#!/usr/bin/env python3
"""M6 Static Security & Pragmatic SOLID Scanner for Laravel Go and Laravel Rust targets."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any


IGNORED_DIRS = {"vendor", "target", "node_modules", ".git", ".laravel-migrate"}

RAW_SQL_GO_RE = re.compile(
    r"\.(?:Raw|Exec|Query|QueryRow)\s*\(\s*(?:fmt\.Sprintf\(|[a-zA-Z0-9_]+\s*\+)",
)
RAW_SQL_RUST_RE = re.compile(
    r"(?:sqlx::(?:query|raw_sql)|query_as)\s*(?:::<[^>]+>)?\s*\(\s*&?\s*format!\s*\(",
)
HARDCODED_SECRET_RE = re.compile(
    r"(?:password|secret|api_key|token)\s*[:=]\s*\"(?!change_me|example|test|dummy)[^\"]{8,}\"",
    re.IGNORECASE,
)
SPECULATIVE_REPO_RE = re.compile(
    r"(?:type\s+\w*Repository\s+interface|pub\s+trait\s+\w*Repository\b)",
)
UNTYPED_MAP_BIND_GO_RE = re.compile(
    r"json\.NewDecoder\([^)]*\)\.Decode\(\s*&\s*map\[string\]",
)


def scan_target_security_and_solid(target_dir: Path, kind: str) -> dict[str, Any]:
    """Scan Go or Rust target files for security anti-patterns and Pragmatic SOLID smells."""
    if kind not in ("go", "rust"):
        raise ValueError(f"Unsupported kind: {kind}")

    root = target_dir.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Target directory not found: {root}")

    ext = ".go" if kind == "go" else ".rs"
    findings: list[dict[str, Any]] = []
    advisories: list[dict[str, Any]] = []
    files_scanned = 0

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
        for fname in sorted(filenames):
            if not fname.endswith(ext):
                continue
            path = Path(dirpath) / fname
            rel = path.relative_to(root).as_posix()
            is_test = (
                rel.startswith("tests/")
                or fname.endswith("_test.go")
                or fname.endswith("_test.rs")
            )
            files_scanned += 1
            text = path.read_text(encoding="utf-8", errors="replace")
            lines = text.splitlines()

            if kind == "go":
                for m in RAW_SQL_GO_RE.finditer(text):
                    findings.append(
                        {"severity": "high", "rule": "raw_sql_interpolation", "file": rel, "match": m.group(0)}
                    )
                for m in UNTYPED_MAP_BIND_GO_RE.finditer(text):
                    findings.append(
                        {"severity": "medium", "rule": "untyped_mass_assignment", "file": rel, "match": m.group(0)}
                    )
            else:
                for m in RAW_SQL_RUST_RE.finditer(text):
                    findings.append(
                        {"severity": "high", "rule": "raw_sql_interpolation", "file": rel, "match": m.group(0)}
                    )

            if not is_test:
                for m in HARDCODED_SECRET_RE.finditer(text):
                    findings.append(
                        {"severity": "high", "rule": "hardcoded_secret", "file": rel, "match": "<redacted>"}
                    )

            for m in SPECULATIVE_REPO_RE.finditer(text):
                advisories.append(
                    {"rule": "speculative_repository_abstraction", "file": rel, "match": m.group(0)}
                )

            if ("handlers/" in rel or "src/http/handlers/" in rel) and len(lines) > 350:
                advisories.append(
                    {
                        "rule": "oversized_handler",
                        "file": rel,
                        "detail": f"{len(lines)} lines (>350); consider extracting domain service/operation.",
                    }
                )

    high_count = sum(1 for f in findings if f["severity"] == "high")
    return {
        "framework": f"laravel-{kind}",
        "target_path": str(root),
        "files_scanned": files_scanned,
        "passed": high_count == 0,
        "findings": findings,
        "solid_advisories": advisories,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan Go/Rust target for security & SOLID issues.")
    parser.add_argument("--target", required=True)
    parser.add_argument("--kind", required=True, choices=["go", "rust"])
    parser.add_argument("--output")
    args = parser.parse_args(argv)

    res = scan_target_security_and_solid(Path(args.target), args.kind)
    encoded = json.dumps(res, indent=2) + "\n"
    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(encoded, encoding="utf-8")
    print(encoded.strip())
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
