#!/usr/bin/env python3
"""Static Security and Pragmatic SOLID Scanner for Laravel Go and Laravel Rust targets."""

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

JS_TS_EXTENSIONS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"}
TEMPLATE_EXTENSIONS = {".html", ".htm"}
CONFIG_EXTENSIONS = {".toml", ".yaml", ".yml", ".dockerfile"}
EXAMPLE_SUFFIXES = (".example", ".sample", ".template", ".dist")

_CHAR_LITERAL_RE = re.compile(
    r"^'(?:[^'\\\r\n]|\\(?:[abfnrtv0\\'\"?]|x[0-9a-fA-F]{2}|u\{[0-9a-fA-F_]{1,6}\}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|[0-7]{1,3}))'"
)
_RUST_RAW_STRING_START_RE = re.compile(r'^(?:b?r)(#*)"')
_RUST_LIFETIME_HEAD_RE = re.compile(r"^'(_|static|[A-Za-z][A-Za-z0-9_]*)(?![A-Za-z0-9_']|://)")

_GO_PAREN_ARG_INNER = r"(?:[^()]|\([^()]*\))*"

RAW_SQL_PATTERNS = (
    (
        "raw_sql_sprintf",
        re.compile(
            r'fmt\.Sprintf\s*\(\s*["`]\s*(?:SELECT|INSERT|UPDATE|DELETE|WITH)\b'
            r'|fmt\.Sprintf\s*\(\s*["`]\s*(?:WHERE|AND|OR|ORDER\s+BY|GROUP\s+BY|HAVING|SET|JOIN|VALUES)\b'
            r'[^"`]*(?:=|!=|<>|\bLIKE\b|\bILIKE\b|\bIN\s*\(|\bIS\b|%[svdqx]|\+)',
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "raw_sql_concat",
        re.compile(
            rf'\bdb\.(?:Raw|Exec|Query|QueryRow|Select|SelectOne|Where|OrWhere|First|Find|Pluck|Count)\s*\({_GO_PAREN_ARG_INNER}?'
            r'(?:fmt\.Sprintf\s*\(|["`][^"`]*["`]\s*\+\s*(?!["`\s]*["`])|[A-Za-z_][A-Za-z0-9_.]*\s*\+\s*["`])',
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "raw_sql_rust_format",
        re.compile(
            r'(?:sqlx::(?:query(?:_as|_scalar)?|raw_sql)|query_as|query_scalar)\s*(?:::<[^>]+>)?\s*\(\s*(?:&?\s*format!\s*\(|[^)]*["\']\s*\+\s*(?!["\']))',
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "raw_sql_rust_laravel_raw",
        re.compile(
            r'(?:laravel::)?db::raw!\s*\(\s*(?:&?\s*format!\s*\(|[^)]*["\']\s*\+\s*(?!["\']))',
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "raw_sql_rust_unprepared",
        re.compile(
            r'(?:laravel::)?db::unprepared\s*\(\s*(?:&?\s*format!\s*\(|&\s*[A-Za-z_][A-Za-z0-9_]*\s*\)|[A-Za-z_][A-Za-z0-9_]*\s*\)|[^)]*["\']\s*\+\s*(?!["\']))',
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "raw_sql_rust_string_format",
        re.compile(
            r'format!\s*\(\s*(?:r#*)?["\']\s*(?:SELECT|INSERT|UPDATE|DELETE|WITH)\b'
            r'|format!\s*\(\s*(?:r#*)?["\']\s*(?:WHERE|AND|OR|ORDER\s+BY|GROUP\s+BY|HAVING|SET|JOIN|VALUES)\b'
            r'[^"\']*(?:=|!=|<>|\bLIKE\b|\bILIKE\b|\bIN\s*\(|\bIS\b|\{[^}]*\})',
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "raw_sql_multiline_builder",
        re.compile(
            r'["`]\s*(?:SELECT|INSERT|UPDATE|DELETE|WITH|WHERE|AND|OR|ORDER\s+BY|GROUP\s+BY|HAVING)\b[^"`]*["`]\s*\+\s*(?!["`\s]*["`])'
            r'|(?:\+=|\.push_str\s*\(|\.WriteString\s*\()\s*(?:&?\s*format!\s*\(|fmt\.Sprintf\s*\()\s*(?:r#*)?["`]\s*(?:SELECT|INSERT|UPDATE|DELETE|WITH|WHERE|AND|OR|ORDER\s+BY|GROUP\s+BY|HAVING|SET|JOIN|VALUES|LIMIT|OFFSET)\b',
            re.IGNORECASE | re.DOTALL,
        ),
    ),
)

_SECRET_VAR_NAMES = (
    r"app_key|jwt_secret|api_secret|db_password|postgres_password|mysql_password|redis_password"
    r"|stripe_secret|webhook_secret|webhook_signing_secret|aws_secret_access_key|private_key"
    r"|client_secret|signing_key|github_token|mail_password|secret_key|auth_secret|token_secret"
    r"|encryption_key|master_key|reverb_app_secret|hmac_secret|api_key|access_secret|db_pass"
)

HARDCODED_SECRET_RE = re.compile(
    rf'(?:^|[\s,(;{{])(?:const|let|var|pub\s+const|static)?\s*'
    rf'(?:[a-z0-9_]*?(?:{_SECRET_VAR_NAMES})|[a-z]+(?:Secret|Password|Passwd|SigningKey|PrivateKey|ApiKey|AuthToken))\b'
    r'(?:\s*:\s*[^=;\n]+|\s+string)?\s*[:=]+\s*["\'`]([^"\'`\r\n]{8,})["\'`]',
    re.IGNORECASE,
)

ENV_YAML_SECRET_RE = re.compile(
    rf'^\s*(?:-\s*|ENV\s+|ARG\s+)?'
    rf'(?:{_SECRET_VAR_NAMES}|[A-Z0-9_]+_(?:SECRET|PASSWORD|PRIVATE_KEY|SIGNING_KEY|API_KEY))\s*'
    r'(?:(?:=|:)\s*(?:["\']([^"\'\r\n]+)["\']|([^\r\n#]+))|\s+["\']?([^"\'\s#\r\n]{8,})["\']?)',
    re.IGNORECASE,
)

TOKEN_FORMAT_PATTERNS = (
    re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z_]{8,}\b"),
    re.compile(r"\bgh[pousr]_[0-9A-Za-z]{10,}\b"),
    re.compile(r"\bgithub_pat_[0-9A-Za-z_]{16,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"),
)

DSN_CREDENTIALS_RE = re.compile(
    r"(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqp|amqps|mssql|sqlserver)"
    r"://([^/\s\"'`<>@:]*):([^/\s\"'`<>@]+)@([^\s\"'`<>]+)",
    re.IGNORECASE,
)

SAFE_PLACEHOLDER_RE = re.compile(
    r"^(?:"
    r"\$\{[^}]*\}|\$\([^)]*\)|env:|vault:|arn:|<[^>]+>|\{\{.*\}\}"
    r"|(?:changeme|replace[_-]?me|placeholder|example|dummy|sample|todo|null|none|true|false)"
    r"|your[_-][a-z0-9_]+"
    r"|(?:base64:)?([A-Za-z0-9])\1{15,}=*"
    r"|[*xX]{6,}"
    r")$",
    re.IGNORECASE,
)

SPECULATIVE_REPO_RE = re.compile(
    r"(?:type\s+[A-Za-z0-9_]+Repository\s+interface\b|pub\s+trait\s+[A-Za-z0-9_]+Repository\b)"
)

_SIG_IDENT_RE = re.compile(
    r"\b(?!sig_alg|sig_type|sig_header|hash_alg|hash_type)[a-zA-Z0-9_]*(?:sig|signature|hmac|mac|digest|hash|x_hub|x_stripe)[a-zA-Z0-9_]*\b",
    re.IGNORECASE,
)
_WEBHOOK_CMP_IDENT_RE = re.compile(
    r"\b(?:expected|provided|computed|actual|got|want|incoming|header_val|received)(?:_[a-zA-Z0-9_]+)?\b",
    re.IGNORECASE,
)
_SAFE_CMP_OPERAND_RE = re.compile(
    r'^(?:""|\'\'|\d+(?:\.\d+)?|nil|null|None|true|false|.*(?:\.len\(\)|len\([^)]*\)|ConstantTimeCompare|constant_time_eq|hmac\.Equal|timingSafeEqual).*)$'
)
_SAFE_SHORT_LITERAL_RE = re.compile(r'^["\'][a-zA-Z0-9_.:/-]{0,16}["\']$')

_CSRF_BYPASS_RE = re.compile(
    r"\.(?:Without|WithoutMiddleware|without_middleware)\s*\([^)]*(?:ValidateCSRFToken|PreventRequestForgery|VerifyCsrfToken|csrf)[^)]*\)"
    r"|(?:ValidateCSRFToken|PreventRequestForgery|VerifyCsrfToken)\s*\{[^}]*Except\s*:\s*\[\]string\s*\{\s*[\"']\*[\"']\s*\}[^}]*\}"
    r"|Except\s*:\s*\[\]string\s*\{\s*[\"']\*[\"']\s*\}",
    re.IGNORECASE | re.DOTALL,
)

_HANDLER_SPLIT_RE = re.compile(
    r"\b(?:func\s*(?:\([^)]*\)\s*)?|(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+)(?=[A-Za-z_])"
)

_DTO_NAME_RE = re.compile(
    r"^(?:Store|Create|Update|Patch|Upsert|Login|Register|Filter|Search|Query)|"
    r"(?:Request|Input|DTO|Dto|Payload|Form|Params|Filter|Filters|Command|Body|Criteria|Spec)$"
)


def _strip_comments_preserve_lines(text: str, ext: str = "") -> str:
    """Strip // and /* */ comments outside string literals while preserving line numbers and Rust lifetimes."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str: str | None = None
    in_line = False
    in_block = False
    norm_ext = ext.lower()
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
            if ch == in_str or (in_str == "'" and ch == "\n"):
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
        if norm_ext in (".rs", "") and ch in ("r", "b") and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
            raw_m = _RUST_RAW_STRING_START_RE.match(text, i)
            if raw_m:
                closing = '"' + raw_m.group(1)
                end_idx = text.find(closing, raw_m.end())
                if end_idx != -1:
                    span_end = end_idx + len(closing)
                    out.append(text[i:span_end])
                    i = span_end
                    continue
        if ch in ('"', "`"):
            in_str = ch
            out.append(ch)
            i += 1
            continue
        if ch == "'":
            char_m = _CHAR_LITERAL_RE.match(text, i)
            if char_m:
                out.append(char_m.group(0))
                i = char_m.end()
                continue
            if norm_ext in (".rs", ".go"):
                out.append(ch)
                i += 1
                continue
            if norm_ext == "":
                lt_m = _RUST_LIFETIME_HEAD_RE.match(text, i)
                if lt_m:
                    ident = lt_m.group(1)
                    j = i - 1
                    while j >= 0 and text[j] in " \t":
                        j -= 1
                    prev_non_ws = text[j] if j >= 0 else ""
                    line_end = text.find("\n", lt_m.end())
                    rest_line = text[lt_m.end():] if line_end == -1 else text[lt_m.end():line_end]
                    if ident in ("_", "static") or len(ident) == 1 or prev_non_ws in "<&+" or "'" not in rest_line:
                        out.append(ch)
                        i += 1
                        continue
            in_str = ch
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_hash_comments_preserve_lines(text: str, *, require_space_before_inline: bool = False) -> str:
    """Strip # line comments outside quotes while preserving line numbers and URLs."""
    out_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        nl = "\n" if line.endswith("\n") else ""
        body = line[:-1] if nl else line
        in_q: str | None = None
        cut: int | None = None
        for idx, ch in enumerate(body):
            if in_q:
                if ch == "\\" and in_q == '"':
                    continue
                if ch == in_q and (idx == 0 or body[idx - 1] != "\\" or in_q == "'"):
                    in_q = None
                continue
            if ch in ('"', "'"):
                in_q = ch
                continue
            if ch == "#":
                if not require_space_before_inline or idx == 0 or body[idx - 1].isspace():
                    cut = idx
                    break
        out_lines.append((body[:cut] if cut is not None else body) + nl)
    return "".join(out_lines)


def _strip_html_comments_preserve_lines(text: str) -> str:
    """Strip HTML and Blade comments while preserving newlines."""
    def _blank_preserving_newlines(m: re.Match[str]) -> str:
        return "\n" * m.group(0).count("\n")

    stripped = re.sub(r"<!--.*?-->", _blank_preserving_newlines, text, flags=re.DOTALL)
    return re.sub(r"\{\{--.*?--\}\}", _blank_preserving_newlines, stripped, flags=re.DOTALL)


def _strip_comments_for_file(text: str, path: Path, category: str) -> str:
    if category == "env":
        return _strip_hash_comments_preserve_lines(text, require_space_before_inline=True)
    if category == "config":
        return _strip_hash_comments_preserve_lines(text, require_space_before_inline=False)
    if category == "template":
        return _strip_html_comments_preserve_lines(text)
    return _strip_comments_preserve_lines(text, ext=path.suffix.lower())


def _classify_scanned_file(path: Path, code_exts: set[str]) -> str | None:
    fname = path.name
    lower_name = fname.lower()
    suffix = path.suffix.lower()
    if suffix in code_exts:
        return "code"
    if suffix in JS_TS_EXTENSIONS:
        return "js"
    if lower_name.endswith(".blade.php") or suffix in TEMPLATE_EXTENSIONS:
        return "template"
    if lower_name == ".env" or lower_name.startswith(".env.") or lower_name.endswith(".env"):
        return "env"
    if lower_name == "dockerfile" or lower_name.startswith("dockerfile.") or suffix in CONFIG_EXTENSIONS:
        return "config"
    return None


def _is_example_file(path: Path) -> bool:
    lower_name = path.name.lower()
    return any(lower_name.endswith(sfx) for sfx in EXAMPLE_SUFFIXES)


def _is_safe_secret_value(val: str) -> bool:
    v = val.strip()
    if not v or len(v) < 6:
        return True
    if SAFE_PLACEHOLDER_RE.match(v):
        return True
    lower = v.lower()
    if any(tok in lower for tok in ("example", "placeholder", "changeme", "replace_me", "your_", "<your")):
        return True
    return False


def _has_real_token_format(line: str) -> bool:
    for pat in TOKEN_FORMAT_PATTERNS:
        for m in pat.finditer(line):
            tok = m.group(0)
            low = tok.lower()
            if tok == "AKIAIOSFODNN7EXAMPLE" or low.endswith("example") or "placeholder" in low or "xxxxxx" in low:
                continue
            return True
    return False


_CI_FIXTURE_PASSWORDS = frozenset({"password", "secret", "postgres", "mysql", "laravel", "test", "testing", "root", "changeme"})
_CI_LOCAL_HOSTS = ("127.0.0.1", "localhost", "postgres", "mysql", "mariadb", "redis")


def _check_secrets_and_dsns(
    rel: str,
    clean_lines: list[str],
    *,
    is_example: bool,
    category: str,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    rel_norm = rel.replace("\\", "/")
    fname_lower = Path(rel).name.lower()
    clean_blob = "\n".join(clean_lines)
    is_local_dev_env = (
        category == "env"
        and not any(tok in fname_lower for tok in ("prod", "production", "staging", "live"))
        and bool(re.search(r"^\s*APP_ENV\s*=\s*(?:local|development|dev|testing)\b", clean_blob, re.IGNORECASE | re.MULTILINE))
    )
    is_ci_workflow = rel_norm.startswith(".github/workflows/")
    for idx, line in enumerate(clean_lines, start=1):
        flagged = False
        if _has_real_token_format(line):
            flagged = True
        if not flagged and not is_example:
            for dsn_m in DSN_CREDENTIALS_RE.finditer(line):
                user_part, pass_part, host_part = dsn_m.group(1), dsn_m.group(2), dsn_m.group(3)
                if any(tok in user_part + pass_part for tok in ("${", "$(", "{", "}", "%s", "%v", "<", ">")):
                    continue
                if re.fullmatch(r"[*xX]+", pass_part):
                    continue
                if is_ci_workflow and pass_part.lower() in _CI_FIXTURE_PASSWORDS:
                    host_only = host_part.split("/", 1)[0].split(":", 1)[0].lower()
                    if host_only in _CI_LOCAL_HOSTS:
                        continue
                flagged = True
                break
        if not flagged and not is_example:
            if category in ("env", "config"):
                m_env = ENV_YAML_SECRET_RE.search(line)
                if m_env:
                    val = m_env.group(1) or m_env.group(2) or m_env.group(3) or ""
                    key_m = re.match(r"^\s*(?:-\s*|ENV\s+|ARG\s+)?([A-Za-z0-9_]+)", line)
                    key_upper = key_m.group(1).upper() if key_m else ""
                    if is_local_dev_env and key_upper == "APP_KEY" and val.strip().startswith("base64:"):
                        val = ""
                    elif is_ci_workflow and val.strip().lower() in _CI_FIXTURE_PASSWORDS:
                        val = ""
                    if val and not _is_safe_secret_value(val):
                        flagged = True
            if not flagged:
                sec_m = HARDCODED_SECRET_RE.search(line)
                if sec_m and not _is_safe_secret_value(sec_m.group(1)):
                    flagged = True
        if flagged:
            findings.append(
                {
                    "rule": "hardcoded_secret",
                    "severity": "high",
                    "file": rel,
                    "line": idx,
                    "snippet": "<redacted>",
                }
            )
    return findings


def _check_non_const_sig_cmp(rel: str, clean_lines: list[str], lines: list[str]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    rel_l = rel.lower()
    is_wh_rel = any(seg in rel_l for seg in ("webhook", "hmac", "signature", "handlers/", "middleware/", "services/", "support/"))
    is_wh_explicit = "webhook" in rel_l or "hmac" in rel_l
    if not is_wh_rel:
        return findings

    for idx, line in enumerate(clean_lines, start=1):
        for cmp_m in re.finditer(r"(===?|!==?)", line):
            left_raw = re.split(r"(?:\bif\b|&&|\|\||[;{},=(]|\breturn\b)", line[: cmp_m.start()])[-1].strip()
            right_raw = re.split(r"(?:&&|\|\||[;{},)]|\bthen\b)", line[cmp_m.end() :])[0].strip()
            if not left_raw or not right_raw:
                continue
            if _SAFE_CMP_OPERAND_RE.match(left_raw) or _SAFE_CMP_OPERAND_RE.match(right_raw):
                continue
            has_sig_word = bool(_SIG_IDENT_RE.search(left_raw) or _SIG_IDENT_RE.search(right_raw))
            has_wh_word = is_wh_explicit and bool(
                (_WEBHOOK_CMP_IDENT_RE.search(left_raw) and not _SAFE_SHORT_LITERAL_RE.match(right_raw))
                or (_WEBHOOK_CMP_IDENT_RE.search(right_raw) and not _SAFE_SHORT_LITERAL_RE.match(left_raw))
            )
            if has_sig_word or has_wh_word:
                findings.append(
                    {
                        "rule": "non_constant_time_webhook_sig",
                        "severity": "high",
                        "file": rel,
                        "line": idx,
                        "snippet": lines[idx - 1].strip()[:120] if 1 <= idx <= len(lines) else line.strip()[:120],
                    }
                )
                break
    return findings


def _extract_brace_body(text: str, open_brace_idx: int) -> str:
    depth = 0
    for idx in range(open_brace_idx, len(text)):
        if text[idx] == "{":
            depth += 1
        elif text[idx] == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx + 1 : idx]
    return text[open_brace_idx + 1 :]


def _check_cors_and_csrf(
    rel: str,
    clean_text: str,
    lines: list[str],
    *,
    cors_supports_credentials: bool,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()

    def _add(rule: str, pos: int) -> None:
        line_no = clean_text.count("\n", 0, pos) + 1
        key = (rule, line_no)
        if key in seen:
            return
        seen.add(key)
        snippet = lines[line_no - 1].strip()[:120] if 1 <= line_no <= len(lines) else ""
        findings.append({"rule": rule, "severity": "high", "file": rel, "line": line_no, "snippet": snippet})

    file_has_allow_creds = cors_supports_credentials or bool(
        re.search(r'["\']access-control-allow-credentials["\']\s*,\s*["\']true["\']', clean_text, re.IGNORECASE)
    )
    if file_has_allow_creds:
        for cm in re.finditer(r'["\']access-control-allow-origin["\']\s*,\s*["\']\*["\']', clean_text, re.IGNORECASE | re.DOTALL):
            _add("wildcard_cors_with_credentials", cm.start())

    for hc_m in re.finditer(r"\bHandleCORS\s*\{", clean_text):
        body = _extract_brace_body(clean_text, hc_m.end() - 1)
        if re.search(r'AllowedOrigins\s*:\s*\[\]string\s*\{\s*["\']\*["\']\s*\}', body) and re.search(
            r"AllowCredentials\s*:\s*true\b", body
        ):
            _add("wildcard_cors_with_credentials", hc_m.start())

    if re.search(r"CorsLayer|allow_credentials\s*\(\s*true\s*\)", clean_text):
        if re.search(r"allow_credentials\s*\(\s*true\s*\)", clean_text) and re.search(
            r"(?:AllowOrigin::any\s*\(|allow_origin\s*\(\s*Any\b)", clean_text
        ):
            m_any = re.search(r"(?:AllowOrigin::any\s*\(|allow_origin\s*\(\s*Any\b)", clean_text)
            if m_any:
                _add("wildcard_cors_with_credentials", m_any.start())

    for fn_m in re.finditer(r"\bfunc\s+resolveCorsOrigin\s*\([^)]*\)[^{]*\{", clean_text):
        body = _extract_brace_body(clean_text, fn_m.end() - 1)
        returns = re.findall(r"\breturn\s+([^\r\n;]+)", body)
        if returns and returns[-1].strip() == "origin":
            _add("cors_origin_reflection", fn_m.start())

    for fn_m in re.finditer(r"\bfn\s+resolve_cors_origin\s*\([^)]*\)[^{]*\{", clean_text):
        body = _extract_brace_body(clean_text, fn_m.end() - 1)
        tail = [ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("}")]
        if tail and "Some(origin.to_string())" in tail[-1]:
            _add("cors_origin_reflection", fn_m.start())

    for aof_m in re.finditer(r"\bAllowOriginFunc\s*:\s*func\s*\([^)]*\)\s*bool\s*\{", clean_text):
        body = _extract_brace_body(clean_text, aof_m.end() - 1)
        if re.search(r"\breturn\s+true\b", body):
            _add("cors_origin_reflection", aof_m.start())

    for mir_m in re.finditer(r"AllowOrigin::mirror_request\s*\(", clean_text):
        _add("cors_origin_reflection", mir_m.start())

    for hdr_m in re.finditer(
        r'["\']access-control-allow-origin["\']\s*,\s*(?:r\.Header\.Get\s*\(\s*["\']Origin["\']|request\.header\s*\(\s*["\']origin["\'])',
        clean_text,
        re.IGNORECASE,
    ):
        _add("cors_origin_reflection", hdr_m.start())

    for csrf_m in _CSRF_BYPASS_RE.finditer(clean_text):
        chunk = csrf_m.group(0)
        if chunk.lower().startswith("except") and "csrf" not in clean_text.lower():
            continue
        _add("csrf_protection_disabled", csrf_m.start())

    return findings


def _check_mass_assignment(
    rel: str,
    clean_text: str,
    lines: list[str],
    *,
    kind: str,
    known_models: set[str],
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    seen_lines: set[int] = set()

    def _add(pos: int) -> None:
        line_no = clean_text.count("\n", 0, pos) + 1
        if line_no in seen_lines:
            return
        seen_lines.add(line_no)
        snippet = lines[line_no - 1].strip()[:120] if 1 <= line_no <= len(lines) else ""
        findings.append(
            {
                "rule": "mass_assignment_model_bind",
                "severity": "high",
                "file": rel,
                "line": line_no,
                "snippet": snippet,
            }
        )

    if kind == "go":
        for m_dir in re.finditer(r"\b[A-Za-z_][A-Za-z0-9_]*\.BindInto\s*\(\s*&\s*models\.[A-Za-z_][A-Za-z0-9_]*", clean_text):
            _add(m_dir.start())

        for fn_chunk in _HANDLER_SPLIT_RE.split(clean_text)[1:]:
            chunk_offset = clean_text.find(fn_chunk)
            for m_bind in re.finditer(r"\b[A-Za-z_][A-Za-z0-9_]*\.BindInto\s*\(\s*&\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)", fn_chunk):
                var_name = m_bind.group(1)
                prefix = fn_chunk[: m_bind.start()]
                var_decl = re.search(
                    rf"(?:\bvar\s+{re.escape(var_name)}\s+([A-Za-z_][A-Za-z0-9_.]*)|\b{re.escape(var_name)}\s*:=\s*&?\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\{{)",
                    prefix,
                )
                if not var_decl:
                    continue
                type_name = (var_decl.group(1) or var_decl.group(2) or "").strip()
                if type_name == "struct" or not type_name:
                    continue
                if type_name.startswith("models."):
                    _add(chunk_offset + m_bind.start())
                    continue
                short_type = type_name.rsplit(".", 1)[-1]
                if _DTO_NAME_RE.search(short_type):
                    continue
                persisted = bool(
                    re.search(rf"\b(?:model|db)\.(?:Create|Update|Save|Updates)\s*\([^)]*&\s*{re.escape(var_name)}\b", fn_chunk)
                )
                if short_type.lower() in known_models or persisted:
                    _add(chunk_offset + m_bind.start())
    elif kind == "rust":
        for m_rs in re.finditer(
            r"(?:(?:Json|Form|Validated)\s*<[^>]*(?:\bmodels::[A-Za-z_][A-Za-z0-9_]*)|\bbind_into\s*\(\s*&\s*(?:mut\s+)?models::[A-Za-z_][A-Za-z0-9_]*)",
            clean_text,
        ):
            _add(m_rs.start())

    return findings


def _check_path_traversal(rel: str, clean_text: str, *, kind: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    rel_l = rel.lower()
    is_handler_or_route = any(seg in rel_l for seg in ("storage_compat", "handlers/", "controllers/", "routes/"))
    if not is_handler_or_route:
        return findings

    has_public_file_fn = bool(
        re.search(r"\b(?:func\s+(?:\([^)]*\)\s*)?(?:ServePublic|DownloadPublic)|(?:pub\s+)?(?:async\s+)?fn\s+(?:serve_public|download_public))\b", clean_text)
    )
    if kind == "go":
        has_dynamic_file_serve = bool(
            re.search(r"\b(?:web\.File|web\.Download|http\.ServeFile|os\.ReadFile|os\.Open|ioutil\.ReadFile)\s*\(", clean_text)
            and re.search(r"(?:filepath\.Join|path\.Join|r\.PathValue|r\.URL\.Query|r\.Query|r\.Input|r\.Param|fmt\.Sprintf)", clean_text)
            and "resolveSafePath" not in clean_text
        )
        if ("storage_compat" in rel_l or has_public_file_fn or has_dynamic_file_serve) and "EvalSymlinks" not in clean_text:
            findings.append(
                {
                    "rule": "symlink_path_traversal_risk",
                    "severity": "high",
                    "file": rel,
                    "line": 1,
                    "snippet": "File-serving handler missing filepath.EvalSymlinks canonicalization",
                }
            )
    elif kind == "rust":
        has_dynamic_file_serve = bool(
            re.search(
                r"(?:File::new|File::download|NamedFile::open|ServeFile::new|(?:std|tokio)::fs::(?:read|read_to_string|File::open))\s*\(",
                clean_text,
            )
            and re.search(r"(?:\.join\s*\(|PathBuf::from|Path::new|format!\s*\(|Params\s*\(|request\.param|request\.query)", clean_text)
            and "resolve_safe_path" not in clean_text
        )
        if ("storage_compat" in rel_l or has_public_file_fn or has_dynamic_file_serve) and "canonicalize" not in clean_text:
            findings.append(
                {
                    "rule": "symlink_path_traversal_risk",
                    "severity": "high",
                    "file": rel,
                    "line": 1,
                    "snippet": "File-serving handler missing fs::canonicalize root verification",
                }
            )
    return findings


def _check_tenant_isolation(
    rel: str,
    clean_text: str,
    multi_tenant_tables: list[str],
) -> list[dict[str, Any]]:
    advisory: list[dict[str, Any]] = []
    if not ("handlers/" in rel or "/handlers/" in rel or "middleware/" in rel or "/middleware/" in rel):
        return advisory

    # Detect trusting unverified X-Tenant-ID headers without auth/membership validation.
    if re.search(r'["\']x-tenant-id["\']', clean_text, re.IGNORECASE):
        has_verified_claim = bool(
            re.search(
                r"\b(?:SanctumUserID|tenant_user|user_tenants|memberships|belongs_to_tenant|belongsToTenant|can_access_tenant|canAccessTenant|verify_tenant|VerifyTenant|claims\.TenantID)\b",
                clean_text,
            )
        )
        has_optional_header_filter = bool(
            re.search(
                r'(?:r\.Header\.Get\s*\(\s*["\']X-Tenant-ID["\']\s*\)|request\.header\s*\(\s*["\']x-tenant-id["\']\s*\))',
                clean_text,
                re.IGNORECASE,
            )
        )
        if has_optional_header_filter and not has_verified_claim:
            advisory.append(
                {
                    "rule": "untrusted_tenant_header",
                    "file": rel,
                    "note": "Trusts client X-Tenant-ID header without authenticated tenant membership verification and skips scoping when omitted.",
                }
            )

    if multi_tenant_tables and ("handlers/" in rel or "/handlers/" in rel):
        mentions_tenant_tbl = any(tbl in clean_text for tbl in multi_tenant_tables)
        if mentions_tenant_tbl:
            fn_chunks = _HANDLER_SPLIT_RE.split(clean_text)
            tenant_markers = ("tenant", "organization_id", "workspace_id")
            unscoped_fn = any(
                any(tbl in ch for tbl in multi_tenant_tables) and not any(tm in ch.lower() for tm in tenant_markers)
                for ch in fn_chunks[1:]
            )
            if (not any(tm in clean_text.lower() for tm in tenant_markers)) or unscoped_fn:
                advisory.append(
                    {
                        "rule": "tenant_scope_missing",
                        "file": rel,
                        "note": f"Queries tenant-scoped table without visible tenant filter ({multi_tenant_tables}).",
                    }
                )
    return advisory


def _norm_route_path(uri: str) -> str:
    p = "/" + uri.strip().lstrip("/")
    p = re.sub(r"/+", "/", p)
    p = re.sub(r"\{[^}]+\}", "{*}", p)
    p = re.sub(r":[A-Za-z_][A-Za-z0-9_]*", "{*}", p)
    if len(p) > 1:
        p = p.rstrip("/")
    return p


def _expand_rbac_tokens(tokens: list[str]) -> set[str]:
    out: set[str] = set()
    for tok in tokens:
        raw = tok.strip().lower()
        if not raw:
            continue
        out.add(raw)
        if ":" in raw:
            prefix, rest = raw.split(":", 1)
            for item in re.split(r"[|,]", rest):
                item = item.strip()
                if item:
                    out.add(f"{prefix}:{item}")
                    out.add(f"{prefix}_{re.sub(r'[^a-z0-9]+', '_', item).strip('_')}")
                    out.add(item)
    return out


def _rbac_satisfied(required_mw: list[str], target_tokens: set[str], has_rbac_mw: bool) -> bool:
    if not required_mw:
        return True
    if not has_rbac_mw:
        return False
    norm_target = _expand_rbac_tokens(list(target_tokens))
    for req in required_mw:
        req_expanded = _expand_rbac_tokens([req])
        if not (req_expanded & norm_target):
            return False
    return True


def _collect_go_routes(root: Path, test_hints: tuple[str, ...]) -> list[dict[str, Any]]:
    routes_dir = root / "routes"
    if not routes_dir.is_dir():
        return []
    found: list[dict[str, Any]] = []
    for path in sorted(routes_dir.rglob("*.go")):
        rel = path.relative_to(root).as_posix()
        if any(rel.endswith(h) or rel.startswith(h) or f"/{h}" in rel for h in test_hints):
            continue
        text = _strip_comments_preserve_lines(path.read_text(encoding="utf-8", errors="replace"), ext=".go")
        vars_mw: dict[str, dict[str, Any]] = {
            name: {"auth": False, "rbac": set(), "has_rbac": False, "prefix": ""}
            for name in ("route", "api", "web", "r", "router")
        }
        for line_no, line in enumerate(text.splitlines(), start=1):
            assign_m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*:?=\s*(.+)$", line)
            if assign_m:
                lhs, rhs = assign_m.group(1), assign_m.group(2)
                base_m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*\.", rhs)
                base_state = vars_mw.get(base_m.group(1), {"auth": False, "rbac": set(), "has_rbac": False, "prefix": ""}) if base_m else {"auth": False, "rbac": set(), "has_rbac": False, "prefix": ""}
                new_auth = bool(base_state["auth"])
                new_rbac = set(base_state["rbac"])
                new_has_rbac = bool(base_state["has_rbac"])
                new_prefix = str(base_state["prefix"])
                pref_m = re.search(r'\.(?:Prefix|Group)\s*\(\s*["\']([^"\']+)["\']', rhs)
                if pref_m:
                    new_prefix = _norm_route_path(new_prefix.rstrip("/") + "/" + pref_m.group(1).lstrip("/"))
                if re.search(r"RequireSanctumBearer|RequireAuth|Sanctum", rhs):
                    new_auth = True
                for rb_m in re.finditer(r"RequireRoleOrPermission\s*\(([^)]*)\)", rhs):
                    new_has_rbac = True
                    new_rbac.update(re.findall(r'["\']([^"\']+)["\']', rb_m.group(1)))
                vars_mw[lhs] = {"auth": new_auth, "rbac": new_rbac, "has_rbac": new_has_rbac, "prefix": new_prefix}

            use_m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\.Use\s*\((.+)\)", line)
            if use_m and use_m.group(1) in vars_mw:
                st = vars_mw[use_m.group(1)]
                if re.search(r"RequireSanctumBearer|RequireAuth|Sanctum", use_m.group(2)):
                    st["auth"] = True
                for rb_m in re.finditer(r"RequireRoleOrPermission\s*\(([^)]*)\)", use_m.group(2)):
                    st["has_rbac"] = True
                    st["rbac"].update(re.findall(r'["\']([^"\']+)["\']', rb_m.group(1)))

            reg_m = re.search(
                r"\b([A-Za-z_][A-Za-z0-9_]*)(?:\.Middleware\s*\(([^)]*)\))*\.(Get|Post|Put|Patch|Delete|Options|Any)\s*\(\s*\"([^\"]+)\"",
                line,
            )
            if reg_m:
                var_name = reg_m.group(1)
                st = vars_mw.get(var_name, {"auth": False, "rbac": set(), "has_rbac": False, "prefix": ""})
                inline_part = line[: reg_m.start(3)]
                has_auth = bool(st["auth"]) or bool(re.search(r"RequireSanctumBearer|RequireAuth|Sanctum", inline_part))
                rbac_set = set(st["rbac"])
                has_rbac = bool(st["has_rbac"])
                for rb_m in re.finditer(r"RequireRoleOrPermission\s*\(([^)]*)\)", inline_part):
                    has_rbac = True
                    rbac_set.update(re.findall(r'["\']([^"\']+)["\']', rb_m.group(1)))
                raw_path = reg_m.group(4)
                full_path = _norm_route_path(str(st["prefix"]).rstrip("/") + "/" + raw_path.lstrip("/")) if st["prefix"] else _norm_route_path(raw_path)
                found.append(
                    {
                        "method": reg_m.group(3).upper(),
                        "path": full_path,
                        "auth": has_auth,
                        "rbac": rbac_set,
                        "has_rbac": has_rbac,
                        "file": rel,
                        "line": line_no,
                    }
                )
    return found


def _collect_rust_rbac_map(root: Path) -> dict[str, set[str]]:
    rbac_map: dict[str, set[str]] = {}
    rbac_file = root / "src" / "http" / "middleware" / "rbac.rs"
    if not rbac_file.is_file():
        return rbac_map
    text = _strip_comments_preserve_lines(rbac_file.read_text(encoding="utf-8", errors="replace"), ext=".rs")
    for fn_m in re.finditer(r"\bpub\s+(?:async\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)\b[^{]*\{", text):
        fn_name = fn_m.group(1)
        body = _extract_brace_body(text, fn_m.end() - 1)
        toks = set(re.findall(r'["\']((?:role|permission|can|role_or_permission):[^"\']+)["\']', body))
        if not toks and fn_name.startswith("require_rbac_"):
            toks.add(fn_name[len("require_rbac_") :])
        rbac_map[fn_name] = toks
    return rbac_map


def _collect_rust_routes(root: Path, test_hints: tuple[str, ...]) -> list[dict[str, Any]]:
    routes_dir = root / "src" / "routes"
    if not routes_dir.is_dir():
        return []
    rbac_map = _collect_rust_rbac_map(root)
    found: list[dict[str, Any]] = []
    for path in sorted(routes_dir.rglob("*.rs")):
        rel = path.relative_to(root).as_posix()
        if any(rel.endswith(h) or rel.startswith(h) or f"/{h}" in rel for h in test_hints):
            continue
        text = _strip_comments_preserve_lines(path.read_text(encoding="utf-8", errors="replace"), ext=".rs")
        scope_stack: list[dict[str, Any]] = []
        pending_scope: dict[str, Any] | None = None
        for line_no, line in enumerate(text.splitlines(), start=1):
            mw_m = re.search(r"\.middleware\s*\(\s*([A-Za-z0-9_:]+)\s*\)\s*\.group\s*\(", line)
            if mw_m:
                mw_fn = mw_m.group(1).rsplit("::", 1)[-1]
                sc = {"auth": "sanctum" in mw_fn.lower() or "require_auth" in mw_fn.lower(), "rbac": set(), "has_rbac": False}
                if mw_fn.startswith("require_rbac"):
                    sc["has_rbac"] = True
                    sc["rbac"] = set(rbac_map.get(mw_fn) or {mw_fn[len("require_rbac_") :]})
                pending_scope = sc

            reg_m = re.search(r"\broute\.(get|post|put|patch|delete|any)\s*\(\s*\"([^\"]+)\"", line)
            if reg_m:
                has_auth = any(s["auth"] for s in scope_stack)
                rbac_set: set[str] = set()
                has_rbac = False
                for s in scope_stack:
                    if s["has_rbac"]:
                        has_rbac = True
                        rbac_set.update(s["rbac"])
                found.append(
                    {
                        "method": reg_m.group(1).upper(),
                        "path": _norm_route_path(reg_m.group(2)),
                        "auth": has_auth,
                        "rbac": rbac_set,
                        "has_rbac": has_rbac,
                        "file": rel,
                        "line": line_no,
                    }
                )

            opens = line.count("{")
            closes = line.count("}")
            for _ in range(opens):
                if pending_scope is not None:
                    scope_stack.append(pending_scope)
                    pending_scope = None
                else:
                    scope_stack.append({"auth": False, "rbac": set(), "has_rbac": False})
            for _ in range(closes):
                if scope_stack:
                    scope_stack.pop()
    return found


def _check_route_auth_downgrades(
    root: Path,
    kind: str,
    inv: dict[str, Any],
    test_hints: tuple[str, ...],
) -> list[dict[str, Any]]:
    inv_routes = inv.get("routes")
    if not isinstance(inv_routes, list) or not inv_routes:
        return []

    target_routes = _collect_go_routes(root, test_hints) if kind == "go" else (_collect_rust_routes(root, test_hints) if kind == "rust" else [])
    if not target_routes:
        return []

    by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for tr in target_routes:
        by_key.setdefault((tr["method"], tr["path"]), []).append(tr)

    findings: list[dict[str, Any]] = []
    seen_findings: set[tuple[str, int, str]] = set()
    for rt in inv_routes:
        if not isinstance(rt, dict):
            continue
        raw_uri = str(rt.get("uri") or "").strip()
        if not raw_uri:
            continue
        mw_raw = [str(m).strip() for m in (rt.get("middleware") or []) if str(m).strip()]
        without_raw = {str(m).strip().lower() for m in (rt.get("without_middleware") or []) if str(m).strip()}
        eff_mw = [m for m in mw_raw if m.lower() not in without_raw]

        needs_auth = any(m.lower() == "auth" or m.lower().startswith("auth:") for m in eff_mw)
        rbac_reqs = [m for m in eff_mw if m.lower().startswith(("role:", "permission:", "role_or_permission:", "can:"))]
        if not needs_auth and not rbac_reqs:
            continue

        methods = [str(m).upper() for m in (rt.get("methods") or []) if str(m).strip()]
        if not methods:
            m_one = str(rt.get("method") or "GET").upper()
            methods = [m_one]

        norm_uri = _norm_route_path(raw_uri)
        cand_paths = [norm_uri]
        if norm_uri.startswith("/api/"):
            cand_paths.append(norm_uri[4:])
        elif norm_uri == "/api":
            cand_paths.append("/")

        for m_name in methods:
            if m_name in ("HEAD", "OPTIONS", "RESOURCE", "APIRESOURCE", "VIEW", "REDIRECT", "PERMANENTREDIRECT", "FALLBACK"):
                continue
            matched_routes: list[dict[str, Any]] = []
            for cp in cand_paths:
                matched_routes.extend(by_key.get((m_name, cp), []))
                matched_routes.extend(by_key.get(("ANY", cp), []))
            for tr in matched_routes:
                missing_parts: list[str] = []
                if needs_auth and not tr["auth"]:
                    missing_parts.append("auth")
                if rbac_reqs and not _rbac_satisfied(rbac_reqs, tr["rbac"], tr["has_rbac"]):
                    missing_parts.extend(rbac_reqs)
                if missing_parts:
                    fkey = (tr["file"], tr["line"], f"{m_name} {tr['path']}")
                    if fkey in seen_findings:
                        continue
                    seen_findings.add(fkey)
                    findings.append(
                        {
                            "rule": "route_auth_downgrade",
                            "severity": "high",
                            "file": tr["file"],
                            "line": tr["line"],
                            "snippet": f"{m_name} {tr['path']} missing required middleware: {', '.join(missing_parts)}",
                        }
                    )
    return findings


def scan_target(
    target_dir: Path,
    kind: str,
    audit_inventory_json: Path | None = None,
    *,
    extra_rules: list[tuple[str, re.Pattern[str]]] | None = None,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Scan registered target source, config, and template files for security anti-patterns and SOLID smells."""
    profile = get_target_profile(kind, workspace=workspace)
    if not profile:
        raise ValueError(f"Unsupported kind: {kind}")

    inv: dict[str, Any] = {}
    multi_tenant_tables: list[str] = []
    cors_supports_credentials = False
    known_models: set[str] = set()
    if audit_inventory_json and audit_inventory_json.is_file():
        inv = json.loads(audit_inventory_json.read_text(encoding="utf-8"))
        mt = (inv.get("tenancy_and_databases") or {}).get("multi_tenancy") or {}
        if mt.get("detected"):
            multi_tenant_tables = [str(t) for t in (mt.get("tenant_scoped_tables") or [])]
        cp = inv.get("config_policies") or {}
        cors_supports_credentials = bool(cp.get("cors_supports_credentials") or (cp.get("cors_policy") or {}).get("supports_credentials"))
        for mdl in inv.get("models") or []:
            known_models.add(Path(str(mdl)).stem.lower())
        for tbl in (inv.get("schema") or {}).keys():
            t_low = str(tbl).lower()
            known_models.add(t_low)
            if t_low.endswith("s"):
                known_models.add(t_low[:-1])

    root = target_dir.resolve()
    code_exts = {e.lower() for e in (profile.get("source_extensions") or [f".{kind}"])}
    test_hints = tuple(profile.get("test_path_hints") or ["tests/"])
    active_sql_rules: list[tuple[str, re.Pattern[str]]] = []
    for rule_spec in profile.get("security_rules") or []:
        if isinstance(rule_spec, dict) and rule_spec.get("id") and rule_spec.get("pattern"):
            active_sql_rules.append((str(rule_spec["id"]), re.compile(str(rule_spec["pattern"]))))
    active_sql_rules.extend(extra_rules or [])
    if kind in ("go", "rust"):
        active_sql_rules.extend(RAW_SQL_PATTERNS)

    blocking: list[dict[str, Any]] = []
    advisory: list[dict[str, Any]] = []
    scanned_files = 0

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
        for fname in sorted(filenames):
            path = Path(dirpath) / fname
            category = _classify_scanned_file(path, code_exts)
            if category is None:
                continue
            rel = path.relative_to(root).as_posix()
            is_test = any(rel.endswith(h) or rel.startswith(h) or f"/{h}" in rel for h in test_hints)
            is_example = _is_example_file(path)
            scanned_files += 1
            text = path.read_text(encoding="utf-8", errors="replace")
            clean_text = _strip_comments_for_file(text, path, category)
            lines = text.splitlines()
            clean_lines = clean_text.splitlines()

            if category == "code":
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

            if not is_test:
                blocking.extend(
                    _check_secrets_and_dsns(rel, clean_lines, is_example=is_example, category=category)
                )

            if not is_test and category in ("code", "js"):
                blocking.extend(_check_non_const_sig_cmp(rel, clean_lines, lines))

            if not is_test and category in ("code", "config"):
                blocking.extend(
                    _check_cors_and_csrf(
                        rel,
                        clean_text,
                        lines,
                        cors_supports_credentials=cors_supports_credentials,
                    )
                )

            if not is_test and category == "code":
                blocking.extend(
                    _check_mass_assignment(
                        rel,
                        clean_text,
                        lines,
                        kind=kind,
                        known_models=known_models,
                    )
                )
                blocking.extend(_check_path_traversal(rel, clean_text, kind=kind))

                if "throttle" in rel.lower():
                    if re.search(r"(?:X-Forwarded-For|x-forwarded-for)", clean_text) and "TRUSTED_PROXIES" not in clean_text:
                        advisory.append(
                            {
                                "rule": "untrusted_forwarded_for_rate_limit",
                                "file": rel,
                                "note": "Throttle middleware reads X-Forwarded-For without TRUSTED_PROXIES gating.",
                            }
                        )

                if "webhook" in rel.lower() and not re.search(
                    r"(?:hmac|ConstantTime|constant_time|verify_slice|Equal|Signature)", clean_text, re.IGNORECASE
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

                if kind == "rust" and "src/http/handlers/" in rel and ".unwrap()" in clean_text:
                    advisory.append(
                        {
                            "rule": "rust_handler_unwrap",
                            "file": rel,
                            "note": "Avoid .unwrap() inside HTTP handlers to prevent request-triggered panics.",
                        }
                    )

                advisory.extend(_check_tenant_isolation(rel, clean_text, multi_tenant_tables))

    if inv:
        blocking.extend(_check_route_auth_downgrades(root, kind, inv, test_hints))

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
