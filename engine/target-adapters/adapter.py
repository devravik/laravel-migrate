#!/usr/bin/env python3
"""M4/M5 Target Adapters for Laravel Go and Laravel Rust (reconciliation, PHP-independence, quality gates)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

_ADAPTER_DIR = Path(__file__).resolve().parent
if str(_ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(_ADAPTER_DIR))
from target_registry import get_target_profile  # noqa: E402


PHP_RUNTIME_DEP_RE = re.compile(
    r"(\bphp\s+artisan\b|\bphp-fpm\b|/usr/bin/php\b|\bcomposer\s+(?:install|run|exec)\b|exec\.Command(?:Context)?\([^)]*[\"']php[\"']|Command::new\([\"']php[\"'])",
    re.IGNORECASE,
)


def inspect_existing_target(target_dir: Path, kind: str, workspace: Path | None = None) -> dict[str, Any]:
    """Inventory existing target files using its registered profile layout globs."""
    root = target_dir.resolve()
    if not root.is_dir():
        return {"exists": False, "kind": kind, "path": str(root)}

    def _glob_many(patterns: list[str]) -> list[str]:
        found: set[str] = set()
        for pat in patterns:
            found.update(p.relative_to(root).as_posix() for p in root.glob(pat) if p.is_file())
        return sorted(found)

    profile = get_target_profile(kind, workspace=workspace)
    if not profile:
        raise ValueError(f"Unsupported target kind: {kind}")

    result: dict[str, Any] = {
        "exists": True,
        "kind": profile["kind"],
        "framework": profile.get("framework", f"laravel-{profile['kind']}"),
        "path": str(root),
    }
    for key, globs in (profile.get("layout_globs") or {}).items():
        result[key] = _glob_many(list(globs))
    return result


def check_php_independence(target_dir: Path) -> dict[str, Any]:
    """Verify target source and deployment files contain no accidental PHP/Composer runtime calls."""
    root = target_dir.resolve()
    findings: list[dict[str, str]] = []
    if not root.is_dir():
        return {"independent": False, "findings": [{"file": str(root), "detail": "target directory missing"}]}

    scan_exts = {".go", ".rs", ".sh", ".yml", ".yaml", ".json", ".toml", ".service"}
    scan_names = {"Dockerfile", "Makefile", "Procfile", ".env", ".env.example", ".env.production", "compose.yml", "compose.yaml"}
    ignored_dirs = {"vendor", "target", "node_modules", ".git", ".laravel-migrate"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ignored_dirs)
        for fname in sorted(filenames):
            path = Path(dirpath) / fname
            if path.suffix not in scan_exts and path.name not in scan_names:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if path.name.startswith(".env"):
                text = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
            for match in PHP_RUNTIME_DEP_RE.finditer(text):
                findings.append(
                    {
                        "file": path.relative_to(root).as_posix(),
                        "match": match.group(0),
                    }
                )

    return {
        "independent": len(findings) == 0,
        "findings": findings,
    }


def _run_gate(cmd: list[str], cwd: Path, *, timeout: int = 180) -> dict[str, Any]:
    if shutil.which(cmd[0]) is None:
        return {"command": " ".join(cmd), "status": "blocked", "reason": f"{cmd[0]} not installed"}
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        return {
            "command": " ".join(cmd),
            "status": "failed",
            "exit_code": 124,
            "stdout": (exc.stdout or "")[-2000:] if isinstance(exc.stdout, str) else "",
            "stderr": f"Gate timed out after {timeout}s",
        }
    return {
        "command": " ".join(cmd),
        "status": "passed" if proc.returncode == 0 else "failed",
        "exit_code": proc.returncode,
        "stdout": proc.stdout[-2000:],
        "stderr": proc.stderr[-2000:],
    }


def _is_allowed_gate_argv(argv: list[str], kind: str) -> bool:
    if not argv:
        return False
    joined = " ".join(argv)
    if re.search(r"[;&|`$><]", joined):
        return False
    allowed_bins = {
        "go": {"go", "gofmt", "golangci-lint", "staticcheck"},
        "rust": {"cargo", "rustfmt", "rustc"},
    }.get(kind, {argv[0]})
    allowed_bins = allowed_bins | {"npm", "pnpm", "yarn", "bun", "make", "laravel"}
    if argv[0] not in allowed_bins:
        return False
    if argv[0] == "gofmt" and "-w" in argv[1:]:
        return False
    if argv[:2] == ["cargo", "fmt"] and "--check" not in argv[2:]:
        return False
    return True


def _run_shell_or_argv_gate(cmd: list[str], cwd: Path, *, mode: str = "exit_zero") -> dict[str, Any]:
    res = _run_gate(cmd, cwd)
    if mode == "clean_stdout" and res["status"] == "passed" and (res.get("stdout") or "").strip():
        res["status"] = "failed"
    return res


def _matches_command_prefix(cmd_str: str, profile: dict[str, Any], kind: str) -> bool:
    prefixes = [str(p).strip() for p in (profile.get("command_prefixes") or []) if str(p).strip()]
    if not prefixes:
        return True
    expanded = list(prefixes) + (["go vet", "golangci-lint", "staticcheck"] if kind == "go" else []) + (["rustfmt"] if kind == "rust" else []) + ["pnpm run", "yarn run", "bun run", "make"]
    return any(cmd_str == p.strip() or cmd_str.startswith(p.strip() + " ") or cmd_str.startswith(p) for p in expanded)


def run_native_quality_gates(
    target_dir: Path,
    kind: str,
    *,
    framework_intel_json: Path | None = None,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Run quality gates from discovered framework intelligence or registered target profile."""
    import shlex

    root = target_dir.resolve()
    profile = get_target_profile(kind, workspace=workspace)
    if not profile:
        raise ValueError(f"Unsupported target kind: {kind}")

    gates: list[dict[str, Any]] = []
    discovered_cmds: list[str] = []
    intel_candidate = framework_intel_json
    if intel_candidate is None and workspace is not None:
        auto_intel = workspace / ".laravel-migrate" / "framework-intelligence" / kind / "api-capabilities.json"
        if auto_intel.is_file():
            intel_candidate = auto_intel

    if intel_candidate is not None and intel_candidate.is_file():
        try:
            intel = json.loads(intel_candidate.read_text(encoding="utf-8"))
            for raw_cmd in intel.get("detected_commands") or []:
                s = str(raw_cmd).strip()
                if not s:
                    continue
                try:
                    argv = shlex.split(s)
                except ValueError:
                    continue
                if _is_allowed_gate_argv(argv, kind) and _matches_command_prefix(s, profile, kind):
                    discovered_cmds.append(s)
        except (OSError, json.JSONDecodeError):
            discovered_cmds = []

    if discovered_cmds:
        for cmd_str in discovered_cmds:
            argv = shlex.split(cmd_str)
            if argv:
                gates.append(_run_gate(argv, root))
    elif profile.get("quality_gates"):
        for g_spec in profile["quality_gates"]:
            cmd = list(g_spec["command"])
            if g_spec.get("fallback_command") and not ((shutil.which("gcc") or shutil.which("cc")) and os.environ.get("CGO_ENABLED") != "0"):
                cmd = list(g_spec["fallback_command"])
            gates.append(_run_shell_or_argv_gate(cmd, root, mode=str(g_spec.get("mode", "exit_zero"))))
    else:
        for cmd_str in profile.get("default_validation_commands") or []:
            argv = shlex.split(str(cmd_str))
            if argv:
                gates.append(_run_gate(argv, root))

    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            scripts = (json.loads(pkg_json.read_text(encoding="utf-8"))).get("scripts") or {}
        except (OSError, json.JSONDecodeError):
            scripts = {}
        pm = (
            "pnpm"
            if (root / "pnpm-lock.yaml").is_file() and shutil.which("pnpm")
            else (
                "yarn"
                if (root / "yarn.lock").is_file() and shutil.which("yarn")
                else ("bun" if ((root / "bun.lock").is_file() or (root / "bun.lockb").is_file()) and shutil.which("bun") else "npm")
            )
        )
        for script_name in ("types:check", "lint", "check", "test", "build"):
            if script_name in scripts:
                gates.append(_run_gate([pm, "run", script_name], root))

    statuses = {g["status"] for g in gates}
    if not gates:
        overall = "unverified"
    elif "failed" in statuses:
        overall = "failed"
    elif "blocked" in statuses:
        overall = "blocked"
    else:
        overall = "passed"

    return {
        "framework": profile.get("framework", f"laravel-{kind}"),
        "target_path": str(root),
        "gate_source": "discovered_agents_commands" if discovered_cmds else "target_profile",
        "overall_status": overall,
        "gates": gates,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect and verify Laravel Go/Rust targets.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_insp = sub.add_parser("inspect", help="Inspect existing target files for reconciliation.")
    p_insp.add_argument("--target", required=True)
    p_insp.add_argument("--kind", required=True)
    p_insp.add_argument("--workspace")

    p_ind = sub.add_parser("check-php-independence", help="Ensure zero PHP/Composer runtime dependencies.")
    p_ind.add_argument("--target", required=True)

    p_gates = sub.add_parser("run-gates", help="Run native format, lint, and test gates.")
    p_gates.add_argument("--target", required=True)
    p_gates.add_argument("--kind", required=True)
    p_gates.add_argument("--framework-intel", help="Optional api-capabilities.json path with discovered AGENTS.md commands.")
    p_gates.add_argument("--workspace")
    p_gates.add_argument("--output", help="Optional JSON output file path.")

    args = parser.parse_args(argv)
    ws_path = Path(args.workspace) if getattr(args, "workspace", None) else None
    if args.command == "inspect":
        res = inspect_existing_target(Path(args.target), args.kind, workspace=ws_path)
        print(json.dumps(res, indent=2))
        return 0
    if args.command == "check-php-independence":
        res = check_php_independence(Path(args.target))
        print(json.dumps(res, indent=2))
        return 0 if res["independent"] else 1

    res = run_native_quality_gates(
        Path(args.target),
        args.kind,
        framework_intel_json=Path(args.framework_intel) if getattr(args, "framework_intel", None) else None,
        workspace=ws_path,
    )
    encoded = json.dumps(res, indent=2) + "\n"
    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(encoded, encoding="utf-8")
    print(encoded.strip())
    return 0 if res["overall_status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
