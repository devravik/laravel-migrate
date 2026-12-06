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

_ADAPTER_DIR = Path(__file__).resolve().parent
if str(_ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(_ADAPTER_DIR))
from target_registry import get_target_profile  # noqa: E402


IGNORED_DIRS = {"vendor", "target", "node_modules", ".git", ".laravel-migrate"}

RAW_SQL_PATTERNS = (
    ("raw_sql_sprintf", re.compile(r'fmt\.Sprintf\s*\(\s*["\']\s*(?:SELECT|INSERT|UPDATE|DELETE)\b', re.IGNORECASE)),
    ("raw_sql_concat", re.compile(r'\bdb\.(?:Raw|Exec|Query)\s*\([^)]*\+', re.IGNORECASE)),
    ("raw_sql_rust_format", re.compile(r'(?:sqlx::query|query_as)\s*\(\s*&?\s*format!\s*\(', re.IGNORECASE)),
    ("raw_sql_rust_string_format", re.compile(r'format!\s*\(\s*["\']\s*(?:SELECT|INSERT|UPDATE|DELETE)\b', re.IGNORECASE)),
)

HARDCODED_SECRET_RE = re.compile(
    r'\b(?:APP_KEY|JWT_SECRET|API_SECRET|DB_PASSWORD|STRIPE_SECRET)\b(?:\s*:\s*[^=]+|\s+string)?\s*[:=]+\s*["\']([^"\']{8,})["\']'
)

SPECULATIVE_REPO_RE = re.compile(
    r'(?:type\s+[A-Za-z0-9_]+Repository\s+interface\b|pub\s+trait\s+[A-Za-z0-9_]+Repository\b)'
)

NON_CONST_SIG_CMP_RE = re.compile(
    r'\b(?:sig|signature|expected_sig|provided_sig|hmac_header)\b\s*(?:==|!=)(?!\s*["\']{2}(?:\s|$|[{);&|]))'
)


