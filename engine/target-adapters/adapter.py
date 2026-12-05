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


PHP_RUNTIME_DEP_RE = re.compile(
    r"(\bphp\s+artisan\b|\bcomposer\s+(?:install|run|exec)\b|exec\.Command\([\"']php[\"']|Command::new\([\"']php[\"'])",
    re.IGNORECASE,
)


def inspect_existing_target(target_dir: Path, kind: str) -> dict[str, Any]:
    """Inventory existing Go or Rust files so existing target work is preserved."""
    root = target_dir.resolve()
    if not root.is_dir():
        return {"exists": False, "kind": kind, "path": str(root)}

    def _glob(pattern: str) -> list[str]:
        return sorted(p.relative_to(root).as_posix() for p in root.glob(pattern) if p.is_file())

    if kind == "go":
        return {
            "exists": True,
            "kind": "go",
            "path": str(root),
            "bootstrap": _glob("bootstrap/**/*.go"),
            "routes": _glob("routes/**/*.go"),
            "handlers": _glob("handlers/**/*.go"),
            "models": _glob("models/**/*.go"),
            "services": _glob("services/**/*.go"),
            "migrations": _glob("database/migrations/**/*"),
            "tests": _glob("tests/**/*.go"),
            "frontend_pages": _glob("resources/js/pages/**/*"),
        }

    return {
        "exists": True,
        "kind": "rust",
        "path": str(root),
        "bootstrap": _glob("src/app.rs"),
        "routes": _glob("src/routes/**/*.rs"),
        "handlers": _glob("src/http/handlers/**/*.rs"),
        "middleware": _glob("src/http/middleware/**/*.rs"),
        "models": _glob("src/models/**/*.rs"),
        "migrations": _glob("database/migrations/**/*"),
        "tests": _glob("tests/**/*.rs"),
        "frontend_pages": _glob("resources/js/pages/**/*"),
    }


def check_php_independence(target_dir: Path) -> dict[str, Any]:
    """Verify target source and deployment files contain no accidental PHP/Composer runtime calls."""
    root = target_dir.resolve()
    findings: list[dict[str, str]] = []
    if not root.is_dir():
        return {"independent": False, "findings": [{"file": str(root), "detail": "target directory missing"}]}

    scan_exts = {".go", ".rs", ".sh", ".yml", ".yaml", ".json", ".toml", ".service"}
    ignored_dirs = {"vendor", "target", "node_modules", ".git", ".laravel-migrate"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ignored_dirs)
        for fname in sorted(filenames):
            path = Path(dirpath) / fname
            if path.suffix not in scan_exts and path.name != "Dockerfile":
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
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


def _run_gate(cmd: list[str], cwd: Path) -> dict[str, Any]:
    if shutil.which(cmd[0]) is None:
        return {"command": " ".join(cmd), "status": "blocked", "reason": f"{cmd[0]} not installed"}
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=False)
    return {
        "command": " ".join(cmd),
        "status": "passed" if proc.returncode == 0 else "failed",
        "exit_code": proc.returncode,
        "stdout": proc.stdout[-2000:],
        "stderr": proc.stderr[-2000:],
    }


def run_native_quality_gates(target_dir: Path, kind: str) -> dict[str, Any]:
    """Run native format, lint/vet, test, and frontend checks for Go or Rust target."""
    root = target_dir.resolve()
    gates: list[dict[str, Any]] = []

    if kind == "go":
        if shutil.which("gofmt") is None:
            gates.append({"command": "gofmt -l .", "status": "blocked", "reason": "gofmt not installed"})
        else:
            fmt = subprocess.run(["gofmt", "-l", "."], cwd=str(root), capture_output=True, text=True, check=False)
            unformatted = fmt.stdout.strip()
            gates.append(
                {
                    "command": "gofmt -l .",
                    "status": "passed" if fmt.returncode == 0 and not unformatted else "failed",
                    "stdout": unformatted,
                }
            )
        gates.append(_run_gate(["go", "vet", "./..."], root))
        if (shutil.which("gcc") or shutil.which("cc")) and os.environ.get("CGO_ENABLED") != "0":
            gates.append(_run_gate(["go", "test", "-race", "./..."], root))
        else:
            gates.append(_run_gate(["go", "test", "./..."], root))
    elif kind == "rust":
        gates.append(_run_gate(["cargo", "fmt", "--check"], root))
        gates.append(_run_gate(["cargo", "clippy", "--all-targets", "--all-features", "--", "-D", "warnings"], root))
        gates.append(_run_gate(["cargo", "test", "--all-targets"], root))
    else:
        raise ValueError(f"Unsupported target kind: {kind}")

    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            scripts = (json.loads(pkg_json.read_text(encoding="utf-8"))).get("scripts") or {}
        except (OSError, json.JSONDecodeError):
            scripts = {}
        for script_name in ("types:check", "check", "build"):
            if script_name in scripts:
                gates.append(_run_gate(["npm", "run", script_name], root))

    statuses = {g["status"] for g in gates}
    if "failed" in statuses:
        overall = "failed"
    elif "blocked" in statuses:
        overall = "blocked"
    else:
        overall = "passed"

    return {
        "framework": f"laravel-{kind}",
        "target_path": str(root),
        "overall_status": overall,
        "gates": gates,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect and verify Laravel Go/Rust targets.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_insp = sub.add_parser("inspect", help="Inspect existing target files for reconciliation.")
    p_insp.add_argument("--target", required=True)
    p_insp.add_argument("--kind", required=True, choices=["go", "rust"])

    p_ind = sub.add_parser("check-php-independence", help="Ensure zero PHP/Composer runtime dependencies.")
    p_ind.add_argument("--target", required=True)

    p_gates = sub.add_parser("run-gates", help="Run native Go/Rust format, lint, and test gates.")
    p_gates.add_argument("--target", required=True)
    p_gates.add_argument("--kind", required=True, choices=["go", "rust"])
    p_gates.add_argument("--output", help="Optional JSON output file path.")

    args = parser.parse_args(argv)
    if args.command == "inspect":
        res = inspect_existing_target(Path(args.target), args.kind)
        print(json.dumps(res, indent=2))
        return 0
    if args.command == "check-php-independence":
        res = check_php_independence(Path(args.target))
        print(json.dumps(res, indent=2))
        return 0 if res["independent"] else 1

    res = run_native_quality_gates(Path(args.target), args.kind)
    encoded = json.dumps(res, indent=2) + "\n"
    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(encoded, encoding="utf-8")
    print(encoded.strip())
    return 0 if res["overall_status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
