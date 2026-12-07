#!/usr/bin/env python3
"""Shared PreToolUse safety guard for Antigravity, Claude Code, and Gemini CLI."""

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
    r"(?:[0-9]*(?:>>?|>\||<>)|&>>?|\btee\b|\bsed\s+[^\n;|&]*(?:-i|--in-place)|\bperl\s+[^\n;|&]*-[ip]|\bruby\s+[^\n;|&]*-i|\bfind\b[^\n;|&]*-exec|\bxargs\b|\bdd\b|\bgit\s+(?:apply|reset\s+--hard|clean|checkout\s+(?:--\s+)?|\brestore\b)|\bpatch\b|\b[g]?awk\b[^\n;|&]*inplace|\bunlink\b|\bcp\b|\bmv\b|\brm\b|\btouch\b|\binstall\b|\bchmod\b|\bchown\b|\btruncate\b|\bcurl\b[^\n;|&]*\s(?:-o|-O|--output)\b|\bwget\b[^\n;|&]*\s(?:-O|--output-document)\b|\btar\b[^\n;|&]*-x|\brsync\b|\bphp\s+artisan\s+make:)",
    re.IGNORECASE,
)
INLINE_SCRIPT_WRITE_RE = re.compile(
    r"\b(?:write_text|write_bytes|file_put_contents|writeFileSync|writeFile|appendFileSync|appendFile|rmSync|mkdirSync|copyFileSync|renameSync|unlinkSync|shutil\.(?:copy\w*|move|rmtree)|os\.(?:remove|unlink|rename|replace|makedirs|mkdir)|open\s*\([^)]*['\"](?:w|a|x|r\+)[+b]*['\"])",
)
_READONLY_INSPECT_CMD_RE = re.compile(
    r"^\s*(?:grep|rg|egrep|fgrep|cat|head|tail|less|more|wc|stat|file|ls|git\s+(?:status|diff|log|show|grep))\b",
    re.IGNORECASE,
)
_READONLY_FORBIDDEN_TOKEN_RE = re.compile(
    r"(?:\bartisan\b|\bmigrate:(?:fresh|reset|rollback|refresh)\b|\bdb:wipe\b|\bpsql\b|\bmysql\b|\bmariadb\b|\bsqlite3\b|\bpg_restore\b|\bDROP\b|\bTRUNCATE\b|\bDELETE\b|\$\(|`)",
    re.IGNORECASE,
)
_TRUSTED_ENGINE_SEG_RE = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*(?:python3?|py(?:\s+-3)?)\s+[^\n;|&]*(?:engine[/\\]|scripts[/\\])[^\n;|&]*\.py\b",
)