def scan_target(
    target_dir: Path,
    kind: str,
    audit_inventory_json: Path | None = None,
    *,
    extra_rules: list[tuple[str, re.Pattern[str]]] | None = None,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Scan registered target source files for security anti-patterns and SOLID smells."""
    profile = get_target_profile(kind, workspace=workspace)
    if not profile:
        raise ValueError(f"Unsupported kind: {kind}")

    multi_tenant_tables: list[str] = []
    cors_supports_credentials = False
    if audit_inventory_json and audit_inventory_json.is_file():
        inv = json.loads(audit_inventory_json.read_text(encoding="utf-8"))
        mt = (inv.get("tenancy_and_databases") or {}).get("multi_tenancy") or {}
        if mt.get("detected"):
            multi_tenant_tables = [str(t) for t in (mt.get("tenant_scoped_tables") or [])]
        cp = inv.get("config_policies") or {}
        cors_supports_credentials = bool(cp.get("cors_supports_credentials") or (cp.get("cors_policy") or {}).get("supports_credentials"))

    root = target_dir.resolve()
    exts = set(profile.get("source_extensions") or [f".{kind}"])
    test_hints = tuple(profile.get("test_path_hints") or ["tests/"])
    active_sql_rules = list(RAW_SQL_PATTERNS) + list(extra_rules or [])
    for rule_spec in profile.get("security_rules") or []:
        if isinstance(rule_spec, dict) and rule_spec.get("id") and rule_spec.get("pattern"):
            active_sql_rules.append((str(rule_spec["id"]), re.compile(str(rule_spec["pattern"]))))

    blocking: list[dict[str, Any]] = []
    advisory: list[dict[str, Any]] = []
    scanned_files = 0

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
        for fname in sorted(filenames):
            path = Path(dirpath) / fname
            if path.suffix not in exts:
                continue
            rel = path.relative_to(root).as_posix()
            is_test = any(rel.endswith(h) or rel.startswith(h) or f"/{h}" in rel for h in test_hints)
            scanned_files += 1
            text = path.read_text(encoding="utf-8", errors="replace")
            lines = text.splitlines()

            for idx, line in enumerate(lines, start=1):
                for rule_id, pat in active_sql_rules:
                    if pat.search(line):
                        blocking.append(
                            {
                                "rule": rule_id,
                                "severity": "high",
                                "file": rel,
                                "line": idx,
                                "snippet": line.strip()[:120],
                            }
                        )
                if not is_test:
                    sec_m = HARDCODED_SECRET_RE.search(line)
                    if sec_m and not sec_m.group(1).startswith(("${", "env:")):
                        blocking.append(
                            {
                                "rule": "hardcoded_secret",
                                "severity": "high",
                                "file": rel,
                                "line": idx,
                                "snippet": "<redacted>",
                            }
                        )
                    if "webhook" in rel.lower() and NON_CONST_SIG_CMP_RE.search(line):
                        blocking.append(
                            {
                                "rule": "non_constant_time_webhook_sig",
                                "severity": "high",
                                "file": rel,
                                "line": idx,
                                "snippet": line.strip()[:120],
                            }
                        )
                    if cors_supports_credentials and re.search(
                        r'["\']access-control-allow-origin["\']\s*,\s*["\']\*["\']',
                        line,
                        re.IGNORECASE,
                    ):
                        blocking.append(
                            {
                                "rule": "wildcard_cors_with_credentials",
                                "severity": "high",
                                "file": rel,
                                "line": idx,
                                "snippet": line.strip()[:120],
                            }
                        )

            if not is_test and "webhook" in rel.lower() and not re.search(
                r"(?:hmac|ConstantTime|verify_slice|Equal|Signature)", text, re.IGNORECASE
            ):
                advisory.append(
                    {
                        "rule": "webhook_signature_check_missing",
                        "file": rel,
                        "note": "Verify inbound webhook handler validates cryptographic signatures.",
                    }
                )

            if SPECULATIVE_REPO_RE.search(text):
                advisory.append(
                    {
                        "rule": "speculative_repository_abstraction",
                        "file": rel,
                        "note": "Verify repository abstraction is genuinely needed per Pragmatic SOLID.",
                    }
                )

            if ("handlers/" in rel or "/handlers/" in rel) and len(lines) > 400:
                advisory.append(
                    {
                        "rule": "oversized_handler",
                        "file": rel,
                        "lines": len(lines),
                        "note": "Consider extracting cohesive domain service/operation functions.",
                    }
                )

            if multi_tenant_tables and not is_test and ("handlers/" in rel or "/handlers/" in rel):
                mentions_tenant_tbl = any(tbl in text for tbl in multi_tenant_tables)
                if mentions_tenant_tbl and "tenant" not in text.lower():
                    advisory.append(
                        {
                            "rule": "tenant_scope_missing",
                            "file": rel,
                            "note": f"Queries tenant-scoped table without visible tenant filter ({multi_tenant_tables}).",
                        }
                    )

    passed = len(blocking) == 0
    return {
        "framework": profile.get("framework", f"laravel-{kind}"),
        "target_path": str(root),
        "scanned_files": scanned_files,
        "passed": passed,
        "status": "verified" if passed else "failed",
        "blocking_findings": blocking,
        "advisory_warnings": advisory,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Static security & Pragmatic SOLID scanner.")
    parser.add_argument("--target", required=True)
    parser.add_argument("--kind", required=True)
    parser.add_argument("--audit-inventory")
    parser.add_argument("--workspace")
    parser.add_argument("--output")
    args = parser.parse_args(argv)

    res = scan_target(
        Path(args.target),
        args.kind,
        audit_inventory_json=Path(args.audit_inventory) if args.audit_inventory else None,
    )
    encoded = json.dumps(res, indent=2) + "\n"
    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(encoded, encoding="utf-8")
    print(encoded.strip())
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
