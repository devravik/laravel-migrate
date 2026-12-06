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
    ("raw_sql_sprintf", re.compile(r'fmt\.Sprintf\s*\(\s*["\']\s*(?:SELECT|INSERT|UPDATE|DELETE)\b', re.IGNORECASE | re.DOTALL)),
    ("raw_sql_concat", re.compile(r'\bdb\.(?:Raw|Exec|Query)\s*\([^)]*\+', re.IGNORECASE | re.DOTALL)),
    ("raw_sql_rust_format", re.compile(r'(?:sqlx::query|query_as|sqlx::raw_sql)\s*(?:::<[^>]+>)?\s*\(\s*&?\s*format!\s*\(', re.IGNORECASE | re.DOTALL)),
    ("raw_sql_rust_string_format", re.compile(r'format!\s*\(\s*["\']\s*(?:SELECT|INSERT|UPDATE|DELETE)\b', re.IGNORECASE | re.DOTALL)),
)

HARDCODED_SECRET_RE = re.compile(
    r'\b(?:APP_KEY|JWT_SECRET|API_SECRET|DB_PASSWORD|STRIPE_SECRET|WEBHOOK_SECRET|AWS_SECRET_ACCESS_KEY|REDIS_PASSWORD|PRIVATE_KEY|CLIENT_SECRET|SIGNING_KEY|GITHUB_TOKEN|MAIL_PASSWORD)\b(?:\s*:\s*[^=]+|\s+string)?\s*[:=]+\s*["\']([^"\']{8,})["\']'
)

SPECULATIVE_REPO_RE = re.compile(
    r'(?:type\s+[A-Za-z0-9_]+Repository\s+interface\b|pub\s+trait\s+[A-Za-z0-9_]+Repository\b)'
)

NON_CONST_SIG_CMP_RE = re.compile(
    r'\b(?:sig|signature|expected_sig|provided_sig|hmac_header|webhook_sig|x_signature)\b\s*(?:==|!=)(?!\s*["\']{2}(?:\s|$|[{);&|]))'
)


def _strip_comments_preserve_lines(text: str) -> str:
    """Strip // and /* */ comments outside string literals while preserving line numbers."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str: str | None = None
    in_line = False
    in_block = False
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_line:
            if ch == "\n":
                in_line = False
                out.append("\n")
            i += 1
            continue
        if in_block:
            if ch == "*" and nxt == "/":
                in_block = False
                i += 2
                continue
            if ch == "\n":
                out.append("\n")
            i += 1
            continue
        if in_str:
            out.append(ch)
            if ch == "\\" and in_str != "`" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block = True
            i += 2
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
        out.append(ch)
        i += 1
    return "".join(out)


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
            clean_text = _strip_comments_preserve_lines(text)
            lines = text.splitlines()
            clean_lines = clean_text.splitlines()
            seen_rule_lines: set[tuple[str, int]] = set()

            for rule_id, pat in active_sql_rules:
                for m_sql in pat.finditer(clean_text):
                    line_no = clean_text.count("\n", 0, m_sql.start()) + 1
                    key = (rule_id, line_no)
                    if key in seen_rule_lines:
                        continue
                    seen_rule_lines.add(key)
                    snippet = lines[line_no - 1].strip()[:120] if 1 <= line_no <= len(lines) else m_sql.group(0)[:120]
                    blocking.append(
                        {
                            "rule": rule_id,
                            "severity": "high",
                            "file": rel,
                            "line": line_no,
                            "snippet": snippet,
                        }
                    )

            for idx, line in enumerate(clean_lines, start=1):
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
                    if ("webhook" in rel.lower() or "handlers/" in rel or "middleware/" in rel) and NON_CONST_SIG_CMP_RE.search(line):
                        blocking.append(
                            {
                                "rule": "non_constant_time_webhook_sig",
                                "severity": "high",
                                "file": rel,
                                "line": idx,
                                "snippet": lines[idx - 1].strip()[:120],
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
                                "snippet": lines[idx - 1].strip()[:120],
                            }
                        )

            if cors_supports_credentials and not is_test:
                for cm_multi in re.finditer(
                    r'["\']access-control-allow-origin["\']\s*,\s*["\']\*["\']',
                    clean_text,
                    re.IGNORECASE | re.DOTALL,
                ):
                    line_no = clean_text.count("\n", 0, cm_multi.start()) + 1
                    if not any(b["rule"] == "wildcard_cors_with_credentials" and b["file"] == rel and b["line"] == line_no for b in blocking):
                        blocking.append(
                            {
                                "rule": "wildcard_cors_with_credentials",
                                "severity": "high",
                                "file": rel,
                                "line": line_no,
                                "snippet": lines[line_no - 1].strip()[:120] if 1 <= line_no <= len(lines) else "",
                            }
                        )

            if not is_test and "storage_compat" in rel and ("ServePublic" in clean_text or "serve_public" in clean_text):
                if kind == "go" and "EvalSymlinks" not in clean_text:
                    blocking.append(
                        {
                            "rule": "symlink_path_traversal_risk",
                            "severity": "high",
                            "file": rel,
                            "line": 1,
                            "snippet": "ServePublic missing filepath.EvalSymlinks canonicalization",
                        }
                    )
                elif kind == "rust" and "canonicalize" not in clean_text:
                    blocking.append(
                        {
                            "rule": "symlink_path_traversal_risk",
                            "severity": "high",
                            "file": rel,
                            "line": 1,
                            "snippet": "serve_public missing fs::canonicalize root verification",
                        }
                    )

            if not is_test and "throttle" in rel.lower():
                if re.search(r'(?:X-Forwarded-For|x-forwarded-for)', clean_text) and "TRUSTED_PROXIES" not in clean_text:
                    advisory.append(
                        {
                            "rule": "untrusted_forwarded_for_rate_limit",
                            "file": rel,
                            "note": "Throttle middleware reads X-Forwarded-For without TRUSTED_PROXIES gating.",
                        }
                    )

            if not is_test and "webhook" in rel.lower() and not re.search(
                r"(?:hmac|ConstantTime|verify_slice|Equal|Signature)", clean_text, re.IGNORECASE
            ):
                advisory.append(
                    {
                        "rule": "webhook_signature_check_missing",
                        "file": rel,
                        "note": "Verify inbound webhook handler validates cryptographic signatures.",
                    }
                )

            if SPECULATIVE_REPO_RE.search(clean_text):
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

            if not is_test and kind == "rust" and "src/http/handlers/" in rel and ".unwrap()" in clean_text:
                advisory.append(
                    {
                        "rule": "rust_handler_unwrap",
                        "file": rel,
                        "note": "Avoid .unwrap() inside HTTP handlers to prevent request-triggered panics.",
                    }
                )

            if multi_tenant_tables and not is_test and ("handlers/" in rel or "/handlers/" in rel):
                mentions_tenant_tbl = any(tbl in clean_text for tbl in multi_tenant_tables)
                if mentions_tenant_tbl:
                    fn_chunks = re.split(r'\b(?:func|pub\s+async\s+fn)\s+(?=[A-Za-z_])', clean_text)
                    unscoped_fn = any(
                        any(tbl in ch for tbl in multi_tenant_tables) and "tenant" not in ch.lower()
                        for ch in fn_chunks[1:]
                    )
                    if ("tenant" not in clean_text.lower()) or unscoped_fn:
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
        workspace=Path(args.workspace) if args.workspace else None,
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