def _split_shell_segments(cmd: str) -> list[str]:
    """Split a shell command on &&, ||, ;, |, &, and newlines outside quotes."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)

    def _flush() -> None:
        seg = "".join(buf).strip()
        if seg:
            segments.append(seg)
        buf.clear()

    while i < n:
        ch = cmd[i]
        nxt = cmd[i + 1] if i + 1 < n else ""
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(nxt)
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch in (";", "\n"):
            _flush()
            i += 1
            continue
        if ch == "&" and nxt == "&":
            _flush()
            i += 2
            continue
        if ch == "|" and nxt == "|":
            _flush()
            i += 2
            continue
        prev = cmd[i - 1] if i > 0 else ""
        if ch == "|" and prev != ">":
            _flush()
            i += 1
            continue
        if ch == "&" and prev != ">" and nxt != ">":
            _flush()
            i += 1
            continue
        buf.append(ch)
        i += 1

    _flush()
    return segments
_SHELL_NAMES = {"sh", "bash", "dash", "zsh", "ksh", "ash", "sh.exe", "bash.exe"}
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
_SHELL_TOOL_NAMES = {"run_command", "bash", "run_shell_command", "send_command_input"}


def _resolve_candidate(raw_path: str, base_dir: Path) -> Path:
    normalized = str(raw_path).replace("\\", "/")
    p = Path(normalized)
    if not p.is_absolute():
        p = base_dir / p
    return p.resolve()


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _state_matches_paths(candidate: Path, state: dict[str, Any], paths: list[Path]) -> bool:
    mig_dir = candidate / ".laravel-migrate"
    roots: list[Path] = [mig_dir]
    src_str = (state.get("source") or {}).get("path")
    if src_str:
        roots.append(Path(str(src_str).replace("\\", "/")))
    for t_meta in (state.get("targets") or {}).values():
        if isinstance(t_meta, dict) and t_meta.get("path"):
            roots.append(Path(str(t_meta["path"]).replace("\\", "/")))
    return any(_is_within(p, r) for p in paths for r in roots)


def _find_migration_state_checked(
    start_dir: Path,
    probe_target: Path | None = None,
    probe_targets: list[Path] | None = None,
) -> tuple[Path | None, dict[str, Any] | None, str | None]:
    start_resolved = start_dir.resolve()
    roots_to_walk: list[Path] = [start_resolved]
    match_paths: list[Path] = [start_resolved]

    if probe_target is not None:
        resolved_t = probe_target.resolve()
        if resolved_t not in roots_to_walk:
            roots_to_walk.append(resolved_t)
        if resolved_t not in match_paths:
            match_paths.append(resolved_t)

    for pt in probe_targets or ():
        resolved_pt = pt.resolve()
        if resolved_pt not in roots_to_walk:
            roots_to_walk.append(resolved_pt)
        if resolved_pt not in match_paths:
            match_paths.append(resolved_pt)

    seen_ancestors: set[Path] = set()
    ancestor_candidates: list[Path] = []
    for root in roots_to_walk:
        for cand in (root, *root.parents):
            if cand not in seen_ancestors:
                seen_ancestors.add(cand)
                ancestor_candidates.append(cand)

    for candidate in ancestor_candidates:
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

    # Check child and sibling directories, binding ONLY if start_dir or a probe path
    # belongs to that state's source, registered targets, or .laravel-migrate directory.
    seen_relatives: set[Path] = set(seen_ancestors)
    relative_candidates: list[Path] = []
    parent_dirs_to_scan: list[Path] = []
    for anc in (start_resolved, *start_resolved.parents):
        if anc.is_dir() and anc not in parent_dirs_to_scan:
            parent_dirs_to_scan.append(anc)
        if anc.parent == anc:
            break
    # Limit upward sibling scans to start_dir and its immediate ancestors (up to 3 levels)
    for scan_dir in parent_dirs_to_scan[:3]:
        try:
            for child in sorted(scan_dir.iterdir(), key=lambda p: p.name):
                if child.is_dir() and not child.name.startswith(".") and child not in seen_relatives:
                    if (child / ".laravel-migrate" / "state.json").is_file():
                        seen_relatives.add(child)
                        relative_candidates.append(child)
        except OSError:
            pass

    for candidate in relative_candidates:
        state_file = candidate / ".laravel-migrate" / "state.json"
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as err:
            if any(_is_within(p, candidate) for p in match_paths):
                return (
                    candidate,
                    None,
                    f"Blocked by laravel-migrate safety guard: unreadable or corrupt state file '{state_file}' ({err}).",
                )
            continue
        if isinstance(state, dict) and _state_matches_paths(candidate, state, match_paths):
            return candidate, state, None

    return None, None, None


def find_migration_state(start_dir: Path) -> tuple[Path, dict[str, Any]] | tuple[None, None]:
    ws_root, state, err = _find_migration_state_checked(start_dir)
    if err or state is None or ws_root is None:
        return None, None
    return ws_root, state


def _is_protected_state_artifact(target: Path, ws_root: Path) -> bool:
    mig = ws_root / ".laravel-migrate"
    if not _is_within(target, mig):
        return False
    rel = target.resolve().relative_to(mig.resolve()).as_posix()
    if rel in (".", "state.json", "source-fingerprint.json", "plans", "plans/go", "plans/rust", "verification", "reports"):
        return True
    if rel.startswith("target-fingerprint"):
        return True
    for protected_dir in ("audit", "contracts", "framework-intelligence", "progress"):
        if rel == protected_dir or rel.startswith(protected_dir + "/"):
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
            if not plan_file.is_file():
                return (
                    False,
                    f"Blocked by laravel-migrate safety guard: approved plan file '{plan_file}' is missing or deleted. Regenerate and re-approve plan before writing target code.",
                )
            cur_hash = hashlib.sha256(plan_file.read_bytes()).hexdigest()
            if approval.get("plan_sha256") != cur_hash:
                return (
                    False,
                    "Blocked by laravel-migrate safety guard: plan.json changed after approval. Re-confirm plan with user and re-run approve-plan.",
                )
    return True, ""


def _unwrap_subshell_c(seg: str) -> str | None:
    """If seg invokes `sh -c <script>` or `bash -c <script>`, return <script>."""
    try:
        tokens = shlex.split(seg)
    except ValueError:
        return None
    if not tokens:
        return None
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "env" or ("=" in tok and not tok.startswith("-")):
            idx += 1
            continue
        break
    if idx >= len(tokens):
        return None
    exe = Path(tokens[idx].replace("\\", "/")).name.lower()
    if exe not in _SHELL_NAMES:
        return None
    idx += 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]):
            if idx + 1 < len(tokens):
                return tokens[idx + 1]
            return None
        if tok == "-o" and idx + 1 < len(tokens):
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        break
    return None


def _iter_shell_segments(cmd: str, base_cwd: Path) -> list[tuple[str, Path, bool]]:
    """Yield (segment, effective_cwd, segment_uses_trusted_engine), unwrapping subshell -c."""
    effective_cwd = base_cwd.resolve()
    out: list[tuple[str, Path, bool]] = []
    for seg_stripped in _split_shell_segments(cmd):
        inner = _unwrap_subshell_c(seg_stripped)
        if inner is not None:
            out.extend(_iter_shell_segments(inner, effective_cwd))
            continue

        cd_m = re.match(r"^(?:\(\s*)?(?:cd|pushd)\s+(['\"][^'\"]+['\"]|[^\s;&|()]+)", seg_stripped)
        if cd_m:
            effective_cwd = _resolve_candidate(cd_m.group(1).strip("'\""), effective_cwd)

        uses_trusted = bool(
            _TRUSTED_ENGINE_SEG_RE.match(seg_stripped)
            and not MUTATING_SHELL_VERB_RE.search(seg_stripped)
            and not INLINE_SCRIPT_WRITE_RE.search(seg_stripped)
        )
        out.append((seg_stripped, effective_cwd, uses_trusted))
    return out


def _is_pure_readonly_cmd(cmd: str) -> bool:
    """Return True only when EVERY chained/piped segment is a pure read-only inspection command."""
    if not cmd or not cmd.strip():
        return False
    if MUTATING_SHELL_VERB_RE.search(cmd) or INLINE_SCRIPT_WRITE_RE.search(cmd) or DESTRUCTIVE_DB_RE.search(cmd):
        return False
    segments = _split_shell_segments(cmd)
    if not segments:
        return False
    for seg in segments:
        if _unwrap_subshell_c(seg) is not None:
            return False
        if not _READONLY_INSPECT_CMD_RE.match(seg):
            return False
        if _READONLY_FORBIDDEN_TOKEN_RE.search(seg):
            return False
        if DESTRUCTIVE_DB_RE.search(seg) or MUTATING_SHELL_VERB_RE.search(seg) or INLINE_SCRIPT_WRITE_RE.search(seg):
            return False
    return True


def _extract_segment_write_paths(seg_stripped: str, effective_cwd: Path) -> list[Path]:
    """Extract likely filesystem destination paths from one shell segment."""
    candidates: list[Path] = []
    for m in re.finditer(r"(?:^|[^0-9])(?:[012]?(?:>>?|>\||<>)|&>>?)\s*([^\s;|&()]+)", seg_stripped):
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
        skip_cmds = {
            "cat", "echo", "printf", "sed", "perl", "ruby", "find", "xargs", "dd",
            "git", "patch", "awk", "gawk", "unlink", "cp", "mv", "rm", "tee",
            "touch", "install", "chmod", "chown", "truncate", "python3", "python",
            "py", "php", "node", "curl", "wget", "tar", "rsync",
        }
        for tok in tokens:
            if tok.startswith("-") or "://" in tok or tok in skip_cmds:
                continue
            if tok.startswith("of=") and len(tok) > 3:
                candidates.append(_resolve_candidate(tok[3:], effective_cwd))
                continue
            if "/" in tok or "\\" in tok or "." in tok:
                candidates.append(_resolve_candidate(tok, effective_cwd))
            else:
                candidates.append(_resolve_candidate(tok, effective_cwd))
        for q_tok in re.findall(r"'([^'\s]+)'", seg_stripped) + re.findall(r'"([^"\s]+)"', seg_stripped):
            candidates.append(_resolve_candidate(q_tok, effective_cwd))
        candidates.append(effective_cwd)
    return candidates


def _extract_shell_write_paths(cmd: str, cwd: Path) -> list[Path]:
    """Extract likely filesystem destination paths from mutating shell commands."""
    candidates: list[Path] = []
    for seg_stripped, effective_cwd, _ in _iter_shell_segments(cmd, cwd):
        candidates.extend(_extract_segment_write_paths(seg_stripped, effective_cwd))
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

    cmd = ""
    shell_segments: list[tuple[str, Path, bool]] = []
    shell_probe_targets: list[Path] = []
    if lower_tool in _SHELL_TOOL_NAMES:
        cmd = str(
            tool_args.get("CommandLine")
            or tool_args.get("command")
            or tool_args.get("Input")
            or tool_args.get("input")
            or ""
        )
        shell_segments = _iter_shell_segments(cmd, cwd)
        for seg_stripped, effective_cwd, _ in shell_segments:
            shell_probe_targets.append(effective_cwd)
            shell_probe_targets.extend(_extract_segment_write_paths(seg_stripped, effective_cwd))

    ws_root, state, corrupt_reason = _find_migration_state_checked(
        cwd, probe_target=probe_target, probe_targets=shell_probe_targets
    )
    if corrupt_reason:
        return False, corrupt_reason
    if not state or ws_root is None:
        return True, ""

    source_str = (state.get("source") or {}).get("path")
    source_path = Path(str(source_str).replace("\\", "/")).resolve() if source_str else None

    target_entries: list[tuple[str, Path]] = []
    for t_kind, t_meta in (state.get("targets") or {}).items():
        if isinstance(t_meta, dict) and t_meta.get("path"):
            target_entries.append((str(t_kind), Path(str(t_meta["path"]).replace("\\", "/")).resolve()))

    if lower_tool in _WRITE_TOOL_NAMES and raw_target:
        target = _resolve_candidate(str(raw_target), cwd)
        return _authorize_write_path(target, ws_root, state, source_path, target_entries, allow_state_mutation_via_engine=False)

    if lower_tool in _SHELL_TOOL_NAMES:
        is_pure_readonly = _is_pure_readonly_cmd(cmd)
        if not is_pure_readonly:
            if DESTRUCTIVE_DB_RE.search(cmd) or PROD_DB_MUTATION_RE.search(cmd):
                return (
                    False,
                    "Blocked by laravel-migrate safety guard: destructive database or production DB command detected. Run only against isolated test clones with explicit user confirmation.",
                )
            for seg_stripped, _, _ in shell_segments:
                if DESTRUCTIVE_DB_RE.search(seg_stripped) or PROD_DB_MUTATION_RE.search(seg_stripped):
                    return (
                        False,
                        "Blocked by laravel-migrate safety guard: destructive database or production DB command detected. Run only against isolated test clones with explicit user confirmation.",
                    )

        for seg_stripped, effective_cwd, seg_uses_trusted in shell_segments:
            for cand in _extract_segment_write_paths(seg_stripped, effective_cwd):
                ok, reason = _authorize_write_path(
                    cand,
                    ws_root,
                    state,
                    source_path,
                    target_entries,
                    allow_state_mutation_via_engine=seg_uses_trusted,
                )
                if not ok:
                    return False, reason

    return True, ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="laravel-migrate PreToolUse safety guard.")
    parser.add_argument("--runtime", choices=["antigravity", "claude", "gemini"], default="antigravity")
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

    # Claude Code & Gemini CLI BeforeTool/PreToolUse hook payload
    tool_name = str(payload.get("tool_name") or "")
    tool_args = payload.get("tool_input") or {}
    allowed, reason = evaluate_tool_call(tool_name, tool_args, cwd)
    if not allowed:
        print(reason, file=sys.stderr)
        return 2
    if args.runtime == "gemini":
        print(json.dumps({"decision": "allow"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
