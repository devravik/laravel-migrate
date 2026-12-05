#!/usr/bin/env python3
"""Shared PreToolUse safety guard for Antigravity and Claude Code."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any


DESTRUCTIVE_DB_RE = re.compile(
    r"(\bDROP\s+(?:DATABASE|SCHEMA|TABLE)\b|\bTRUNCATE\s+TABLE\b|\bartisan\s+(?:migrate:fresh|db:wipe)\b)",
    re.IGNORECASE,
)


def find_migration_state(start_dir: Path) -> tuple[Path, dict[str, Any]] | tuple[None, None]:
    cur = start_dir.resolve()
    for candidate in (cur, *cur.parents):
        state_file = candidate / ".laravel-migrate" / "state.json"
        if state_file.is_file():
            try:
                return candidate, json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None, None
    return None, None


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def evaluate_tool_call(
    tool_name: str,
    tool_args: dict[str, Any],
    cwd: Path,
) -> tuple[bool, str]:
    """Return (allowed, reason). Only enforces migration guards when state.json exists."""
    ws_root, state = find_migration_state(cwd)
    if not state or ws_root is None:
        return True, ""

    source_str = (state.get("source") or {}).get("path")
    source_path = Path(source_str) if source_str else None

    target_paths: list[Path] = []
    for t_meta in (state.get("targets") or {}).values():
        if isinstance(t_meta, dict) and t_meta.get("path"):
            target_paths.append(Path(t_meta["path"]))

    lower_tool = tool_name.lower()
    if lower_tool in ("write_file", "edit_file", "write", "edit"):
        raw_target = (
            tool_args.get("Path")
            or tool_args.get("file_path")
            or tool_args.get("path")
            or ""
        )
        if raw_target:
            target = Path(raw_target)
            if not target.is_absolute():
                target = cwd / target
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

    if lower_tool in ("run_command", "bash"):
        cmd = (
            tool_args.get("CommandLine")
            or tool_args.get("command")
            or ""
        )
        if DESTRUCTIVE_DB_RE.search(cmd):
            return (
                False,
                "Blocked by laravel-migrate safety guard: destructive database command detected. Run only against isolated test clones with explicit user confirmation.",
            )

    return True, ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="laravel-migrate PreToolUse safety guard.")
    parser.add_argument("--runtime", choices=["antigravity", "claude"], default="antigravity")
    args = parser.parse_args(argv)

    raw = sys.stdin.read().strip()
    if not raw:
        if args.runtime == "antigravity":
            print(json.dumps({"decision": "allow"}))
        return 0

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        if args.runtime == "antigravity":
            print(json.dumps({"decision": "allow"}))
        return 0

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
