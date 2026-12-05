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
    r"(\bDROP\s+(?:DATABASE|SCHEMA|TABLE)\b|\bTRUNCATE\s+TABLE\b|\bartisan\s+(?:migrate:fresh|migrate:reset|db:wipe)\b)",
    re.IGNORECASE,
)
PROD_DB_MUTATION_RE = re.compile(
    r"(?:APP_ENV\s*=\s*prod(?:uction)?|--env\s*=\s*prod(?:uction)?|\bprod(?:uction)?_db\b|\bpsql\b[^|;&]*\b(?:INSERT|UPDATE|DELETE|ALTER|DROP|TRUNCATE)\b|\bmysql\b[^|;&]*\b(?:INSERT|UPDATE|DELETE|ALTER|DROP|TRUNCATE)\b)",
    re.IGNORECASE,
)
MUTATING_SHELL_VERB_RE = re.compile(
    r"(?:>>?|\btee\b|\bsed\s+[^\n;|&]*-i|\bperl\s+[^\n;|&]*-[ip]|\bruby\s+[^\n;|&]*-i|\bfind\b[^\n;|&]*-exec|\bxargs\b|\bdd\b|\bgit\s+(?:apply|reset\s+--hard|clean|checkout\s+--)|\bpatch\b|\b[g]?awk\b[^\n;|&]*inplace|\bunlink\b|\bcp\b|\bmv\b|\brm\b|\btouch\b|\binstall\b|\bchmod\b|\btruncate\b)",
    re.IGNORECASE,
)
INLINE_SCRIPT_WRITE_RE = re.compile(
    r"\b(?:write_text|write_bytes|file_put_contents|writeFileSync|writeFile|open\s*\([^)]*['\"](?:w|a|x)['\"])",
)


def _find_migration_state_checked(start_dir: Path) -> tuple[Path | None, dict[str, Any] | None, str | None]:
    cur = start_dir.resolve()
    for candidate in (cur, *cur.parents):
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


def _authorize_write_path(
    target: Path,
    ws_root: Path,
    state: dict[str, Any],
    source_path: Path | None,
    target_paths: list[Path],
) -> tuple[bool, str]:
    if source_path and _is_within(target, source_path):
        return (
            False,
            f"Blocked by laravel-migrate safety guard: source PHP directory '{source_path}' is read-only during migration.",
        )
    if any(_is_within(target, t_dir) for t_dir in target_paths):
        pending_changes = [
            c
            for c in (state.get("scope_changes") or [])
            if c.get("status") == "pending_confirmation"
        ]
        if pending_changes:
            return (
                False,
                f"Blocked by laravel-migrate safety guard: unconfirmed out-of-plan scope change(s) {[c['item'] for c in pending_changes]}. Inform user and confirm before editing target code.",
            )
        approval = state.get("plan_approval") or {}
        if approval.get("status") != "approved":
            return (
                False,
                "Blocked by laravel-migrate safety guard: migration plan and package decisions are not approved yet. Present plan to user and run approve-plan before writing target code.",
            )
        tgt_kind = approval.get("target") or state.get("active_target")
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
    cd_m = re.search(r"\bcd\s+([^\s;&|]+)", cmd)
    if cd_m:
        effective_cwd = _resolve_candidate(cd_m.group(1).strip("'\""), effective_cwd)

    candidates: list[Path] = []
    # Redirects (excluding /dev/null and fd dups like 2>&1)
    for m in re.finditer(r"(?:^|[^0-9])>>?\s*([^\s;|&]+)", cmd):
        raw = m.group(1).strip("'\"")
        if raw.startswith("&") or raw == "/dev/null":
            continue
        candidates.append(_resolve_candidate(raw, effective_cwd))

    # tee <file>
    for m in re.finditer(r"\btee\s+(?:-a\s+)?([^\s;|&]+)", cmd):
        candidates.append(_resolve_candidate(m.group(1).strip("'\""), effective_cwd))

    # Shell tokens under mutating verbs or inline script writers
    has_mutator = bool(MUTATING_SHELL_VERB_RE.search(cmd) or INLINE_SCRIPT_WRITE_RE.search(cmd))
    if has_mutator:
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            tokens = cmd.split()
        for tok in tokens:
            if tok.startswith("-") or "://" in tok or tok in (
                "cat", "echo", "printf", "sed", "perl", "ruby", "find", "xargs", "dd",
                "git", "patch", "awk", "gawk", "unlink", "cp", "mv", "rm", "tee",
                "python3", "python", "php", "node",
            ):
                continue
            if tok.startswith("of=") and len(tok) > 3:
                candidates.append(_resolve_candidate(tok[3:], effective_cwd))
                continue
            if "/" in tok or "." in tok:
                candidates.append(_resolve_candidate(tok, effective_cwd))
        # Also catch paths quoted inside python3 -c / inline scripts
        for q_tok in re.findall(r"['\"]([^'\"]*(?:/|\\)[^'\"]+)['\"]", cmd):
            candidates.append(_resolve_candidate(q_tok, effective_cwd))
        # If running `cd <protected> && mutator`, include effective_cwd itself
        candidates.append(effective_cwd)

    return candidates


def evaluate_tool_call(
    tool_name: str,
    tool_args: dict[str, Any],
    cwd: Path,
) -> tuple[bool, str]:
    """Return (allowed, reason). Enforces migration guards fail-closed when state.json exists or is corrupt."""
    ws_root, state, corrupt_reason = _find_migration_state_checked(cwd)
    if corrupt_reason:
        return False, corrupt_reason
    if not state or ws_root is None:
        return True, ""

    source_str = (state.get("source") or {}).get("path")
    source_path = Path(source_str).resolve() if source_str else None

    target_paths: list[Path] = []
    for t_meta in (state.get("targets") or {}).values():
        if isinstance(t_meta, dict) and t_meta.get("path"):
            target_paths.append(Path(t_meta["path"]).resolve())

    lower_tool = tool_name.lower()
    if lower_tool in ("write_file", "edit_file", "write", "edit"):
        raw_target = (
            tool_args.get("Path")
            or tool_args.get("file_path")
            or tool_args.get("path")
            or ""
        )
        if raw_target:
            target = _resolve_candidate(str(raw_target), cwd)
            return _authorize_write_path(target, ws_root, state, source_path, target_paths)

    if lower_tool in ("run_command", "bash"):
        cmd = (
            tool_args.get("CommandLine")
            or tool_args.get("command")
            or ""
        )
        if DESTRUCTIVE_DB_RE.search(cmd) or PROD_DB_MUTATION_RE.search(cmd):
            return (
                False,
                "Blocked by laravel-migrate safety guard: destructive database or production DB command detected. Run only against isolated test clones with explicit user confirmation.",
            )
        for cand in _extract_shell_write_paths(cmd, cwd):
            ok, reason = _authorize_write_path(cand, ws_root, state, source_path, target_paths)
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
