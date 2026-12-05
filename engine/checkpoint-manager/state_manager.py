#!/usr/bin/env python3
"""Persistent state and source-fingerprint manager for .laravel-migrate/."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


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
    "artisan",
    "routes/**/*.php",
    "database/migrations/**/*.php",
    "app/**/*.php",
    "config/**/*.php",
)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically to avoid corrupting state on interruption."""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def compute_source_fingerprint(source_dir: Path) -> dict[str, Any]:
    """Compute SHA-256 fingerprint of key Laravel PHP source files."""
    files: dict[str, str] = {}
    for pattern in FINGERPRINT_PATTERNS:
        for file_path in sorted(source_dir.glob(pattern)):
            if file_path.is_file():
                rel = file_path.relative_to(source_dir).as_posix()
                if rel in files:
                    continue
                digest = hashlib.sha256(file_path.read_bytes()).hexdigest()
                files[rel] = digest

    aggregate = hashlib.sha256(
        "\n".join(f"{k}:{files[k]}" for k in sorted(files)).encode("utf-8")
    ).hexdigest()

    return {
        "schema_version": 1,
        "source_path": str(source_dir.resolve()),
        "generated_at": utc_now(),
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
    """Initialize .laravel-migrate/ directory tree, state.json, and source fingerprint."""
    ws = workspace.resolve()
    mig_dir = ws / ".laravel-migrate"
    for sub in STATE_SUBDIRS:
        (mig_dir / sub).mkdir(parents=True, exist_ok=True)

    state_path = mig_dir / "state.json"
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
        "features": existing.get("features", {}),
    }

    atomic_write_json(state_path, state)

    if source_path and source_path.is_dir():
        fp = compute_source_fingerprint(source_path)
        atomic_write_json(mig_dir / "source-fingerprint.json", fp)

    return state


def update_target(
    workspace: Path,
    kind: str,
    target_path: Path,
    status: str = "configured",
    framework_version: str | None = None,
) -> dict[str, Any]:
    if kind not in ("go", "rust"):
        raise ValueError(f"Unsupported target kind: {kind}")

    ws = workspace.resolve()
    state = load_state(ws)
    state.setdefault("targets", {})[kind] = {
        "path": str(target_path.resolve()),
        "status": status,
        "framework_version": framework_version,
        "updated_at": utc_now(),
    }
    state["active_target"] = kind
    state["updated_at"] = utc_now()
    atomic_write_json(ws / ".laravel-migrate" / "state.json", state)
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
    state = load_state(ws)
    features = state.setdefault("features", {})
    features[feature_id] = {
        "status": status,
        "target": target or state.get("active_target"),
        "notes": notes,
        "updated_at": utc_now(),
    }
    state["updated_at"] = utc_now()
    atomic_write_json(ws / ".laravel-migrate" / "state.json", state)
    return state


def update_milestone(workspace: Path, milestone: str, status: str) -> dict[str, Any]:
    allowed = {"pending", "in_progress", "completed", "blocked", "failed"}
    if status not in allowed:
        raise ValueError(f"Invalid milestone status '{status}'. Expected one of: {sorted(allowed)}")

    ws = workspace.resolve()
    state = load_state(ws)
    state.setdefault("milestones", {})[milestone] = status
    state["updated_at"] = utc_now()
    atomic_write_json(ws / ".laravel-migrate" / "state.json", state)
    return state


def check_source_drift(workspace: Path) -> dict[str, Any]:
    """Compare live PHP source files against the stored source-fingerprint.json."""
    ws = workspace.resolve()
    fp_path = ws / ".laravel-migrate" / "source-fingerprint.json"
    if not fp_path.is_file():
        raise FileNotFoundError(f"Fingerprint not found: {fp_path}")

    saved = json.loads(fp_path.read_text(encoding="utf-8"))
    source_path = Path(saved["source_path"])
    current = compute_source_fingerprint(source_path)

    old_files: dict[str, str] = saved.get("files", {})
    new_files: dict[str, str] = current.get("files", {})

    added = sorted(set(new_files) - set(old_files))
    removed = sorted(set(old_files) - set(new_files))
    modified = sorted(k for k in (set(old_files) & set(new_files)) if old_files[k] != new_files[k])

    return {
        "has_drift": bool(added or removed or modified),
        "saved_sha256": saved.get("aggregate_sha256"),
        "current_sha256": current.get("aggregate_sha256"),
        "added_files": added,
        "removed_files": removed,
        "modified_files": modified,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage .laravel-migrate persistent state.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize .laravel-migrate state directory.")
    p_init.add_argument("--workspace", default=".")
    p_init.add_argument("--source", help="Path to Laravel PHP source directory.")
    p_init.add_argument("--go-target", help="Optional path to Laravel Go target.")
    p_init.add_argument("--rust-target", help="Optional path to Laravel Rust target.")
    p_init.add_argument("--active-target", choices=["go", "rust"])

    p_status = sub.add_parser("status", help="Show current state.json.")
    p_status.add_argument("--workspace", default=".")

    p_target = sub.add_parser("set-target", help="Register Go or Rust target.")
    p_target.add_argument("--workspace", default=".")
    p_target.add_argument("--kind", required=True, choices=["go", "rust"])
    p_target.add_argument("--path", required=True)
    p_target.add_argument("--status", default="configured")
    p_target.add_argument("--version", dest="framework_version")

    p_feat = sub.add_parser("update-feature", help="Update a feature status.")
    p_feat.add_argument("--workspace", default=".")
    p_feat.add_argument("--feature", required=True)
    p_feat.add_argument("--status", required=True)
    p_feat.add_argument("--target", choices=["go", "rust"])
    p_feat.add_argument("--notes")

    p_mile = sub.add_parser("update-milestone", help="Update a milestone status.")
    p_mile.add_argument("--workspace", default=".")
    p_mile.add_argument("--milestone", required=True)
    p_mile.add_argument("--status", required=True)

    p_drift = sub.add_parser("check-drift", help="Check if PHP source changed since audit.")
    p_drift.add_argument("--workspace", default=".")

    args = parser.parse_args(argv)
    ws = Path(args.workspace)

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
    elif args.command == "update-milestone":
        res = update_milestone(ws, milestone=args.milestone, status=args.status)
    elif args.command == "check-drift":
        res = check_source_drift(ws)
    else:
        return 1

    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
