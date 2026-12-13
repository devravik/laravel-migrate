#!/usr/bin/env python3
"""Persistent state and source-fingerprint manager for .laravel-migrate/."""

from __future__ import annotations

import argparse
import contextvars
from contextlib import contextmanager
import hashlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt  # type: ignore[import-not-found]
except ImportError:
    msvcrt = None  # type: ignore[assignment]

_CLI_LOCK_TIMEOUT: contextvars.ContextVar[float | None] = contextvars.ContextVar("_CLI_LOCK_TIMEOUT", default=None)


def _default_lock_timeout(override: float | None = None) -> float:
    if override is not None:
        return max(0.0, float(override))
    cli_val = _CLI_LOCK_TIMEOUT.get()
    if cli_val is not None:
        return max(0.0, float(cli_val))
    env_val = os.environ.get("LARAVEL_MIGRATE_LOCK_TIMEOUT", "").strip()
    if env_val:
        try:
            return max(0.0, float(env_val))
        except ValueError:
            pass
    return 5.0

_STATE_ENGINE_DIR = Path(__file__).resolve().parent.parent
if str(_STATE_ENGINE_DIR / "target-adapters") not in sys.path:
    sys.path.insert(0, str(_STATE_ENGINE_DIR / "target-adapters"))
from target_registry import get_target_profile, is_supported_target  # noqa: E402


STATE_SUBDIRS = (
    "audit",
    "contracts",
    "plans/go",
    "plans/rust",
    "progress",
    "verification",
    "deployment",
    "reports",
    "framework-intelligence/go",
    "framework-intelligence/rust",
)

FINGERPRINT_PATTERNS = (
    "composer.json",
    "composer.lock",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    ".env.example",
    "artisan",
    "*.php",
    "phpunit.xml*",
    "pest.php",
    "vite.config.*",
    "webpack.mix.js",
    "Dockerfile*",
    "docker-compose*.yml",
    "bootstrap/**/*.php",
    "routes/**/*.php",
    "database/migrations/**/*.php",
    "database/seeders/**/*.php",
    "database/factories/**/*.php",
    "database/schema/**/*",
    "app/**/*.php",
    "config/**/*.php",
    "lang/**/*",
    "resources/**/*",
    "public/**/*",
    "tests/**/*.php",
    "Modules/**/*.php",
    "packages/**/*.php",
    "src/**/*.php",
    "domain/**/*.php",
    "config/*.yaml",
    "config/*.yml",
    "config/*.json",
    "Makefile",
    "scripts/**/*",
)


_TARGET_FINGERPRINT_PATTERNS: dict[str, tuple[str, ...]] = {
    "go": (
        "go.mod",
        "go.sum",
        "**/*.go",
        ".env.example",
        "Dockerfile*",
        "docker-compose*.yml",
        "docker-compose*.yaml",
        "Makefile",
        "scripts/**/*",
        "deployment/**/*",
        "config/**/*",
        "**/*.sql",
        "**/*.toml",
        "**/*.yaml",
        "**/*.yml",
        "**/*.json",
        "**/*.conf",
        "certs/**/*",
    ),
    "rust": (
        "Cargo.toml",
        "Cargo.lock",
        "**/*.rs",
        ".env.example",
        "Dockerfile*",
        "docker-compose*.yml",
        "docker-compose*.yaml",
        "Makefile",
        "scripts/**/*",
        "deployment/**/*",
        "config/**/*",
        "**/*.sql",
        "**/*.toml",
        "**/*.yaml",
        "**/*.yml",
        "**/*.json",
        "**/*.conf",
        "certs/**/*",
    ),
}

_SECRET_ENV_KEY_RE = re.compile(r"(?:SECRET|PASSWORD|PASS|TOKEN|KEY|CREDENTIAL|PRIVATE|AUTH|DSN)", re.IGNORECASE)


def _compute_nonsecret_config_digest(root: Path) -> str:
    """M67: Digest non-secret config entries & secret key names without storing secret values."""
    entries: list[str] = []
    for rel in (".env.example", "deployment/production.env.example", ".env"):
        p = root / rel
        if not p.is_file():
            continue
        for raw_line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            key = k.strip()
            if _SECRET_ENV_KEY_RE.search(key):
                entries.append(f"{rel}:{key}=<REDACTED>")
            else:
                entries.append(f"{rel}:{key}={v.strip()}")
    return hashlib.sha256("\n".join(sorted(entries)).encode("utf-8")).hexdigest()


def _resolve_fingerprint_patterns(
    base: tuple[str, ...],
    workspace: Path | None,
    config_section: str,
    extra_patterns: tuple[str, ...] | list[str] | None = None,
) -> list[str]:
    patterns = list(base)
    if workspace is not None:
        mig = workspace / ".laravel-migrate"
        cfg_file = mig / "fingerprint-config.json"
        if cfg_file.is_file():
            try:
                cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                for p in cfg.get(config_section) or []:
                    if isinstance(p, str) and p.strip():
                        patterns.append(p.strip())
                for p in cfg.get("extra_patterns") or []:
                    if isinstance(p, str) and p.strip():
                        patterns.append(p.strip())
            except (OSError, json.JSONDecodeError, TypeError):
                pass
        if config_section == "source_patterns":
            inv_file = mig / "audit" / "inventory.json"
            if inv_file.is_file():
                try:
                    inv = json.loads(inv_file.read_text(encoding="utf-8"))
                    for d in inv.get("custom_source_dirs") or []:
                        if isinstance(d, str) and d.strip():
                            patterns.append(f"{d.strip().rstrip('/')}/**/*.php")
                    for p in inv.get("extra_fingerprint_patterns") or []:
                        if isinstance(p, str) and p.strip():
                            patterns.append(p.strip())
                except (OSError, json.JSONDecodeError, TypeError):
                    pass
    if extra_patterns:
        for p in extra_patterns:
            if isinstance(p, str) and p.strip():
                patterns.append(p.strip())
    deduped: list[str] = []
    for p in patterns:
        if p not in deduped:
            deduped.append(p)
    return deduped


def _digest_file_map(files: dict[str, str]) -> str:
    return hashlib.sha256(
        "\n".join(f"{k}:{files[k]}" for k in sorted(files)).encode("utf-8")
    ).hexdigest()


def _default_patterns_for_target(kind: str, workspace: Path | None = None) -> tuple[str, ...]:
    if kind in _TARGET_FINGERPRINT_PATTERNS:
        return _TARGET_FINGERPRINT_PATTERNS[kind]
    profile = get_target_profile(kind, workspace=workspace)
    if not profile:
        raise ValueError(f"Unsupported target kind: {kind}")
    pats: list[str] = list(profile.get("manifest_files") or []) + list(profile.get("lockfiles") or [])
    for ext in profile.get("source_extensions") or [f".{kind}"]:
        pats.append(f"**/*{ext}")
    pats.extend(["Dockerfile*", "docker-compose*.yml", "config/**/*", "deployment/**/*"])
    return tuple(dict.fromkeys(pats))


