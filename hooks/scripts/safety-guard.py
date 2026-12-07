#!/usr/bin/env python3
"""Shared PreToolUse safety guard for Antigravity and Claude Code."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import sys
from pathlib import Path
from typing import Any


DESTRUCTIVE_DB_RE = re.compile(
    r"(\bDROP\s+(?:DATABASE|SCHEMA|TABLE|VIEW|INDEX)\b|\bTRUNCATE\s+(?:TABLE\s+)?\w+|\bDELETE\s+FROM\s+\w+|\bartisan\s+(?:migrate:fresh|migrate:reset|migrate:rollback|migrate:refresh|db:wipe)\b)",
    re.IGNORECASE,
)
PROD_DB_MUTATION_RE = re.compile(
    r"(?:APP_ENV\s*=\s*prod(?:uction)?|--env\s*=\s*prod(?:uction)?|\bprod(?:uction)?_db\b|\b(?:psql|mysql|mariadb|sqlite3|pg_restore)\b[^|;&]*\b(?:INSERT|UPDATE|DELETE|ALTER|DROP|TRUNCATE)\b|\bsqlite3\b[^|;&]*prod)",
    re.IGNORECASE,
)
MUTATING_SHELL_VERB_RE = re.compile(
    r"(?:[0-9]*>>?|\btee\b|\bsed\s+[^\n;|&]*(?:-i|--in-place)|\bperl\s+[^\n;|&]*-[ip]|\bruby\s+[^\n;|&]*-i|\bfind\b[^\n;|&]*-exec|\bxargs\b|\bdd\b|\bgit\s+(?:apply|reset\s+--hard|clean|checkout\s+(?:--\s+)?|\brestore\b)|\bpatch\b|\b[g]?awk\b[^\n;|&]*inplace|\bunlink\b|\bcp\b|\bmv\b|\brm\b|\btouch\b|\binstall\b|\bchmod\b|\btruncate\b|\bcurl\b[^\n;|&]*\s(?:-o|-O|--output)\b|\bwget\b[^\n;|&]*\s(?:-O|--output-document)\b|\btar\b[^\n;|&]*-x|\brsync\b|\bphp\s+artisan\s+make:)",
    re.IGNORECASE,
)
INLINE_SCRIPT_WRITE_RE = re.compile(
    r"\b(?:write_text|write_bytes|file_put_contents|writeFileSync|writeFile|shutil\.(?:copy\w*|move|rmtree)|os\.(?:remove|unlink|rename|replace)|open\s*\([^)]*['\"](?:w|a|x|r\+)[+b]*['\"])",
)
_READONLY_INSPECT_CMD_RE = re.compile(
    r"^\s*(?:grep|rg|egrep|fgrep|cat|head|tail|less|more|wc|stat|file|ls|git\s+(?:status|diff|log|show|grep))\b",
    re.IGNORECASE,
)
_WRITE_TOOL_NAMES = {
    "write_file",
    "edit_file",
    "write",
    "edit",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "multiedit",
    "notebookedit",
    "replace",
}
_SHELL_TOOL_NAMES = {"run_command", "bash", "run_shell_command"}


def _find_migration_state_checked(
    start_dir: Path,
    probe_target: Path | None = None,
) -> tuple[Path | None, dict[str, Any] | None, str | None]:
    roots_to_walk: list[Path] = [start_dir.resolve()]
    if probe_target is not None:
        resolved_t = probe_target.resolve()
        if resolved_t not in roots_to_walk:
            roots_to_walk.append(resolved_t)

    seen: set[Path] = set()
    search_candidates: list[Path] = []
    for root in roots_to_walk:
        for cand in (root, *root.parents):
            if cand not in seen:
                seen.add(cand)
                search_candidates.append(cand)
        if root.is_dir():
            try:
                for child in sorted(root.iterdir(), key=lambda p: p.name):
                    if child.is_dir() and not child.name.startswith(".") and child not in seen:
                        if (child / ".laravel-migrate" / "state.json").is_file():
                            seen.add(child)
                            search_candidates.append(child)
            except OSError:
                pass

    for candidate in search_candidates:
        state_file = candidate / ".laravel-migrate" / "state.json"
        if state_file.is_file():
            try:
                return candidate, json.loads(state_file.read_text(encoding="utf-8")), None
            except (OSError, json.JSONDecodeError) as err:
                return (
                    candidate,
                    None,
                    f"Blocked by laravel-migrate safety guard: unreadable or corrupt state file '{state_file}' ({err}).",
                )
    return None, None, None


def find_migration_state(start_dir: Path) -> tuple[Path, dict[str, Any]] | tuple[None, None]:
    ws_root, state, err = _find_migration_state_checked(start_dir)
    if err or state is None or ws_root is None:
        return None, None
    return ws_root, state


def _resolve_candidate(raw_path: str, base_dir: Path) -> Path:
    p = Path(raw_path)
    if not p.is_absolute():
        p = base_dir / p
    return p.resolve()


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _is_protected_state_artifact(target: Path, ws_root: Path) -> bool:
    mig = ws_root / ".laravel-migrate"
    if not _is_within(target, mig):
        return False
    rel = target.resolve().relative_to(mig.resolve()).as_posix()
    if rel in ("state.json", "source-fingerprint.json") or rel.startswith("target-fingerprint"):
        return True
    if rel.startswith(("plans/", "verification/", "reports/")) and rel.endswith(".json"):
        return True
    return False


def _authorize_write_path(
    target: Path,
    ws_root: Path,
    state: dict[str, Any],
    source_path: Path | None,
    target_entries: list[tuple[str, Path]],
    *,
    allow_state_mutation_via_engine: bool = False,
) -> tuple[bool, str]:
    if source_path and _is_within(target, source_path):
        return (
            False,
            f"Blocked by laravel-migrate safety guard: source PHP directory '{source_path}' is read-only during migration.",
        )
    if (not allow_state_mutation_via_engine) and _is_protected_state_artifact(target, ws_root):
        return (
            False,
            f"Blocked by laravel-migrate safety guard: direct manual edits to protected state/plan/verification artifact '{target}' are forbidden; use the laravel-migrate engine CLIs.",
        )

    matched_targets = [(kind, t_dir) for kind, t_dir in target_entries if _is_within(target, t_dir)]
    if matched_targets:
        tgt_kind = matched_targets[0][0]
        pending_changes = [
            c
            for c in (state.get("scope_changes") or [])
            if c.get("status") == "pending_confirmation"
            and (not tgt_kind or c.get("target") in (None, tgt_kind))
        ]
        if pending_changes:
            return (
                False,
                f"Blocked by laravel-migrate safety guard: unconfirmed out-of-plan scope change(s) {[c['item'] for c in pending_changes]}. Inform user and confirm before editing target code.",
            )
        approvals = state.get("plan_approvals") or {}
        legacy_approval = state.get("plan_approval") or {}
        approval = (
            approvals.get(tgt_kind)
            if isinstance(approvals.get(tgt_kind), dict)
            else (legacy_approval if legacy_approval.get("target") in (None, tgt_kind) else {})
        )
        if approval.get("status") != "approved":
            return (
                False,
                f"Blocked by laravel-migrate safety guard: migration plan for target '{tgt_kind}' is not approved yet. Present plan to user and run approve-plan before writing target code.",
            )
        if tgt_kind:
            plan_file = ws_root / ".laravel-migrate" / "plans" / str(tgt_kind) / "plan.json"
            if plan_file.is_file():
                cur_hash = hashlib.sha256(plan_file.read_bytes()).hexdigest()
                if approval.get("plan_sha256") != cur_hash:
                    return (
                        False,
                        "Blocked by laravel-migrate safety guard: plan.json changed after approval. Re-confirm plan with user and re-run approve-plan.",
                    )
    return True, ""


def _extract_shell_write_paths(cmd: str, cwd: Path) -> list[Path]:
    """Extract likely filesystem destination paths from mutating shell commands."""
    effective_cwd = cwd.resolve()
    candidates: list[Path] = []
    # Track sequential cd / pushd segments across chained commands
    segments = re.split(r"(?:&&|\|\||;)", cmd)
    for seg in segments:
        seg_stripped = seg.strip()
        cd_m = re.match(r"^(?:\(\s*)?(?:cd|pushd)\s+(['\"][^'\"]+['\"]|[^\s;&|()]+)", seg_stripped)
        if cd_m:
            effective_cwd = _resolve_candidate(cd_m.group(1).strip("'\""), effective_cwd)

        for m in re.finditer(r"(?:^|[^0-9])(?:[012]?>>?|&>>?)\s*([^\s;|&()]+)", seg_stripped):
            raw = m.group(1).strip("'\"")
            if raw.startswith("&") or raw == "/dev/null":
                continue
            candidates.append(_resolve_candidate(raw, effective_cwd))

        for m in re.finditer(r"\btee\s+(?:-a\s+)?([^\s;|&()]+)", seg_stripped):
            candidates.append(_resolve_candidate(m.group(1).strip("'\""), effective_cwd))

        has_mutator = bool(MUTATING_SHELL_VERB_RE.search(seg_stripped) or INLINE_SCRIPT_WRITE_RE.search(seg_stripped))
        if has_mutator:
            try:
                tokens = shlex.split(seg_stripped)
            except ValueError:
                tokens = seg_stripped.split()
            for tok in tokens:
                if tok.startswith("-") or "://" in tok or tok in (
                    "cat", "echo", "printf", "sed", "perl", "ruby", "find", "xargs", "dd",
                    "git", "patch", "awk", "gawk", "unlink", "cp", "mv", "rm", "tee",
                    "python3", "python", "php", "node", "curl", "wget", "tar", "rsync",
                ):
                    continue
                if tok.startswith("of=") and len(tok) > 3:
                    candidates.append(_resolve_candidate(tok[3:], effective_cwd))
                    continue
                if "/" in tok or "." in tok:
                    candidates.append(_resolve_candidate(tok, effective_cwd))
            for q_tok in re.findall(r"['\"]([^'\"]*(?:/|\\)[^'\"]+)['\"]", seg_stripped):
                candidates.append(_resolve_candidate(q_tok, effective_cwd))
            candidates.append(effective_cwd)

    return candidates


def evaluate_tool_call(
    tool_name: str,
    tool_args: dict[str, Any],
    cwd: Path,
) -> tuple[bool, str]:
    """Return (allowed, reason). Enforces migration guards fail-closed when state.json exists or is corrupt."""
    lower_tool = tool_name.lower()
    raw_target = (
        tool_args.get("Path")
        or tool_args.get("file_path")
        or tool_args.get("path")
        or tool_args.get("TargetFile")
        or tool_args.get("target_file")
        or tool_args.get("notebook_path")
        or ""
    )
    probe_target = _resolve_candidate(str(raw_target), cwd) if (lower_tool in _WRITE_TOOL_NAMES and raw_target) else None

    ws_root, state, corrupt_reason = _find_migration_state_checked(cwd, probe_target=probe_target)
    if corrupt_reason:
        return False, corrupt_reason
    if not state or ws_root is None:
        return True, ""

    source_str = (state.get("source") or {}).get("path")
    source_path = Path(source_str).resolve() if source_str else None

    target_entries: list[tuple[str, Path]] = []
    for t_kind, t_meta in (state.get("targets") or {}).items():
        if isinstance(t_meta, dict) and t_meta.get("path"):
            target_entries.append((str(t_kind), Path(t_meta["path"]).resolve()))

    if lower_tool in _WRITE_TOOL_NAMES and raw_target:
        target = _resolve_candidate(str(raw_target), cwd)
        return _authorize_write_path(target, ws_root, state, source_path, target_entries, allow_state_mutation_via_engine=False)

    if lower_tool in _SHELL_TOOL_NAMES:
        cmd = (
            tool_args.get("CommandLine")
            or tool_args.get("command")
            or ""
        )
        is_pure_readonly = bool(_READONLY_INSPECT_CMD_RE.match(cmd)) and not MUTATING_SHELL_VERB_RE.search(cmd) and not INLINE_SCRIPT_WRITE_RE.search(cmd)
        if not is_pure_readonly and (DESTRUCTIVE_DB_RE.search(cmd) or PROD_DB_MUTATION_RE.search(cmd)):
            return (
                False,
                "Blocked by laravel-migrate safety guard: destructive database or production DB command detected. Run only against isolated test clones with explicit user confirmation.",
            )
        # Allow legitimate laravel-migrate engine scripts inside run_command to update .laravel-migrate state
        uses_trusted_engine = bool(
            re.search(r"python3?\s+[^\n;|&]*(?:engine/|scripts/)[^\n;|&]*\.py\b", cmd)
            and not INLINE_SCRIPT_WRITE_RE.search(cmd)
        )
        for cand in _extract_shell_write_paths(cmd, cwd):
            ok, reason = _authorize_write_path(
                cand,
                ws_root,
                state,
                source_path,
                target_entries,
                allow_state_mutation_via_engine=uses_trusted_engine,
            )
            if not ok:
                return False, reason

    return True, ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="laravel-migrate PreToolUse safety guard.")
    parser.add_argument("--runtime", choices=["antigravity", "claude"], default="antigravity")
    args = parser.parse_args(argv)

    raw = sys.stdin.read().strip()
    if not raw:
        reason = "Blocked by laravel-migrate safety guard: empty hook payload (fail-closed)."
        if args.runtime == "antigravity":
            print(json.dumps({"decision": "deny", "reason": reason}))
            return 0
        print(reason, file=sys.stderr)
        return 2

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as err:
        reason = f"Blocked by laravel-migrate safety guard: malformed JSON hook payload ({err})."
        if args.runtime == "antigravity":
            print(json.dumps({"decision": "deny", "reason": reason}))
            return 0
        print(reason, file=sys.stderr)
        return 2

    cwd = Path(payload.get("cwd") or ".")

    if args.runtime == "antigravity":
        tool_call = payload.get("toolCall") or {}
        tool_name = str(tool_call.get("name") or "")
        tool_args = tool_call.get("args") or {}
        allowed, reason = evaluate_tool_call(tool_name, tool_args, cwd)
        if allowed:
            print(json.dumps({"decision": "allow"}))
        else:
            print(json.dumps({"decision": "deny", "reason": reason}))
        return 0

    # Claude Code hook payload
    tool_name = str(payload.get("tool_name") or "")
    tool_args = payload.get("tool_input") or {}
    allowed, reason = evaluate_tool_call(tool_name, tool_args, cwd)
    if not allowed:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