def compute_target_fingerprint(
    target_dir: Path,
    kind: str,
    *,
    workspace: Path | None = None,
    extra_patterns: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Compute deterministic SHA-256 fingerprint of target source, config & deployment files."""
    base_patterns = _default_patterns_for_target(kind, workspace=workspace)
    files: dict[str, str] = {}
    root = target_dir.resolve()
    patterns = _resolve_fingerprint_patterns(
        base_patterns,
        workspace,
        f"target_patterns_{kind}",
        extra_patterns=extra_patterns,
    )
    for pattern in patterns:
        for file_path in sorted(root.glob(pattern)):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(root).as_posix()
            if any(part in (".git", "vendor", "target", "node_modules", ".laravel-migrate", ".laravel-migrate-generated") for part in Path(rel).parts):
                continue
            if rel not in files:
                files[rel] = hashlib.sha256(file_path.read_bytes()).hexdigest()
    return {
        "schema_version": 1,
        "target_kind": kind,
        "target_path": str(root),
        "generated_at": utc_now(),
        "patterns": patterns,
        "nonsecret_config_sha256": _compute_nonsecret_config_digest(root),
        "file_count": len(files),
        "aggregate_sha256": _digest_file_map(files),
        "files": files,
    }


def _active_target_from_state(ws: Path) -> str | None:
    state_path = ws / ".laravel-migrate" / "state.json"
    if not state_path.is_file():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        val = str(data.get("active_target") or "").strip()
        return val or None
    except (OSError, json.JSONDecodeError):
        return None


def _write_target_fingerprint_unlocked(
    ws: Path,
    kind: str,
    target_dir: Path,
    *,
    fp_data: dict[str, Any] | None = None,
    sync_default: bool | None = None,
) -> dict[str, Any] | None:
    if not target_dir.is_dir() or not is_supported_target(kind, workspace=ws):
        return None
    fp = fp_data if fp_data is not None else compute_target_fingerprint(target_dir, kind, workspace=ws)
    atomic_write_json(ws / ".laravel-migrate" / f"target-fingerprint.{kind}.json", fp)
    if sync_default is None:
        active = _active_target_from_state(ws)
        sync_default = (active is None) or (active == kind)
    if sync_default:
        atomic_write_json(ws / ".laravel-migrate" / "target-fingerprint.json", fp)
    return fp


def record_target_fingerprint(
    workspace: Path,
    kind: str | None = None,
    *,
    extra_patterns: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Record or refresh per-target and active .laravel-migrate/target-fingerprint*.json under exclusive lock."""
    ws = workspace.resolve()
    state = load_state(ws)
    active = str(state.get("active_target") or "").strip() or None
    k = str(kind or active or "")
    if not k or not is_supported_target(k, workspace=ws):
        raise ValueError("No active supported target configured.")
    t_info = (state.get("targets") or {}).get(k) or {}
    t_path_raw = t_info.get("path")
    if not t_path_raw or not Path(str(t_path_raw)).is_dir():
        raise FileNotFoundError(f"Target directory not found for '{k}': {t_path_raw}")
    fp = compute_target_fingerprint(Path(str(t_path_raw)), k, workspace=ws, extra_patterns=extra_patterns)
    with workspace_lock(ws, holder="target_fingerprint"):
        cur_state = load_state(ws)
        cur_active = str(cur_state.get("active_target") or "").strip() or None
        sync_default = (cur_active is None) or (cur_active == k)
        _write_target_fingerprint_unlocked(ws, k, Path(str(t_path_raw)), fp_data=fp, sync_default=sync_default)
        return fp


def check_target_drift(workspace: Path, *, kind: str | None = None, fail_closed: bool = False) -> dict[str, Any]:
    """M51/M67: Detect uncheckpointed modifications to target Go/Rust code, config, and deployment inputs."""
    ws = workspace.resolve()
    mig = ws / ".laravel-migrate"
    resolved_kind = kind
    if not resolved_kind and (mig / "state.json").is_file():
        try:
            resolved_kind = str((json.loads((mig / "state.json").read_text(encoding="utf-8"))).get("active_target") or "") or None
        except (OSError, json.JSONDecodeError):
            resolved_kind = None
    fp_path = mig / f"target-fingerprint.{resolved_kind}.json" if resolved_kind else (mig / "target-fingerprint.json")
    if not fp_path.is_file():
        fp_path = mig / "target-fingerprint.json"
    if not fp_path.is_file():
        return {"has_drift": False, "configured": False, "added_files": [], "removed_files": [], "modified_files": []}
    try:
        saved = json.loads(fp_path.read_text(encoding="utf-8"))
        if not isinstance(saved, dict) or not isinstance(saved.get("files"), dict) or not saved.get("target_path") or not saved.get("target_kind"):
            raise ValueError(f"Malformed target fingerprint: {fp_path}")
        old_files: dict[str, str] = saved["files"]
        expected_agg = _digest_file_map(old_files)
        if saved.get("aggregate_sha256") != expected_agg:
            raise ValueError(f"Corrupt target fingerprint digest in {fp_path}")
        target_path = Path(str(saved["target_path"]))
        if not target_path.is_dir():
            raise FileNotFoundError(f"Target directory does not exist: {target_path}")
        current = compute_target_fingerprint(
            target_path,
            str(saved["target_kind"]),
            workspace=ws,
            extra_patterns=saved.get("patterns"),
        )
    except (OSError, json.JSONDecodeError, ValueError, TypeError, FileNotFoundError) as exc:
        if fail_closed:
            return {
                "has_drift": True,
                "drifted": True,
                "configured": True,
                "fingerprint_corrupt": True,
                "error": str(exc),
                "added_files": [],
                "removed_files": [],
                "modified_files": [],
            }
        raise
    new_files: dict[str, str] = current.get("files", {})
    added = sorted(set(new_files) - set(old_files))
    removed = sorted(set(old_files) - set(new_files))
    modified = sorted(k for k in (set(old_files) & set(new_files)) if old_files[k] != new_files[k])
    cfg_drifted = bool(
        saved.get("nonsecret_config_sha256")
        and saved.get("nonsecret_config_sha256") != current.get("nonsecret_config_sha256")
    )
    drifted = bool(added or removed or modified or cfg_drifted)
    return {
        "has_drift": drifted,
        "drifted": drifted,
        "configured": True,
        "target_kind": saved["target_kind"],
        "config_drifted": cfg_drifted,
        "saved_sha256": saved.get("aggregate_sha256"),
        "current_sha256": current.get("aggregate_sha256"),
        "added_files": added,
        "removed_files": removed,
        "modified_files": modified,
    }


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically with fsync to avoid corrupting state on interruption."""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


class StateLockError(RuntimeError):
    """Raised when a workspace migration lock is already held by another active process."""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            process_query_limited = 0x1000
            still_active = 259
            handle = kernel32.OpenProcess(process_query_limited, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return int(exit_code.value) == still_active
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _acquire_file_lock_nb(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    if msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError(str(exc)) from exc
        return
    raise RuntimeError("No supported file locking backend available on this platform.")


def _release_file_lock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def inspect_workspace_lock(workspace: Path) -> dict[str, Any]:
    """Inspect .laravel-migrate/.state.lock & lock metadata without blocking."""
    ws = workspace.resolve()
    mig = ws / ".laravel-migrate"
    lock_file = mig / ".state.lock"
    meta_file = mig / "progress" / "lock.json"
    meta: dict[str, Any] = {}
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
    locked = False
    if lock_file.is_file():
        fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                _acquire_file_lock_nb(fd)
                _release_file_lock(fd)
            except BlockingIOError:
                locked = True
        finally:
            os.close(fd)
    pid = int(meta.get("pid") or 0) if isinstance(meta, dict) else 0
    return {
        "locked": locked,
        "stale": bool(meta) and (not locked) and bool(pid and not _pid_alive(pid)),
        "metadata": meta,
    }


@contextmanager
def workspace_lock(workspace: Path, holder: str = "agent", timeout_seconds: float | None = None):
    """Advisory non-blocking-with-timeout exclusive lock guarding concurrent .laravel-migrate state mutations."""
    ws = workspace.resolve()
    mig = ws / ".laravel-migrate"
    mig.mkdir(parents=True, exist_ok=True)
    lock_file = mig / ".state.lock"
    meta_file = mig / "progress" / "lock.json"
    meta_file.parent.mkdir(parents=True, exist_ok=True)

    resolved_timeout = _default_lock_timeout(timeout_seconds)
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + resolved_timeout
    acquired = False
    try:
        while True:
            try:
                _acquire_file_lock_nb(fd)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise StateLockError(
                        f"Workspace lock held by another active migration process ({lock_file})"
                    )
                time.sleep(0.02)
        stale_meta_cleared = meta_file.is_file()
        atomic_write_json(
            meta_file,
            {"pid": os.getpid(), "holder": holder, "acquired_at": utc_now()},
        )
        yield {"stale_lock_cleared": stale_meta_cleared}
    finally:
        if acquired:
            try:
                if meta_file.is_file():
                    meta_file.unlink()
            except OSError:
                pass
            try:
                _release_file_lock(fd)
            except OSError:
                pass
        os.close(fd)


def _mutate_state_unlocked(ws: Path, mutator: Any) -> dict[str, Any]:
    """Read, mutate, bump revision, and atomically write state.json (caller MUST hold workspace_lock)."""
    state = load_state(ws)
    mutator(state)
    state["state_revision"] = int(state.get("state_revision") or 0) + 1
    state["updated_at"] = utc_now()
    atomic_write_json(ws / ".laravel-migrate" / "state.json", state)
    return state


def save_state_locked(
    workspace: Path,
    mutator: Any,
    *,
    holder: str = "state_mutator",
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Mutate .laravel-migrate/state.json safely under exclusive lock with monotonic state_revision."""
    ws = workspace.resolve()
    with workspace_lock(ws, holder=holder, timeout_seconds=timeout_seconds):
        return _mutate_state_unlocked(ws, mutator)


def _sync_top_level_in_flight(st: dict[str, Any]) -> None:
    in_flight_map = st.get("in_flight_checkpoints")
    if not isinstance(in_flight_map, dict):
        st["in_flight_checkpoint"] = None
        return
    act = str(st.get("active_target") or "").strip()
    if act and isinstance(in_flight_map.get(act), dict):
        st["in_flight_checkpoint"] = dict(in_flight_map[act])
        return
    for val in in_flight_map.values():
        if isinstance(val, dict):
            st["in_flight_checkpoint"] = dict(val)
            return
    st["in_flight_checkpoint"] = None


def _append_journal_unlocked(journal_path: Path, event: dict[str, Any]) -> None:
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    with journal_path.open("a", encoding="utf-8") as jf:
        jf.write(json.dumps(event) + "\n")
        jf.flush()
        os.fsync(jf.fileno())


def begin_feature_checkpoint(
    workspace: Path,
    feature_id: str,
    step_name: str,
    holder: str = "migrate",
    *,
    target: str | None = None,
) -> dict[str, Any]:
    """Record start of a migration step atomically with crash-recovery journal entry."""
    ws = workspace.resolve()
    journal_path = ws / ".laravel-migrate" / "progress" / "journal.jsonl"
    now = utc_now()
    resolved_target: list[str] = []

    def _mutate(st: dict[str, Any]) -> None:
        tgt = str(target or st.get("active_target") or "default")
        resolved_target[:] = [tgt]
        prev_tgt = ((st.get("features_by_target") or {}).get(tgt) or {}).get(feature_id) or {}
        fw_ev = prev_tgt.get("framework_evidence") or ((st.get("framework_evidence_by_target") or {}).get(tgt) or {}).get(feature_id)
        entry: dict[str, Any] = {
            "status": "in_progress",
            "target": tgt if tgt != "default" else None,
            "notes": f"In progress: {step_name}",
            "updated_at": now,
        }
        if isinstance(fw_ev, dict) and fw_ev:
            entry["framework_evidence"] = dict(fw_ev)
        st.setdefault("features", {})[feature_id] = dict(entry)
        st.setdefault("features_by_target", {}).setdefault(tgt, {})[feature_id] = dict(entry)
        ckpt = {
            "feature_id": feature_id,
            "target": tgt if tgt != "default" else None,
            "step": step_name,
            "started_at": now,
            "pid": os.getpid(),
        }
        st.setdefault("in_flight_checkpoints", {})[tgt] = dict(ckpt)
        st.setdefault("in_flight_by_target", {})[tgt] = dict(ckpt)
        act_t_name = str(st.get("active_target") or "default")
        if tgt == act_t_name or not isinstance(st.get("in_flight_checkpoint"), dict):
            st["in_flight_checkpoint"] = dict(ckpt)

    with workspace_lock(ws, holder=holder):
        st = _mutate_state_unlocked(ws, _mutate)
        _append_journal_unlocked(
            journal_path,
            {
                "event": "begin",
                "target": resolved_target[0] if resolved_target else None,
                "feature_id": feature_id,
                "step": step_name,
                "ts": now,
            },
        )

    act_t = str(resolved_target[0] if resolved_target and resolved_target[0] != "default" else (st.get("active_target") or ""))
    t_path_raw = ((st.get("targets") or {}).get(act_t) or {}).get("path") if act_t else None
    if t_path_raw and Path(str(t_path_raw)).is_dir() and is_supported_target(act_t, workspace=ws):
        fp = compute_target_fingerprint(Path(str(t_path_raw)), act_t, workspace=ws)
        with workspace_lock(ws, holder=f"{holder}_fingerprint"):
            cur_active = _active_target_from_state(ws)
            _write_target_fingerprint_unlocked(
                ws,
                act_t,
                Path(str(t_path_raw)),
                fp_data=fp,
                sync_default=(cur_active is None or cur_active == act_t),
            )
    return st


def complete_feature_checkpoint(
    workspace: Path,
    feature_id: str,
    step_name: str,
    *,
    status: str = "implemented",
    notes: str | None = None,
    holder: str = "migrate",
    target: str | None = None,
) -> dict[str, Any]:
    """Complete an in-flight checkpoint atomically and clear crash recovery pointer."""
    ws = workspace.resolve()
    journal_path = ws / ".laravel-migrate" / "progress" / "journal.jsonl"
    now = utc_now()
    resolved_target: list[str] = []

    def _mutate(st: dict[str, Any]) -> None:
        tgt = str(target or st.get("active_target") or "default")
        expected_tgt = tgt if tgt != "default" else None
        resolved_target[:] = [tgt]
        prev_tgt = ((st.get("features_by_target") or {}).get(tgt) or {}).get(feature_id) or {}
        fw_ev = prev_tgt.get("framework_evidence") or ((st.get("framework_evidence_by_target") or {}).get(tgt) or {}).get(feature_id)
        entry: dict[str, Any] = {
            "status": status,
            "target": expected_tgt,
            "notes": notes or f"Completed step: {step_name}",
            "updated_at": now,
        }
        if isinstance(fw_ev, dict) and fw_ev:
            entry["framework_evidence"] = dict(fw_ev)
        st.setdefault("features", {})[feature_id] = dict(entry)
        st.setdefault("features_by_target", {}).setdefault(tgt, {})[feature_id] = dict(entry)

        in_flight_map = st.get("in_flight_checkpoints")
        if isinstance(in_flight_map, dict):
            cur_tgt_ckpt = in_flight_map.get(tgt)
            if (
                isinstance(cur_tgt_ckpt, dict)
                and cur_tgt_ckpt.get("feature_id") == feature_id
                and cur_tgt_ckpt.get("target") in (None, expected_tgt)
            ):
                in_flight_map.pop(tgt, None)

        legacy_map = st.get("in_flight_by_target")
        if isinstance(legacy_map, dict):
            cur_legacy = legacy_map.get(tgt)
            if (
                isinstance(cur_legacy, dict)
                and cur_legacy.get("feature_id") == feature_id
                and cur_legacy.get("target") in (None, expected_tgt)
            ):
                legacy_map[tgt] = None

        top_ckpt = st.get("in_flight_checkpoint")
        if (
            isinstance(top_ckpt, dict)
            and top_ckpt.get("feature_id") == feature_id
            and top_ckpt.get("target") in (None, expected_tgt)
        ):
            _sync_top_level_in_flight(st)

    with workspace_lock(ws, holder=holder):
        st = _mutate_state_unlocked(ws, _mutate)
        _append_journal_unlocked(
            journal_path,
            {
                "event": "complete",
                "target": resolved_target[0] if resolved_target else None,
                "feature_id": feature_id,
                "step": step_name,
                "status": status,
                "ts": now,
            },
        )

    act_t = str(resolved_target[0] if resolved_target and resolved_target[0] != "default" else (st.get("active_target") or ""))
    t_path_raw = ((st.get("targets") or {}).get(act_t) or {}).get("path") if act_t else None
    if t_path_raw and Path(str(t_path_raw)).is_dir() and is_supported_target(act_t, workspace=ws):
        fp = compute_target_fingerprint(Path(str(t_path_raw)), act_t, workspace=ws)
        with workspace_lock(ws, holder=f"{holder}_fingerprint"):
            cur_active = _active_target_from_state(ws)
            _write_target_fingerprint_unlocked(
                ws,
                act_t,
                Path(str(t_path_raw)),
                fp_data=fp,
                sync_default=(cur_active is None or cur_active == act_t),
            )
    return st


def _read_journal_latest(journal_path: Path) -> tuple[dict[tuple[str, str], dict[str, Any]], int]:
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    entries_read = 0
    if not journal_path.is_file():
        return latest, entries_read
    try:
        lines = journal_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return latest, entries_read
    for line in lines:
        s = line.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        fid = str(ev.get("feature_id") or "").strip()
        event = str(ev.get("event") or "").strip()
        if not fid or event not in ("begin", "complete"):
            continue
        tgt = str(ev.get("target") or "default").strip() or "default"
        latest[(tgt, fid)] = ev
        entries_read += 1
    return latest, entries_read


def resume_from_crash(workspace: Path, *, target: str | None = None) -> dict[str, Any]:
    """Recover from an interrupted migration inside exclusive lock, enforcing fail-closed source & target drift checks."""
    ws = workspace.resolve()
    mig = ws / ".laravel-migrate"
    journal_path = mig / "progress" / "journal.jsonl"

    cleaned_tmp: list[str] = []
    journal_reconciled: list[dict[str, Any]] = []
    journal_latest, journal_entries_read = _read_journal_latest(journal_path)

    def _reconcile_and_resume(st: dict[str, Any]) -> None:
        st["last_resumed_at"] = utc_now()
        f_by_t = st.setdefault("features_by_target", {})
        f_top = st.setdefault("features", {})
        in_flight_map = st.setdefault("in_flight_checkpoints", {})
        legacy_in_flight = st.setdefault("in_flight_by_target", {})
        fw_by_t = st.get("framework_evidence_by_target") or {}

        for (tgt, fid), ev in journal_latest.items():
            expected_tgt = tgt if tgt != "default" else None
            tgt_feats = f_by_t.setdefault(tgt, {})
            cur_rec = tgt_feats.get(fid) if isinstance(tgt_feats.get(fid), dict) else None
            cur_status = str(cur_rec.get("status") or "") if cur_rec else ""
            ev_kind = ev.get("event")
            fw_ev = (cur_rec or {}).get("framework_evidence") or (fw_by_t.get(tgt) or {}).get(fid)

            if ev_kind == "complete":
                target_status = str(ev.get("status") or "implemented")
                if cur_rec is None or cur_status in ("", "planned", "in_progress"):
                    new_rec: dict[str, Any] = {
                        "status": target_status,
                        "target": expected_tgt,
                        "notes": f"Reconciled from journal: {ev.get('step') or 'complete'}",
                        "updated_at": str(ev.get("ts") or utc_now()),
                    }
                    if isinstance(fw_ev, dict) and fw_ev:
                        new_rec["framework_evidence"] = dict(fw_ev)
                    tgt_feats[fid] = dict(new_rec)
                    if fid not in f_top or (isinstance(f_top.get(fid), dict) and f_top[fid].get("target") in (None, expected_tgt)):
                        f_top[fid] = dict(new_rec)
                    if isinstance(in_flight_map.get(tgt), dict) and in_flight_map[tgt].get("feature_id") == fid:
                        in_flight_map.pop(tgt, None)
                    if isinstance(legacy_in_flight.get(tgt), dict) and legacy_in_flight[tgt].get("feature_id") == fid:
                        legacy_in_flight[tgt] = None
                    journal_reconciled.append({"target": tgt, "feature_id": fid, "event": "complete", "status": target_status})
            elif ev_kind == "begin":
                if cur_rec is None or cur_status in ("", "planned"):
                    step = str(ev.get("step") or "implement")
                    ts = str(ev.get("ts") or utc_now())
                    new_rec = {
                        "status": "in_progress",
                        "target": expected_tgt,
                        "notes": f"Reconciled in_progress from journal: {step}",
                        "updated_at": ts,
                    }
                    if isinstance(fw_ev, dict) and fw_ev:
                        new_rec["framework_evidence"] = dict(fw_ev)
                    tgt_feats[fid] = dict(new_rec)
                    if fid not in f_top or (isinstance(f_top.get(fid), dict) and f_top[fid].get("target") in (None, expected_tgt)):
                        f_top[fid] = dict(new_rec)
                    if not isinstance(in_flight_map.get(tgt), dict):
                        ckpt = {
                            "feature_id": fid,
                            "target": expected_tgt,
                            "step": step,
                            "started_at": ts,
                            "pid": 0,
                        }
                        in_flight_map[tgt] = dict(ckpt)
                        legacy_in_flight[tgt] = dict(ckpt)
                    journal_reconciled.append({"target": tgt, "feature_id": fid, "event": "begin", "status": "in_progress"})

        _sync_top_level_in_flight(st)

    with workspace_lock(ws, holder="crash_recovery") as lock_ctx:
        tmp_candidates: list[Path] = []
        for pat in (".state.json.*", ".source-fingerprint.json.*", ".target-fingerprint*.json.*"):
            tmp_candidates.extend(sorted(mig.glob(pat)))
        ver_dir = mig / "verification"
        if ver_dir.is_dir():
            tmp_candidates.extend(sorted(ver_dir.rglob(".*.json.*")))
        seen_tmp: set[Path] = set()
        for p in tmp_candidates:
            if p in seen_tmp or not p.is_file():
                continue
            seen_tmp.add(p)
            try:
                p.unlink()
                cleaned_tmp.append(p.relative_to(mig).as_posix())
            except OSError:
                pass

        stale_lock_cleared = bool(lock_ctx.get("stale_lock_cleared")) if isinstance(lock_ctx, dict) else False
        state = _mutate_state_unlocked(ws, _reconcile_and_resume)
        active_target = target or state.get("active_target")
        features_by_tgt = (state.get("features_by_target") or {}).get(str(active_target)) if active_target else None
        if isinstance(features_by_tgt, dict) and features_by_tgt:
            features = features_by_tgt
        else:
            raw_feats = state.get("features") or {}
            features = {
                fid: meta
                for fid, meta in raw_feats.items()
                if not active_target or not isinstance(meta, dict) or meta.get("target") in (None, active_target)
            }
        plan_order: list[str] = []
        if active_target:
            plan_p = mig / "plans" / str(active_target) / "plan.json"
            if plan_p.is_file():
                try:
                    plan_data = json.loads(plan_p.read_text(encoding="utf-8"))
                    plan_order = [
                        str(f.get("feature_id") or f.get("feature"))
                        for f in (plan_data.get("features") or [])
                        if isinstance(f, dict) and (f.get("feature_id") or f.get("feature"))
                    ]
                except (OSError, json.JSONDecodeError):
                    plan_order = []

        all_ids = plan_order + [fid for fid in sorted(features) if fid not in plan_order]
        completed = [fid for fid in all_ids if (features.get(fid) or {}).get("status") in ("implemented", "verified")]
        interrupted = [fid for fid in all_ids if (features.get(fid) or {}).get("status") == "in_progress"]
        in_flight: dict[str, Any] | None = None
        if active_target:
            tgt_key = str(active_target)
            cand_ckpt = (state.get("in_flight_checkpoints") or {}).get(tgt_key) or (state.get("in_flight_by_target") or {}).get(tgt_key)
            if isinstance(cand_ckpt, dict):
                in_flight = cand_ckpt
            else:
                top_ckpt = state.get("in_flight_checkpoint")
                if isinstance(top_ckpt, dict) and top_ckpt.get("target") in (None, tgt_key):
                    in_flight = top_ckpt
        else:
            in_flight = state.get("in_flight_checkpoint")
        if (
            isinstance(in_flight, dict)
            and in_flight.get("feature_id")
            and (not active_target or in_flight.get("target") in (None, active_target))
            and in_flight["feature_id"] not in interrupted
            and in_flight["feature_id"] not in completed
        ):
            interrupted.insert(0, str(in_flight["feature_id"]))
        pending = [fid for fid in all_ids if fid not in completed and fid not in interrupted]

    drift = check_source_drift(ws, fail_closed=True)
    target_drift = check_target_drift(ws, kind=str(active_target) if active_target else None, fail_closed=True)

    source_drifted = bool(drift.get("has_drift", True))
    target_drifted = bool(target_drift.get("has_drift", False))
    return {
        "resumable": (not source_drifted) and (not target_drifted),
        "cleaned_temp_files": cleaned_tmp,
        "stale_lock_cleared": stale_lock_cleared,
        "journal_entries_read": journal_entries_read,
        "journal_reconciled": journal_reconciled,
        "completed_features": completed,
        "interrupted_features": interrupted,
        "pending_features": pending,
        "next_feature_to_resume": (interrupted[0] if interrupted else (pending[0] if pending else None)),
        "in_flight_checkpoint": in_flight,
        "source_drift": drift,
        "target_drift": target_drift,
        "state_revision": state.get("state_revision", 1),
    }


def _is_excluded_source_file(source_dir: Path, rel: str) -> bool:
    parts = Path(rel).parts
    if any(part in (".git", "vendor", "node_modules") for part in parts):
        return True
    if len(parts) >= 2 and parts[0] == "public" and parts[1] == "build":
        return True
    probe = source_dir
    for part in parts:
        probe = probe / part
        if probe.is_symlink():
            return True
    return False


def compute_source_fingerprint(
    source_dir: Path,
    *,
    workspace: Path | None = None,
    extra_patterns: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Compute SHA-256 fingerprint of key Laravel PHP source files (configurable & inventory-derived)."""
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Source directory does not exist: {source_dir}")
    files: dict[str, str] = {}
    patterns = _resolve_fingerprint_patterns(
        FINGERPRINT_PATTERNS,
        workspace,
        "source_patterns",
        extra_patterns=extra_patterns,
    )
    for pattern in patterns:
        for file_path in sorted(source_dir.glob(pattern)):
            if file_path.is_file():
                rel = file_path.relative_to(source_dir).as_posix()
                if rel in files or _is_excluded_source_file(source_dir, rel):
                    continue
                digest = hashlib.sha256(file_path.read_bytes()).hexdigest()
                files[rel] = digest

    aggregate = _digest_file_map(files)

    return {
        "schema_version": 1,
        "source_path": str(source_dir.resolve()),
        "generated_at": utc_now(),
        "patterns": patterns,
        "file_count": len(files),
        "aggregate_sha256": aggregate,
        "files": files,
    }


def load_state(workspace: Path) -> dict[str, Any]:
    state_path = workspace / ".laravel-migrate" / "state.json"
    if not state_path.is_file():
        raise FileNotFoundError(f"State file not found: {state_path}")
    return json.loads(state_path.read_text(encoding="utf-8"))


def init_workspace(
    workspace: Path,
    source_path: Path | None = None,
    go_target: Path | None = None,
    rust_target: Path | None = None,
    active_target: str | None = None,
) -> dict[str, Any]:
    """Initialize .laravel-migrate/ directory tree, state.json, and source/target fingerprints."""
    ws = workspace.resolve()
    mig_dir = ws / ".laravel-migrate"
    for sub in STATE_SUBDIRS:
        (mig_dir / sub).mkdir(parents=True, exist_ok=True)

    state_path = mig_dir / "state.json"
    with workspace_lock(ws, holder="init_workspace"):
        existing: dict[str, Any] = {}
        if state_path.is_file():
            existing = json.loads(state_path.read_text(encoding="utf-8"))

        now = utc_now()
        resolved_source = (
            str(source_path.resolve())
            if source_path
            else existing.get("source", {}).get("path")
        )

        targets = existing.get("targets", {"go": None, "rust": None})
        if go_target:
            targets["go"] = {"path": str(go_target.resolve()), "status": "detected"}
        if rust_target:
            targets["rust"] = {"path": str(rust_target.resolve()), "status": "detected"}

        state: dict[str, Any] = {
            "schema_version": 1,
            "workspace_root": str(ws),
            "created_at": existing.get("created_at", now),
            "updated_at": now,
            "state_revision": int(existing.get("state_revision") or 0) + 1,
            "phase": existing.get("phase", "audited" if resolved_source else "initialized"),
            "active_target": active_target or existing.get("active_target"),
            "source": {
                "path": resolved_source,
                "framework": "laravel-php",
            },
            "targets": targets,
            "milestones": existing.get(
                "milestones",
                {
                    "M1_audit": "completed" if resolved_source else "pending",
                    "M2_framework_intelligence": "pending",
                    "M3_contracts_and_verification": "pending",
                    "M4_go_migration": "pending",
                    "M5_rust_migration": "pending",
                    "M6_deployment_readiness": "pending",
                },
            ),
            "plan_approval": existing.get(
                "plan_approval",
                {
                    "status": "pending",
                    "target": None,
                    "plan_sha256": None,
                    "package_decisions": {},
                    "approved_at": None,
                },
            ),
            "plan_approvals": existing.get("plan_approvals", {}),
            "scope_changes": existing.get("scope_changes", []),
            "features": existing.get("features", {}),
            "features_by_target": existing.get("features_by_target", {}),
            "in_flight_checkpoint": existing.get("in_flight_checkpoint"),
            "in_flight_checkpoints": existing.get("in_flight_checkpoints", {}),
            "in_flight_by_target": existing.get("in_flight_by_target", {}),
            "framework_evidence": existing.get("framework_evidence", {}),
            "framework_evidence_by_target": existing.get("framework_evidence_by_target", {}),
        }

        atomic_write_json(state_path, state)

    # Compute expensive SHA-256 fingerprints outside workspace_lock
    source_fp: dict[str, Any] | None = None
    if source_path and source_path.is_dir():
        source_fp = compute_source_fingerprint(source_path, workspace=ws)

    target_fps: dict[str, tuple[Path, dict[str, Any]]] = {}
    for t_kind, t_meta in (state.get("targets") or {}).items():
        if t_kind and is_supported_target(str(t_kind), workspace=ws) and isinstance(t_meta, dict) and t_meta.get("path"):
            t_dir = Path(str(t_meta["path"]))
            if t_dir.is_dir():
                target_fps[str(t_kind)] = (t_dir, compute_target_fingerprint(t_dir, str(t_kind), workspace=ws))

    if source_fp is not None or target_fps:
        with workspace_lock(ws, holder="init_workspace_fingerprints"):
            if source_fp is not None:
                atomic_write_json(mig_dir / "source-fingerprint.json", source_fp)
            cur_active = _active_target_from_state(ws)
            for t_kind, (t_dir, t_fp) in target_fps.items():
                sync_default = (cur_active is None) or (cur_active == t_kind)
                _write_target_fingerprint_unlocked(ws, t_kind, t_dir, fp_data=t_fp, sync_default=sync_default)

    return state


def update_target(
    workspace: Path,
    kind: str,
    target_path: Path,
    status: str = "configured",
    framework_version: str | None = None,
) -> dict[str, Any]:
    ws = workspace.resolve()
    if not is_supported_target(kind, workspace=ws):
        raise ValueError(f"Unsupported target kind: {kind}")
    resolved_tgt = target_path.resolve()

    def _mut(state: dict[str, Any]) -> None:
        state.setdefault("targets", {})[kind] = {
            "path": str(resolved_tgt),
            "status": status,
            "framework_version": framework_version,
            "updated_at": utc_now(),
        }
        state["active_target"] = kind

    target_fp = compute_target_fingerprint(resolved_tgt, kind, workspace=ws) if resolved_tgt.is_dir() else None
    with workspace_lock(ws, holder="update_target"):
        state = _mutate_state_unlocked(ws, _mut)
        if target_fp is not None:
            _write_target_fingerprint_unlocked(ws, kind, resolved_tgt, fp_data=target_fp, sync_default=True)
        return state


def update_feature(
    workspace: Path,
    feature_id: str,
    status: str,
    target: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    allowed = {
        "planned",
        "in_progress",
        "implemented",
        "verified",
        "partially_verified",
        "unverified",
        "blocked",
        "failed",
    }
    if status not in allowed:
        raise ValueError(f"Invalid status '{status}'. Expected one of: {sorted(allowed)}")

    ws = workspace.resolve()

    def _mut(state: dict[str, Any]) -> None:
        tgt = str(target or state.get("active_target") or "default")
        entry: dict[str, Any] = {
            "status": status,
            "target": target or state.get("active_target"),
            "notes": notes,
            "updated_at": utc_now(),
        }
        prev_tgt = ((state.get("features_by_target") or {}).get(tgt) or {}).get(feature_id) or {}
        if prev_tgt.get("framework_evidence"):
            entry["framework_evidence"] = prev_tgt["framework_evidence"]
        features = state.setdefault("features", {})
        features[feature_id] = entry
        state.setdefault("features_by_target", {}).setdefault(tgt, {})[feature_id] = dict(entry)

    return save_state_locked(ws, _mut, holder="update_feature")


def update_milestone(workspace: Path, milestone: str, status: str) -> dict[str, Any]:
    allowed = {"pending", "in_progress", "completed", "blocked", "failed"}
    if status not in allowed:
        raise ValueError(f"Invalid milestone status '{status}'. Expected one of: {sorted(allowed)}")

    ws = workspace.resolve()

    def _mut(state: dict[str, Any]) -> None:
        state.setdefault("milestones", {})[milestone] = status

    return save_state_locked(ws, _mut, holder="update_milestone")


def check_source_drift(workspace: Path, *, fail_closed: bool = False) -> dict[str, Any]:
    """Compare live PHP source files against stored source-fingerprint.json (M51 fail-closed option)."""
    ws = workspace.resolve()
    fp_path = ws / ".laravel-migrate" / "source-fingerprint.json"
    try:
        if not fp_path.is_file():
            raise FileNotFoundError(f"Fingerprint not found: {fp_path}")

        saved = json.loads(fp_path.read_text(encoding="utf-8"))
        if not isinstance(saved, dict) or not isinstance(saved.get("files"), dict) or not saved.get("source_path"):
            raise ValueError(f"Malformed source fingerprint: {fp_path}")
        old_files: dict[str, str] = saved["files"]
        expected_agg = _digest_file_map(old_files)
        if saved.get("aggregate_sha256") != expected_agg:
            raise ValueError(f"Corrupt source fingerprint digest in {fp_path}")

        source_path = Path(str(saved["source_path"]))
        current = compute_source_fingerprint(
            source_path,
            workspace=ws,
            extra_patterns=saved.get("patterns"),
        )
    except (FileNotFoundError, OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        if fail_closed:
            return {
                "has_drift": True,
                "drifted": True,
                "fingerprint_corrupt": True,
                "error": str(exc),
                "saved_sha256": None,
                "current_sha256": None,
                "added_files": [],
                "removed_files": [],
                "modified_files": [],
            }
        raise

    new_files: dict[str, str] = current.get("files", {})

    added = sorted(set(new_files) - set(old_files))
    removed = sorted(set(old_files) - set(new_files))
    modified = sorted(k for k in (set(old_files) & set(new_files)) if old_files[k] != new_files[k])
    drifted = bool(added or removed or modified)

    return {
        "has_drift": drifted,
        "drifted": drifted,
        "fingerprint_corrupt": False,
        "saved_sha256": saved.get("aggregate_sha256"),
        "current_sha256": current.get("aggregate_sha256"),
        "added_files": added,
        "removed_files": removed,
        "modified_files": modified,
    }


def _plan_sha256(plan_path: Path) -> str:
    return hashlib.sha256(plan_path.read_bytes()).hexdigest()


def approve_plan(
    workspace: Path,
    target: str,
    package_decisions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Record explicit developer approval of plan.json, discovery evidence hash, and package decisions."""
    ws = workspace.resolve()
    if not is_supported_target(target, workspace=ws):
        raise ValueError(f"Unsupported target: {target}")

    plan_dir = ws / ".laravel-migrate" / "plans" / target
    plan_path = plan_dir / "plan.json"
    evidence_path = plan_dir / "package-discovery-evidence.json"

    def _mut(state: dict[str, Any]) -> None:
        if not plan_path.is_file():
            raise FileNotFoundError(f"Migration plan not found: {plan_path}")

        plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
        approvals = state.setdefault("plan_approvals", {})
        prior_tgt_approval = approvals.get(target)
        if not isinstance(prior_tgt_approval, dict):
            legacy = state.get("plan_approval") or {}
            prior_tgt_approval = legacy if legacy.get("target") == target else {}
        existing_decisions = dict(prior_tgt_approval.get("package_decisions") or {})
        merged_decisions = {**existing_decisions, **(package_decisions or {})}

        required_pkgs = list(plan_data.get("decisions_required_packages") or [])
        missing = [p for p in required_pkgs if not str(merged_decisions.get(p, "")).strip()]
        if missing:
            raise ValueError(
                f"Developer decisions required before plan approval for packages: {missing}"
            )

        plan_sha = _plan_sha256(plan_path)
        ev_sha = _plan_sha256(evidence_path) if evidence_path.is_file() else None
        ev_data = json.loads(evidence_path.read_text(encoding="utf-8")) if evidence_path.is_file() else {}
        ev_by_pkg = {
            str(item.get("package")): item
            for item in (ev_data.get("packages") or plan_data.get("package_compatibility") or [])
            if isinstance(item, dict) and item.get("package")
        }
        now_ts = utc_now()
        decision_records: dict[str, dict[str, Any]] = {}
        for pkg_name, strategy in sorted(merged_decisions.items()):
            pkg_meta = ev_by_pkg.get(pkg_name) or {}
            decision_records[pkg_name] = {
                "package": pkg_name,
                "chosen_strategy": strategy,
                "verification_status": pkg_meta.get("verification_status", "unverified"),
                "classification": pkg_meta.get("classification", "unknown"),
                "discovery_timestamp": pkg_meta.get("discovery_timestamp") or ev_data.get("discovery_timestamp"),
                "discovery_evidence_sha256": ev_sha,
                "plan_sha256": plan_sha,
                "recorded_at": now_ts,
            }

        approval_record = {
            "status": "approved",
            "approved": True,
            "target": target,
            "plan_sha256": plan_sha,
            "discovery_evidence_sha256": ev_sha,
            "package_decisions": merged_decisions,
            "decision_records": decision_records,
            "approved_at": now_ts,
        }
        state["active_target"] = target
        approvals[target] = dict(approval_record)
        state["plan_approval"] = approval_record
        history = list(state.get("decision_history") or [])
        history.append(
            {
                "event": "plan_approved",
                "target": target,
                "plan_sha256": plan_sha,
                "discovery_evidence_sha256": ev_sha,
                "decisions": decision_records,
                "approved_at": now_ts,
            }
        )
        state["decision_history"] = history

    return save_state_locked(ws, _mut, holder="approve_plan")


def propose_scope_change(
    workspace: Path,
    kind: str,
    item: str,
    reason: str,
    confirm: bool = False,
    *,
    target: str | None = None,
) -> dict[str, Any]:
    """Record an out-of-plan discovery (pending user confirmation or confirmed)."""
    allowed_kinds = {"new_feature", "new_package", "architecture_change", "schema_change"}
    if kind not in allowed_kinds:
        raise ValueError(f"Invalid scope change kind '{kind}'. Expected one of: {sorted(allowed_kinds)}")

    ws = workspace.resolve()

    def _mut(state: dict[str, Any]) -> None:
        changes: list[dict[str, Any]] = list(state.get("scope_changes") or [])
        now = utc_now()
        updated = False
        for entry in changes:
            if entry.get("kind") == kind and entry.get("item") == item:
                entry["reason"] = reason
                entry["status"] = "confirmed" if confirm else "pending_confirmation"
                entry["updated_at"] = now
                if target:
                    entry["target"] = target
                updated = True
                break

        if not updated:
            changes.append(
                {
                    "kind": kind,
                    "item": item,
                    "reason": reason,
                    **({"target": target} if target else {}),
                    "status": "confirmed" if confirm else "pending_confirmation",
                    "created_at": now,
                    "updated_at": now,
                }
            )

        state["scope_changes"] = changes
        if confirm:
            approval = state.get("plan_approval") or {}
            approvals = state.setdefault("plan_approvals", {})
            tgt = target or approval.get("target") or state.get("active_target")
            if tgt:
                plan_path = ws / ".laravel-migrate" / "plans" / str(tgt) / "plan.json"
                tgt_app = approvals.get(str(tgt)) or (approval if approval.get("target") == tgt else None)
                if plan_path.is_file() and isinstance(tgt_app, dict) and tgt_app.get("status") == "approved":
                    plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
                    req_pkgs = list(plan_data.get("decisions_required_packages") or [])
                    decs = tgt_app.get("package_decisions") or {}
                    missing = [p for p in req_pkgs if not str(decs.get(p, "")).strip()]
                    if missing:
                        raise ValueError(
                            f"Scope change introduced undecided packages requiring approve-plan: {missing}"
                        )
                    new_sha = _plan_sha256(plan_path)
                    tgt_app["plan_sha256"] = new_sha
                    approvals[str(tgt)] = tgt_app
                    if approval.get("target") == tgt:
                        approval["plan_sha256"] = new_sha
                        state["plan_approval"] = approval

    return save_state_locked(ws, _mut, holder="propose_scope_change")


def check_plan_gate(workspace: Path, target: str | None = None) -> dict[str, Any]:
    """Verify plan is approved, unmodified since approval, and has no unconfirmed scope changes."""
    ws = workspace.resolve()
    state = load_state(ws)
    legacy_approval = state.get("plan_approval") or {}
    tgt = target or state.get("active_target") or legacy_approval.get("target")
    approvals = state.get("plan_approvals") or {}
    approval = approvals.get(str(tgt)) if (tgt and isinstance(approvals.get(str(tgt)), dict)) else legacy_approval

    pending_changes = [
        c
        for c in (state.get("scope_changes") or [])
        if c.get("status") == "pending_confirmation"
        and (not tgt or c.get("target") in (None, tgt))
    ]
    if pending_changes:
        return {
            "allowed": False,
            "reason": f"Unconfirmed out-of-plan scope change(s): {[c['item'] for c in pending_changes]}. Inform user and confirm before proceeding.",
            "pending_scope_changes": pending_changes,
        }

    if approval.get("status") != "approved":
        return {
            "allowed": False,
            "reason": "Migration plan is not approved yet. Present plan and package decisions to developer and run approve-plan first.",
            "pending_scope_changes": [],
        }

    if tgt and approval.get("target") and approval.get("target") != tgt:
        return {
            "allowed": False,
            "reason": f"Approved plan target is '{approval.get('target')}', not '{tgt}'.",
            "pending_scope_changes": [],
        }

    if tgt:
        plan_path = ws / ".laravel-migrate" / "plans" / str(tgt) / "plan.json"
        if plan_path.is_file() and approval.get("plan_sha256") != _plan_sha256(plan_path):
            return {
                "allowed": False,
                "reason": "plan.json changed after approval. Re-present changes to developer and re-run approve-plan.",
                "pending_scope_changes": [],
            }

    return {"allowed": True, "reason": "", "pending_scope_changes": []}


def record_framework_evidence(
    workspace: Path,
    feature_id: str,
    framework: str,
    framework_version: str,
    loaded_instructions: list[str],
    documentation_references: list[str] | None = None,
    implementation_reviewed: bool = True,
    *,
    target: str | None = None,
) -> dict[str, Any]:
    """Persist auditable per-feature Framework Intelligence instruction evidence inside exclusive state lock."""
    ws = workspace.resolve()

    def _mut(state: dict[str, Any]) -> None:
        inferred_tgt = (
            "go"
            if "go" in framework.lower()
            else ("rust" if "rust" in framework.lower() else str(state.get("active_target") or "default"))
        )
        tgt = str(target or inferred_tgt)
        ev_entry = {
            "feature": feature_id,
            "target": tgt if tgt != "default" else None,
            "framework": framework,
            "framework_version": framework_version,
            "loaded_instructions": sorted({str(x) for x in loaded_instructions if str(x).strip()}),
            "documentation_references": sorted({str(x) for x in (documentation_references or []) if str(x).strip()}),
            "implementation_reviewed": bool(implementation_reviewed),
            "updated_at": utc_now(),
        }
        state.setdefault("framework_evidence", {})[feature_id] = ev_entry
        state.setdefault("framework_evidence_by_target", {}).setdefault(tgt, {})[feature_id] = dict(ev_entry)
        f_by_t = state.setdefault("features_by_target", {}).setdefault(tgt, {})
        f_rec = f_by_t.setdefault(feature_id, {"status": "planned", "target": tgt if tgt != "default" else None, "notes": None})
        f_rec["framework_evidence"] = dict(ev_entry)
        if feature_id in (state.get("features") or {}) and (
            state["features"][feature_id].get("target") in (None, tgt)
        ):
            state["features"][feature_id]["framework_evidence"] = dict(ev_entry)

    return save_state_locked(ws, _mut, holder="record_framework_evidence")


APPROVED_EVIDENCE_PRODUCERS = {
    "laravel-migrate-runner",
    "laravel-migrate-db-comparator",
    "laravel-migrate-deployment",
    "laravel-migrate-interop",
    "laravel-migrate-ci-import",
}

BOUNDARY_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = {
    "state.database_records": ("schema_parity", "delta_parity"),
    "state.sessions_and_auth": ("login_roundtrip", "session_restoration", "logout_or_revocation"),
    "state.queues_and_events": ("php_payload_handling", "retry_or_drain_safety"),
    "state.crypt_encrypted_fields": ("bidirectional_encrypt_decrypt",),
    "state.cache_and_redis": ("key_compatibility", "lock_or_ttl_parity"),
    "state.files_and_object_storage": ("upload_read_parity", "signed_url_or_metadata"),
    "state.external_integrations": ("signature_or_idempotency",),
}

ROLLBACK_CONTRACTS: dict[str, dict[str, Any]] = {
    "preserve": {
        "rollback_possible": True,
        "requires_rollback_artifact": True,
        "recovery_mode": "backward_compatible_read_write",
    },
    "transform": {
        "rollback_possible": True,
        "requires_rollback_artifact": True,
        "recovery_mode": "reverse_transform_verified",
    },
    "bridge": {
        "rollback_possible": True,
        "requires_rollback_artifact": True,
        "recovery_mode": "dual_format_bridge_verified",
    },
    "drain": {
        "rollback_possible": False,
        "requires_rollback_artifact": False,
        "recovery_mode": "drain_before_cutover_and_acknowledge_irreversibility",
    },
    "invalidate_with_approval": {
        "rollback_possible": False,
        "requires_rollback_artifact": False,
        "recovery_mode": "explicit_invalidation_limitation_acknowledged",
    },
}


def _resolve_verification_artifact(ws: Path, artifact_path: Path) -> tuple[Path, str, str]:
    """Resolve an artifact strictly inside .laravel-migrate/verification, blocking symlinks and path escapes."""
    ver_dir = (ws / ".laravel-migrate" / "verification").resolve()
    raw_ver = ws / ".laravel-migrate" / "verification"
    raw = Path(artifact_path)
    if ".." in raw.parts:
        raise ValueError(f"Path traversal not permitted in evidence artifact: {artifact_path}")
    cand = (ws / raw) if not raw.is_absolute() else raw

    try:
        rel_from_ver = cand.relative_to(raw_ver)
    except ValueError:
        try:
            rel_from_ver = cand.relative_to(ver_dir)
        except ValueError as err:
            raise ValueError(
                f"Evidence artifact must reside inside .laravel-migrate/verification: {artifact_path}"
            ) from err
        probe_base = ver_dir
    else:
        probe_base = raw_ver

    probe = probe_base
    for part in rel_from_ver.parts:
        probe = probe / part
        if probe.is_symlink():
            raise ValueError(f"Symlink escape not permitted in evidence path: {probe}")

    if cand.is_symlink():
        raise ValueError(f"Symlink evidence artifact rejected: {artifact_path}")
    resolved = cand.resolve()
    try:
        resolved.relative_to(ver_dir)
    except ValueError as err:
        raise ValueError(
            f"Evidence artifact escapes .laravel-migrate/verification directory: {artifact_path}"
        ) from err
    if resolved == ver_dir or not resolved.is_file():
        raise ValueError(f"State evidence artifact does not exist: {artifact_path}")

    raw_bytes = resolved.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    stored_path = resolved.relative_to(ws).as_posix()
    return resolved, stored_path, sha256


_SAFE_PROBE_ENV_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "TMP",
    "TEMP",
    "TERM",
    "GOPATH",
    "GOMODCACHE",
    "GOCACHE",
    "CGO_ENABLED",
    "CARGO_HOME",
    "RUSTUP_HOME",
    "COMPOSER_HOME",
    "LARAVEL_MIGRATE_ROOT",
)

_DESTRUCTIVE_PROBE_RE = re.compile(
    r"(\bmigrate:fresh\b|\bmigrate:reset\b|\bmigrate:rollback\b|\bdb:wipe\b|\bdrop\s+(?:database|schema|table|view|index)\b|\btruncate\s+(?:table\s+)?\w+|\bdelete\s+from\s+\w+|\brm\s+-rf\b|\bAPP_ENV\s*=\s*production\b)",
    re.IGNORECASE,
)


def _safe_probe_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Allowlisted subprocess environment stripping production DB credentials and secret keys."""
    env: dict[str, str] = {}
    for k in _SAFE_PROBE_ENV_KEYS:
        if k in os.environ:
            env[k] = os.environ[k]
    app_env_val = str(os.environ.get("APP_ENV") or "").lower()
    if app_env_val in ("testing", "local", "test"):
        env["APP_ENV"] = os.environ["APP_ENV"]
        for db_k in ("DB_CONNECTION", "DB_HOST", "DB_PORT", "DB_DATABASE", "DB_USERNAME", "CACHE_STORE", "SESSION_DRIVER", "QUEUE_CONNECTION"):
            if db_k in os.environ:
                env[db_k] = os.environ[db_k]
    for k, v in os.environ.items():
        if k.startswith(("TEST_", "PHPUNIT_", "PEST_")) and not any(s in k.upper() for s in ("PROD", "LIVE_SECRET", "PRIVATE_KEY")):
            env[k] = v
    if extra_env:
        for k, v in extra_env.items():
            env[str(k)] = str(v)
    return env


_PYTHON_UNITTEST_HARNESS = r"""
import importlib.util, json, os, pathlib, sys, unittest

report_path = os.environ["_LM_PROBE_REPORT"]
nonce = os.environ["_LM_PROBE_NONCE"]
mode = os.environ["_LM_PROBE_MODE"]
target = os.environ["_LM_PROBE_TARGET"]
extra_args = json.loads(os.environ.get("_LM_PROBE_ARGS", "[]"))

loader = unittest.TestLoader()
if mode == "file":
    p = pathlib.Path(target).resolve()
    sys.path.insert(0, str(p.parent))
    spec = importlib.util.spec_from_file_location("_lm_probe_mod", str(p))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to import probe module: {p}")
    mod = importlib.util.module_from_spec(spec)
    # Set module name != '__main__' so guarded unittest.main() blocks do not double-run
    spec.loader.exec_module(mod)
    suite = loader.loadTestsFromModule(mod)
elif mode == "unittest_module":
    suite = loader.loadTestsFromNames([target] + list(extra_args))
else:
    raise RuntimeError(f"Unsupported probe mode: {mode}")

cases = []

class _RecordingResult(unittest.TextTestResult):
    def addSuccess(self, test):
        super().addSuccess(test)
        tid = test.id()
        parts = tid.split(".")
        cases.append({
            "name": tid,
            "class_method": ".".join(parts[-2:]) if len(parts) >= 2 else tid,
            "short_name": parts[-1],
            "outcome": "passed",
        })
    def addFailure(self, test, err):
        super().addFailure(test, err)
        tid = test.id()
        parts = tid.split(".")
        cases.append({
            "name": tid,
            "class_method": ".".join(parts[-2:]) if len(parts) >= 2 else tid,
            "short_name": parts[-1],
            "outcome": "failed",
        })
    def addError(self, test, err):
        super().addError(test, err)
        tid = test.id()
        parts = tid.split(".")
        cases.append({
            "name": tid,
            "class_method": ".".join(parts[-2:]) if len(parts) >= 2 else tid,
            "short_name": parts[-1],
            "outcome": "failed",
        })
    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        tid = test.id()
        parts = tid.split(".")
        cases.append({
            "name": tid,
            "class_method": ".".join(parts[-2:]) if len(parts) >= 2 else tid,
            "short_name": parts[-1],
            "outcome": "skipped",
        })

runner = unittest.TextTestRunner(stream=sys.stderr, verbosity=2, resultclass=_RecordingResult)
res = runner.run(suite)
passed_cnt = sum(1 for c in cases if c["outcome"] == "passed")
failed_cnt = len(res.failures) + len(res.errors)
skipped_cnt = len(res.skipped)
with open(report_path, "w", encoding="utf-8") as fh:
    json.dump({
        "nonce": nonce,
        "runner": "python-unittest",
        "tests_run": int(res.testsRun),
        "assertions_total": len(cases),
        "assertions_passed": passed_cnt,
        "assertions_failed": failed_cnt,
        "assertions_skipped": skipped_cnt,
        "test_cases": cases,
    }, fh)
sys.exit(0 if res.wasSuccessful() and len(cases) > 0 and skipped_cnt == 0 else 1)
"""


def register_probe_test_manifest(
    workspace: Path,
    boundaries_manifest: dict[str, dict[str, list[str]]],
    *,
    output_path: Path | None = None,
) -> Path:
    """Register a trusted test-ID -> boundary-checks mapping inside .laravel-migrate/verification/."""
    ws = workspace.resolve()
    ver_dir = (ws / ".laravel-migrate" / "verification").resolve()
    dest = output_path if output_path is not None else (ver_dir / "test-manifest.json")
    if not dest.is_absolute():
        dest = ws / dest
    dest_resolved = dest.resolve()
    if dest_resolved.parent != ver_dir and ver_dir not in dest_resolved.parents:
        raise ValueError(f"Test manifest must reside inside .laravel-migrate/verification: {dest}")
    with workspace_lock(ws, holder="register_probe_manifest"):
        atomic_write_json(
            dest_resolved,
            {"schema_version": 1, "boundaries": boundaries_manifest},
        )
    return dest_resolved


def _load_probe_test_manifest(
    ws: Path,
    boundary_id: str,
    probe_manifest: dict[str, Any] | None = None,
    manifest_path: Path | None = None,
) -> dict[str, list[str]]:
    raw_obj: dict[str, Any] = {}
    if probe_manifest is not None:
        raw_obj = probe_manifest
    else:
        cand = manifest_path if manifest_path is not None else (ws / ".laravel-migrate" / "verification" / "test-manifest.json")
        if not cand.is_absolute():
            cand = ws / cand
        if cand.is_file():
            resolved, _, _ = _resolve_verification_artifact(ws, cand)
            raw_obj = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(raw_obj, dict):
        return {}
    if isinstance(raw_obj.get("boundaries"), dict):
        b_map = raw_obj["boundaries"].get(boundary_id)
        return {str(k): [str(c) for c in (v or [])] for k, v in (b_map or {}).items()} if isinstance(b_map, dict) else {}
    if isinstance(raw_obj.get(boundary_id), dict):
        return {str(k): [str(c) for c in (v or [])] for k, v in raw_obj[boundary_id].items()}
    if all(isinstance(v, list) for v in raw_obj.values()):
        return {str(k): [str(c) for c in (v or [])] for k, v in raw_obj.items()}
    return {}


def _normalize_exe_name(cmd_token: str) -> str:
    name = Path(cmd_token).name.lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def _detect_and_prepare_probe_command(command: list[str]) -> tuple[list[str], str, Path | None, str]:
    """Rewrite known test runner invocations to emit tamper-resistant non-stdout reports; reject fake print scripts."""
    exe = _normalize_exe_name(command[0])
    if exe.startswith("python"):
        # Direct `.py` test file
        if len(command) >= 2 and not command[1].startswith("-") and command[1].endswith(".py"):
            fd, rep = tempfile.mkstemp(prefix=".lm-probe-ut-", suffix=".json")
            os.close(fd)
            nonce = secrets.token_hex(16)
            return (
                [command[0], "-c", _PYTHON_UNITTEST_HARNESS],
                "python-unittest",
                Path(rep),
                json.dumps({"nonce": nonce, "mode": "file", "target": command[1], "args": command[2:]}),
            )
        # `python -m unittest ...`
        if len(command) >= 4 and command[1] == "-m" and command[2] == "unittest":
            fd, rep = tempfile.mkstemp(prefix=".lm-probe-ut-", suffix=".json")
            os.close(fd)
            nonce = secrets.token_hex(16)
            return (
                [command[0], "-c", _PYTHON_UNITTEST_HARNESS],
                "python-unittest",
                Path(rep),
                json.dumps({"nonce": nonce, "mode": "unittest_module", "target": command[3], "args": command[4:]}),
            )
        # `python -m pytest ...`
        if len(command) >= 3 and command[1] == "-m" and command[2] == "pytest":
            fd, rep = tempfile.mkstemp(prefix=".lm-probe-junit-", suffix=".xml")
            os.close(fd)
            return (list(command) + [f"--junitxml={rep}"], "pytest", Path(rep), "")
        # `python -c ...` or other non-test invocations NEVER pass structured verification
        return (list(command), "unrecognized", None, "")

    if exe == "pytest":
        fd, rep = tempfile.mkstemp(prefix=".lm-probe-junit-", suffix=".xml")
        os.close(fd)
        return (list(command) + [f"--junitxml={rep}"], "pytest", Path(rep), "")

    if exe == "pest" or (exe == "php" and len(command) >= 2 and _normalize_exe_name(command[1]) == "pest"):
        fd, rep = tempfile.mkstemp(prefix=".lm-probe-pest-", suffix=".xml")
        os.close(fd)
        return (list(command) + [f"--log-junit={rep}"], "pest", Path(rep), "")

    if (
        exe == "phpunit"
        or (exe == "php" and len(command) >= 2 and _normalize_exe_name(command[1]) == "phpunit")
        or (exe == "php" and len(command) >= 3 and _normalize_exe_name(command[1]) == "artisan" and command[2] == "test")
    ):
        fd, rep = tempfile.mkstemp(prefix=".lm-probe-phpunit-", suffix=".xml")
        os.close(fd)
        return (list(command) + [f"--log-junit={rep}"], "phpunit", Path(rep), "")

    if exe == "go" and len(command) >= 2 and command[1] == "test":
        cmd = list(command)
        if "-json" not in cmd:
            cmd.insert(2, "-json")
        return (cmd, "go-test-json", None, "")

    if exe == "cargo" and len(command) >= 2 and command[1] == "test":
        return (list(command), "cargo-test", None, "")

    return (list(command), "unrecognized", None, "")


def _collect_structured_probe_results(
    runner_kind: str,
    report_path: Path | None,
    nonce: str,
    stdout: str,
    stderr: str,
) -> dict[str, Any]:
    """Parse real runner-produced files/events (never arbitrary stdout JSON or summary lines)."""
    empty = {
        "recognized": False,
        "test_framework": "unrecognized",
        "assertions_total": 0,
        "assertions_passed": 0,
        "assertions_failed": 0,
        "assertions_skipped": 0,
        "test_cases": [],
    }
    if runner_kind == "python-unittest" and report_path is not None and report_path.is_file():
        try:
            rep = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return empty
        if not isinstance(rep, dict) or rep.get("nonce") != nonce:
            return empty
        cases = list(rep.get("test_cases") or [])
        total = int(rep.get("assertions_total") or 0)
        return {
            "recognized": total > 0 and len(cases) > 0,
            "test_framework": "python-unittest",
            "assertions_total": total,
            "assertions_passed": int(rep.get("assertions_passed") or 0),
            "assertions_failed": int(rep.get("assertions_failed") or 0),
            "assertions_skipped": int(rep.get("assertions_skipped") or 0),
            "test_cases": cases,
        }

    if runner_kind in ("pytest", "phpunit", "pest") and report_path is not None and report_path.is_file():
        try:
            tree = ET.parse(report_path)
            root = tree.getroot()
        except (OSError, ET.ParseError):
            return empty
        cases = []
        p_cnt, f_cnt, sk_cnt = 0, 0, 0
        for tc in root.iter("testcase"):
            cls = str(tc.attrib.get("classname") or "").strip()
            name = str(tc.attrib.get("name") or "").strip()
            full_id = f"{cls}.{name}" if cls else name
            if tc.find("skipped") is not None:
                outcome = "skipped"
                sk_cnt += 1
            elif tc.find("failure") is not None or tc.find("error") is not None:
                outcome = "failed"
                f_cnt += 1
            else:
                outcome = "passed"
                p_cnt += 1
            cases.append(
                {
                    "name": full_id,
                    "class_method": f"{cls.split('.')[-1]}.{name}" if cls else name,
                    "short_name": name,
                    "outcome": outcome,
                }
            )
        return {
            "recognized": len(cases) > 0,
            "test_framework": runner_kind,
            "assertions_total": len(cases),
            "assertions_passed": p_cnt,
            "assertions_failed": f_cnt,
            "assertions_skipped": sk_cnt,
            "test_cases": cases,
        }

    if runner_kind == "go-test-json":
        go_leaf: dict[tuple[str, str], dict[str, str]] = {}
        raw_names: set[tuple[str, str]] = set()
        for ln in stdout.splitlines():
            ls = ln.strip()
            if ls.startswith("{") and '"Action"' in ls and '"Test"' in ls:
                try:
                    ev = json.loads(ls)
                except json.JSONDecodeError:
                    continue
                act = ev.get("Action")
                tname = ev.get("Test")
                pkg = str(ev.get("Package") or "")
                if tname and act in ("pass", "fail", "skip"):
                    raw_names.add((pkg, str(tname)))
                    go_leaf[(pkg, str(tname))] = {
                        "name": str(tname),
                        "class_method": str(tname),
                        "short_name": str(tname).split("/")[-1],
                        "outcome": "passed" if act == "pass" else ("failed" if act == "fail" else "skipped"),
                    }
        parents_with_subtests = {
            (pkg, tname.rsplit("/", 1)[0])
            for (pkg, tname) in raw_names
            if "/" in tname
        }
        go_cases = [
            row
            for key, row in go_leaf.items()
            if key not in parents_with_subtests
        ]
        go_pass = sum(1 for c in go_cases if c["outcome"] == "passed")
        go_fail = sum(1 for c in go_cases if c["outcome"] == "failed")
        go_skip = sum(1 for c in go_cases if c["outcome"] == "skipped")
        return {
            "recognized": len(go_cases) > 0,
            "test_framework": "go-test-json",
            "assertions_total": len(go_cases),
            "assertions_passed": go_pass,
            "assertions_failed": go_fail,
            "assertions_skipped": go_skip,
            "test_cases": go_cases,
        }

    if runner_kind == "cargo-test":
        c_cases: list[dict[str, str]] = []
        seen_c: set[str] = set()
        c_pass, c_fail, c_skip = 0, 0, 0
        for ln in f"{stdout}\n{stderr}".splitlines():
            m = re.match(r"^test\s+(.+?)\s+\.\.\.\s+(ok|FAILED|ignored)\s*$", ln.strip())
            if m:
                tname, st = m.group(1).strip(), m.group(2)
                if tname in seen_c:
                    continue
                seen_c.add(tname)
                outcome = "passed" if st == "ok" else ("failed" if st == "FAILED" else "skipped")
                c_cases.append({"name": tname, "class_method": tname, "short_name": tname.split("::")[-1], "outcome": outcome})
                if outcome == "passed":
                    c_pass += 1
                elif outcome == "failed":
                    c_fail += 1
                else:
                    c_skip += 1
        return {
            "recognized": len(c_cases) > 0,
            "test_framework": "cargo-test",
            "assertions_total": len(c_cases),
            "assertions_passed": c_pass,
            "assertions_failed": c_fail,
            "assertions_skipped": c_skip,
            "test_cases": c_cases,
        }

    return empty


def _map_tests_to_manifest_checks(
    test_cases: list[dict[str, Any]],
    manifest_map: dict[str, list[str]],
) -> list[str]:
    """Resolve verified boundary checks strictly from executed passing test cases listed in trusted manifest."""
    verified: list[str] = []
    for tc in test_cases:
        if tc.get("outcome") != "passed":
            continue
        candidates = [
            str(tc.get("name") or ""),
            str(tc.get("class_method") or ""),
            str(tc.get("short_name") or ""),
        ]
        for cand in candidates:
            if not cand or cand not in manifest_map:
                continue
            for chk in manifest_map[cand]:
                if chk not in verified:
                    verified.append(chk)
    return verified


def _validate_evidence_artifact(
    ws: Path,
    artifact_path: Path,
    *,
    expected_boundary_id: str | None = None,
    expected_target: str | None = None,
    expected_audit_sha: str | None = None,
    expected_source_fp_sha: str | None = None,
    expected_plan_sha: str | None = None,
    is_rollback: bool = False,
) -> tuple[str, str]:
    """Validate artifact path containment, strict schema-v1 producer, provenance fingerprints, assertion totals, and complete boundary checks."""
    resolved, stored_path, sha256 = _resolve_verification_artifact(ws, artifact_path)
    try:
        payload = json.loads(resolved.read_bytes().decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise ValueError(f"State evidence artifact is invalid JSON ({artifact_path}): {err}") from err
    if not isinstance(payload, dict):
        raise ValueError(f"State evidence artifact must be a JSON object: {artifact_path}")

    # No bypasses for database-parity or cutover-rehearsal: every boundary must satisfy strict schema-v1 + producer + fingerprints!
    if payload.get("schema_version") != 1:
        raise ValueError(
            f"State evidence artifact '{artifact_path}' must include schema_version=1"
        )
    producer = str(payload.get("producer") or "")
    if producer not in APPROVED_EVIDENCE_PRODUCERS:
        raise ValueError(
            f"Evidence artifact producer '{producer}' is not an approved verification runner ({sorted(APPROVED_EVIDENCE_PRODUCERS)})"
        )
    if producer == "laravel-migrate-ci-import":
        ci_prov = payload.get("ci_provenance")
        if (
            not isinstance(ci_prov, dict)
            or not str(ci_prov.get("workflow_run_id") or "").strip()
            or not str(ci_prov.get("commit_sha") or "").strip()
            or not str(ci_prov.get("external_sha256") or "").strip()
        ):
            raise ValueError(f"Imported CI evidence artifact '{artifact_path}' missing verifiable ci_provenance")
    if not str(payload.get("run_id") or "").strip():
        raise ValueError(f"Evidence artifact '{artifact_path}' missing non-empty run_id")

    art_boundary = str(payload.get("boundary_id") or "")
    if expected_boundary_id and art_boundary != expected_boundary_id:
        raise ValueError(
            f"Evidence artifact boundary_id '{art_boundary}' does not match expected boundary '{expected_boundary_id}'"
        )
    if expected_target and str(payload.get("target") or "") != expected_target:
        raise ValueError(
            f"Evidence artifact target '{payload.get('target')}' does not match active target '{expected_target}'"
        )
    if expected_audit_sha:
        if str(payload.get("audit_fingerprint") or "") != expected_audit_sha:
            raise ValueError("Evidence artifact audit_fingerprint does not match current audit/inventory.json")
    if expected_source_fp_sha:
        if str(payload.get("source_fingerprint") or "") != expected_source_fp_sha:
            raise ValueError("Evidence artifact source_fingerprint does not match current source-fingerprint.json")
    if expected_plan_sha:
        if str(payload.get("plan_fingerprint") or "") != expected_plan_sha:
            raise ValueError("Evidence artifact plan_fingerprint does not match current plan.json")

    if expected_boundary_id == "state.database_records" and not is_rollback:
        cat_info = payload.get("catalog_inspection")
        if isinstance(cat_info, dict) and cat_info.get("status") != "complete":
            raise ValueError(
                f"Database evidence artifact '{artifact_path}' has incomplete catalog_inspection status={cat_info.get('status')!r}"
            )
        if payload.get("compatible") is False or payload.get("parity") is False:
            raise ValueError(f"Database evidence artifact '{artifact_path}' reported compatible/parity failure")

    cmd = payload.get("command")
    if not ((isinstance(cmd, list) and len(cmd) > 0) or (isinstance(cmd, str) and cmd.strip())):
        raise ValueError(f"Evidence artifact '{artifact_path}' missing non-empty executed command")
    if payload.get("exit_code") != 0:
        raise ValueError(f"Evidence artifact '{artifact_path}' exit_code must equal 0 (got {payload.get('exit_code')!r})")

    total = payload.get("assertions_total")
    passed_cnt = payload.get("assertions_passed")
    failed_cnt = payload.get("assertions_failed")
    skipped_cnt = payload.get("assertions_skipped", 0)
    if (
        not isinstance(total, int)
        or isinstance(total, bool)
        or total <= 0
        or not isinstance(passed_cnt, int)
        or isinstance(passed_cnt, bool)
        or passed_cnt != total
        or failed_cnt != 0
        or (isinstance(skipped_cnt, int) and skipped_cnt != 0)
        or payload.get("status") not in ("passed", "verified")
    ):
        raise ValueError(
            f"Evidence artifact '{artifact_path}' failed strict assertion checks "
            f"(status={payload.get('status')!r}, total={total!r}, passed={passed_cnt!r}, failed={failed_cnt!r}, skipped={skipped_cnt!r})"
        )

    if is_rollback:
        if payload.get("rollback_tested") is not True:
            raise ValueError(f"Rollback artifact '{artifact_path}' must record rollback_tested=True")
    elif expected_boundary_id and expected_boundary_id in BOUNDARY_REQUIRED_CHECKS:
        checks = payload.get("checks_verified")
        required_opts = set(BOUNDARY_REQUIRED_CHECKS[expected_boundary_id])
        if not isinstance(checks, list) or not required_opts.issubset({str(c) for c in checks}):
            raise ValueError(
                f"Evidence artifact '{artifact_path}' missing required boundary checks: "
                f"expected subset {sorted(required_opts)}, got {checks!r}"
            )

    return stored_path, sha256


def _workspace_fingerprints(ws: Path, active_target: str | None) -> tuple[str, str, str]:
    mig = ws / ".laravel-migrate"
    inv_path = mig / "audit" / "inventory.json"
    audit_sha = hashlib.sha256(inv_path.read_bytes()).hexdigest() if inv_path.is_file() else ""
    fp_path = mig / "source-fingerprint.json"
    source_sha = str(json.loads(fp_path.read_text(encoding="utf-8")).get("aggregate_sha256") or "") if fp_path.is_file() else ""
    plan_sha = ""
    if active_target:
        plan_path = mig / "plans" / str(active_target) / "plan.json"
        if plan_path.is_file():
            plan_sha = hashlib.sha256(plan_path.read_bytes()).hexdigest()
    return audit_sha, source_sha, plan_sha


def _terminate_process_tree(proc: subprocess.Popen[Any]) -> None:
    if os.name == "nt":
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass
        return
    killpg = getattr(os, "killpg", None)
    getpgid = getattr(os, "getpgid", None)
    sigkill = getattr(signal, "SIGKILL", None)
    if killpg is not None and getpgid is not None and sigkill is not None:
        try:
            killpg(getpgid(proc.pid), sigkill)
            return
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def execute_state_probe(
    workspace: Path,
    boundary_id: str,
    command: list[str],
    *,
    target: str | None = None,
    probe_manifest: dict[str, Any] | None = None,
    manifest_path: Path | None = None,
    test_suite: str = "state-probe",
    is_rollback: bool = False,
    output_path: Path | None = None,
    timeout_seconds: int = 60,
    allow_mutating: bool = False,
    destructive_approved: bool = False,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute a genuine test runner command and derive boundary checks solely from a trusted test manifest."""
    if not command:
        raise ValueError("command must be non-empty")
    if boundary_id not in BOUNDARY_REQUIRED_CHECKS:
        raise ValueError(f"Unsupported boundary_id for probe: {boundary_id}")
    joined_cmd = " ".join(command)
    if _DESTRUCTIVE_PROBE_RE.search(joined_cmd) and not (allow_mutating and destructive_approved):
        raise ValueError(
            f"Blocked destructive/production command in state probe without allow_mutating=True & destructive_approved=True: {joined_cmd}"
        )

    ws = workspace.resolve()
    mig = ws / ".laravel-migrate"
    state = load_state(ws)
    state_active_target = str(state.get("active_target") or "").strip() or None
    active_target = str(target or state_active_target or "go")
    audit_sha, source_sha, plan_sha = _workspace_fingerprints(ws, active_target)

    slug = boundary_id.replace(".", "-")
    default_name = f"{slug}-rollback.json" if is_rollback else f"{slug}-evidence.json"
    default_rel_dir = Path(active_target) if (target or state_active_target) else Path(".")
    target_out = output_path if output_path is not None else (mig / "verification" / default_rel_dir / default_name)
    if not target_out.is_absolute():
        target_out = ws / target_out
    ver_dir = (mig / "verification").resolve()
    target_out.parent.mkdir(parents=True, exist_ok=True)
    if target_out.resolve().parent != ver_dir and ver_dir not in target_out.resolve().parents:
        raise ValueError(f"Probe output must reside inside .laravel-migrate/verification: {target_out}")

    manifest_map = _load_probe_test_manifest(ws, boundary_id, probe_manifest=probe_manifest, manifest_path=manifest_path)

    bound_timeout = max(1, min(int(timeout_seconds), 300))
    max_bytes = 256_000
    started_at = utc_now()
    timed_out = False
    stdout_raw = ""
    stderr_raw = ""
    exit_code = -1

    actual_cmd, runner_kind, report_path, harness_meta_raw = _detect_and_prepare_probe_command(command)
    probe_env = _safe_probe_env(extra_env)
    nonce = ""
    if runner_kind == "python-unittest" and report_path is not None:
        meta = json.loads(harness_meta_raw)
        nonce = str(meta["nonce"])
        probe_env["_LM_PROBE_REPORT"] = str(report_path)
        probe_env["_LM_PROBE_NONCE"] = nonce
        probe_env["_LM_PROBE_MODE"] = str(meta["mode"])
        probe_env["_LM_PROBE_TARGET"] = str(meta["target"])
        probe_env["_LM_PROBE_ARGS"] = json.dumps(meta["args"])

    probe_cwd = ws
    if runner_kind in ("phpunit", "pest"):
        src_path_raw = (state.get("source") or {}).get("path")
        if src_path_raw:
            src_dir = Path(str(src_path_raw))
            if src_dir.is_dir():
                probe_cwd = src_dir
    elif runner_kind in ("go-test-json", "cargo-test"):
        t_meta = (state.get("targets") or {}).get(active_target)
        if isinstance(t_meta, dict) and t_meta.get("path"):
            t_dir = Path(str(t_meta["path"]))
            if t_dir.is_dir():
                probe_cwd = t_dir

    popen_kwargs: dict[str, Any] = {
        "cwd": str(probe_cwd),
        "env": probe_env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    if os.name == "nt":
        create_new_pg = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if create_new_pg:
            popen_kwargs["creationflags"] = create_new_pg
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(actual_cmd, **popen_kwargs)
        try:
            out, err = proc.communicate(timeout=bound_timeout)
            stdout_raw = (out or "")[:max_bytes]
            stderr_raw = (err or "")[:max_bytes]
            exit_code = int(proc.returncode)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_tree(proc)
            out, err = proc.communicate()
            stdout_raw = (out or "")[:max_bytes]
            stderr_raw = f"Probe timed out after {bound_timeout}s\n{(err or '')}"[:max_bytes]
            exit_code = 124

        completed_at = utc_now()
        parsed = _collect_structured_probe_results(runner_kind, report_path, nonce, stdout_raw, stderr_raw)
    finally:
        if report_path is not None and report_path.exists():
            try:
                report_path.unlink()
            except OSError:
                pass

    total_cnt = parsed["assertions_total"]
    passed_cnt = parsed["assertions_passed"]
    failed_cnt = parsed["assertions_failed"]
    skipped_cnt = parsed["assertions_skipped"]
    declared_checks = _map_tests_to_manifest_checks(parsed["test_cases"], manifest_map)

    all_passed = (
        not timed_out
        and exit_code == 0
        and parsed["recognized"]
        and total_cnt > 0
        and passed_cnt == total_cnt
        and failed_cnt == 0
        and skipped_cnt == 0
    )
    probe_status = "passed" if all_passed else ("unverified" if (not timed_out and exit_code == 0 and not parsed["recognized"]) else "failed")

    run_entropy = secrets.token_hex(4)
    payload: dict[str, Any] = {
        "schema_version": 1,
        "producer": "laravel-migrate-runner",
        "artifact_kind": "rollback_verification" if is_rollback else "state_verification",
        "probe_mode": "mutating" if allow_mutating else "read_only",
        "run_id": f"run-{hashlib.sha256(f'{started_at}|{run_entropy}|{boundary_id}|{joined_cmd}'.encode()).hexdigest()[:12]}",
        "boundary_id": boundary_id,
        "target": active_target,
        "source_fingerprint": source_sha,
        "audit_fingerprint": audit_sha,
        "plan_fingerprint": plan_sha,
        "test_suite": test_suite,
        "test_framework": parsed["test_framework"],
        "test_cases": parsed["test_cases"],
        "manifest_mapped": bool(manifest_map),
        "started_at": started_at,
        "completed_at": completed_at,
        "timeout_seconds": bound_timeout,
        "timed_out": timed_out,
        "command": command,
        "exit_code": exit_code,
        "assertions_total": total_cnt,
        "assertions_passed": passed_cnt,
        "assertions_failed": failed_cnt,
        "assertions_skipped": skipped_cnt,
        "checks_verified": declared_checks,
        "rollback_tested": bool(is_rollback and all_passed),
        "status": probe_status,
        "stdout_tail": stdout_raw[-1000:],
        "stderr_tail": stderr_raw[-1000:],
    }
    with workspace_lock(ws, holder="state_probe_result"):
        atomic_write_json(target_out, payload)
    return {"artifact": target_out.relative_to(ws).as_posix(), "payload": payload}


def import_state_evidence(
    workspace: Path,
    source_file: Path,
    boundary_id: str,
    dest_name: str | None = None,
) -> dict[str, Any]:
    """Import an external CI schema-v1 evidence JSON, preserving and validating original provenance and fingerprints."""
    ws = workspace.resolve()
    src = source_file.resolve()
    if not src.is_file():
        raise ValueError(f"External CI evidence file not found: {source_file}")
    raw_bytes = src.read_bytes()
    payload = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError("Imported evidence must be a schema_version=1 JSON object")
    orig_producer = str(payload.get("producer") or "")
    if orig_producer not in APPROVED_EVIDENCE_PRODUCERS:
        raise ValueError(f"Imported evidence has untrusted producer '{orig_producer}'")
    if payload.get("boundary_id") != boundary_id:
        raise ValueError(
            f"Imported evidence boundary_id '{payload.get('boundary_id')}' != '{boundary_id}'"
        )

    state = load_state(ws)
    active_target = str(state.get("active_target") or "") or None
    audit_sha, source_sha, plan_sha = _workspace_fingerprints(ws, active_target)

    # Reject stale or mismatched fingerprints instead of rewriting them!
    if audit_sha and str(payload.get("audit_fingerprint") or "") != audit_sha:
        raise ValueError("Imported CI evidence audit_fingerprint does not match current audit/inventory.json")
    if source_sha and str(payload.get("source_fingerprint") or "") != source_sha:
        raise ValueError("Imported CI evidence source_fingerprint does not match current source-fingerprint.json")
    if plan_sha and str(payload.get("plan_fingerprint") or "") != plan_sha:
        raise ValueError("Imported CI evidence plan_fingerprint does not match current plan.json")

    ci_prov = payload.get("ci_provenance") if isinstance(payload.get("ci_provenance"), dict) else {}
    ext_sha = hashlib.sha256(raw_bytes).hexdigest()
    workflow_run_id = str(ci_prov.get("workflow_run_id") or payload.get("workflow_run_id") or "").strip()
    commit_sha = str(ci_prov.get("commit_sha") or payload.get("commit_sha") or "").strip()
    if not workflow_run_id or not commit_sha:
        raise ValueError("Imported CI evidence must include non-empty workflow_run_id and commit_sha")

    # Preserve original producer and fingerprints untouched; attach import audit trail separately
    imported_payload = {
        **payload,
        "ci_provenance": {
            **ci_prov,
            "workflow_run_id": workflow_run_id,
            "commit_sha": commit_sha,
            "original_producer": orig_producer,
            "external_sha256": ext_sha,
            "imported_from": str(src),
            "imported_at": utc_now(),
        },
    }
    imp_dir = ws / ".laravel-migrate" / "verification" / "imported"
    imp_dir.mkdir(parents=True, exist_ok=True)
    fname = Path(dest_name or src.name).name
    dest = imp_dir / fname
    with workspace_lock(ws, holder="import_evidence"):
        atomic_write_json(dest, imported_payload)
        _validate_evidence_artifact(
            ws,
            dest,
            expected_boundary_id=boundary_id,
            expected_target=active_target,
            expected_audit_sha=audit_sha,
            expected_source_fp_sha=source_sha,
            expected_plan_sha=plan_sha,
            is_rollback=bool(imported_payload.get("rollback_tested") is True),
        )
    return {"artifact": dest.relative_to(ws).as_posix(), "external_sha256": ext_sha}


def record_state_verification(
    workspace: Path,
    boundary_id: str,
    strategy_selected: str,
    implementation_status: str = "pending",
    verification_status: str = "unverified",
    rollback_verified: bool = False,
    approved: bool = False,
    evidence_artifact: Path | None = None,
    rollback_artifact: Path | None = None,
    test_suite: str = "",
    command: str = "",
    exit_code: int | None = None,
    approved_by: str = "",
    strategy_override_approved: bool = False,
    override_reason: str = "",
    recovery_limitation_acknowledged: bool = False,
    recovery_limitation_reason: str = "",
    *,
    target: str | None = None,
) -> dict[str, Any]:
    """Record strict evidence-backed state boundary verification & rollback recovery contract under workspace lock."""
    if strategy_selected not in ROLLBACK_CONTRACTS:
        raise ValueError(f"Unsupported strategy '{strategy_selected}'")
    ws = workspace.resolve()
    mig = ws / ".laravel-migrate"

    with workspace_lock(ws, holder="record_state_verification"):
        inv_path = mig / "audit" / "inventory.json"
        if not inv_path.is_file():
            raise ValueError("Cannot verify state boundary before audit/inventory.json exists.")
        inv_data = json.loads(inv_path.read_text(encoding="utf-8"))
        audited_boundaries = {
            str(b.get("boundary_id")): b
            for b in (inv_data.get("state_compatibility") or [])
            if isinstance(b, dict) and b.get("boundary_id")
        }
        if boundary_id not in audited_boundaries:
            raise ValueError(f"Unknown boundary_id '{boundary_id}' not present in current audit/inventory.json")

        state = load_state(ws)
        active_target = target or state.get("active_target")
        active_target_str = str(active_target) if active_target else None
        planned_strategy: str | None = None
        if active_target_str:
            plan_path = mig / "plans" / active_target_str / "plan.json"
            if plan_path.is_file():
                plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
                for pb in plan_data.get("state_boundaries") or []:
                    if isinstance(pb, dict) and pb.get("boundary_id") == boundary_id:
                        planned_strategy = str(pb.get("strategy_selected") or pb.get("strategy") or "")
                        break

        if planned_strategy and strategy_selected != planned_strategy:
            if not (strategy_override_approved and approved_by.strip() and override_reason.strip()):
                raise ValueError(
                    f"Strategy '{strategy_selected}' does not match planned strategy '{planned_strategy}' "
                    "without explicit strategy_override_approved=True, approved_by, and override_reason"
                )

        audit_sha256, source_fp_sha, plan_sha256 = _workspace_fingerprints(ws, active_target_str)

        evidence_obj: dict[str, Any] | None = None
        if verification_status in ("verified", "partially_verified") or evidence_artifact is not None:
            if evidence_artifact is None:
                raise ValueError(f"verification_status='{verification_status}' requires a real JSON evidence_artifact")
            ev_rel, ev_sha = _validate_evidence_artifact(
                ws,
                Path(evidence_artifact),
                expected_boundary_id=boundary_id,
                expected_target=active_target_str,
                expected_audit_sha=audit_sha256,
                expected_source_fp_sha=source_fp_sha,
                expected_plan_sha=plan_sha256,
                is_rollback=False,
            )
            ev_payload = json.loads((ws / ev_rel).read_text(encoding="utf-8"))
            recorded_exit = 0 if exit_code is None else int(exit_code)
            if recorded_exit != 0:
                raise ValueError(f"Cannot record passing state verification with non-zero exit_code={recorded_exit}")
            evidence_obj = {
                "artifact": ev_rel,
                "sha256": ev_sha,
                "producer": ev_payload.get("producer", "laravel-migrate-db-comparator"),
                "run_id": ev_payload.get("run_id"),
                "test_suite": test_suite or str(ev_payload.get("test_suite") or ""),
                "command": command or str(ev_payload.get("command") or ""),
                "exit_code": recorded_exit,
                "verified_at": utc_now(),
            }

        contract_tpl = ROLLBACK_CONTRACTS[strategy_selected]
        rollback_obj: dict[str, Any] = {
            "verified": False,
            "artifact": None,
            "sha256": None,
            "rollback_possible": contract_tpl["rollback_possible"],
            "recovery_mode": contract_tpl["recovery_mode"],
            "limitation_acknowledged": bool(recovery_limitation_acknowledged),
            "limitation_reason": recovery_limitation_reason,
        }
        if rollback_verified:
            if rollback_artifact is None:
                raise ValueError("rollback_verified=True requires a real JSON rollback_artifact")
            rb_rel, rb_sha = _validate_evidence_artifact(
                ws,
                Path(rollback_artifact),
                expected_boundary_id=boundary_id,
                expected_target=active_target_str,
                expected_audit_sha=audit_sha256,
                expected_source_fp_sha=source_fp_sha,
                expected_plan_sha=plan_sha256,
                is_rollback=True,
            )
            rollback_obj.update({"verified": True, "artifact": rb_rel, "sha256": rb_sha, "verified_at": utc_now()})
        elif (not contract_tpl["requires_rollback_artifact"]) and verification_status in ("verified", "partially_verified"):
            if not (recovery_limitation_acknowledged and approved and approved_by.strip() and recovery_limitation_reason.strip()):
                raise ValueError(
                    f"Irreversible strategy '{strategy_selected}' requires either a passing rollback_artifact or explicit "
                    "recovery_limitation_acknowledged=True, approved=True, approved_by, and recovery_limitation_reason"
                )

        ver_path = mig / "verification" / "state-compatibility.json"
        existing = json.loads(ver_path.read_text(encoding="utf-8")) if ver_path.is_file() else {"schema_version": 1, "boundaries": {}}
        boundaries = existing.setdefault("boundaries", {})
        rec_entry = {
            "boundary_id": boundary_id,
            "target": active_target_str,
            "strategy_selected": strategy_selected,
            "planned_strategy": planned_strategy,
            "strategy_override_approved": bool(strategy_override_approved),
            "override_reason": override_reason,
            "approved_by": approved_by,
            "implementation_status": implementation_status,
            "verification_status": verification_status,
            "rollback_verified": bool(rollback_obj["verified"]),
            "approved": bool(approved),
            "source_fingerprint_sha256": source_fp_sha,
            "audit_sha256": audit_sha256,
            "plan_sha256": plan_sha256,
            "evidence": evidence_obj,
            "rollback": rollback_obj,
            "updated_at": utc_now(),
        }
        boundaries[boundary_id] = rec_entry
        if active_target_str:
            existing.setdefault("boundaries_by_target", {}).setdefault(active_target_str, {})[boundary_id] = dict(rec_entry)
            tgt_ver_path = mig / "verification" / active_target_str / "state-compatibility.json"
            tgt_ver_path.parent.mkdir(parents=True, exist_ok=True)
            tgt_existing = (
                json.loads(tgt_ver_path.read_text(encoding="utf-8"))
                if tgt_ver_path.is_file()
                else {"schema_version": 1, "target": active_target_str, "boundaries": {}}
            )
            tgt_existing.setdefault("boundaries", {})[boundary_id] = dict(rec_entry)
            tgt_existing["updated_at"] = utc_now()
            atomic_write_json(tgt_ver_path, tgt_existing)
        existing["updated_at"] = utc_now()
        atomic_write_json(ver_path, existing)
        return existing


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--lock-timeout",
        type=float,
        default=None,
        help="Workspace lock timeout in seconds (overrides LARAVEL_MIGRATE_LOCK_TIMEOUT).",
    )
    parser = argparse.ArgumentParser(description="Manage .laravel-migrate persistent state.")
    parser.add_argument(
        "--lock-timeout",
        dest="top_lock_timeout",
        type=float,
        default=None,
        help="Workspace lock timeout in seconds (overrides LARAVEL_MIGRATE_LOCK_TIMEOUT).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", parents=[common], help="Initialize .laravel-migrate state directory.")
    p_init.add_argument("--workspace", default=".")
    p_init.add_argument("--source", help="Path to Laravel PHP source directory.")
    p_init.add_argument("--go-target", help="Optional path to Laravel Go target.")
    p_init.add_argument("--rust-target", help="Optional path to Laravel Rust target.")
    p_init.add_argument("--active-target")

    p_status = sub.add_parser("status", parents=[common], help="Show current state.json.")
    p_status.add_argument("--workspace", default=".")

    p_target = sub.add_parser("set-target", parents=[common], help="Register migration target.")
    p_target.add_argument("--workspace", default=".")
    p_target.add_argument("--kind", required=True)
    p_target.add_argument("--path", required=True)
    p_target.add_argument("--status", default="configured")
    p_target.add_argument("--version", dest="framework_version")

    p_feat = sub.add_parser("update-feature", parents=[common], help="Update a feature status.")
    p_feat.add_argument("--workspace", default=".")
    p_feat.add_argument("--feature", required=True)
    p_feat.add_argument("--status", required=True)
    p_feat.add_argument("--target")
    p_feat.add_argument("--notes")

    p_mile = sub.add_parser("update-milestone", parents=[common], help="Update a milestone status.")
    p_mile.add_argument("--workspace", default=".")
    p_mile.add_argument("--milestone", required=True)
    p_mile.add_argument("--status", required=True)

    p_drift = sub.add_parser("check-drift", parents=[common], help="Check if PHP source changed since audit.")
    p_drift.add_argument("--workspace", default=".")
    p_drift.add_argument("--fail-closed", action="store_true")

    p_app = sub.add_parser("approve-plan", parents=[common], help="Record developer approval of plan & package decisions.")
    p_app.add_argument("--workspace", default=".")
    p_app.add_argument("--target", required=True)
    p_app.add_argument(
        "--decisions-file",
        help="Optional JSON file mapping package names to chosen strategies.",
    )
    p_app.add_argument(
        "--decision",
        action="append",
        default=[],
        help="Package decision in 'vendor/pkg=strategy' format (repeatable).",
    )

    p_scope = sub.add_parser("propose-scope-change", parents=[common], help="Log or confirm an out-of-plan scope change.")
    p_scope.add_argument("--workspace", default=".")
    p_scope.add_argument(
        "--kind",
        required=True,
        choices=["new_feature", "new_package", "architecture_change", "schema_change"],
    )
    p_scope.add_argument("--item", required=True)
    p_scope.add_argument("--reason", required=True)
    p_scope.add_argument("--target")
    p_scope.add_argument("--confirm", action="store_true")

    p_gate = sub.add_parser("check-plan-gate", parents=[common], help="Verify plan approval & no pending scope changes.")
    p_gate.add_argument("--workspace", default=".")
    p_gate.add_argument("--target")

    p_bf = sub.add_parser("begin-feature", parents=[common], help="Start atomic crash-safe feature checkpoint.")
    p_bf.add_argument("--workspace", default=".")
    p_bf.add_argument("--feature", required=True)
    p_bf.add_argument("--step", default="implement")
    p_bf.add_argument("--target")

    p_cf = sub.add_parser("complete-feature", parents=[common], help="Complete atomic feature checkpoint & refresh target fingerprint.")
    p_cf.add_argument("--workspace", default=".")
    p_cf.add_argument("--feature", required=True)
    p_cf.add_argument("--step", default="implement")
    p_cf.add_argument("--status", default="implemented")
    p_cf.add_argument("--notes")
    p_cf.add_argument("--target")

    p_tfp = sub.add_parser("record-target-fingerprint", parents=[common], help="Record per-target fingerprint under lock.")
    p_tfp.add_argument("--workspace", default=".")
    p_tfp.add_argument("--kind")

    p_tdr = sub.add_parser("check-target-drift", parents=[common], help="Check target code/config drift against fingerprint.")
    p_tdr.add_argument("--workspace", default=".")
    p_tdr.add_argument("--kind")
    p_tdr.add_argument("--fail-closed", action="store_true")

    p_fwe = sub.add_parser("record-framework-evidence", parents=[common], help="Record per-feature loaded target skill instructions.")
    p_fwe.add_argument("--workspace", default=".")
    p_fwe.add_argument("--feature", required=True)
    p_fwe.add_argument("--framework", required=True)
    p_fwe.add_argument("--framework-version", required=True)
    p_fwe.add_argument("--instruction", action="append", default=[])
    p_fwe.add_argument("--doc-ref", action="append", default=[])
    p_fwe.add_argument("--reviewed", action="store_true")
    p_fwe.add_argument("--target")

    p_st = sub.add_parser("verify-state", parents=[common], help="Record evidence-backed state boundary verification & rollback proof.")
    p_st.add_argument("--workspace", default=".")
    p_st.add_argument("--target")
    p_st.add_argument("--boundary-id", required=True)
    p_st.add_argument("--strategy", required=True, choices=["preserve", "transform", "drain", "bridge", "invalidate_with_approval"])
    p_st.add_argument("--implementation-status", default="pending", choices=["pending", "implemented", "failed"])
    p_st.add_argument("--verification-status", default="unverified", choices=["unverified", "partially_verified", "verified", "failed"])
    p_st.add_argument("--rollback-verified", action="store_true")
    p_st.add_argument("--approved", action="store_true")
    p_st.add_argument("--evidence-artifact", help="Path to passing verification JSON artifact.")
    p_st.add_argument("--rollback-artifact", help="Path to passing rollback verification JSON artifact.")
    p_st.add_argument("--test-suite", default="")
    p_st.add_argument("--command", dest="executed_command", default="")
    p_st.add_argument("--exit-code", type=int)
    p_st.add_argument("--approved-by", default="")
    p_st.add_argument("--strategy-override-approved", action="store_true")
    p_st.add_argument("--override-reason", default="")
    p_st.add_argument("--recovery-limitation-acknowledged", action="store_true")
    p_st.add_argument("--recovery-limitation-reason", default="")

    p_probe = sub.add_parser("run-state-probe", parents=[common], help="Execute a state verification test runner command using a trusted test manifest.")
    p_probe.add_argument("--workspace", default=".")
    p_probe.add_argument("--target")
    p_probe.add_argument("--boundary-id", required=True)
    p_probe.add_argument("--test-suite", default="state-probe")
    p_probe.add_argument("--manifest", help="Path to test-manifest.json mapping test IDs to boundary checks.")
    p_probe.add_argument("--env", action="append", default=[], help="Extra non-prod probe env KEY=VAL (repeatable).")
    p_probe.add_argument("--timeout", type=int, default=60)
    p_probe.add_argument("--allow-mutating", action="store_true")
    p_probe.add_argument("--destructive-approved", action="store_true")
    p_probe.add_argument("--rollback", action="store_true")
    p_probe.add_argument("--output", help="Optional artifact path inside .laravel-migrate/verification.")
    p_probe.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to execute after `--`.")

    p_man = sub.add_parser("register-probe-manifest", parents=[common], help="Register trusted test-ID -> boundary-checks manifest in .laravel-migrate/verification.")
    p_man.add_argument("--workspace", default=".")
    p_man.add_argument("--file", required=True, help="JSON file mapping boundaries -> test_id -> [checks].")
    p_man.add_argument("--output")

    p_imp = sub.add_parser("import-evidence", parents=[common], help="Import an external CI schema-v1 evidence JSON into .laravel-migrate/verification/imported/.")
    p_imp.add_argument("--workspace", default=".")
    p_imp.add_argument("--source-file", required=True)
    p_imp.add_argument("--boundary-id", required=True)
    p_imp.add_argument("--dest-name", help="Optional filename inside verification/imported/.")

    p_res = sub.add_parser("resume", parents=[common], help="Recover from interrupted migration crash & return resume plan.")
    p_res.add_argument("--workspace", default=".")
    p_res.add_argument("--target")

    p_lck = sub.add_parser("lock-status", parents=[common], help="Inspect workspace concurrency lock status.")
    p_lck.add_argument("--workspace", default=".")

    args = parser.parse_args(argv)
    ws = Path(args.workspace)
    lock_timeout_val = args.lock_timeout if args.lock_timeout is not None else args.top_lock_timeout
    lock_tok = _CLI_LOCK_TIMEOUT.set(lock_timeout_val)
    try:
        return _dispatch_cli(args, ws)
    finally:
        _CLI_LOCK_TIMEOUT.reset(lock_tok)


def _dispatch_cli(args: argparse.Namespace, ws: Path) -> int:

    if args.command == "init":
        res = init_workspace(
            ws,
            source_path=Path(args.source) if args.source else None,
            go_target=Path(args.go_target) if args.go_target else None,
            rust_target=Path(args.rust_target) if args.rust_target else None,
            active_target=args.active_target,
        )
    elif args.command == "status":
        res = load_state(ws)
    elif args.command == "set-target":
        res = update_target(
            ws,
            kind=args.kind,
            target_path=Path(args.path),
            status=args.status,
            framework_version=args.framework_version,
        )
    elif args.command == "update-feature":
        res = update_feature(
            ws,
            feature_id=args.feature,
            status=args.status,
            target=args.target,
            notes=args.notes,
        )
    elif args.command == "begin-feature":
        res = begin_feature_checkpoint(ws, args.feature, args.step, target=args.target)
    elif args.command == "complete-feature":
        res = complete_feature_checkpoint(
            ws,
            args.feature,
            args.step,
            status=args.status,
            notes=args.notes,
            target=args.target,
        )
    elif args.command == "record-target-fingerprint":
        res = record_target_fingerprint(ws, kind=args.kind)
    elif args.command == "check-target-drift":
        res = check_target_drift(ws, kind=args.kind, fail_closed=bool(args.fail_closed))
    elif args.command == "update-milestone":
        res = update_milestone(ws, milestone=args.milestone, status=args.status)
    elif args.command == "check-drift":
        res = check_source_drift(ws, fail_closed=bool(args.fail_closed))
    elif args.command == "approve-plan":
        decisions: dict[str, str] = {}
        if args.decisions_file:
            file_data = json.loads(Path(args.decisions_file).read_text(encoding="utf-8"))
            if not isinstance(file_data, dict):
                raise ValueError("--decisions-file must contain a JSON object mapping packages to strategies")
            for k, v in file_data.items():
                decisions[str(k).strip()] = str(v).strip()
        for item in args.decision:
            if "=" not in item:
                raise ValueError(f"Expected 'package=decision', got '{item}'")
            k, v = item.split("=", 1)
            decisions[k.strip()] = v.strip()
        res = approve_plan(ws, target=args.target, package_decisions=decisions)
    elif args.command == "propose-scope-change":
        res = propose_scope_change(
            ws, kind=args.kind, item=args.item, reason=args.reason, confirm=args.confirm, target=args.target
        )
    elif args.command == "check-plan-gate":
        res = check_plan_gate(ws, target=args.target)
        print(json.dumps(res, indent=2))
        return 0 if res["allowed"] else 1
    elif args.command == "record-framework-evidence":
        res = record_framework_evidence(
            ws,
            feature_id=args.feature,
            framework=args.framework,
            framework_version=args.framework_version,
            loaded_instructions=args.instruction,
            documentation_references=args.doc_ref,
            implementation_reviewed=args.reviewed,
            target=args.target,
        )
    elif args.command == "verify-state":
        res = record_state_verification(
            ws,
            boundary_id=args.boundary_id,
            strategy_selected=args.strategy,
            implementation_status=args.implementation_status,
            verification_status=args.verification_status,
            rollback_verified=args.rollback_verified,
            approved=args.approved,
            evidence_artifact=Path(args.evidence_artifact) if args.evidence_artifact else None,
            rollback_artifact=Path(args.rollback_artifact) if args.rollback_artifact else None,
            test_suite=args.test_suite,
            command=args.executed_command,
            exit_code=args.exit_code,
            approved_by=args.approved_by,
            strategy_override_approved=args.strategy_override_approved,
            override_reason=args.override_reason,
            recovery_limitation_acknowledged=args.recovery_limitation_acknowledged,
            recovery_limitation_reason=args.recovery_limitation_reason,
            target=args.target,
        )
    elif args.command == "run-state-probe":
        raw_cmd = list(args.cmd or [])
        if raw_cmd and raw_cmd[0] == "--":
            raw_cmd = raw_cmd[1:]
        probe_extra_env: dict[str, str] = {}
        for item in args.env:
            if "=" not in item:
                raise ValueError(f"Expected 'KEY=VAL' for --env, got '{item}'")
            ek, ev = item.split("=", 1)
            probe_extra_env[ek.strip()] = ev
        res = execute_state_probe(
            ws,
            boundary_id=args.boundary_id,
            command=raw_cmd,
            target=args.target,
            manifest_path=Path(args.manifest) if args.manifest else None,
            test_suite=args.test_suite,
            is_rollback=args.rollback,
            output_path=Path(args.output) if args.output else None,
            timeout_seconds=args.timeout,
            allow_mutating=args.allow_mutating,
            destructive_approved=args.destructive_approved,
            extra_env=probe_extra_env or None,
        )
    elif args.command == "register-probe-manifest":
        raw_man = json.loads(Path(args.file).read_text(encoding="utf-8"))
        out_p = register_probe_test_manifest(
            ws,
            raw_man.get("boundaries", raw_man),
            output_path=Path(args.output) if args.output else None,
        )
        res = {"manifest": str(out_p)}
    elif args.command == "import-evidence":
        res = import_state_evidence(
            ws,
            source_file=Path(args.source_file),
            boundary_id=args.boundary_id,
            dest_name=args.dest_name,
        )
    elif args.command == "resume":
        res = resume_from_crash(ws, target=args.target)
    elif args.command == "lock-status":
        res = inspect_workspace_lock(ws)
    else:
        return 1

    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
