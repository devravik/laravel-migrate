#!/usr/bin/env python3
"""Deterministic read-only static auditor for Laravel PHP applications."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from package_advisor import assess_packages  # noqa: E402


def _load_sql_ddl_parser():
    cmp_path = Path(__file__).resolve().parent.parent / "database-comparator" / "compare_database.py"
    spec = importlib.util.spec_from_file_location("lm_audit_compare_db", cmp_path)
    if spec and spec.loader:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return getattr(mod, "parse_sql_ddl_schema", None)
    return None


parse_sql_ddl_schema = _load_sql_ddl_parser()


SECRET_ENV_PATTERNS = re.compile(
    r"(KEY|SECRET|PASSWORD|PASS|TOKEN|CREDENTIAL|PRIVATE|CERT|AUTH|DSN)",
    re.IGNORECASE,
)

ROUTE_CALL_RE = re.compile(
    r"Route::(get|post|put|patch|delete|options|any|match|resource|apiResource)\s*\(\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)

SCHEMA_CREATE_RE = re.compile(
    r"Schema::create\s*\(\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)

SCHEMA_TABLE_RE = re.compile(
    r"Schema::table\s*\(\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)

MODEL_TABLE_RE = re.compile(r"\$table\s*=\s*['\"]([^'\"]+)['\"]")
MODEL_CASTS_RE = re.compile(r"(?:\$casts\s*=\s*(?:\[|\barray\s*\()|function\s+casts\s*\([^)]*\)\s*(?::\s*array)?\s*\{)", re.DOTALL)
RULE_ENTRY_RE = re.compile(r"['\"]([a-zA-Z0-9_.*-]+)['\"]\s*=>\s*([^,\n\]]+)")
POLICY_METHOD_RE = re.compile(r"public\s+function\s+([a-zA-Z0-9_]+)\s*\(")


def _consume_heredoc(text: str, pos: int) -> int | None:
    """If text[pos:] starts a PHP heredoc/nowdoc (<<<TAG), return index right after closing TAG."""
    if not text.startswith("<<<", pos):
        return None
    nl = text.find("\n", pos)
    if nl == -1:
        return None
    header = text[pos + 3 : nl].strip()
    m = re.match(r"^(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1$", header)
    if not m:
        return None
    tag = m.group(2)
    end_m = re.search(rf"^[ \t]*{re.escape(tag)}(?=[ \t]*(?:;|,|\)|\]|$))", text[nl + 1 :], re.MULTILINE)
    if not end_m:
        return len(text)
    return nl + 1 + end_m.end()


def _strip_php_comments(text: str) -> str:
    """Strip PHP line/block comments outside strings/heredocs while preserving PHP 8 #[...] attributes."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_q: str | None = None
    while i < n:
        ch = text[i]
        if in_q:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == in_q:
                in_q = None
            i += 1
        elif ch in ("'", '"'):
            in_q = ch
            out.append(ch)
            i += 1
        elif text.startswith("<<<", i):
            h_end = _consume_heredoc(text, i)
            if h_end is not None:
                out.append(text[i:h_end])
                i = h_end
                continue
            out.append(ch)
            i += 1
        elif text.startswith("//", i) or (ch == "#" and not text.startswith("#[", i)):
            nl = text.find("\n", i)
            i = n if nl == -1 else nl
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _find_matching_bracket(text: str, open_pos: int, open_ch: str = "[", close_ch: str = "]") -> int:
    """Return index right after matching close bracket, respecting quotes, PHP comments, attributes, and heredocs."""
    if open_pos < 0 or open_pos >= len(text) or text[open_pos] != open_ch:
        return min(len(text), max(0, open_pos + 1))
    depth = 1
    i = open_pos + 1
    in_q: str | None = None
    n = len(text)
    while i < n and depth > 0:
        ch = text[i]
        if in_q:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_q:
                in_q = None
        else:
            if text.startswith("//", i) or (ch == "#" and not text.startswith("#[", i)):
                nl = text.find("\n", i)
                i = n if nl == -1 else nl + 1
                continue
            if text.startswith("/*", i):
                end = text.find("*/", i + 2)
                i = n if end == -1 else end + 2
                continue
            if text.startswith("<<<", i):
                h_end = _consume_heredoc(text, i)
                if h_end is not None:
                    i = h_end
                    continue
            if ch in ("'", '"'):
                in_q = ch
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
        i += 1
    return i


def _split_top_level_args(text: str) -> list[str]:
    """Split PHP argument/array items by top-level commas respecting quotes, comments, heredocs, and brackets."""
    items: list[str] = []
    cur: list[str] = []
    p_depth = 0
    b_depth = 0
    c_depth = 0
    in_q: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_q:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                cur.append(text[i])
            elif ch == in_q:
                in_q = None
        else:
            if text.startswith("//", i) or (ch == "#" and not text.startswith("#[", i)):
                nl = text.find("\n", i)
                i = n if nl == -1 else nl + 1
                continue
            if text.startswith("/*", i):
                end = text.find("*/", i + 2)
                i = n if end == -1 else end + 2
                continue
            if text.startswith("<<<", i):
                h_end = _consume_heredoc(text, i)
                if h_end is not None:
                    cur.append(text[i:h_end])
                    i = h_end
                    continue
            if ch in ("'", '"'):
                in_q = ch
                cur.append(ch)
            elif ch == "(":
                p_depth += 1
                cur.append(ch)
            elif ch == ")":
                p_depth = max(0, p_depth - 1)
                cur.append(ch)
            elif ch == "[":
                b_depth += 1
                cur.append(ch)
            elif ch == "]":
                b_depth = max(0, b_depth - 1)
                cur.append(ch)
            elif ch == "{":
                c_depth += 1
                cur.append(ch)
            elif ch == "}":
                c_depth = max(0, c_depth - 1)
                cur.append(ch)
            elif ch == "," and p_depth == 0 and b_depth == 0 and c_depth == 0:
                items.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _unwrap_php_array_literal(expr: str) -> str | None:
    """Return inner content of a `[...]` or `array(...)` PHP array expression, or None if not an array literal."""
    s = expr.strip()
    if s.startswith("["):
        end = _find_matching_bracket(s, 0, "[", "]")
        return s[1 : end - 1]
    am = re.match(r"^array\s*\(", s, re.IGNORECASE)
    if am:
        end = _find_matching_bracket(s, am.end() - 1, "(", ")")
        return s[am.end() : end - 1]
    return None


def _split_pipe_outside_regex(inner: str) -> list[str]:
    """Split pipe-delimited validation rule string while preserving pipes inside regex:/.../ clauses."""
    parts: list[str] = []
    cur: list[str] = []
    in_regex = False
    regex_delim = ""
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if not in_regex and "".join(cur).strip().lower() in ("regex:", "not_regex:") and ch in ("/", "#", "~", "%"):
            in_regex = True
            regex_delim = ch
            cur.append(ch)
        elif in_regex:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                cur.append(inner[i + 1])
                i += 2
                continue
            if ch == regex_delim:
                in_regex = False
        elif ch == "|":
            tok = "".join(cur).strip()
            if tok:
                parts.append(tok)
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _normalize_php_rule_item(item: str, enums_map: dict[str, dict[str, Any]] | None = None) -> list[str]:
    """Translate a single PHP array-rule item (string literal, Rule:: helper, closure, or custom rule) into tokens."""
    tok = item.strip().strip(",").strip()
    if not tok:
        return []
    if (tok.startswith("'") and tok.endswith("'")) or (tok.startswith('"') and tok.endswith('"')):
        inner = tok[1:-1].strip()
        return _split_pipe_outside_regex(inner)
    if tok.startswith("Rule::when"):
        open_p = tok.find("(")
        if open_p != -1:
            end_p = _find_matching_bracket(tok, open_p, "(", ")")
            w_args = _split_top_level_args(tok[open_p + 1 : end_p - 1])
            collected: list[str] = []
            for arg_idx in (1, 2):
                if arg_idx < len(w_args):
                    arr_inner = _unwrap_php_array_literal(w_args[arg_idx])
                    if arr_inner is not None:
                        for sub_item in _split_top_level_args(arr_inner):
                            collected.extend(_normalize_php_rule_item(sub_item, enums_map))
                    else:
                        collected.extend(_normalize_php_rule_item(w_args[arg_idx], enums_map))
            if collected:
                return collected
        return []
    if tok.startswith("Rule::unique"):
        m_str = re.search(r"Rule::unique\s*\(\s*['\"]([^'\"]+)['\"](?:\s*,\s*['\"]([^'\"]+)['\"])?\s*\)", tok)
        m_cls = None if m_str else re.search(r"Rule::unique\s*\(\s*([A-Za-z0-9_\\]+)::class(?:\s*,\s*['\"]([^'\"]+)['\"])?\s*\)", tok)
        tbl = ""
        col = "NULL"
        if m_str:
            tbl, col = m_str.group(1), m_str.group(2) or "NULL"
        elif m_cls:
            short = m_cls.group(1).split("\\")[-1]
            snake = re.sub(r"(?<!^)(?=[A-Z])", "_", short).lower()
            tbl = _pluralize_table(snake)
            col = m_cls.group(2) or "NULL"
        if tbl:
            ign_idx = tok.find("->ignore(")
            if ign_idx == -1:
                ign_idx = tok.find("->ignoreModel(")
            ign_val = ""
            if ign_idx != -1:
                open_p = tok.find("(", ign_idx)
                end_p = _find_matching_bracket(tok, open_p, "(", ")")
                ign_arg = tok[open_p + 1 : end_p - 1].strip()
                ign_val = ign_arg.split(",", 1)[0].strip().strip("'\"") or "route_id"
                if "$" in ign_val or "->" in ign_val or "(" in ign_val:
                    ign_val = "route_id"
            clauses: list[str] = []
            for wn_m in re.finditer(r"->whereNull\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", tok):
                clauses.append(f"{wn_m.group(1)},NULL")
            for wnn_m in re.finditer(r"->whereNotNull\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", tok):
                clauses.append(f"{wnn_m.group(1)},NOT_NULL")
            for w_m in re.finditer(r"->where\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", tok):
                clauses.append(f"{w_m.group(1)},{w_m.group(2)}")
            base = f"unique:{tbl},{col}"
            if ign_val:
                base += f",{ign_val}"
            elif clauses:
                base += ",NULL,id"
            if clauses:
                base += "," + ",".join(clauses)
            return [base]
    if tok.startswith("Rule::exists"):
        m_str = re.search(r"Rule::exists\s*\(\s*['\"]([^'\"]+)['\"](?:\s*,\s*['\"]([^'\"]+)['\"])?\s*\)", tok)
        m_cls = None if m_str else re.search(r"Rule::exists\s*\(\s*([A-Za-z0-9_\\]+)::class(?:\s*,\s*['\"]([^'\"]+)['\"])?\s*\)", tok)
        base = ""
        if m_str:
            base = f"exists:{m_str.group(1)}" + (f",{m_str.group(2)}" if m_str.group(2) else "")
        elif m_cls:
            short = m_cls.group(1).split("\\")[-1]
            snake = re.sub(r"(?<!^)(?=[A-Z])", "_", short).lower()
            tbl = _pluralize_table(snake)
            base = f"exists:{tbl}" + (f",{m_cls.group(2)}" if m_cls.group(2) else "")
        if base:
            clauses = []
            for wn_m in re.finditer(r"->whereNull\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", tok):
                clauses.append(f"{wn_m.group(1)},NULL")
            for wnn_m in re.finditer(r"->whereNotNull\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", tok):
                clauses.append(f"{wnn_m.group(1)},NOT_NULL")
            for w_m in re.finditer(r"->where\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", tok):
                clauses.append(f"{w_m.group(1)},{w_m.group(2)}")
            if clauses:
                base += "," + ",".join(clauses)
            return [base]
    if tok.startswith("Rule::in"):
        m = re.search(r"Rule::in\s*\(\s*(?:\[([^\]]+)\]|array\s*\(([^)]+)\))\s*\)", tok, re.IGNORECASE)
        if m:
            inner_vals = m.group(1) or m.group(2) or ""
            vals = re.findall(r"['\"]([^'\"]+)['\"]", inner_vals)
            if vals:
                return [f"in:{','.join(vals)}"]
        m_enum = re.search(r"Rule::in\s*\(\s*([A-Za-z0-9_\\]+)::cases\(", tok)
        if m_enum:
            enum_short = m_enum.group(1).split("\\")[-1]
            if enums_map and enum_short in enums_map and enums_map[enum_short].get("values"):
                return [f"in:{','.join(str(v) for v in enums_map[enum_short]['values'])}"]
            return [f"enum:{enum_short}"]
    if tok.startswith("Rule::notIn"):
        m = re.search(r"Rule::notIn\s*\(\s*(?:\[([^\]]+)\]|array\s*\(([^)]+)\))\s*\)", tok, re.IGNORECASE)
        if m:
            inner_vals = m.group(1) or m.group(2) or ""
            vals = re.findall(r"['\"]([^'\"]+)['\"]", inner_vals)
            if vals:
                return [f"not_in:{','.join(vals)}"]
    if tok.startswith("Rule::enum"):
        m_en = re.search(r"Rule::enum\s*\(\s*([A-Za-z0-9_\\]+)::class", tok)
        if m_en:
            enum_short = m_en.group(1).split("\\")[-1]
            return [f"enum:{enum_short}"]
        return ["string"]
    for cond_fn, cond_rule in (
        ("requiredIf", "required_if"),
        ("prohibitedIf", "prohibited_if"),
        ("excludeIf", "exclude_if"),
    ):
        if cond_fn in tok:
            cm = re.search(rf"{cond_fn}\s*\(", tok)
            if cm:
                c_end = _find_matching_bracket(tok, cm.end() - 1, "(", ")")
                arg_txt = tok[cm.end() : c_end - 1].strip()
                c_args = _split_top_level_args(arg_txt)
                if len(c_args) >= 2 and all(a.startswith(("'", '"')) and a.endswith(("'", '"')) for a in c_args[:2]):
                    return [f"{cond_rule}:{c_args[0].strip(chr(39) + chr(34))},{c_args[1].strip(chr(39) + chr(34))}"]
            return [f"{cond_rule}:conditional"]
    if tok.startswith("Password::"):
        pw_tokens: list[str] = []
        pm = re.search(r"Password::min\s*\(\s*(\d+)\s*\)", tok)
        if pm:
            pw_tokens.append(f"min:{pm.group(1)}")
        elif "Password::defaults" in tok:
            pw_tokens.append("password_defaults")
        else:
            pw_tokens.append("password")
        for mod_fn, mod_tok in (
            ("->letters(", "password_letters"),
            ("->mixedCase(", "password_mixed_case"),
            ("->numbers(", "password_numbers"),
            ("->symbols(", "password_symbols"),
            ("->uncompromised(", "password_uncompromised"),
        ):
            if mod_fn in tok:
                pw_tokens.append(mod_tok)
        return pw_tokens
    if tok.startswith(("File::", "Rule::file")):
        f_tokens = ["file"]
        if "->image(" in tok or "File::image" in tok:
            f_tokens.append("image")
        tm = re.search(r"(?:File::types|->types)\s*\(\s*(?:\[([^\]]+)\]|['\"]([^'\"]+)['\"])", tok)
        if tm:
            raw_types = tm.group(1) or tm.group(2) or ""
            t_vals = re.findall(r"['\"]([^'\"]+)['\"]", raw_types) if tm.group(1) else [raw_types]
            if t_vals:
                f_tokens.append(f"mimes:{','.join(t_vals)}")
        max_m = re.search(r"->max\s*\(\s*(?:(\d+)|['\"]([^'\"]+)['\"])\s*\)", tok)
        if max_m:
            f_tokens.append(f"max:{max_m.group(1) or max_m.group(2)}")
        min_m = re.search(r"->min\s*\(\s*(?:(\d+)|['\"]([^'\"]+)['\"])\s*\)", tok)
        if min_m:
            f_tokens.append(f"min:{min_m.group(1) or min_m.group(2)}")
        return f_tokens
    new_m = re.match(r"new\s+([A-Za-z0-9_\\]+)\s*(?:\(|$)", tok)
    if new_m:
        return [f"custom_rule:{new_m.group(1).split(chr(92))[-1]}"]
    if re.match(r"^(?:function|fn)\s*\(", tok):
        return ["closure_rule"]
    return []


def _parse_php_rule_array_block(block: str, enums_map: dict[str, dict[str, Any]] | None = None) -> dict[str, str]:
    """Parse a PHP validation associative array supporting [], array(...), closures, Rule::when, and Rule:: helpers."""
    rules: dict[str, str] = {}
    i = 0
    n = len(block)
    key_re = re.compile(r"['\"]([a-zA-Z0-9_.*-]+)['\"]\s*=>\s*")
    while i < n:
        km = key_re.search(block, i)
        if not km:
            break
        field = km.group(1)
        val_start = km.end()
        while val_start < n and block[val_start].isspace():
            val_start += 1
        if val_start >= n:
            break
        if block[val_start] == "[" or re.match(r"array\s*\(", block[val_start:], re.IGNORECASE):
            if block[val_start] == "[":
                arr_end = _find_matching_bracket(block, val_start, "[", "]")
                arr_inner = block[val_start + 1 : arr_end - 1]
            else:
                am = re.match(r"array\s*\(", block[val_start:], re.IGNORECASE)
                assert am is not None
                open_p = val_start + am.end() - 1
                arr_end = _find_matching_bracket(block, open_p, "(", ")")
                arr_inner = block[open_p + 1 : arr_end - 1]
            items = _split_top_level_args(arr_inner)
            tokens: list[str] = []
            for item in items:
                tokens.extend(_normalize_php_rule_item(item, enums_map))
            if tokens:
                rules[field] = "|".join(tokens)
            i = arr_end
        elif block[val_start] in ("'", '"'):
            q = block[val_start]
            j = val_start + 1
            while j < n:
                if block[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if block[j] == q:
                    break
                j += 1
            val = block[val_start + 1 : j].strip()
            if val:
                rules[field] = val
            i = j + 1
        else:
            # Scan expression cleanly to top-level comma respecting nested parens/brackets/braces/quotes
            p_d = 0
            b_d = 0
            c_d = 0
            in_q_v: str | None = None
            stmt_end = val_start
            while stmt_end < n:
                ch_v = block[stmt_end]
                if in_q_v:
                    if ch_v == "\\" and stmt_end + 1 < n:
                        stmt_end += 2
                        continue
                    if ch_v == in_q_v:
                        in_q_v = None
                else:
                    if ch_v in ("'", '"'):
                        in_q_v = ch_v
                    elif ch_v == "(":
                        p_d += 1
                    elif ch_v == ")":
                        p_d = max(0, p_d - 1)
                    elif ch_v == "[":
                        b_d += 1
                    elif ch_v == "]":
                        b_d = max(0, b_d - 1)
                    elif ch_v == "{":
                        c_d += 1
                    elif ch_v == "}":
                        c_d = max(0, c_d - 1)
                    elif ch_v == "," and p_d == 0 and b_d == 0 and c_d == 0:
                        break
                stmt_end += 1
            expr_toks = _normalize_php_rule_item(block[val_start:stmt_end], enums_map)
            if expr_toks:
                rules[field] = "|".join(expr_toks)
            i = stmt_end + 1
    return rules


def _extract_mw_tokens(expr: str) -> list[str]:
    vals: list[str] = []
    # Preserve concatenated middleware class parameters such as RoleMiddleware::class . ':admin|editor'
    concat_pat = re.compile(r"([A-Za-z0-9_\\]+)::class\s*\.\s*['\"]([^'\"]+)['\"]")
    cleaned_expr = expr
    for m in concat_pat.finditer(expr):
        cls_short = m.group(1).split("\\")[-1]
        vals.append(f"{cls_short}{m.group(2)}")
    cleaned_expr = concat_pat.sub(" ", cleaned_expr)
    for tok in re.findall(r"['\"]([^'\"]+)['\"]|([A-Za-z0-9_\\]+)::class", cleaned_expr):
        if tok[0]:
            vals.append(tok[0])
        elif tok[1]:
            vals.append(tok[1].split("\\")[-1])
    return vals


def _extract_controller_middleware(text: str) -> list[dict[str, Any]]:
    """Extract $this->middleware(...) in __construct() and Laravel 11+ HasMiddleware::middleware()."""
    rules: list[dict[str, Any]] = []
    # 1. Classic $this->middleware('auth:sanctum')->only([...])->except([...]);
    for m in re.finditer(r"\$this->middleware\s*\(", text):
        p_open = m.end() - 1
        p_end = _find_matching_bracket(text, p_open, "(", ")")
        inner_mw = text[p_open + 1 : p_end - 1].strip()
        mws = _extract_mw_tokens(inner_mw)
        if not mws:
            continue
        stmt_end = text.find(";", p_end)
        tail = text[p_end:stmt_end] if stmt_end != -1 else ""
        only_m = re.search(r"->only\s*\(([^)]+)\)", tail, re.DOTALL)
        exc_m = re.search(r"->except\s*\(([^)]+)\)", tail, re.DOTALL)
        only = re.findall(r"['\"]([^'\"]+)['\"]", only_m.group(1)) if only_m else []
        exc = re.findall(r"['\"]([^'\"]+)['\"]", exc_m.group(1)) if exc_m else []
        rules.append({"middleware": mws, "only": only, "except": exc})
    # 2. Laravel 11+ HasMiddleware: new Middleware('auth:sanctum', only: [...], except: [...])
    for m in re.finditer(r"new\s+(?:\\?Illuminate\\Routing\\Controllers\\)?Middleware\s*\(", text):
        end_p = _find_matching_bracket(text, m.end() - 1, "(", ")")
        inner = text[m.end() : end_p - 1]
        first_part = inner.split(", only:", 1)[0].split(", except:", 1)[0]
        mws = _extract_mw_tokens(first_part)
        only_m = re.search(r"only\s*:\s*(\[[^\]]+\]|['\"][^'\"]+['\"])", inner, re.DOTALL)
        exc_m = re.search(r"except\s*:\s*(\[[^\]]+\]|['\"][^'\"]+['\"])", inner, re.DOTALL)
        only = re.findall(r"['\"]([^'\"]+)['\"]", only_m.group(1)) if only_m else []
        exc = re.findall(r"['\"]([^'\"]+)['\"]", exc_m.group(1)) if exc_m else []
        if mws:
            rules.append({"middleware": mws, "only": only, "except": exc})
    return rules


def _extract_php_use_aliases(text: str) -> dict[str, str]:
    """Map short PHP class aliases from `use Namespace\\Class [as Alias];` statements to FQCNs."""
    aliases: dict[str, str] = {}
    clean = _strip_php_comments(text)
    for m in re.finditer(r"^\s*use\s+([A-Za-z0-9_\\]+)(?:\s+as\s+([A-Za-z0-9_]+))?\s*;", clean, re.MULTILINE):
        fqcn = m.group(1).lstrip("\\")
        alias = m.group(2) or fqcn.split("\\")[-1]
        aliases[alias] = fqcn
    # Grouped use App\Http\Controllers\{Admin\OrderController, UserController as UC};
    for gm in re.finditer(r"^\s*use\s+([A-Za-z0-9_\\]+)\\\{([^}]+)\}\s*;", clean, re.MULTILINE):
        base_ns = gm.group(1).strip("\\")
        for part in gm.group(2).split(","):
            item = part.strip()
            if not item:
                continue
            as_m = re.match(r"^([A-Za-z0-9_\\]+)\s+as\s+([A-Za-z0-9_]+)$", item)
            if as_m:
                sub, alias = as_m.group(1).lstrip("\\"), as_m.group(2)
            else:
                sub = item.lstrip("\\")
                alias = sub.split("\\")[-1]
            aliases[alias] = f"{base_ns}\\{sub}"
    return aliases


def _extract_inline_validation_rules_from_block(block: str, enums_map: dict[str, dict[str, Any]] | None = None) -> dict[str, str]:
    """Extract inline $request->validate / validateWithBag / $this->validate / Validator::make rules."""
    extracted: dict[str, str] = {}
    for vm in re.finditer(r"(?:->validate|->validateWithBag|Validator::make)\s*\(", block):
        call_open = vm.end() - 1
        call_end = _find_matching_bracket(block, call_open, "(", ")")
        call_inner = block[call_open + 1 : call_end - 1]
        call_head = block[max(0, vm.start() - 12) : vm.end()]
        # Validator::make($data, $rules, $messages), validateWithBag($bag, $rules, $messages), $this->validate($req, $rules, $messages)
        if re.search(r"(?:validateWithBag|Validator::make|\$this->validate)\s*\($", call_head):
            rule_arg_idx = 1
        else:
            rule_arg_idx = 0
        args = _split_top_level_args(call_inner)
        if rule_arg_idx < len(args):
            rules_inner = _unwrap_php_array_literal(args[rule_arg_idx])
            if rules_inner is not None:
                parsed = _parse_php_rule_array_block(rules_inner, enums_map=enums_map)
                for k, v in parsed.items():
                    extracted.setdefault(k, v)
    return extracted


def _extract_method_call_graph(method_body: str, injected_deps: dict[str, str]) -> dict[str, Any]:
    """Extract service/action/job/event calls and DB transaction/lock primitives inside a controller method."""
    calls: list[str] = []
    for cm in re.finditer(r"\$this->([a-zA-Z0-9_]+)->([a-zA-Z0-9_]+)\s*\(", method_body):
        prop, fn = cm.group(1), cm.group(2)
        dep_cls = injected_deps.get(prop)
        if dep_cls or prop.lower().endswith(("service", "action", "repository", "handler", "gateway", "client")):
            target_lbl = f"{dep_cls or prop}->{fn}"
            if target_lbl not in calls:
                calls.append(target_lbl)
    for sm in re.finditer(r"\b([A-Z][A-Za-z0-9_]+(?:Service|Action|Handler|Repository))::([a-zA-Z0-9_]+)\s*\(", method_body):
        lbl = f"{sm.group(1)}::{sm.group(2)}"
        if lbl not in calls:
            calls.append(lbl)
    for am in re.finditer(r"\bapp\s*\(\s*([A-Za-z0-9_\\]+)::class\s*\)\s*->\s*([a-zA-Z0-9_]+)\s*\(", method_body):
        lbl = f"{am.group(1).split(chr(92))[-1]}->{am.group(2)}"
        if lbl not in calls:
            calls.append(lbl)
    dispatched_jobs = sorted(set(re.findall(r"\b([A-Z][A-Za-z0-9_]+)::dispatch(?:Sync|AfterResponse)?\s*\(", method_body)))
    dispatched_events = sorted(set(re.findall(r"\bevent\s*\(\s*new\s+([A-Za-z0-9_\\]+)", method_body)))
    has_tx = bool(re.search(r"\bDB::(?:transaction|beginTransaction)\s*\(", method_body))
    locks = sorted(
        {
            m.group(1) or f"{m.group(2)}::lock"
            for m in re.finditer(r"(?:->|::)\s*(lockForUpdate|sharedLock)\s*\(|\b(Cache|Redis)::lock\s*\(", method_body)
        }
    )
    return {
        "service_calls": calls,
        "dispatched_jobs": dispatched_jobs,
        "dispatched_events": [e.split("\\")[-1] for e in dispatched_events],
        "db_transaction": has_tx,
        "locks": locks,
    }


def _collect_controller_and_action_files(source_dir: Path) -> tuple[list[str], list[str]]:
    """Collect standard and modular controller and action PHP files."""
    ctrl_files: list[str] = list(_list_php_files(source_dir, "app/Http/Controllers"))
    for pattern_base in ("app/Domains", "app/Modules", "Modules"):
        base_d = source_dir / pattern_base
        if base_d.is_dir():
            for p in sorted(base_d.rglob("*.php")):
                if p.is_file() and ("/Controllers/" in p.as_posix() or p.stem.endswith("Controller")):
                    rel = p.relative_to(source_dir).as_posix()
                    if rel not in ctrl_files:
                        ctrl_files.append(rel)

    action_files: list[str] = list(_list_php_files(source_dir, "app/Actions"))
    for pattern_base in ("app/Domains", "app/Modules", "Modules"):
        base_d = source_dir / pattern_base
        if base_d.is_dir():
            for p in sorted(base_d.rglob("*.php")):
                if p.is_file() and ("/Actions/" in p.as_posix() or p.stem.endswith("Action")):
                    rel = p.relative_to(source_dir).as_posix()
                    if rel not in action_files:
                        action_files.append(rel)
    return sorted(set(ctrl_files)), sorted(set(action_files))


def inspect_controller_actions(
    source_dir: Path,
    enums_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Extract per-method validation rules, FormRequests, middleware, views, pagination, resources, and call graphs."""
    ctrl_files, action_files = _collect_controller_and_action_files(source_dir)
    all_handler_files = sorted(set(ctrl_files + action_files))

    parsed_entries: list[tuple[str, str, str, dict[str, Any]]] = []
    stem_counts: dict[str, int] = {}
    inline_rules: dict[str, dict[str, str]] = {}
    method_request_rules: dict[str, dict[str, dict[str, str]]] = {}

    for rel in all_handler_files:
        text = _read_text(source_dir / rel)
        clean = _strip_php_comments(text)
        ns_m = re.search(r"^\s*namespace\s+([A-Za-z0-9_\\]+)\s*;", clean, re.MULTILINE)
        cls_m = re.search(r"^\s*(?:final\s+|abstract\s+|readonly\s+)*class\s+([A-Za-z0-9_]+)", clean, re.MULTILINE)
        ctrl_stem = cls_m.group(1) if cls_m else Path(rel).stem
        ctrl_fqcn = f"{ns_m.group(1)}\\{ctrl_stem}" if ns_m else ctrl_stem
        stem_counts[ctrl_stem] = stem_counts.get(ctrl_stem, 0) + 1

        # Constructor property promotion / property injection for service call graph
        injected_deps: dict[str, str] = {}
        for pm in re.finditer(r"(?:private|protected|public)\s+(?:readonly\s+)?([A-Za-z0-9_\\]+)\s+\$([a-zA-Z0-9_]+)", clean):
            injected_deps[pm.group(2)] = pm.group(1).split("\\")[-1]

        pagination_modes: list[str] = []
        if re.search(r"->paginate\s*\(", clean):
            pagination_modes.append("length_aware")
        if re.search(r"->simplePaginate\s*\(", clean):
            pagination_modes.append("simple")
        if re.search(r"->cursorPaginate\s*\(", clean):
            pagination_modes.append("cursor")
        resources_used = sorted(set(re.findall(r"([A-Za-z0-9_]+Resource)::(?:collection|make)\s*\(|new\s+([A-Za-z0-9_]+Resource)\s*\(", clean)))
        flat_res = sorted({a or b for a, b in resources_used if (a or b)})
        form_requests = sorted(set(re.findall(r"\b([A-Za-z0-9_]+Request)\s+\$", clean)))
        ctrl_mw = _extract_controller_middleware(clean)
        views = sorted(set(re.findall(r"\bview\s*\(\s*['\"]([^'\"]+)['\"]", clean)))
        inertia_pages = sorted(set(re.findall(r"(?:Inertia::render|inertia)\s*\(\s*['\"]([^'\"]+)['\"]", clean)))
        has_downloads = bool(re.search(r"(?:response\s*\(\s*\)\s*->\s*(?:download|streamDownload)|Storage::(?:disk\([^)]*\)\s*->\s*)?download)\s*\(", clean))
        query_filters = sorted(
            {
                m_f.group(1) or m_f.group(2)
                for m_f in re.finditer(
                    r"\$request->(?:query|input|string|integer|boolean|filled|has)\s*\(\s*['\"]([a-zA-Z0-9_.-]+)['\"]|AllowedFilter::(?:exact|partial|scope|callback)?\s*\(\s*['\"]([a-zA-Z0-9_.-]+)['\"]",
                    clean,
                )
                if (m_f.group(1) or m_f.group(2)) not in ("page", "per_page", "_token", "_method")
            }
        )
        allowed_sorts = sorted(
            {
                m_s.group(1) or m_s.group(2)
                for m_s in re.finditer(
                    r"->orderBy(?:Desc)?\s*\(\s*['\"]([a-zA-Z0-9_.-]+)['\"]|AllowedSort::field\s*\(\s*['\"]([a-zA-Z0-9_.-]+)['\"]",
                    clean,
                )
            }
        )
        eager_loads: set[str] = set()
        for ew in re.finditer(r"->(?:with|load)\s*\(\s*(\[[^\]]+\]|['\"][^'\"]+['\"])\s*\)", clean):
            eager_loads.update(re.findall(r"['\"]([a-zA-Z0-9_.-]+)['\"]", ew.group(1)))

        methods_meta: dict[str, dict[str, Any]] = {}
        file_inline_merged: dict[str, str] = {}
        per_method_inline: dict[str, dict[str, str]] = {}
        for fn_m in re.finditer(r"(?:public|protected|private)?\s*(?:static\s+)?function\s+([a-zA-Z0-9_]+)\s*\(", clean):
            m_name = fn_m.group(1)
            p_open = fn_m.end() - 1
            p_end = _find_matching_bracket(clean, p_open, "(", ")")
            params_str = clean[p_open + 1 : p_end - 1]
            brace_pos = clean.find("{", p_end)
            semi_pos = clean.find(";", p_end)
            if brace_pos == -1 or (semi_pos != -1 and semi_pos < brace_pos):
                continue
            body_end = _find_matching_bracket(clean, brace_pos, "{", "}")
            m_body = clean[brace_pos + 1 : body_end - 1]
            if m_name == "__construct":
                for p_m in re.finditer(r"([A-Za-z0-9_\\]+)\s+\$([a-zA-Z0-9_]+)", params_str):
                    injected_deps.setdefault(p_m.group(2), p_m.group(1).split("\\")[-1])
                continue
            if m_name == "middleware":
                continue

            m_frs = sorted(set(re.findall(r"([A-Za-z0-9_\\]+Request)\s+\$", params_str)))
            m_frs_short = [fr.split("\\")[-1] for fr in m_frs]
            m_inline = _extract_inline_validation_rules_from_block(m_body, enums_map=enums_map)
            response_wrapper = None
            non_err_wrappers: list[str] = []
            fallback_wrappers: list[str] = []
            for json_call in re.finditer(r"->json\s*\(\s*(\[)", m_body):
                array_open = json_call.start(1)
                array_end = _find_matching_bracket(m_body, array_open, "[", "]")
                first_entry = re.match(r"\s*(['\"])([A-Za-z_][A-Za-z0-9_]*)\1\s*=>", m_body[array_open + 1 : array_end - 1])
                if not first_entry:
                    continue
                key_name = first_entry.group(2)
                tail_after_arr = m_body[array_end : array_end + 32]
                st_m = re.match(r"\s*,\s*(\d{3})\b", tail_after_arr)
                status_num = int(st_m.group(1)) if st_m else 200
                fallback_wrappers.append(key_name)
                if status_num < 400 and key_name.lower() not in ("message", "error", "errors"):
                    non_err_wrappers.append(key_name)
            if non_err_wrappers:
                response_wrapper = non_err_wrappers[-1]
            elif fallback_wrappers:
                response_wrapper = fallback_wrappers[0]
            if m_inline:
                per_method_inline[m_name] = m_inline
                for rk, rv in m_inline.items():
                    file_inline_merged.setdefault(rk, rv)
            call_info = _extract_method_call_graph(m_body, injected_deps)
            methods_meta[m_name] = {
                "form_requests": m_frs_short,
                "inline_rules": m_inline,
                "response_wrapper": response_wrapper,
                **call_info,
            }

        if not methods_meta:
            file_inline_merged = _extract_inline_validation_rules_from_block(clean, enums_map=enums_map)
        elif not file_inline_merged:
            file_inline_merged = _extract_inline_validation_rules_from_block(clean, enums_map=enums_map)

        if file_inline_merged:
            inline_rules[rel] = file_inline_merged
        if per_method_inline:
            method_request_rules[rel] = per_method_inline

        meta_entry: dict[str, Any] = {
            "file": rel,
            "controller_fqcn": ctrl_fqcn,
            "is_invokable": "__invoke" in methods_meta,
            "pagination_modes": pagination_modes,
            "api_resources": flat_res,
            "form_requests": form_requests,
            "constructor_middleware": ctrl_mw,
            "views": views,
            "inertia_pages": inertia_pages,
            "has_downloads": has_downloads,
            "query_filters": query_filters,
            "allowed_sorts": allowed_sorts,
            "eager_loads": sorted(eager_loads),
            "has_inline_validation": bool(file_inline_merged),
            "uses_soft_deletes_queries": bool(re.search(r"(?:withTrashed|onlyTrashed|restore|forceDelete)", clean)),
            "has_restore_action": bool(re.search(r"function\s+restore\s*\(|->restore\s*\(", clean)),
            "methods": methods_meta,
        }
        parsed_entries.append((ctrl_stem, ctrl_fqcn, rel, meta_entry))

    actions_by_controller: dict[str, Any] = {}
    for ctrl_stem, ctrl_fqcn, rel, meta_entry in parsed_entries:
        if stem_counts.get(ctrl_stem, 0) > 1:
            key = ctrl_fqcn if ctrl_fqcn not in actions_by_controller else rel
        else:
            key = ctrl_stem
        actions_by_controller[key] = meta_entry

    return {
        "controllers": actions_by_controller,
        "inline_request_rules": inline_rules,
        "method_request_rules": method_request_rules,
        "controller_files": ctrl_files,
        "action_files": action_files,
    }


RESOURCE_ACTIONS = (
    ("get", "", "index"),
    ("get", "/create", "create"),
    ("post", "", "store"),
    ("get", "/{id}", "show"),
    ("get", "/{id}/edit", "edit"),
    ("put", "/{id}", "update"),
    ("delete", "/{id}", "destroy"),
)
API_RESOURCE_ACTIONS = (
    ("get", "", "index"),
    ("post", "", "store"),
    ("get", "/{id}", "show"),
    ("put", "/{id}", "update"),
    ("delete", "/{id}", "destroy"),
)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _list_php_files(base: Path, rel: str) -> list[str]:
    target = base / rel
    if not target.is_dir():
        return []
    return sorted(p.relative_to(base).as_posix() for p in target.rglob("*.php") if p.is_file())


def inspect_packages(source_dir: Path) -> dict[str, Any]:
    composer = _read_json(source_dir / "composer.json") or {}
    composer_lock = _read_json(source_dir / "composer.lock") or {}
    package_json = _read_json(source_dir / "package.json") or {}

    locked_versions: dict[str, str] = {}
    for section in ("packages", "packages-dev"):
        for pkg in composer_lock.get(section, []):
            if isinstance(pkg, dict) and pkg.get("name"):
                locked_versions[pkg["name"]] = str(pkg.get("version", ""))

    php_require = composer.get("require", {}) if isinstance(composer.get("require"), dict) else {}
    php_dev = composer.get("require-dev", {}) if isinstance(composer.get("require-dev"), dict) else {}

    return {
        "composer": {
            "require": {
                name: {
                    "constraint": constraint,
                    "locked": locked_versions.get(name),
                }
                for name, constraint in sorted(php_require.items())
            },
            "require_dev": {
                name: {
                    "constraint": constraint,
                    "locked": locked_versions.get(name),
                }
                for name, constraint in sorted(php_dev.items())
            },
        },
        "npm": {
            "dependencies": dict(sorted((package_json.get("dependencies") or {}).items())),
            "devDependencies": dict(sorted((package_json.get("devDependencies") or {}).items())),
            "scripts": dict(sorted((package_json.get("scripts") or {}).items())),
        },
    }


def _join_uri(prefix: str, uri: str) -> str:
    parts = [p.strip("/") for p in (prefix, uri) if p and p.strip("/")]
    return "/" + "/".join(parts)


def _extract_ordered_mw_ops(chain: str) -> list[tuple[str, list[str]]]:
    """Extract ordered ('add'|'remove', tokens) middleware operations from a fluent Route chain."""
    events: list[tuple[int, str, list[str]]] = []
    for mw_m in re.finditer(r"(?:^|->|\:\:)middleware\s*\(", chain):
        p_open = mw_m.end() - 1
        p_end = _find_matching_bracket(chain, p_open, "(", ")")
        toks = _extract_mw_tokens(chain[p_open + 1 : p_end - 1])
        if toks:
            events.append((mw_m.start(), "add", toks))
    for wmw_m in re.finditer(r"->withoutMiddleware\s*\(", chain):
        p_open = wmw_m.end() - 1
        p_end = _find_matching_bracket(chain, p_open, "(", ")")
        toks = _extract_mw_tokens(chain[p_open + 1 : p_end - 1])
        if toks:
            events.append((wmw_m.start(), "remove", toks))
    events.sort(key=lambda e: e[0])
    return [(kind, toks) for _, kind, toks in events]


def _apply_mw_ops(base_mw: list[str], ops: list[tuple[str, list[str]]]) -> list[str]:
    """Apply add/remove middleware operations in exact source evaluation order."""
    out = list(base_mw)
    for kind, toks in ops:
        if kind == "add":
            for t in toks:
                if t not in out:
                    out.append(t)
        elif kind == "remove":
            rm_set = set(toks)
            out = [m for m in out if m not in rm_set]
    return out


def _strip_closure_bodies(stmt_ctx: str) -> str:
    """Replace {...} closure bodies in a Route statement with '{}' so outer fluent chains stay isolated."""
    out: list[str] = []
    i = 0
    n = len(stmt_ctx)
    in_q: str | None = None
    while i < n:
        ch = stmt_ctx[i]
        if in_q:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(stmt_ctx[i + 1])
                i += 2
                continue
            if ch == in_q:
                in_q = None
            i += 1
        elif ch in ("'", '"'):
            in_q = ch
            out.append(ch)
            i += 1
        elif ch == "{" and i > 0 and re.search(r"(?:static\s+)?function\s*\([^)]*\)(?:\s*use\s*\([^)]*\))?(?:\s*:\s*[\\?A-Za-z0-9_|&]+)?\s*$", stmt_ctx[max(0, i - 180) : i]):
            end_b = _find_matching_bracket(stmt_ctx, i, "{", "}")
            out.append("{}")
            i = end_b
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _extract_group_blocks(text: str) -> list[dict[str, Any]]:
    """Locate fluent Route::...->group(...) and legacy array Route::group([...], ...) blocks with sorted brace ranges."""
    blocks: list[dict[str, Any]] = []
    # 1. Fluent Route::prefix(...)->middleware(...)->controller(...)->name(...)->domain(...)->group(function () [use (...)] { ... })
    group_re = re.compile(
        r"Route::([^;{}]*?)->group\s*\(\s*(?:static\s+)?function\s*\([^)]*\)(?:\s*use\s*\([^)]*\))?(?:\s*:\s*[\\?A-Za-z0-9_|&]+)?\s*\{",
        re.DOTALL,
    )
    for m in group_re.finditer(text):
        chain = m.group(1)
        prefix_m = re.search(r"prefix\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", chain)
        prefix = prefix_m.group(1) if prefix_m else ""
        mw_ops = _extract_ordered_mw_ops(chain)
        middleware = [t for k, toks in mw_ops if k == "add" for t in toks]
        without_mw = [t for k, toks in mw_ops if k == "remove" for t in toks]
        ctrl_m = re.search(r"controller\s*\(\s*([A-Za-z0-9_\\]+)::class\s*\)", chain)
        ctrl_raw = ctrl_m.group(1).lstrip("\\") if ctrl_m else ""
        ctrl = ctrl_raw.split("\\")[-1] if ctrl_raw else ""
        as_m = re.search(r"name\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", chain)
        name_prefix = as_m.group(1) if as_m else ""
        dom_m = re.search(r"domain\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", chain)
        ns_m = re.search(r"namespace\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", chain)
        open_brace = m.end() - 1
        end_pos = _find_matching_bracket(text, open_brace, "{", "}")
        blocks.append(
            {
                "start": m.end(),
                "end": end_pos - 1,
                "prefix": prefix,
                "mw_ops": mw_ops,
                "middleware": middleware,
                "without_middleware": without_mw,
                "controller": ctrl,
                "controller_raw": ctrl_raw,
                "name_prefix": name_prefix,
                "domain": dom_m.group(1) if dom_m else "",
                "namespace": ns_m.group(1).strip("\\") if ns_m else "",
                "scope_bindings": ("scopeBindings(" in chain) and ("withoutScopedBindings(" not in chain),
                "without_scoped_bindings": "withoutScopedBindings(" in chain,
            }
        )

    # 2. Legacy Laravel 5-10 array syntax: Route::group(['prefix' => 'v1', ...], function () { ... }) or Route::group(array(...), ...)
    arr_group_re = re.compile(r"Route::group\s*\(\s*(?:\[|\barray\s*\()", re.DOTALL | re.IGNORECASE)
    for m in arr_group_re.finditer(text):
        arr_open = m.end() - 1
        is_paren = text[arr_open] == "("
        arr_end = _find_matching_bracket(text, arr_open, "(" if is_paren else "[", ")" if is_paren else "]")
        arr_body = text[arr_open + 1 : arr_end - 1]
        fn_m = re.match(r"\s*,\s*(?:static\s+)?function\s*\([^)]*\)(?:\s*use\s*\([^)]*\))?(?:\s*:\s*[\\?A-Za-z0-9_|&]+)?\s*\{", text[arr_end:], re.DOTALL)
        if not fn_m:
            continue
        open_brace = arr_end + fn_m.end() - 1
        end_pos = _find_matching_bracket(text, open_brace, "{", "}")
        pref_m = re.search(r"['\"]prefix['\"]\s*=>\s*['\"]([^'\"]+)['\"]", arr_body)
        as_m = re.search(r"['\"]as['\"]\s*=>\s*['\"]([^'\"]+)['\"]", arr_body)
        dom_m = re.search(r"['\"]domain['\"]\s*=>\s*['\"]([^'\"]+)['\"]", arr_body)
        ns_m = re.search(r"['\"]namespace['\"]\s*=>\s*['\"]([^'\"]+)['\"]", arr_body)
        mw_m = re.search(r"['\"]middleware['\"]\s*=>\s*(\[[^\]]+\]|array\s*\([^)]+\)|['\"][^'\"]+['\"])", arr_body, re.DOTALL | re.IGNORECASE)
        middleware = _extract_mw_tokens(mw_m.group(1)) if mw_m else []
        blocks.append(
            {
                "start": open_brace + 1,
                "end": end_pos - 1,
                "prefix": pref_m.group(1) if pref_m else "",
                "mw_ops": [("add", middleware)] if middleware else [],
                "middleware": middleware,
                "without_middleware": [],
                "controller": "",
                "controller_raw": "",
                "name_prefix": as_m.group(1) if as_m else "",
                "domain": dom_m.group(1) if dom_m else "",
                "namespace": ns_m.group(1).strip("\\") if ns_m else "",
                "scope_bindings": False,
                "without_scoped_bindings": False,
            }
        )
    blocks.sort(key=lambda b: b["start"])
    return blocks


def _find_route_statement_end(text: str, start_pos: int) -> int:
    """Find statement-terminating semicolon respecting nested closures {}, parens (), heredocs, and quotes."""
    p_depth = 0
    b_depth = 0
    s_depth = 0
    in_q: str | None = None
    i = start_pos
    n = len(text)
    while i < n:
        ch = text[i]
        if in_q:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_q:
                in_q = None
        else:
            if text.startswith("//", i) or (ch == "#" and not text.startswith("#[", i)):
                nl = text.find("\n", i)
                i = n if nl == -1 else nl + 1
                continue
            if text.startswith("/*", i):
                end = text.find("*/", i + 2)
                i = n if end == -1 else end + 2
                continue
            if text.startswith("<<<", i):
                h_end = _consume_heredoc(text, i)
                if h_end is not None:
                    i = h_end
                    continue
            if ch in ("'", '"'):
                in_q = ch
            elif ch == "(":
                p_depth += 1
            elif ch == ")":
                p_depth = max(0, p_depth - 1)
            elif ch == "{":
                b_depth += 1
            elif ch == "}":
                b_depth = max(0, b_depth - 1)
            elif ch == "[":
                s_depth += 1
            elif ch == "]":
                s_depth = max(0, s_depth - 1)
            elif ch == ";" and p_depth == 0 and b_depth == 0 and s_depth == 0:
                return i
        i += 1
    return n


def _detect_api_prefix(source_dir: Path) -> str:
    boot_app = source_dir / "bootstrap" / "app.php"
    if boot_app.is_file():
        btxt = _read_text(boot_app)
        m = re.search(r"apiPrefix\s*:\s*['\"]([^'\"]*)['\"]", btxt)
        if m:
            val = m.group(1).strip("/")
            return f"/{val}" if val else ""
    return "/api"


def _resolve_php_file_expr(expr: str, current_file: Path, source_dir: Path) -> Path | None:
    """Resolve `base_path('...')`, `__DIR__.'/...'`, or `'routes/...'` to an existing Path."""
    for m in (
        re.search(r"base_path\s*\(\s*['\"]([^'\"]+\.php)['\"]\s*\)", expr),
        re.search(r"['\"](routes/[^'\"]+\.php)['\"]", expr),
    ):
        if m:
            cand = (source_dir / m.group(1).lstrip("/")).resolve()
            if cand.is_file():
                return cand
    dm = re.search(r"__DIR__\s*\.\s*['\"]([^'\"]+\.php)['\"]", expr)
    if dm:
        cand = (current_file.parent / dm.group(1).lstrip("/")).resolve()
        if not cand.is_file():
            cand = (source_dir / dm.group(1).lstrip("./")).resolve()
        if cand.is_file():
            return cand
    return None


def _collect_route_files_and_wrappers(
    source_dir: Path,
) -> tuple[list[Path], dict[Path, list[dict[str, Any]]], dict[str, str]]:
    """Collect route files, cross-file wrapper attributes (prefix/mw/domain/ns), and global Route::pattern rules."""
    files: dict[Path, None] = {}
    wrappers_by_file: dict[Path, list[dict[str, Any]]] = {}
    global_patterns: dict[str, str] = {}

    routes_dir = source_dir / "routes"
    if routes_dir.is_dir():
        for p in sorted(routes_dir.rglob("*.php")):
            if p.is_file():
                files[p.resolve()] = None

    reg_files: list[Path] = [
        source_dir / "bootstrap" / "app.php",
        source_dir / "app" / "Providers" / "RouteServiceProvider.php",
        source_dir / "routes" / "web.php",
    ]
    for p_rel in _list_php_files(source_dir, "app"):
        if "ServiceProvider" in p_rel or p_rel.startswith("app/Modules/"):
            p_abs = source_dir / p_rel
            if p_abs not in reg_files:
                reg_files.append(p_abs)
    for p in list(files.keys()):
        if p not in reg_files:
            reg_files.append(p)

    visited_reg: set[Path] = set()
    idx = 0
    while idx < len(reg_files):
        reg = reg_files[idx]
        idx += 1
        if not reg.is_file():
            continue
        reg_res = reg.resolve()
        if reg_res in visited_reg:
            continue
        visited_reg.add(reg_res)
        reg_text = _strip_php_comments(_read_text(reg_res))

        for gm in re.finditer(r"Route::pattern\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", reg_text):
            global_patterns[gm.group(1)] = gm.group(2)

        # 1. Discover any referenced route PHP files
        for m in re.finditer(r"base_path\s*\(\s*['\"]([^'\"]+\.php)['\"]\s*\)", reg_text):
            cand = (source_dir / m.group(1).lstrip("/")).resolve()
            if cand.is_file():
                files[cand] = None
                reg_files.append(cand)
        for m in re.finditer(r"__DIR__\s*\.\s*['\"]([^'\"]+\.php)['\"]", reg_text):
            cand = (reg_res.parent / m.group(1).lstrip("/")).resolve()
            if not cand.is_file():
                cand = (source_dir / m.group(1).lstrip("./")).resolve()
            if cand.is_file():
                files[cand] = None
                reg_files.append(cand)
        for m in re.finditer(r"['\"](routes/[^'\"]+\.php)['\"]", reg_text):
            cand = (source_dir / m.group(1)).resolve()
            if cand.is_file():
                files[cand] = None
                reg_files.append(cand)

        # 2. Propagate fluent Route::...->group(base_path('...')) and legacy Route::group([...], base_path('...'))
        blocks = _extract_group_blocks(reg_text)
        for wm in re.finditer(r"Route::([^;{}]*?)->group\s*\(([^;{}]+?)\)\s*;", reg_text, re.DOTALL):
            arg_str = wm.group(2).strip()
            if arg_str.startswith("function"):
                continue
            target_f = _resolve_php_file_expr(arg_str, reg_res, source_dir)
            if not target_f:
                continue
            chain = wm.group(1)
            pref_m = re.search(r"prefix\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", chain)
            as_m = re.search(r"name\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", chain)
            dom_m = re.search(r"domain\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", chain)
            ns_m = re.search(r"namespace\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", chain)
            # Inherit any enclosing closure blocks around wm.start()
            enc_prefixes: list[str] = []
            enc_ops: list[tuple[str, list[str]]] = []
            enc_names: list[str] = []
            enc_dom = ""
            enc_ns = ""
            enc_sb = False
            for gb in blocks:
                if gb["start"] <= wm.start() <= gb["end"]:
                    if gb["prefix"]:
                        enc_prefixes.append(gb["prefix"])
                    enc_ops.extend(gb.get("mw_ops") or [])
                    if gb.get("name_prefix"):
                        enc_names.append(gb["name_prefix"])
                    if gb.get("domain"):
                        enc_dom = gb["domain"]
                    if gb.get("namespace"):
                        enc_ns = gb["namespace"]
                    if gb.get("scope_bindings"):
                        enc_sb = True
                    if gb.get("without_scoped_bindings"):
                        enc_sb = False
            if pref_m:
                enc_prefixes.append(pref_m.group(1))
            enc_ops.extend(_extract_ordered_mw_ops(chain))
            if as_m:
                enc_names.append(as_m.group(1))
            wrappers_by_file.setdefault(target_f, []).append(
                {
                    "prefix": "/".join(p.strip("/") for p in enc_prefixes if p.strip("/")),
                    "mw_ops": enc_ops,
                    "name_prefix": "".join(enc_names),
                    "domain": dom_m.group(1) if dom_m else enc_dom,
                    "namespace": ns_m.group(1).strip("\\") if ns_m else enc_ns,
                    "scope_bindings": (enc_sb or "scopeBindings(" in chain) and ("withoutScopedBindings(" not in chain),
                }
            )

        for lgm in re.finditer(r"Route::group\s*\(\s*(?:\[|\barray\s*\()", reg_text, re.IGNORECASE):
            a_open = lgm.end() - 1
            is_p = reg_text[a_open] == "("
            a_end = _find_matching_bracket(reg_text, a_open, "(" if is_p else "[", ")" if is_p else "]")
            tail_m = re.match(r"\s*,\s*([^;{}]+?)\s*\)\s*;", reg_text[a_end:], re.DOTALL)
            if not tail_m:
                continue
            target_f = _resolve_php_file_expr(tail_m.group(1), reg_res, source_dir)
            if not target_f:
                continue
            arr_body = reg_text[a_open + 1 : a_end - 1]
            pref_m = re.search(r"['\"]prefix['\"]\s*=>\s*['\"]([^'\"]+)['\"]", arr_body)
            as_m = re.search(r"['\"]as['\"]\s*=>\s*['\"]([^'\"]+)['\"]", arr_body)
            dom_m = re.search(r"['\"]domain['\"]\s*=>\s*['\"]([^'\"]+)['\"]", arr_body)
            ns_m = re.search(r"['\"]namespace['\"]\s*=>\s*['\"]([^'\"]+)['\"]", arr_body)
            mw_m = re.search(r"['\"]middleware['\"]\s*=>\s*(\[[^\]]+\]|array\s*\([^)]+\)|['\"][^'\"]+['\"])", arr_body, re.DOTALL | re.IGNORECASE)
            mws = _extract_mw_tokens(mw_m.group(1)) if mw_m else []
            wrappers_by_file.setdefault(target_f, []).append(
                {
                    "prefix": pref_m.group(1) if pref_m else "",
                    "mw_ops": [("add", mws)] if mws else [],
                    "name_prefix": as_m.group(1) if as_m else "",
                    "domain": dom_m.group(1) if dom_m else "",
                    "namespace": ns_m.group(1).strip("\\") if ns_m else "",
                    "scope_bindings": False,
                }
            )

        # 3. Propagate `require [once] ...` / `include [once] ...` inside group closures
        for req_m in re.finditer(r"\b(?:require|require_once|include|include_once)\s+([^;]+);", reg_text):
            target_f = _resolve_php_file_expr(req_m.group(1), reg_res, source_dir)
            if not target_f:
                continue
            enc_prefixes = []
            enc_ops = []
            enc_names = []
            enc_dom = ""
            enc_ns = ""
            enc_sb = False
            for gb in blocks:
                if gb["start"] <= req_m.start() <= gb["end"]:
                    if gb["prefix"]:
                        enc_prefixes.append(gb["prefix"])
                    enc_ops.extend(gb.get("mw_ops") or [])
                    if gb.get("name_prefix"):
                        enc_names.append(gb["name_prefix"])
                    if gb.get("domain"):
                        enc_dom = gb["domain"]
                    if gb.get("namespace"):
                        enc_ns = gb["namespace"]
                    if gb.get("scope_bindings"):
                        enc_sb = True
                    if gb.get("without_scoped_bindings"):
                        enc_sb = False
            if enc_prefixes or enc_ops or enc_names or enc_dom or enc_ns or enc_sb:
                wrappers_by_file.setdefault(target_f, []).append(
                    {
                        "prefix": "/".join(p.strip("/") for p in enc_prefixes if p.strip("/")),
                        "mw_ops": enc_ops,
                        "name_prefix": "".join(enc_names),
                        "domain": enc_dom,
                        "namespace": enc_ns,
                        "scope_bindings": enc_sb,
                    }
                )

    return sorted(files.keys()), wrappers_by_file, global_patterns


def _collect_route_files(source_dir: Path) -> list[Path]:
    """Collect route PHP files recursively under routes/ plus custom route files registered in bootstrap/providers."""
    files, _, _ = _collect_route_files_and_wrappers(source_dir)
    return files


def _resolve_controller_entry(
    controller_actions: dict[str, Any],
    ctrl_name: str,
    ctrl_fqcn: str | None = None,
) -> dict[str, Any]:
    if ctrl_fqcn:
        base_fqcn = ctrl_fqcn.split("@")[0]
        if base_fqcn in controller_actions:
            return controller_actions[base_fqcn]
        for meta in controller_actions.values():
            if isinstance(meta, dict) and meta.get("controller_fqcn") == base_fqcn:
                return meta
    if ctrl_name in controller_actions:
        return controller_actions[ctrl_name]
    matches = [
        meta for meta in controller_actions.values()
        if isinstance(meta, dict) and str(meta.get("controller_fqcn") or "").split("\\")[-1] == ctrl_name
    ]
    return matches[0] if len(matches) == 1 else {}


def _merge_controller_middleware_for_route(
    active_mw: list[str],
    controller_hint: str | None,
    controller_actions: dict[str, Any] | None,
    controller_fqcn_hint: str | None = None,
) -> list[str]:
    if not controller_hint or not controller_actions:
        return active_mw
    ctrl_name, _, action_name = controller_hint.partition("@")
    ctrl_meta = _resolve_controller_entry(controller_actions, ctrl_name, controller_fqcn_hint)
    if not action_name and ctrl_meta.get("is_invokable"):
        action_name = "__invoke"
    merged = list(active_mw)
    for rule in ctrl_meta.get("constructor_middleware") or []:
        only = rule.get("only") or []
        exc = rule.get("except") or []
        if only and (not action_name or action_name not in only):
            continue
        if exc and action_name and action_name in exc:
            continue
        for m in (rule.get("middleware") or []):
            ms = str(m)
            if ms not in merged:
                merged.append(ms)
    return merged


_IRREGULAR_SINGULARS: dict[str, str] = {
    "people": "person",
    "children": "child",
    "media": "media",
    "men": "man",
    "women": "woman",
    "mice": "mouse",
    "geese": "goose",
    "teeth": "tooth",
    "feet": "foot",
    "statuses": "status",
    "addresses": "address",
    "aliases": "alias",
    "quizzes": "quiz",
}
_IRREGULAR_PLURALS: dict[str, str] = {v: k for k, v in _IRREGULAR_SINGULARS.items()}


def _singularize_segment(seg: str) -> str:
    low = seg.lower()
    if low in _IRREGULAR_SINGULARS:
        return _IRREGULAR_SINGULARS[low]
    if low.endswith("ies") and len(seg) > 3:
        return seg[:-3] + "y"
    if re.search(r"(?:ss|sh|ch|x|z)es$", low) and len(seg) > 4:
        return seg[:-2]
    if low.endswith("s") and not low.endswith("ss") and len(seg) > 1:
        return seg[:-1]
    return seg


def inspect_routes_static(
    source_dir: Path,
    controller_actions: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    routes_dir = source_dir / "routes"
    route_files, wrappers_by_file, global_patterns = _collect_route_files_and_wrappers(source_dir)
    if not route_files:
        return []

    route_match_re = re.compile(
        r"Route::match\s*\(\s*(?:\[([^\]]+)\]|array\s*\(([^)]+)\))\s*,\s*['\"]([^'\"]+)['\"]",
        re.IGNORECASE | re.DOTALL,
    )
    route_view_re = re.compile(
        r"Route::view\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]",
        re.IGNORECASE,
    )
    route_redirect_re = re.compile(
        r"Route::(redirect|permanentRedirect)\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"](?:\s*,\s*(\d+))?",
        re.IGNORECASE,
    )
    route_fallback_re = re.compile(r"Route::fallback\s*\(", re.IGNORECASE)
    route_resources_re = re.compile(r"Route::(resources|apiResources)\s*\(\s*(?:\[|array\s*\()", re.IGNORECASE)

    api_prefix = _detect_api_prefix(source_dir)
    route_singleton_re = re.compile(
        r"Route::(singleton|apiSingleton)\s*\(\s*['\"]([^'\"]+)['\"]",
        re.IGNORECASE,
    )
    route_fluent_verb_re = re.compile(
        r"Route::(?:middleware|name|prefix|where|domain|withoutMiddleware|controller|scopeBindings|withoutScopedBindings)\s*\([^;{}]*?->(get|post|put|patch|delete|options|any|resource|apiResource|singleton|apiSingleton)\s*\(\s*['\"]([^'\"]+)['\"]",
        re.IGNORECASE | re.DOTALL,
    )
    route_fluent_view_re = re.compile(
        r"Route::(?:middleware|name|prefix|where|domain|withoutMiddleware|controller)\s*\([^;{}]*?->view\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]",
        re.IGNORECASE | re.DOTALL,
    )
    route_fluent_redirect_re = re.compile(
        r"Route::(?:middleware|name|prefix|where|domain|withoutMiddleware)\s*\([^;{}]*?->(redirect|permanentRedirect)\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"](?:\s*,\s*(\d+))?",
        re.IGNORECASE | re.DOTALL,
    )

    discovered: list[dict[str, Any]] = []
    for route_file in route_files:
        text = _strip_php_comments(_read_text(route_file))
        try:
            rel = route_file.relative_to(source_dir.resolve()).as_posix()
        except ValueError:
            rel = route_file.name
        if route_file.name in ("console.php", "channels.php"):
            continue
        is_api = (
            route_file.name == "api.php"
            or route_file.name.startswith("api_")
            or route_file.name.startswith("api-")
            or (routes_dir.is_dir() and "api" in rel.split("/"))
        )
        base_prefix = api_prefix if is_api else ""
        use_aliases = _extract_php_use_aliases(text)
        groups = _extract_group_blocks(text)
        file_wrappers = wrappers_by_file.get(route_file.resolve()) or []
        file_patterns = dict(global_patterns)
        for gm in re.finditer(r"Route::pattern\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", text):
            file_patterns[gm.group(1)] = gm.group(2)

        call_items: list[tuple[int, int, str, str, str | None, dict[str, Any]]] = []
        seen_method_spans: set[tuple[int, str]] = set()
        for match in ROUTE_CALL_RE.finditer(text):
            m_method, raw_uri = match.groups()
            if m_method.lower() == "match":
                continue
            seen_method_spans.add((match.start(), raw_uri))
            call_items.append((match.start(), match.end(), m_method.lower(), raw_uri, None, {}))
        for fm_v in route_fluent_verb_re.finditer(text):
            v_pos = fm_v.start(1) - 2
            if (v_pos, fm_v.group(2)) in seen_method_spans or any(abs(s - fm_v.start()) < 4 for s, _ in seen_method_spans):
                continue
            call_items.append((v_pos, fm_v.end(), fm_v.group(1).lower(), fm_v.group(2), None, {}))
        for sm in route_singleton_re.finditer(text):
            call_items.append((sm.start(), sm.end(), sm.group(1).lower(), sm.group(2), None, {}))
        for mm in route_match_re.finditer(text):
            verbs_str = mm.group(1) or mm.group(2) or ""
            verbs = [v.lower() for v in re.findall(r"['\"]([a-zA-Z]+)['\"]", verbs_str)]
            for v in verbs or ["get"]:
                call_items.append((mm.start(), mm.end(), v, mm.group(3), None, {}))
        for vm in route_view_re.finditer(text):
            call_items.append((vm.start(), vm.end(), "get", vm.group(1), vm.group(2), {}))
        for fvm in route_fluent_view_re.finditer(text):
            call_items.append((fvm.start(1) - 8, fvm.end(), "get", fvm.group(1), fvm.group(2), {}))
        for rm in route_redirect_re.finditer(text):
            r_kind, r_from, r_to, r_code = rm.groups()
            sc = 301 if r_kind.lower() == "permanentredirect" else int(r_code or 302)
            call_items.append((rm.start(), rm.end(), "any", r_from, None, {"route_kind": "redirect", "redirect_to": r_to, "status_code": sc, "methods": ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]}))
        for frm in route_fluent_redirect_re.finditer(text):
            r_kind, r_from, r_to, r_code = frm.groups()
            sc = 301 if r_kind.lower() == "permanentredirect" else int(r_code or 302)
            call_items.append((frm.start(1) - 2, frm.end(), "any", r_from, None, {"route_kind": "redirect", "redirect_to": r_to, "status_code": sc, "methods": ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]}))
        for fm in route_fallback_re.finditer(text):
            call_items.append((fm.start(), fm.end(), "any", "/{fallback}", None, {"route_kind": "fallback"}))
        for rms in route_resources_re.finditer(text):
            r_kind = "apiresource" if rms.group(1).lower() == "apiresources" else "resource"
            b_open = rms.end() - 1
            is_p = text[b_open] == "("
            b_end = _find_matching_bracket(text, b_open, "(" if is_p else "[", ")" if is_p else "]")
            for pair_m in re.finditer(r"['\"]([^'\"]+)['\"]\s*=>\s*([A-Za-z0-9_\\]+)::class", text[b_open + 1 : b_end - 1]):
                raw_c = pair_m.group(2).lstrip("\\")
                call_items.append((rms.start(), b_end, r_kind, pair_m.group(1), None, {"batch_controller": raw_c.split("\\")[-1], "batch_controller_raw": raw_c}))
        call_items.sort(key=lambda x: x[0])

        for pos, end_pos, method_l, raw_uri, static_view, extra_meta in call_items:
            wrapper_list = file_wrappers if file_wrappers else [{}]
            for wr in wrapper_list:
                active_prefixes: list[str] = []
                wr_prefix = str(wr.get("prefix") or "").strip("/")
                group_prefixes = [g["prefix"].strip("/") for g in groups if g["start"] <= pos <= g["end"] and g["prefix"].strip("/")]
                raw_uri_clean = raw_uri.strip("/")
                if base_prefix:
                    bp_clean = base_prefix.strip("/")
                    already_prefixed = (
                        bool(wr_prefix and (wr_prefix == bp_clean or wr_prefix.startswith(bp_clean + "/")))
                        or (bool(group_prefixes) and (group_prefixes[0] == bp_clean or group_prefixes[0].startswith(bp_clean + "/")))
                        or (not wr_prefix and not group_prefixes and (raw_uri_clean == bp_clean or raw_uri_clean.startswith(bp_clean + "/")))
                    )
                    if not already_prefixed:
                        active_prefixes.append(base_prefix)
                if wr_prefix:
                    active_prefixes.append(wr_prefix)

                active_mw: list[str] = ["api"] if is_api else ([] if route_file.name == "webhooks.php" else ["web"])
                if wr.get("mw_ops"):
                    active_mw = _apply_mw_ops(active_mw, wr["mw_ops"])

                group_ctrl = ""
                group_ctrl_raw = ""
                name_prefixes: list[str] = [wr["name_prefix"]] if wr.get("name_prefix") else []
                domain_val = str(wr.get("domain") or "")
                ns_parts: list[str] = [str(wr["namespace"])] if wr.get("namespace") else []
                scope_bindings = bool(wr.get("scope_bindings"))

                for g in groups:
                    if g["start"] <= pos <= g["end"]:
                        if g["prefix"]:
                            active_prefixes.append(g["prefix"])
                        active_mw = _apply_mw_ops(active_mw, g.get("mw_ops") or [("add", g.get("middleware") or [])])
                        if g.get("controller"):
                            group_ctrl = g["controller"]
                            group_ctrl_raw = g.get("controller_raw") or g["controller"]
                        if g.get("name_prefix"):
                            name_prefixes.append(g["name_prefix"])
                        if g.get("domain"):
                            domain_val = g["domain"]
                        if g.get("namespace"):
                            ns_parts.append(g["namespace"])
                        if g.get("scope_bindings"):
                            scope_bindings = True
                        if g.get("without_scoped_bindings"):
                            scope_bindings = False

                full_prefix = "/".join(p.strip("/") for p in active_prefixes if p.strip("/"))
                if text[pos:].lstrip().startswith("Route::"):
                    stmt_start_prefix = ""
                else:
                    stmt_start_prefix = text[max(0, pos - 400) : pos]
                    last_delim = max(
                        stmt_start_prefix.rfind(";"),
                        stmt_start_prefix.rfind("{"),
                        stmt_start_prefix.rfind("}"),
                    )
                    if last_delim != -1:
                        stmt_start_prefix = stmt_start_prefix[last_delim + 1 :]
                    last_route = stmt_start_prefix.rfind("Route::")
                    if last_route != -1:
                        stmt_start_prefix = stmt_start_prefix[last_route:]
                stmt_end = _find_route_statement_end(text, end_pos)
                stmt_tail = text[end_pos:stmt_end]
                full_stmt_ctx = stmt_start_prefix + text[pos:stmt_end]
                outer_stmt_ctx = _strip_closure_bodies(full_stmt_ctx)

                # Extract statement-level controller() if fluent `Route::controller(X::class)->get(...)`
                stmt_ctrl_m = re.search(r"(?:Route::|->)controller\s*\(\s*([A-Za-z0-9_\\]+)::class\s*\)", outer_stmt_ctx)
                stmt_ctrl_raw = stmt_ctrl_m.group(1).lstrip("\\") if stmt_ctrl_m else group_ctrl_raw
                stmt_ctrl = stmt_ctrl_raw.split("\\")[-1] if stmt_ctrl_raw else group_ctrl

                active_mw = _apply_mw_ops(active_mw, _extract_ordered_mw_ops(outer_stmt_ctx))

                route_name_m = re.search(r"->name\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", outer_stmt_ctx)
                route_name = ("".join(name_prefixes) + route_name_m.group(1)) if route_name_m else None

                stmt_dom_m = re.search(r"->domain\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", outer_stmt_ctx)
                if stmt_dom_m:
                    domain_val = stmt_dom_m.group(1)
                if "->scopeBindings(" in outer_stmt_ctx:
                    scope_bindings = True
                if "->withoutScopedBindings(" in outer_stmt_ctx:
                    scope_bindings = False
                with_trashed = "->withTrashed(" in outer_stmt_ctx

                where_constraints: dict[str, str] = dict(file_patterns)
                for wm in re.finditer(r"->where\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", outer_stmt_ctx):
                    where_constraints[wm.group(1)] = wm.group(2)
                for wm_arr in re.finditer(r"->where\s*\(\s*\[([^\]]+)\]\s*\)", outer_stmt_ctx, re.DOTALL):
                    for kp, vp in re.findall(r"['\"]([^'\"]+)['\"]\s*=>\s*['\"]([^'\"]+)['\"]", wm_arr.group(1)):
                        where_constraints[kp] = vp
                for wm_n in re.finditer(r"->whereNumber\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", outer_stmt_ctx):
                    where_constraints[wm_n.group(1)] = "[0-9]+"
                for wm_u in re.finditer(r"->whereUuid\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", outer_stmt_ctx):
                    where_constraints[wm_u.group(1)] = "uuid"
                for wm_ul in re.finditer(r"->whereUlid\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", outer_stmt_ctx):
                    where_constraints[wm_ul.group(1)] = "ulid"
                for wm_a in re.finditer(r"->whereAlpha\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", outer_stmt_ctx):
                    where_constraints[wm_a.group(1)] = "[a-zA-Z]+"
                for wm_an in re.finditer(r"->whereAlphaNumeric\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", outer_stmt_ctx):
                    where_constraints[wm_an.group(1)] = "[a-zA-Z0-9]+"

                stmt_tail_outer = _strip_closure_bodies(stmt_tail)
                controller_hint: str | None = None
                controller_raw_cls: str | None = None
                # Support Laravel 5-7 array action syntax: ['as' => ..., 'middleware' => ..., 'uses' => ...]
                arr_act_m = re.match(r"^\s*,\s*(?:\[|\barray\s*\()", stmt_tail_outer, re.IGNORECASE)
                if arr_act_m:
                    arr_open_p = arr_act_m.end() - 1
                    is_ap = stmt_tail_outer[arr_open_p] == "("
                    arr_end_p = _find_matching_bracket(stmt_tail_outer, arr_open_p, "(" if is_ap else "[", ")" if is_ap else "]")
                    arr_act_inner = stmt_tail_outer[arr_open_p + 1 : arr_end_p - 1]
                    if re.search(r"['\"](?:uses|as|middleware)['\"]\s*=>", arr_act_inner):
                        act_as_m = re.search(r"['\"]as['\"]\s*=>\s*['\"]([^'\"]+)['\"]", arr_act_inner)
                        if act_as_m and not route_name:
                            route_name = "".join(name_prefixes) + act_as_m.group(1)
                        act_mw_m = re.search(r"['\"]middleware['\"]\s*=>\s*(\[[^\]]+\]|array\s*\([^)]+\)|['\"][^'\"]+['\"])", arr_act_inner, re.DOTALL | re.IGNORECASE)
                        if act_mw_m:
                            active_mw = _apply_mw_ops(active_mw, [("add", _extract_mw_tokens(act_mw_m.group(1)))])
                        uses_str_m = re.search(r"['\"]uses['\"]\s*=>\s*['\"]([A-Za-z0-9_\\]+@[a-zA-Z0-9_]+)['\"]", arr_act_inner)
                        uses_arr_m = re.search(r"['\"]uses['\"]\s*=>\s*\[\s*([A-Za-z0-9_\\]+)::class\s*,\s*['\"]([a-zA-Z0-9_]+)['\"]\s*\]", arr_act_inner)
                        if uses_str_m:
                            c_cls, _, c_act = uses_str_m.group(1).lstrip("\\").partition("@")
                            controller_raw_cls = c_cls
                            controller_hint = f"{c_cls.split(chr(92))[-1]}@{c_act}"
                        elif uses_arr_m:
                            controller_raw_cls = uses_arr_m.group(1).lstrip("\\")
                            controller_hint = f"{controller_raw_cls.split(chr(92))[-1]}@{uses_arr_m.group(2)}"

                cm_arr = re.search(r"\[\s*([A-Za-z0-9_\\]+)::class\s*,\s*['\"]([a-zA-Z0-9_]+)['\"]\s*\]", stmt_tail_outer)
                cm_str = re.search(r"['\"]([A-Za-z0-9_\\]+@[a-zA-Z0-9_]+)['\"]", stmt_tail_outer)
                cm_res = re.search(r",\s*([A-Za-z0-9_\\]+)::class(?:\s*,|\s*\))", stmt_tail_outer)
                cm_res_str = re.search(r"^\s*,\s*['\"]([A-Za-z0-9_\\]+Controller)['\"](?:\s*,|\s*\))", stmt_tail_outer) if method_l in ("resource", "apiresource", "singleton", "apisingleton") else None
                cm_group_act = re.search(r"^\s*,\s*['\"]([a-zA-Z0-9_]+)['\"]\s*\)", stmt_tail_outer) if stmt_ctrl else None
                if controller_hint:
                    pass
                elif cm_arr:
                    controller_raw_cls = cm_arr.group(1).lstrip("\\")
                    controller_hint = f"{controller_raw_cls.split(chr(92))[-1]}@{cm_arr.group(2)}"
                elif cm_str:
                    raw_s = cm_str.group(1).lstrip("\\")
                    c_cls, _, c_act = raw_s.partition("@")
                    controller_raw_cls = c_cls
                    controller_hint = f"{c_cls.split(chr(92))[-1]}@{c_act}"
                elif cm_res:
                    controller_raw_cls = cm_res.group(1).lstrip("\\")
                    controller_hint = controller_raw_cls.split("\\")[-1]
                elif cm_res_str:
                    controller_raw_cls = cm_res_str.group(1).lstrip("\\")
                    controller_hint = controller_raw_cls.split("\\")[-1]
                elif cm_group_act and stmt_ctrl:
                    controller_raw_cls = stmt_ctrl_raw
                    controller_hint = f"{stmt_ctrl}@{cm_group_act.group(1)}"
                elif extra_meta.get("batch_controller"):
                    controller_raw_cls = str(extra_meta.get("batch_controller_raw") or extra_meta["batch_controller"])
                    controller_hint = str(extra_meta["batch_controller"])

                controller_fqcn_base: str | None = None
                if controller_raw_cls:
                    if controller_raw_cls in use_aliases:
                        controller_fqcn_base = use_aliases[controller_raw_cls]
                    elif "\\" in controller_raw_cls:
                        first_seg = controller_raw_cls.split("\\", 1)[0]
                        if first_seg in use_aliases:
                            controller_fqcn_base = use_aliases[first_seg] + "\\" + controller_raw_cls.split("\\", 1)[1]
                        elif ns_parts:
                            ns_joined = "\\".join(ns_parts)
                            controller_fqcn_base = f"{ns_joined}\\{controller_raw_cls}" if not controller_raw_cls.startswith(ns_joined) else controller_raw_cls
                        else:
                            controller_fqcn_base = controller_raw_cls
                    elif ns_parts:
                        controller_fqcn_base = "\\".join(ns_parts) + "\\" + controller_raw_cls
                    else:
                        controller_fqcn_base = controller_raw_cls

                view_hint = static_view
                if not view_hint:
                    vh_m = re.search(r"\bview\s*\(\s*['\"]([^'\"]+)['\"]", stmt_tail)
                    if vh_m:
                        view_hint = vh_m.group(1)
                inertia_m = re.search(r"(?:Inertia::render|inertia)\s*\(\s*['\"]([^'\"]+)['\"]", stmt_tail)
                inertia_hint = inertia_m.group(1) if inertia_m else None

                if method_l in ("resource", "apiresource", "singleton", "apisingleton"):
                    if method_l in ("singleton", "apisingleton"):
                        actions = (("get", "", "show"), ("get", "/edit", "edit"), ("put", "", "update"))
                        if "->creatable(" in outer_stmt_ctx:
                            actions = (("get", "/create", "create"), ("post", "", "store"), *actions)
                        if "->destroyable(" in outer_stmt_ctx:
                            actions = (*actions, ("delete", "", "destroy"))
                    else:
                        actions = API_RESOURCE_ACTIONS if method_l == "apiresource" else RESOURCE_ACTIONS
                    only_m = re.search(r"->only\s*\(\s*(\[[^\]]+\]|array\s*\([^)]+\)|['\"][^'\"]+['\"])\s*\)", outer_stmt_ctx, re.DOTALL | re.IGNORECASE)
                    exc_m = re.search(r"->except\s*\(\s*(\[[^\]]+\]|array\s*\([^)]+\)|['\"][^'\"]+['\"])\s*\)", outer_stmt_ctx, re.DOTALL | re.IGNORECASE)
                    only_actions = set(re.findall(r"['\"]([^'\"]+)['\"]", only_m.group(1))) if only_m else set()
                    except_actions = set(re.findall(r"['\"]([^'\"]+)['\"]", exc_m.group(1))) if exc_m else set()

                    # Resource ->parameters([...]) / ->parameter(res, param) / ->names(...) / ->shallow()
                    param_overrides: dict[str, str] = {}
                    params_m = re.search(r"->parameters\s*\(\s*(?:\[([^\]]+)\]|array\s*\(([^)]+)\))\s*\)", outer_stmt_ctx, re.DOTALL | re.IGNORECASE)
                    if params_m:
                        for pk, pv in re.findall(r"['\"]([^'\"]+)['\"]\s*=>\s*['\"]([^'\"]+)['\"]", params_m.group(1) or params_m.group(2) or ""):
                            param_overrides[pk] = pv
                    for pm_single in re.finditer(r"->parameter\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", outer_stmt_ctx):
                        param_overrides[pm_single.group(1)] = pm_single.group(2)

                    custom_names: dict[str, str] = {}
                    names_prefix_override: str | None = None
                    names_arr_m = re.search(r"->names\s*\(\s*(?:\[([^\]]+)\]|array\s*\(([^)]+)\))\s*\)", outer_stmt_ctx, re.DOTALL | re.IGNORECASE)
                    if names_arr_m:
                        for nk, nv in re.findall(r"['\"]([^'\"]+)['\"]\s*=>\s*['\"]([^'\"]+)['\"]", names_arr_m.group(1) or names_arr_m.group(2) or ""):
                            custom_names[nk] = nv
                    else:
                        names_str_m = re.search(r"->names\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", outer_stmt_ctx)
                        if names_str_m:
                            names_prefix_override = names_str_m.group(1)
                    is_shallow = "->shallow(" in outer_stmt_ctx

                    raw_segs = [s.strip() for s in raw_uri.split(".") if s.strip()]
                    leaf_seg = raw_segs[-1] if raw_segs else raw_uri
                    leaf_param = param_overrides.get(leaf_seg, "id")
                    if len(raw_segs) > 1:
                        nested_parts: list[str] = []
                        for seg_i, seg in enumerate(raw_segs):
                            nested_parts.append(seg)
                            if seg_i < len(raw_segs) - 1:
                                param_n = param_overrides.get(seg, _singularize_segment(seg))
                                nested_parts.append(f"{{{param_n}}}")
                        base_uri = _join_uri(full_prefix, "/".join(nested_parts))
                        shallow_uri = _join_uri(full_prefix, leaf_seg)
                    else:
                        base_uri = _join_uri(full_prefix, raw_uri)
                        shallow_uri = base_uri

                    for http_m, suffix, action_name in actions:
                        if only_actions and action_name not in only_actions:
                            continue
                        if action_name in except_actions:
                            continue
                        act_suffix = suffix.replace("{id}", f"{{{leaf_param}}}")
                        use_base = shallow_uri if (is_shallow and len(raw_segs) > 1 and action_name in ("show", "edit", "update", "destroy")) else base_uri
                        c_hint = f"{controller_hint.split('@')[0]}@{action_name}" if controller_hint else None
                        c_fqcn_hint = f"{controller_fqcn_base}@{action_name}" if controller_fqcn_base else None
                        merged_mw = _merge_controller_middleware_for_route(active_mw, c_hint, controller_actions, c_fqcn_hint)
                        entry: dict[str, Any] = {
                            "file": rel,
                            "method": http_m,
                            "uri": f"{use_base}{act_suffix}",
                            "action": action_name,
                            "middleware": sorted(set(merged_mw)),
                        }
                        if http_m == "put":
                            entry["methods"] = ["put", "patch"]
                        if c_hint:
                            entry["controller"] = c_hint
                        if c_fqcn_hint:
                            entry["controller_fqcn"] = c_fqcn_hint
                        if action_name in custom_names:
                            entry["name"] = "".join(name_prefixes) + custom_names[action_name]
                        elif names_prefix_override:
                            entry["name"] = "".join(name_prefixes) + f"{names_prefix_override}.{action_name}"
                        elif route_name:
                            entry["name"] = f"{route_name}.{action_name}"
                        if domain_val:
                            entry["domain"] = domain_val
                        if scope_bindings:
                            entry["scope_bindings"] = True
                        if with_trashed and action_name in ("show", "edit", "update", "destroy"):
                            entry["with_trashed"] = True
                        discovered.append(entry)
                else:
                    full_uri = _join_uri(full_prefix, raw_uri)
                    c_fqcn_hint = None
                    if controller_fqcn_base and controller_hint:
                        _, _, act = controller_hint.partition("@")
                        c_fqcn_hint = f"{controller_fqcn_base}@{act}" if act else controller_fqcn_base
                    merged_mw = _merge_controller_middleware_for_route(active_mw, controller_hint, controller_actions, c_fqcn_hint)
                    rk_bindings = {pm.group(1): pm.group(2) for pm in re.finditer(r"\{([a-zA-Z0-9_]+)\??:([a-zA-Z0-9_]+)\}", full_uri)}
                    entry = {
                        "file": rel,
                        "method": method_l,
                        "uri": full_uri,
                        "middleware": sorted(set(merged_mw)),
                    }
                    if controller_hint:
                        entry["controller"] = controller_hint
                    if c_fqcn_hint:
                        entry["controller_fqcn"] = c_fqcn_hint
                    if route_name:
                        entry["name"] = route_name
                    if domain_val:
                        entry["domain"] = domain_val
                    if scope_bindings:
                        entry["scope_bindings"] = True
                    if with_trashed:
                        entry["with_trashed"] = True
                    if rk_bindings:
                        entry["route_key_bindings"] = rk_bindings
                    uri_params = set(re.findall(r"\{([a-zA-Z0-9_]+)\??(?::[^}]+)?\}", full_uri))
                    scoped_where = {k: v for k, v in where_constraints.items() if k in uri_params}
                    if scoped_where:
                        entry["where"] = scoped_where
                    if view_hint:
                        entry["view"] = view_hint
                    if inertia_hint:
                        entry["inertia_component"] = inertia_hint
                    if extra_meta.get("route_kind"):
                        entry["route_kind"] = extra_meta["route_kind"]
                    if extra_meta.get("methods"):
                        entry["methods"] = list(extra_meta["methods"])
                    if extra_meta.get("redirect_to") is not None:
                        entry["redirect_to"] = extra_meta["redirect_to"]
                    if extra_meta.get("status_code") is not None:
                        entry["status_code"] = extra_meta["status_code"]
                    discovered.append(entry)
    return discovered


def _sanitized_artisan_env() -> dict[str, str]:
    """Build strictly allowlisted environment for isolated read-only PHP Artisan inspection without secret leakage."""
    env: dict[str, str] = {}
    for k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TMP", "TEMP", "COMPOSER_HOME"):
        if k in os.environ:
            env[k] = os.environ[k]
    env.update(
        {
            "APP_ENV": "testing",
            "APP_DEBUG": "false",
            "DB_CONNECTION": "sqlite",
            "DB_DATABASE": ":memory:",
            "MAIL_MAILER": "array",
            "QUEUE_CONNECTION": "sync",
            "CACHE_STORE": "array",
        }
    )
    return env


def _inspect_routes_artisan(source_dir: Path) -> list[dict[str, Any]] | None:
    if not (source_dir / "artisan").is_file() or not (source_dir / "vendor").is_dir():
        return None
    php_exe = shutil.which("php")
    if not php_exe:
        return None
    proc = subprocess.run(
        [php_exe, "artisan", "route:list", "--json"],
        cwd=str(source_dir),
        env=_sanitized_artisan_env(),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        return None
    try:
        rows = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(rows, list):
        return None

    normalized: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_methods = [m.lower() for m in str(row.get("method", "GET")).split("|") if m.strip() and m.upper() != "HEAD"]
        if not raw_methods:
            raw_methods = ["get"]
        method = raw_methods[0]
        uri = "/" + str(row.get("uri", "")).lstrip("/")
        entry: dict[str, Any] = {
            "file": "artisan:route:list",
            "method": method,
            "methods": raw_methods,
            "uri": uri,
            "name": row.get("name"),
            "action": row.get("action"),
            "middleware": row.get("middleware", []),
        }
        normalized.append(entry)
    return normalized


def _merge_static_metadata_into_artisan(
    artisan_routes: list[dict[str, Any]],
    static_routes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Preserve static route metadata (where, view, inertia, bindings, redirect, domain, controller) on live Artisan routes."""
    by_method_uri: dict[tuple[str, str], dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    for sr in static_routes:
        s_uri = "/" + str(sr.get("uri") or "").lstrip("/")
        s_methods = sr.get("methods") or [sr.get("method") or "get"]
        for sm in s_methods:
            by_method_uri[(str(sm).lower(), s_uri)] = sr
        if sr.get("name"):
            by_name[str(sr["name"])] = sr

    merged_out: list[dict[str, Any]] = []
    meta_keys = (
        "where",
        "view",
        "inertia_component",
        "route_key_bindings",
        "redirect_to",
        "status_code",
        "route_kind",
        "domain",
        "scope_bindings",
        "with_trashed",
        "controller",
        "controller_fqcn",
    )
    for ar in artisan_routes:
        row = dict(ar)
        a_uri = "/" + str(row.get("uri") or "").lstrip("/")
        a_methods = [str(m).lower() for m in (row.get("methods") or [row.get("method") or "get"])]
        match_sr = None
        for am in a_methods:
            if (am, a_uri) in by_method_uri:
                match_sr = by_method_uri[(am, a_uri)]
                break
        if match_sr is None and row.get("name") and str(row["name"]) in by_name:
            match_sr = by_name[str(row["name"])]
        if match_sr:
            for k in meta_keys:
                if k in match_sr and k not in row:
                    row[k] = match_sr[k]
            if match_sr.get("file"):
                row["source_file"] = match_sr["file"]
        merged_out.append(row)
    return merged_out


def inspect_routes(
    source_dir: Path,
    run_artisan: bool = False,
    controller_actions: dict[str, Any] | None = None,
    static_routes: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    if run_artisan:
        artisan_routes = _inspect_routes_artisan(source_dir)
        if artisan_routes is not None:
            st = static_routes if static_routes is not None else inspect_routes_static(source_dir, controller_actions=controller_actions)
            return _merge_static_metadata_into_artisan(artisan_routes, st), "artisan"
    st = static_routes if static_routes is not None else inspect_routes_static(source_dir, controller_actions=controller_actions)
    return st, "static"


def _extract_php_string_list(text: str, prop_name: str) -> list[str]:
    clean = _strip_php_comments(text)
    m = re.search(rf"\${re.escape(prop_name)}\s*=\s*(?:\[|\barray\s*\()", clean)
    if not m:
        return []
    is_paren = clean[m.end() - 1] == "("
    end_p = _find_matching_bracket(clean, m.end() - 1, "(" if is_paren else "[", ")" if is_paren else "]")
    inner = clean[m.end() : end_p - 1]
    return re.findall(r"['\"]([^'\"]+)['\"]", inner)


def _extract_return_array_top_keys(body: str) -> tuple[list[str], list[str]]:
    """Extract top-level keys and nested keys from the `return [...]` or `return array(...)` inside a method body."""
    clean = _strip_php_comments(body)
    ret_m = re.search(r"\breturn\s*(?:\[|\barray\s*\()", clean, re.IGNORECASE)
    if not ret_m:
        # Fallback for array_merge(parent::toArray($request), [...])
        am_m = re.search(r"array_merge\s*\(", clean)
        if not am_m:
            return [], []
        am_end = _find_matching_bracket(clean, am_m.end() - 1, "(", ")")
        args = _split_top_level_args(clean[am_m.end() : am_end - 1])
        top_keys: list[str] = []
        nested_keys: list[str] = []
        for a in args:
            inner = _unwrap_php_array_literal(a)
            if inner is not None:
                tk, nk = _extract_keys_from_assoc_inner(inner)
                top_keys.extend(tk)
                nested_keys.extend(nk)
        return sorted(set(top_keys)), sorted(set(nested_keys))

    open_ch = clean[ret_m.end() - 1]
    close_ch = ")" if open_ch == "(" else "]"
    end_p = _find_matching_bracket(clean, ret_m.end() - 1, open_ch, close_ch)
    inner = clean[ret_m.end() : end_p - 1]
    return _extract_keys_from_assoc_inner(inner)


def _extract_keys_from_assoc_inner(inner: str) -> tuple[list[str], list[str]]:
    """Return (top_level_keys, nested_keys) from inside a PHP associative array literal."""
    top_keys: list[str] = []
    nested_keys: list[str] = []
    for item in _split_top_level_args(inner):
        km = re.match(r"^\s*['\"]([a-zA-Z0-9_.*-]+)['\"]\s*=>\s*(.+)$", item, re.DOTALL)
        if not km:
            continue
        k, val = km.group(1), km.group(2).strip()
        top_keys.append(k)
        sub_inner = _unwrap_php_array_literal(val)
        if sub_inner is not None:
            sub_top, sub_nested = _extract_keys_from_assoc_inner(sub_inner)
            for sk in sub_top + sub_nested:
                nested_keys.append(f"{k}.{sk}")
    return sorted(set(top_keys)), sorted(set(nested_keys))


def inspect_api_resources(source_dir: Path) -> list[dict[str, Any]]:
    """Extract Eloquent JsonResource / ResourceCollection top-level wire keys, wrap, and conditional relations."""
    resources: list[dict[str, Any]] = []
    for rel in _list_php_files(source_dir, "app/Http/Resources"):
        text = _read_text(source_dir / rel)
        clean = _strip_php_comments(text)
        kind = "ResourceCollection" if "ResourceCollection" in clean else "JsonResource"
        to_array_m = re.search(r"function\s+toArray\s*\([^)]*\)[^{]*\{", clean)
        if to_array_m:
            body_end = _find_matching_bracket(clean, to_array_m.end() - 1, "{", "}")
            body = clean[to_array_m.end() : body_end - 1]
        else:
            body = clean
        wire_keys, nested_wire_keys = _extract_return_array_top_keys(body)
        if not wire_keys and not to_array_m:
            wire_keys = sorted(set(re.findall(r"['\"]([a-zA-Z0-9_.-]+)['\"]\s*=>", body)))
        when_loaded = sorted(
            set(re.findall(r"(?:whenLoaded|whenCounted|whenAggregated|whenPivotLoaded)\s*\(\s*['\"]([^'\"]+)['\"]", body))
        )
        has_conditional_when = any(
            tok in body for tok in ("->when(", "$this->when(", "->mergeWhen(", "->whenHas(", "->whenNotNull(")
        )
        extends_parent = bool(re.search(r"parent::toArray\s*\(", body))
        wrap_m = re.search(r"public\s+static\s+(?:\??string\s+)?\$wrap\s*=\s*(null|['\"][^'\"]*['\"])", clean)
        with_keys: list[str] = []
        with_m = re.search(r"function\s+with\s*\([^)]*\)[^{]*\{", clean)
        if with_m:
            w_end = _find_matching_bracket(clean, with_m.end() - 1, "{", "}")
            with_keys, _ = _extract_return_array_top_keys(clean[with_m.end() : w_end - 1])
        res_entry: dict[str, Any] = {
            "file": rel,
            "kind": kind,
            "wire_keys": wire_keys,
            "when_loaded": when_loaded,
            "has_conditional_when": has_conditional_when,
            "extends_parent_to_array": extends_parent,
        }
        if nested_wire_keys:
            res_entry["nested_wire_keys"] = nested_wire_keys
        if wrap_m:
            raw_w = wrap_m.group(1)
            res_entry["wrap"] = None if raw_w.lower() == "null" else raw_w.strip("'\"")
            res_entry["wrap_disabled"] = raw_w.lower() == "null"
        if with_keys:
            res_entry["with_keys"] = with_keys
        resources.append(res_entry)
    return resources


def inspect_enums_and_rules(source_dir: Path) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Extract backed PHP 8.1+ enums (app/Enums) and custom validation rules (app/Rules)."""
    enums_map: dict[str, dict[str, Any]] = {}
    enum_files = sorted(
        set(_list_php_files(source_dir, "app/Enums"))
        | {r for r in _list_php_files(source_dir, "app") if "/Enums/" in r or re.search(r"^\s*enum\s+[A-Za-z0-9_]+", _read_text(source_dir / r), re.MULTILINE)}
    )
    for rel in enum_files:
        clean = _strip_php_comments(_read_text(source_dir / rel))
        em = re.search(r"^\s*enum\s+([A-Za-z0-9_]+)(?:\s*:\s*(string|int))?\s*(?:implements\s+[^{]+)?\{", clean, re.MULTILINE)
        if not em:
            continue
        e_name, backing = em.group(1), em.group(2)
        end_b = _find_matching_bracket(clean, em.end() - 1, "{", "}")
        e_body = clean[em.end() : end_b - 1]
        cases: dict[str, Any] = {}
        values: list[Any] = []
        for cm in re.finditer(r"\bcase\s+([A-Za-z0-9_]+)\s*(?:=\s*([^;]+))?\s*;", e_body):
            c_name = cm.group(1)
            raw_v = cm.group(2).strip() if cm.group(2) else None
            if raw_v is not None:
                if raw_v.startswith(("'", '"')) and raw_v.endswith(("'", '"')):
                    val: Any = raw_v[1:-1]
                elif re.match(r"^-?\d+$", raw_v):
                    val = int(raw_v)
                else:
                    val = raw_v
            else:
                val = c_name
            cases[c_name] = val
            values.append(val)
        enums_map[e_name] = {
            "file": rel,
            "backing_type": backing,
            "cases": cases,
            "values": values,
        }

    custom_rules: list[dict[str, Any]] = []
    for rel in _list_php_files(source_dir, "app/Rules"):
        clean = _strip_php_comments(_read_text(source_dir / rel))
        cls_m = re.search(r"class\s+([A-Za-z0-9_]+)", clean)
        if "ValidationRule" in clean:
            r_kind = "ValidationRule"
        elif "InvokableRule" in clean:
            r_kind = "InvokableRule"
        else:
            r_kind = "Rule"
        msg_m = re.search(r"(?:\$fail\s*\(\s*['\"]([^'\"]+)['\"]|function\s+message\s*\([^)]*\)[^{]*\{\s*return\s+['\"]([^'\"]+)['\"])", clean)
        custom_rules.append(
            {
                "file": rel,
                "class": cls_m.group(1) if cls_m else Path(rel).stem,
                "kind": r_kind,
                "message": (msg_m.group(1) or msg_m.group(2)) if msg_m else None,
            }
        )
    return enums_map, custom_rules


def _extract_php_assoc_dict(block: str) -> dict[str, str]:
    """Parse key => value pairs from a PHP array body cleanly respecting commas inside expressions."""
    out: dict[str, str] = {}
    for item in _split_top_level_args(block):
        km = re.match(r"^\s*['\"]([a-zA-Z0-9_.*-]+)['\"]\s*=>\s*(.+)$", item, re.DOTALL)
        if km:
            val = km.group(2).strip()
            if (val.startswith("'") and val.endswith("'")) or (val.startswith('"') and val.endswith('"')):
                val = val[1:-1]
            out[km.group(1)] = val
    return out


def _extract_model_properties(clean_text: str, raw_text: str) -> dict[str, Any]:
    """Extract raw Eloquent properties, casts, scopes, relationships, attributes, and hooks from a model file."""
    tbl_m = MODEL_TABLE_RE.search(clean_text)
    fillable = _extract_php_string_list(raw_text, "fillable")
    dates_prop = _extract_php_string_list(raw_text, "dates")
    guarded_explicit = bool(re.search(r"\$guarded\s*=", clean_text))
    guarded = _extract_php_string_list(raw_text, "guarded")

    casts: dict[str, str] = {}
    casts_prop_m = re.search(r"\$casts\s*=\s*(?:\[|\barray\s*\()", clean_text, re.IGNORECASE)
    if casts_prop_m:
        is_p = clean_text[casts_prop_m.end() - 1] == "("
        c_end = _find_matching_bracket(clean_text, casts_prop_m.end() - 1, "(" if is_p else "[", ")" if is_p else "]")
        casts.update(_extract_php_assoc_dict(clean_text[casts_prop_m.end() : c_end - 1]))
    casts_fn_m = re.search(r"function\s+casts\s*\([^)]*\)[^{]*\{", clean_text)
    if casts_fn_m:
        cf_end = _find_matching_bracket(clean_text, casts_fn_m.end() - 1, "{", "}")
        cf_body = clean_text[casts_fn_m.end() : cf_end - 1]
        ret_c = re.search(r"return\s*(?:\[|\barray\s*\()", cf_body, re.IGNORECASE)
        if ret_c:
            is_p = cf_body[ret_c.end() - 1] == "("
            rc_end = _find_matching_bracket(cf_body, ret_c.end() - 1, "(" if is_p else "[", ")" if is_p else "]")
            casts.update(_extract_php_assoc_dict(cf_body[ret_c.end() : rc_end - 1]))
    for d_col in dates_prop:
        casts.setdefault(d_col, "datetime")

    pk_m = re.search(r"\$primaryKey\s*=\s*['\"]([^'\"]+)['\"]", clean_text)
    key_type_m = re.search(r"\$keyType\s*=\s*['\"]([^'\"]+)['\"]", clean_text)
    incr_false = bool(re.search(r"\$incrementing\s*=\s*false", clean_text))
    pk_name_tmp = pk_m.group(1) if pk_m else "id"
    uniq_ids_cols: list[str] = []
    uids_m = re.search(r"function\s+uniqueIds\s*\([^)]*\)[^{]*\{", clean_text)
    if uids_m:
        u_end = _find_matching_bracket(clean_text, uids_m.end() - 1, "{", "}")
        u_body = clean_text[uids_m.end() : u_end - 1]
        u_ret = re.search(r"return\s*(?:\[|\barray\s*\()", u_body, re.IGNORECASE)
        if u_ret:
            is_up = u_body[u_ret.end() - 1] == "("
            ur_end = _find_matching_bracket(u_body, u_ret.end() - 1, "(" if is_up else "[", ")" if is_up else "]")
            uniq_ids_cols = re.findall(r"['\"]([^'\"]+)['\"]", u_body[u_ret.end() : ur_end - 1])
    non_pk_uuids = bool("HasUuids" in clean_text and uniq_ids_cols and pk_name_tmp not in uniq_ids_cols and not incr_false and not (key_type_m and key_type_m.group(1) == "string"))
    if "HasUuids" in clean_text and not non_pk_uuids:
        key_strategy = "uuid"
    elif "HasUlids" in clean_text:
        key_strategy = "ulid"
    elif key_type_m and key_type_m.group(1) == "string":
        key_strategy = "string_non_incrementing"
    elif incr_false:
        key_strategy = "int_non_incrementing"
    else:
        key_strategy = "auto_increment_int"

    rk_fn_m = re.search(r"function\s+getRouteKeyName\s*\([^)]*\)[^{]*\{", clean_text)
    rk_val = None
    if rk_fn_m:
        rk_end = _find_matching_bracket(clean_text, rk_fn_m.end() - 1, "{", "}")
        rk_ret = re.search(r"return\s+['\"]([^'\"]+)['\"]", clean_text[rk_fn_m.end() : rk_end - 1])
        if rk_ret:
            rk_val = rk_ret.group(1)
    pp_m = re.search(r"\$perPage\s*=\s*(\d+)", clean_text)
    ts_disabled = bool(re.search(r"\$timestamps\s*=\s*false", clean_text))
    df_m = re.search(r"\$dateFormat\s*=\s*['\"]([^'\"]+)['\"]", clean_text)
    del_at_m = re.search(r"const\s+DELETED_AT\s*=\s*['\"]([^'\"]+)['\"]", clean_text)
    conn_m = re.search(r"\$connection\s*=\s*['\"]([^'\"]+)['\"]", clean_text)

    touches = _extract_php_string_list(raw_text, "touches")
    dispatches_events: dict[str, str] = {}
    de_m = re.search(r"\$dispatchesEvents\s*=\s*(?:\[|\barray\s*\()", clean_text, re.IGNORECASE)
    if de_m:
        is_p = clean_text[de_m.end() - 1] == "("
        de_end = _find_matching_bracket(clean_text, de_m.end() - 1, "(" if is_p else "[", ")" if is_p else "]")
        dispatches_events = _extract_php_assoc_dict(clean_text[de_m.end() : de_end - 1])

    # Scopes: classic scopeFoo() AND Laravel 11+ #[Scope] attribute
    scopes_set = set(re.findall(r"function\s+scope([A-Z][A-Za-z0-9_]*)\s*\(", clean_text))
    for sm in re.finditer(r"#\[(?:\\?Illuminate\\Database\\Eloquent\\Attributes\\)?Scope\]\s*(?:public|protected|private)?\s*function\s+([a-zA-Z0-9_]+)\s*\(", clean_text):
        scopes_set.add(sm.group(1))
    scopes = sorted(scopes_set)

    global_scopes: list[str] = []
    for gsm in re.finditer(r"addGlobalScope\s*\(\s*(?:['\"]([^'\"]+)['\"]|new\s+([A-Za-z0-9_\\]+)|([A-Za-z0-9_\\]+)::class)", clean_text):
        gs_name = gsm.group(1) or (gsm.group(2) or gsm.group(3) or "").split("\\")[-1]
        if gs_name and gs_name not in global_scopes:
            global_scopes.append(gs_name)

    # Accessors/Mutators: legacy getXAttribute/setXAttribute AND multiline Attribute::make/get/set
    acc_mut_set = {
        m.group(1)
        for m in re.finditer(r"function\s+((?:get|set)[A-Z][A-Za-z0-9_]*Attribute)\s*\(", clean_text)
    }
    for fn_m in re.finditer(r"function\s+([a-zA-Z0-9_]+)\s*\([^)]*\)\s*(?::\s*(?:\\?Illuminate\\Database\\Eloquent\\Casts\\)?Attribute\b)?[^{]*\{", clean_text):
        b_end = _find_matching_bracket(clean_text, fn_m.end() - 1, "{", "}")
        fn_body = clean_text[fn_m.end() : b_end - 1]
        if re.search(r"\bAttribute::(?:make|get|set)\s*\(", fn_body):
            acc_mut_set.add(fn_m.group(1))
    acc_mut = sorted(acc_mut_set)

    appends = _extract_php_string_list(raw_text, "appends")
    appends_accessors: dict[str, str] = {}
    for ap in appends:
        camel = re.sub(r"_([a-zA-Z0-9])", lambda m: m.group(1).upper(), ap)
        pascal = camel[:1].upper() + camel[1:]
        legacy_acc = f"get{pascal}Attribute"
        if legacy_acc in acc_mut_set:
            appends_accessors[ap] = legacy_acc
        elif camel in acc_mut_set:
            appends_accessors[ap] = camel
        elif ap in acc_mut_set:
            appends_accessors[ap] = ap

    # Relationships (summary types + full per-method specs)
    rel_types_set: set[str] = set()
    rel_details: list[dict[str, Any]] = []
    rel_fn_re = re.compile(r"(?:public|protected)?\s*function\s+([a-zA-Z0-9_]+)\s*\([^)]*\)[^{]*\{")
    rel_call_re = re.compile(
        r"->\s*(belongsTo|hasMany|hasOne|belongsToMany|hasManyThrough|hasOneThrough|morphTo|morphMany|morphOne|morphToMany|morphedByMany)\s*\("
    )
    for fn_m in rel_fn_re.finditer(clean_text):
        r_name = fn_m.group(1)
        b_end = _find_matching_bracket(clean_text, fn_m.end() - 1, "{", "}")
        r_body = clean_text[fn_m.end() : b_end - 1]
        rm = rel_call_re.search(r_body)
        if not rm:
            continue
        r_type = rm.group(1)
        rel_types_set.add(r_type)
        p_open = rm.end() - 1
        p_end = _find_matching_bracket(r_body, p_open, "(", ")")
        args = _split_top_level_args(r_body[p_open + 1 : p_end - 1])
        related_model = None
        if args and "::class" in args[0]:
            related_model = args[0].split("::class")[0].strip().split("\\")[-1]
        elif args and args[0].startswith(("'", '"')):
            related_model = args[0].strip("'\"").split("\\")[-1]
        spec: dict[str, Any] = {"name": r_name, "type": r_type}
        if related_model and r_type != "morphTo":
            spec["related_model"] = related_model
        if r_type == "belongsToMany":
            if len(args) > 1 and args[1].startswith(("'", '"')):
                spec["pivot_table"] = args[1].strip("'\"")
            if len(args) > 2 and args[2].startswith(("'", '"')):
                spec["foreign_key"] = args[2].strip("'\"")
            if len(args) > 3 and args[3].startswith(("'", '"')):
                spec["related_key"] = args[3].strip("'\"")
        elif r_type in ("belongsTo", "hasMany", "hasOne"):
            if len(args) > 1 and args[1].startswith(("'", '"')):
                spec["foreign_key"] = args[1].strip("'\"")
            if len(args) > 2 and args[2].startswith(("'", '"')):
                spec["owner_key"] = args[2].strip("'\"")
        tail_chain = r_body[p_end:]
        wp_m = re.search(r"->withPivot\s*\(([^)]+)\)", tail_chain)
        if wp_m:
            spec["with_pivot"] = re.findall(r"['\"]([^'\"]+)['\"]", wp_m.group(1))
        if re.search(r"->(?:ofMany|latestOfMany|oldestOfMany)\s*\(", tail_chain):
            spec["of_many"] = True
        if "->withDefault(" in tail_chain:
            spec["with_default"] = True
        rel_details.append(spec)
    for r_t in rel_call_re.findall(clean_text):
        rel_types_set.add(r_t)

    observed_by: list[str] = []
    for ob_raw in re.findall(r"#\[(?:\\?Illuminate\\Database\\Eloquent\\Attributes\\)?ObservedBy\s*\(\s*\[?([A-Za-z0-9_\\,:\s]+)\]?\s*\)\]", clean_text):
        for tok in ob_raw.split(","):
            cls_s = tok.replace("::class", "").strip().split("\\")[-1]
            if cls_s and cls_s not in observed_by:
                observed_by.append(cls_s)

    scoped_by: list[str] = []
    for sb_raw in re.findall(r"#\[(?:\\?Illuminate\\Database\\Eloquent\\Attributes\\)?ScopedBy\s*\(\s*\[?([A-Za-z0-9_\\,:\s]+)\]?\s*\)\]", clean_text):
        for tok in sb_raw.split(","):
            cls_s = tok.replace("::class", "").strip().split("\\")[-1]
            if cls_s and cls_s not in scoped_by:
                scoped_by.append(cls_s)

    return {
        "explicit_table": tbl_m.group(1) if tbl_m else None,
        "primary_key": pk_m.group(1) if pk_m else "id",
        "primary_key_explicit": bool(pk_m),
        "timestamps": not ts_disabled,
        "timestamps_disabled": ts_disabled,
        "fillable": fillable,
        "guarded": guarded,
        "guarded_explicit": guarded_explicit,
        "guarded_explicitly_open": guarded_explicit and len(guarded) == 0,
        "casts": casts,
        "dates": dates_prop,
        "hidden": _extract_php_string_list(raw_text, "hidden"),
        "visible": _extract_php_string_list(raw_text, "visible"),
        "appends": appends,
        "appends_accessors": appends_accessors,
        "with": _extract_php_string_list(raw_text, "with"),
        "key_strategy": key_strategy,
        "route_key_name": rk_val,
        "per_page": int(pp_m.group(1)) if pp_m else None,
        "date_format": df_m.group(1) if df_m else None,
        "deleted_at_column": del_at_m.group(1) if del_at_m else None,
        "connection": conn_m.group(1) if conn_m else None,
        "touches": touches,
        "dispatches_events": dispatches_events,
        "scopes": scopes,
        "global_scopes": global_scopes,
        "accessors_mutators": acc_mut,
        "relationships": sorted(rel_types_set),
        "relationship_details": rel_details,
        "observed_by": observed_by,
        "scoped_by": scoped_by,
        "has_boot_hooks": bool(re.search(r"function\s+boot(?:ed|[A-Z][A-Za-z0-9_]*)?\s*\(|addGlobalScope\s*\(", clean_text)),
        "soft_deletes": "SoftDeletes" in clean_text,
        "has_roles": ("HasRoles" in clean_text or "HasPermissions" in clean_text),
    }


def _collect_modular_dirs(source_dir: Path, kind_dir: str, default_rel: str) -> list[str]:
    """Collect PHP files from the standard Laravel folder plus app/Domains, app/Modules, Modules, and src."""
    out = list(_list_php_files(source_dir, default_rel))
    for base_rel in ("app/Domains", "app/Modules", "Modules", "src", "domain"):
        base_d = source_dir / base_rel
        if not base_d.is_dir():
            continue
        for p in sorted(base_d.rglob("*.php")):
            if p.is_file() and f"/{kind_dir}/" in p.as_posix():
                rel = p.relative_to(source_dir).as_posix()
                if rel not in out:
                    out.append(rel)
    return sorted(set(out))


def inspect_requests_and_policies(
    source_dir: Path,
    enums_map: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, list[str]], dict[str, Any], dict[str, Any]]:
    request_rules: dict[str, Any] = {}
    request_metadata: dict[str, Any] = {}
    for rel in _collect_modular_dirs(source_dir, "Requests", "app/Http/Requests"):
        text = _read_text(source_dir / rel)
        clean_req = _strip_php_comments(text)
        parsed_rules: dict[str, str] = {}
        method_conditional_rules: dict[str, dict[str, str]] = {}
        rules_fn_m = re.search(r"function\s+rules\s*\([^)]*\)[^{]*\{", clean_req)
        if rules_fn_m:
            fn_end = _find_matching_bracket(clean_req, rules_fn_m.end() - 1, "{", "}")
            rules_body = clean_req[rules_fn_m.end() : fn_end - 1]
            for ret_m in re.finditer(r"(?:return|\$[A-Za-z0-9_]+\s*=)\s*(?:\[|\barray\s*\()", rules_body, re.IGNORECASE):
                arr_open = ret_m.end() - 1
                is_p = rules_body[arr_open] == "("
                arr_end = _find_matching_bracket(rules_body, arr_open, "(" if is_p else "[", ")" if is_p else "]")
                block_parsed = _parse_php_rule_array_block(rules_body[arr_open + 1 : arr_end - 1], enums_map=enums_map)
                parsed_rules.update(block_parsed)
            for cond_m in re.finditer(r"isMethod\s*\(\s*['\"]([A-Za-z]+)['\"]\s*\)[^{]*\{", rules_body, re.IGNORECASE):
                c_end = _find_matching_bracket(rules_body, cond_m.end() - 1, "{", "}")
                c_inner = rules_body[cond_m.end() : c_end - 1]
                for ret_c in re.finditer(r"(?:return|\$[A-Za-z0-9_]+\s*=)\s*(?:\[|\barray\s*\()", c_inner, re.IGNORECASE):
                    ao = ret_c.end() - 1
                    ip = c_inner[ao] == "("
                    ae = _find_matching_bracket(c_inner, ao, "(" if ip else "[", ")" if ip else "]")
                    method_conditional_rules[cond_m.group(1).upper()] = _parse_php_rule_array_block(
                        c_inner[ao + 1 : ae - 1], enums_map=enums_map
                    )
        if parsed_rules:
            request_rules[rel] = parsed_rules

        custom_messages: dict[str, str] = {}
        msg_fn_m = re.search(r"function\s+messages\s*\([^)]*\)[^{]*\{", clean_req)
        if msg_fn_m:
            m_fn_end = _find_matching_bracket(clean_req, msg_fn_m.end() - 1, "{", "}")
            m_body = clean_req[msg_fn_m.end() : m_fn_end - 1]
            ret_m = re.search(r"return\s*(?:\[|\barray\s*\()", m_body, re.IGNORECASE)
            if ret_m:
                m_open = ret_m.end() - 1
                is_p = m_body[m_open] == "("
                m_end = _find_matching_bracket(m_body, m_open, "(" if is_p else "[", ")" if is_p else "]")
                custom_messages = _parse_php_rule_array_block(m_body[m_open + 1 : m_end - 1], enums_map=enums_map)

        custom_attrs: dict[str, str] = {}
        attr_fn_m = re.search(r"function\s+attributes\s*\([^)]*\)[^{]*\{", clean_req)
        if attr_fn_m:
            a_fn_end = _find_matching_bracket(clean_req, attr_fn_m.end() - 1, "{", "}")
            a_body = clean_req[attr_fn_m.end() : a_fn_end - 1]
            ret_a = re.search(r"return\s*(?:\[|\barray\s*\()", a_body, re.IGNORECASE)
            if ret_a:
                a_open = ret_a.end() - 1
                is_p = a_body[a_open] == "("
                a_end = _find_matching_bracket(a_body, a_open, "(" if is_p else "[", ")" if is_p else "]")
                custom_attrs = _parse_php_rule_array_block(a_body[a_open + 1 : a_end - 1], enums_map=enums_map)

        prep_fields: list[str] = []
        prep_m = re.search(r"function\s+prepareForValidation\s*\([^)]*\)[^{]*\{", clean_req)
        if prep_m:
            p_end = _find_matching_bracket(clean_req, prep_m.end() - 1, "{", "}")
            prep_body = clean_req[prep_m.end() : p_end - 1]
            for mm in re.finditer(r"\$this->merge(?:IfMissing)?\s*\(\s*(?:\[|\barray\s*\()", prep_body, re.IGNORECASE):
                mo = mm.end() - 1
                ip = prep_body[mo] == "("
                me = _find_matching_bracket(prep_body, mo, "(" if ip else "[", ")" if ip else "]")
                prep_fields.extend(_extract_php_assoc_dict(prep_body[mo + 1 : me - 1]).keys())

        auth_expr = None
        auth_m = re.search(r"function\s+authorize\s*\([^)]*\)[^{]*\{", clean_req)
        if auth_m:
            au_end = _find_matching_bracket(clean_req, auth_m.end() - 1, "{", "}")
            auth_body = re.sub(r"\s+", " ", clean_req[auth_m.end() : au_end - 1].strip())
            auth_expr = auth_body[:200] if auth_body else None

        with_validator_fields: list[str] = []
        for wv_m in re.finditer(r"function\s+(?:withValidator|after)\s*\([^)]*\)[^{]*\{", clean_req):
            wv_end = _find_matching_bracket(clean_req, wv_m.end() - 1, "{", "}")
            wv_body = clean_req[wv_m.end() : wv_end - 1]
            with_validator_fields.extend(re.findall(r"errors\s*\(\s*\)\s*->\s*add\s*\(\s*['\"]([^'\"]+)['\"]", wv_body))

        enum_bindings: dict[str, list[Any]] = {}
        if enums_map:
            for fld, r_str in parsed_rules.items():
                for em in re.finditer(r"\benum:([A-Za-z0-9_]+)", str(r_str)):
                    en = em.group(1)
                    if en in enums_map:
                        enum_bindings[fld] = list(enums_map[en].get("values") or [])

        if (
            custom_messages
            or custom_attrs
            or prep_m
            or auth_m
            or with_validator_fields
            or "withValidator" in clean_req
            or "function after(" in clean_req
            or "$stopOnFirstFailure" in clean_req
            or method_conditional_rules
            or enum_bindings
        ):
            meta_rec: dict[str, Any] = {
                "messages": custom_messages,
                "attributes": custom_attrs,
                "has_prepare_for_validation": bool(prep_m),
                "has_authorize": bool(auth_m),
                "has_with_validator": "withValidator" in clean_req or "function after(" in clean_req,
                "stop_on_first_failure": bool(re.search(r"\$stopOnFirstFailure\s*=\s*true", clean_req)),
            }
            if prep_fields:
                meta_rec["prepare_for_validation_fields"] = sorted(set(prep_fields))
            if auth_expr:
                meta_rec["authorize_expression"] = auth_expr
            if with_validator_fields:
                meta_rec["with_validator_error_fields"] = sorted(set(with_validator_fields))
            if method_conditional_rules:
                meta_rec["method_conditional_rules"] = method_conditional_rules
            if enum_bindings:
                meta_rec["enum_values"] = enum_bindings
            request_metadata[rel] = meta_rec

    policy_abilities: dict[str, list[str]] = {}
    for rel in _collect_modular_dirs(source_dir, "Policies", "app/Policies"):
        text = _read_text(source_dir / rel)
        methods = [
            m
            for m in POLICY_METHOD_RE.findall(text)
            if not m.startswith("__") and m not in ("before", "after")
        ]
        if methods:
            policy_abilities[rel] = methods

    # Collect Model::observe(...) bindings from providers for attachment onto models
    provider_observers: dict[str, list[str]] = {}
    for p_rel in _list_php_files(source_dir, "app/Providers"):
        p_clean = _strip_php_comments(_read_text(source_dir / p_rel))
        for om in re.finditer(r"([A-Za-z0-9_\\]+)::observe\s*\(\s*(\[[^\]]+\]|[A-Za-z0-9_\\]+::class)", p_clean):
            m_short = om.group(1).split("\\")[-1]
            for obs_cls in re.findall(r"([A-Za-z0-9_\\]+)::class", om.group(2)):
                obs_short = obs_cls.split("\\")[-1]
                provider_observers.setdefault(m_short, [])
                if obs_short not in provider_observers[m_short]:
                    provider_observers[m_short].append(obs_short)

    model_candidates: list[str] = []
    for rel_m in _collect_modular_dirs(source_dir, "Models", "app/Models"):
        if "/Concerns/" in rel_m or "/Traits/" in rel_m or "/Enums/" in rel_m or "/Scopes/" in rel_m:
            continue
        txt_m = _read_text(source_dir / rel_m)
        if re.search(r"^\s*(?:trait|interface|enum)\s+[A-Za-z0-9_]+", txt_m, re.MULTILINE):
            continue
        model_candidates.append(rel_m)

    for rel_m in _list_php_files(source_dir, "app"):
        if rel_m in model_candidates or any(part in rel_m for part in ("/Http/", "/Console/", "/Providers/", "/Jobs/", "/Events/", "/Listeners/", "/Mail/", "/Notifications/", "/Policies/", "/Exceptions/", "/Services/", "/Actions/", "/Concerns/", "/Traits/", "/Scopes/", "/Rules/", "/Casts/", "/Enums/")):
            continue
        txt_m = _read_text(source_dir / rel_m)
        if re.search(r"^\s*(?:trait|interface|enum)\s+[A-Za-z0-9_]+", txt_m, re.MULTILINE):
            continue
        if re.search(
            r"\bextends\s+(?:[A-Za-z0-9_\\]+\\)?(?:Model|Authenticatable|Pivot)\b|\buse\s+(?:SoftDeletes|HasFactory|HasApiTokens)\b|\$fillable\s*=|\$table\s*=",
            txt_m,
        ):
            model_candidates.append(rel_m)

    # Parse shared Traits, Concerns, and Scopes so models using them inherit casts/fillable/soft_deletes/scopes
    trait_props_by_name: dict[str, dict[str, Any]] = {}
    for t_dir in ("app/Traits", "app/Concerns", "app/Scopes", "app/Models/Traits", "app/Models/Concerns", "app/Models/Scopes"):
        for t_rel in _list_php_files(source_dir, t_dir):
            t_txt = _read_text(source_dir / t_rel)
            t_clean = _strip_php_comments(t_txt)
            t_m = re.search(r"^\s*(?:trait|class)\s+([A-Za-z0-9_]+)", t_clean, re.MULTILINE)
            t_name = t_m.group(1) if t_m else Path(t_rel).stem
            trait_props_by_name[t_name] = _extract_model_properties(t_clean, t_txt)

    # First pass: parse all candidate classes including abstract and non-abstract BaseModels for inheritance
    parsed_by_rel: dict[str, dict[str, Any]] = {}
    abstract_bases: dict[str, dict[str, Any]] = {}
    all_model_bases: dict[str, dict[str, Any]] = {}
    extends_map: dict[str, str] = {}
    class_name_map: dict[str, str] = {}
    used_traits_map: dict[str, list[str]] = {}
    for rel in sorted(set(model_candidates)):
        text = _read_text(source_dir / rel)
        clean_text = _strip_php_comments(text)
        cls_m = re.search(r"^\s*(abstract\s+)?class\s+([A-Za-z0-9_]+)(?:\s+extends\s+([A-Za-z0-9_\\]+))?", clean_text, re.MULTILINE)
        is_abstract = bool(cls_m and cls_m.group(1))
        cls_name = cls_m.group(2) if cls_m else Path(rel).stem
        parent_cls = cls_m.group(3).split("\\")[-1] if (cls_m and cls_m.group(3)) else ""
        props = _extract_model_properties(clean_text, text)
        used_traits: list[str] = []
        class_body_start = clean_text.find("{", cls_m.end()) if cls_m else -1
        trait_search_region = clean_text[class_body_start:] if class_body_start != -1 else clean_text
        for u_m in re.finditer(r"\buse\s+([A-Za-z0-9_\\,\s]+)\s*;", trait_search_region):
            for ut in u_m.group(1).split(","):
                ut_short = ut.strip().split("\\")[-1]
                if ut_short and ut_short not in used_traits:
                    used_traits.append(ut_short)
        used_traits_map[rel] = used_traits
        class_name_map[rel] = cls_name
        if parent_cls:
            extends_map[rel] = parent_cls
        all_model_bases[cls_name] = props
        if is_abstract:
            abstract_bases[cls_name] = props
        else:
            parsed_by_rel[rel] = props

    model_details: dict[str, Any] = {}
    for rel, props in parsed_by_rel.items():
        cls_name = class_name_map[rel]
        parent_cls = extends_map.get(rel, "")
        base_props = abstract_bases.get(parent_cls) or all_model_bases.get(parent_cls) or {}
        trait_props_list = [trait_props_by_name[tn] for tn in used_traits_map.get(rel, []) if tn in trait_props_by_name]
        merged_casts = dict(base_props.get("casts", {}))
        for tp in trait_props_list:
            merged_casts.update(tp.get("casts") or {})
        merged_casts.update(props["casts"])
        trait_fillable = [f for tp in trait_props_list for f in (tp.get("fillable") or [])]
        merged_fillable = sorted(set(base_props.get("fillable", [])) | set(trait_fillable) | set(props["fillable"])) if not props["fillable"] else props["fillable"]
        merged_guarded = props["guarded"] if props["guarded_explicit"] else base_props.get("guarded", [])
        merged_guarded_open = (
            props["guarded_explicitly_open"]
            if props["guarded_explicit"]
            else bool(base_props.get("guarded_explicitly_open", False))
        )
        merged_soft_deletes = props["soft_deletes"] or bool(base_props.get("soft_deletes", False)) or any(bool(tp.get("soft_deletes")) for tp in trait_props_list)
        merged_ts = props["timestamps"] if props["timestamps_disabled"] else (base_props.get("timestamps", True) and props["timestamps"])
        merged_key_strat = props["key_strategy"] if props["key_strategy"] != "auto_increment_int" else base_props.get("key_strategy", "auto_increment_int")
        merged_global_scopes = sorted(set(base_props.get("global_scopes", [])) | {gs for tp in trait_props_list for gs in (tp.get("global_scopes") or [])} | set(props["global_scopes"]))
        merged_scopes = sorted(set(base_props.get("scopes", [])) | {sc for tp in trait_props_list for sc in (tp.get("scopes") or [])} | set(props["scopes"]))
        merged_with = sorted(set(base_props.get("with", [])) | {w for tp in trait_props_list for w in (tp.get("with") or [])} | set(props["with"]))
        merged_appends = sorted(set(base_props.get("appends", [])) | {a for tp in trait_props_list for a in (tp.get("appends") or [])} | set(props["appends"]))
        merged_hidden = sorted(set(base_props.get("hidden", [])) | {h for tp in trait_props_list for h in (tp.get("hidden") or [])} | set(props["hidden"]))
        merged_visible = sorted(set(base_props.get("visible", [])) | {v for tp in trait_props_list for v in (tp.get("visible") or [])} | set(props["visible"]))
        merged_observers = list(props["observed_by"])
        for po in provider_observers.get(cls_name, []):
            if po not in merged_observers:
                merged_observers.append(po)

        snake = re.sub(r"(?<!^)(?=[A-Z])", "_", cls_name).lower()
        resolved_table = props["explicit_table"] or _pluralize_table(snake)

        entry: dict[str, Any] = {
            "class": cls_name,
            "table": resolved_table,
            "table_explicit": bool(props["explicit_table"]),
            "primary_key": props["primary_key"] if props["primary_key_explicit"] else base_props.get("primary_key", "id"),
            "timestamps": merged_ts,
            "fillable": merged_fillable,
            "guarded": merged_guarded,
            "guarded_explicitly_open": merged_guarded_open,
            "casts": merged_casts,
            "dates": props["dates"] or base_props.get("dates", []),
            "hidden": merged_hidden,
            "visible": merged_visible,
            "appends": merged_appends,
            "with": merged_with,
            "key_strategy": merged_key_strat,
            "route_key_name": props["route_key_name"] or base_props.get("route_key_name"),
            "per_page": props["per_page"] or base_props.get("per_page"),
            "scopes": merged_scopes,
            "global_scopes": merged_global_scopes,
            "accessors_mutators": sorted(set(props["accessors_mutators"]) | {am for tp in trait_props_list for am in (tp.get("accessors_mutators") or [])}),
            "relationships": sorted(set(props["relationships"]) | {r for tp in trait_props_list for r in (tp.get("relationships") or [])}),
            "relationship_details": props["relationship_details"],
            "observed_by": merged_observers,
            "scoped_by": props["scoped_by"],
            "has_boot_hooks": props["has_boot_hooks"] or bool(base_props.get("has_boot_hooks", False)),
            "soft_deletes": merged_soft_deletes,
            "has_roles": props["has_roles"] or bool(base_props.get("has_roles", False)),
        }
        if parent_cls and parent_cls in all_model_bases:
            entry["extends_base_model"] = parent_cls
        if used_traits_map.get(rel):
            entry["traits"] = used_traits_map[rel]
        if props["appends_accessors"]:
            entry["appends_accessors"] = props["appends_accessors"]
        if props["date_format"] or base_props.get("date_format"):
            entry["date_format"] = props["date_format"] or base_props.get("date_format")
        if props["deleted_at_column"] or base_props.get("deleted_at_column"):
            entry["deleted_at_column"] = props["deleted_at_column"] or base_props.get("deleted_at_column")
        if props["touches"]:
            entry["touches"] = props["touches"]
        if props["dispatches_events"]:
            entry["dispatches_events"] = props["dispatches_events"]
        if props["connection"] or base_props.get("connection"):
            entry["connection"] = props["connection"] or base_props.get("connection")
        model_details[rel] = entry

    return request_rules, policy_abilities, model_details, request_metadata


def inspect_console_and_schedules(source_dir: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract Artisan command signatures/descriptions and scheduled task definitions."""
    command_details: list[dict[str, Any]] = []
    for rel in _list_php_files(source_dir, "app/Console/Commands"):
        text = _read_text(source_dir / rel)
        sig_m = re.search(r"\$(?:signature|name)\s*=\s*['\"]([^'\"]+)['\"]", text)
        desc_m = re.search(r"\$description\s*=\s*['\"]([^'\"]+)['\"]", text)
        command_details.append(
            {
                "file": rel,
                "signature": sig_m.group(1) if sig_m else None,
                "name": sig_m.group(1).split()[0] if sig_m else Path(rel).stem,
                "description": desc_m.group(1) if desc_m else None,
            }
        )

    for c_rel_path in ("routes/console.php", "app/Console/Kernel.php"):
        c_fp = source_dir / c_rel_path
        if not c_fp.is_file():
            continue
        c_txt = _strip_php_comments(_read_text(c_fp))
        for ac_m in re.finditer(r"Artisan::command\s*\(\s*['\"]([^'\"]+)['\"]", c_txt):
            sig_str = ac_m.group(1).strip()
            end_pos = _find_route_statement_end(c_txt, ac_m.end())
            tail = c_txt[ac_m.end() : end_pos]
            p_m = re.search(r"->purpose\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", tail)
            cmd_name = sig_str.split()[0] if sig_str else "closure"
            if not any(cd.get("name") == cmd_name and cd.get("file") == c_rel_path for cd in command_details):
                command_details.append(
                    {
                        "file": c_rel_path,
                        "signature": sig_str,
                        "name": cmd_name,
                        "description": p_m.group(1) if p_m else None,
                        "kind": "closure_command",
                    }
                )

    schedules: list[dict[str, Any]] = []
    freq_re = re.compile(
        r"->(every[A-Za-z]+|hourly|hourlyAt|daily|dailyAt|at|twiceDailyAt|twiceDaily|twiceMonthly|quarterly|yearly|weekly|weeklyOn|monthly|monthlyOn|lastDayOfMonth|weekdays|weekends|mondays|tuesdays|wednesdays|thursdays|fridays|saturdays|sundays|timezone|cron)\s*\(([^)]*)\)"
    )
    sched_call_re = re.compile(
        r"(?:Schedule::|\$schedule->)(command|job|exec|call)\s*\(",
    )
    for rel_path in ("routes/console.php", "app/Console/Kernel.php", "bootstrap/app.php"):
        fpath = source_dir / rel_path
        if not fpath.is_file():
            continue
        text = _strip_php_comments(_read_text(fpath))
        for m in sched_call_re.finditer(text):
            kind = m.group(1).lower()
            pos = _find_matching_bracket(text, m.end() - 1, "(", ")")
            raw_target = text[m.end() : pos - 1].strip()
            if kind == "call":
                inv_m = re.match(r"\[\s*([A-Za-z0-9_\\]+)::class\s*,\s*['\"]([a-zA-Z0-9_]+)['\"]\s*\]|([A-Za-z0-9_\\]+)::class", raw_target)
                if inv_m:
                    target = f"{inv_m.group(1).split(chr(92))[-1]}@{inv_m.group(2)}" if inv_m.group(1) else inv_m.group(3).split("\\")[-1]
                else:
                    target = "closure"
            else:
                target_m = re.match(r"['\"]([^'\"]+)['\"]|([A-Za-z0-9_\\]+::class)", raw_target)
                target = (target_m.group(1) or target_m.group(2)) if target_m else raw_target.splitlines()[0][:80]
            stmt_end = _find_route_statement_end(text, pos)
            chain = text[pos:stmt_end] if stmt_end > pos else ""
            freqs = [f"{fm.group(1)}({fm.group(2).strip()})" for fm in freq_re.finditer(chain)]
            tz_m = re.search(r"->timezone\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", chain)
            env_m = re.search(r"->environments\s*\(\s*(\[[^\]]+\]|['\"][^'\"]+['\"])\s*\)", chain)
            rec: dict[str, Any] = {
                "file": rel_path,
                "kind": kind,
                "target": target,
                "frequencies": freqs,
                "without_overlapping": "withoutOverlapping" in chain,
                "on_one_server": "onOneServer" in chain,
                "run_in_background": "runInBackground" in chain,
                "even_in_maintenance_mode": "evenInMaintenanceMode" in chain,
            }
            if tz_m:
                rec["timezone"] = tz_m.group(1)
            if env_m:
                rec["environments"] = re.findall(r"['\"]([^'\"]+)['\"]", env_m.group(1))
            schedules.append(rec)

    return command_details, schedules


def inspect_mail_and_notifications(
    source_dir: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Extract Mailable metadata, Notification channels, and Blade view templates."""
    mails: list[dict[str, Any]] = []
    for rel in _list_php_files(source_dir, "app/Mail"):
        text = _strip_php_comments(_read_text(source_dir / rel))
        subj_m = re.search(r"subject\s*:\s*['\"]([^'\"]+)['\"]|->subject\s*\(\s*['\"]([^'\"]+)['\"]", text)
        view_m = re.search(r"(?:view|markdown)\s*:\s*['\"]([^'\"]+)['\"]|->(?:view|markdown)\s*\(\s*['\"]([^'\"]+)['\"]", text)
        from_m = re.search(r"(?:from\s*:\s*(?:new\s+Address\s*\(\s*)?['\"]([^'\"]+)['\"]|->from\s*\(\s*['\"]([^'\"]+)['\"])", text)
        reply_m = re.search(r"(?:replyTo\s*:\s*[^)]*['\"]([^'\"]+@[^'\"]+)['\"]|->replyTo\s*\(\s*['\"]([^'\"]+)['\"])", text)
        has_attachments = bool(re.search(r"(?:Attachment::from|function\s+attachments\s*\(|->attach(?:FromStorage|Data)?\s*\()", text))
        mail_rec: dict[str, Any] = {
            "file": rel,
            "queued": "ShouldQueue" in text,
            "subject": (subj_m.group(1) or subj_m.group(2)) if subj_m else None,
            "template": (view_m.group(1) or view_m.group(2)) if view_m else None,
            "has_attachments": has_attachments,
        }
        if from_m:
            mail_rec["from"] = from_m.group(1) or from_m.group(2)
        if reply_m:
            mail_rec["reply_to"] = reply_m.group(1) or reply_m.group(2)
        mails.append(mail_rec)

    notifications: list[dict[str, Any]] = []
    for rel in _list_php_files(source_dir, "app/Notifications"):
        text = _strip_php_comments(_read_text(source_dir / rel))
        via_m = re.search(r"function\s+via\s*\([^)]*\)[^{]*\{", text)
        via_body = ""
        if via_m:
            v_end = _find_matching_bracket(text, via_m.end() - 1, "{", "}")
            via_body = text[via_m.end() : v_end - 1]
        channels = re.findall(r"['\"](mail|database|broadcast|slack|vonage|nexmo|[a-z0-9_]+)['\"]|([A-Za-z0-9_\\]+)::class", via_body)
        flat_channels = sorted({(a or b.split("\\")[-1]) for a, b in channels if (a or b)})
        via_queues: dict[str, str] = {}
        vq_m = re.search(r"function\s+viaQueues\s*\([^)]*\)[^{]*\{", text)
        if vq_m:
            vq_end = _find_matching_bracket(text, vq_m.end() - 1, "{", "}")
            vq_ret = re.search(r"return\s*(?:\[|\barray\s*\()", text[vq_m.end() : vq_end - 1], re.IGNORECASE)
            if vq_ret:
                vo = vq_m.end() + vq_ret.end() - 1
                ip = text[vo] == "("
                ve = _find_matching_bracket(text, vo, "(" if ip else "[", ")" if ip else "]")
                via_queues = _extract_php_assoc_dict(text[vo + 1 : ve - 1])
        to_array_keys: list[str] = []
        ta_m = re.search(r"function\s+(?:toArray|toDatabase)\s*\([^)]*\)[^{]*\{", text)
        if ta_m:
            ta_end = _find_matching_bracket(text, ta_m.end() - 1, "{", "}")
            to_array_keys, _ = _extract_return_array_top_keys(text[ta_m.end() : ta_end - 1])
        notif_rec: dict[str, Any] = {
            "file": rel,
            "queued": "ShouldQueue" in text,
            "channels": flat_channels,
            "has_should_send": bool(re.search(r"function\s+shouldSend\s*\(", text)),
        }
        if via_queues:
            notif_rec["via_queues"] = via_queues
        if to_array_keys:
            notif_rec["to_array_keys"] = to_array_keys
        notifications.append(notif_rec)

    views_root = source_dir / "resources" / "views"
    blade_views = (
        sorted(p.relative_to(source_dir).as_posix() for p in views_root.rglob("*.blade.php") if p.is_file())
        if views_root.is_dir()
        else []
    )
    return mails, notifications, blade_views


def inspect_gates_roles_and_webhooks(
    source_dir: Path,
    routes: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Extract Gate definitions, Policy::before/after hooks, role/permission usage, and webhook hints."""
    gates_defined: list[dict[str, str]] = []
    has_gate_before = False
    for rel in _list_php_files(source_dir, "app/Providers") + (["bootstrap/app.php"] if (source_dir / "bootstrap" / "app.php").is_file() else []):
        text = _strip_php_comments(_read_text(source_dir / rel))
        for gm in re.finditer(r"Gate::define\s*\(\s*['\"]([^'\"]+)['\"]", text):
            gates_defined.append({"file": rel, "ability": gm.group(1)})
        for gm_res in re.finditer(r"Gate::resource\s*\(\s*['\"]([^'\"]+)['\"]", text):
            gates_defined.append({"file": rel, "ability": f"{gm_res.group(1)}.*"})
        if "Gate::before" in text or "Gate::after" in text:
            has_gate_before = True

    policy_hooks: dict[str, dict[str, bool]] = {}
    for p_rel in _list_php_files(source_dir, "app/Policies"):
        p_txt = _strip_php_comments(_read_text(source_dir / p_rel))
        has_b = bool(re.search(r"function\s+before\s*\(", p_txt))
        has_a = bool(re.search(r"function\s+after\s*\(", p_txt))
        if has_b or has_a:
            policy_hooks[p_rel] = {"has_before": has_b, "has_after": has_a}

    csrf_except: list[str] = []
    csrf_file = source_dir / "app" / "Http" / "Middleware" / "VerifyCsrfToken.php"
    if csrf_file.is_file():
        csrf_except.extend(_extract_php_string_list(_read_text(csrf_file), "except"))
    boot_file = source_dir / "bootstrap" / "app.php"
    if boot_file.is_file():
        b_txt = _strip_php_comments(_read_text(boot_file))
        vm = re.search(r"validateCsrfTokens\s*\(", b_txt)
        if vm:
            v_end = _find_matching_bracket(b_txt, vm.end() - 1, "(", ")")
            csrf_except.extend(re.findall(r"['\"]([^'\"]+)['\"]", b_txt[vm.end() : v_end - 1]))

    role_files: list[str] = []
    role_patterns = re.compile(r"\b(?:HasRoles|HasPermissions|assignRole|givePermissionTo|hasRole|hasPermissionTo|Gate::allows|Gate::authorize|->authorize)\b")
    for rel in _list_php_files(source_dir, "app"):
        if role_patterns.search(_read_text(source_dir / rel)):
            role_files.append(rel)

    inline_can_middleware = sorted(
        {
            mw
            for r in routes
            for mw in (r.get("middleware") or [])
            if str(mw).startswith(("can:", "role:", "permission:", "role_or_permission:"))
        }
    )

    roles_permissions: dict[str, Any] = {
        "gates": gates_defined,
        "has_gate_before": has_gate_before,
        "role_permission_files": role_files,
        "route_authorization_middleware": inline_can_middleware,
        "csrf_except": sorted(set(csrf_except)),
    }
    if policy_hooks:
        roles_permissions["policy_hooks"] = policy_hooks

    inbound_routes = [
        {"method": r.get("method"), "uri": r.get("uri"), "file": r.get("file")}
        for r in routes
        if any(tok in str(r.get("uri", "")).lower() for tok in ("webhook", "stripe", "paddle", "github", "slack"))
        or any("webhook" in str(m).lower() for m in (r.get("middleware") or []))
    ]
    signature_verifiers: list[str] = []
    outbound_dispatchers: list[str] = []
    for rel in _list_php_files(source_dir, "app"):
        text = _read_text(source_dir / rel)
        if re.search(r"(?:hash_hmac|VerifyWebhookSignature|WebhookSignature|X-Hub-Signature|Stripe-Signature)", text, re.IGNORECASE):
            signature_verifiers.append(rel)
        if re.search(r"(?:WebhookCall::|Http::(?:withHeaders|post)\s*\([^)]*webhook)", text, re.IGNORECASE):
            outbound_dispatchers.append(rel)

    webhooks = {
        "inbound_routes": inbound_routes,
        "signature_verification_files": signature_verifiers,
        "outbound_dispatcher_files": outbound_dispatchers,
        "csrf_except": sorted(set(csrf_except)),
    }
    return roles_permissions, webhooks


def inspect_events_observers_channels_storage(source_dir: Path) -> dict[str, Any]:
    """Map observers, events, event-listener bindings, broadcast channels, jobs, and storage disks."""
    observers = _list_php_files(source_dir, "app/Observers")
    observer_bindings: dict[str, list[str]] = {}
    for rel in _list_php_files(source_dir, "app/Providers"):
        p_clean = _strip_php_comments(_read_text(source_dir / rel))
        for om in re.finditer(r"([A-Za-z0-9_\\]+)::observe\s*\(\s*(\[[^\]]+\]|[A-Za-z0-9_\\]+::class)", p_clean):
            m_short = om.group(1).split("\\")[-1]
            for obs_cls in re.findall(r"([A-Za-z0-9_\\]+)::class", om.group(2)):
                obs_short = obs_cls.split("\\")[-1]
                observer_bindings.setdefault(m_short, [])
                if obs_short not in observer_bindings[m_short]:
                    observer_bindings[m_short].append(obs_short)

    event_details: list[dict[str, Any]] = []
    for rel in _list_php_files(source_dir, "app/Events"):
        clean = _strip_php_comments(_read_text(source_dir / rel))
        cls_m = re.search(r"class\s+([A-Za-z0-9_]+)", clean)
        broadcast_on = re.findall(r"(?:PrivateChannel|PresenceChannel|Channel)\s*\(\s*['\"]([^'\"]+)['\"]", clean)
        bas_m = re.search(r"function\s+broadcastAs\s*\([^)]*\)[^{]*\{\s*return\s+['\"]([^'\"]+)['\"]", clean)
        props = sorted(set(re.findall(r"public\s+(?:readonly\s+)?(?:[?A-Za-z0-9_\\|]+\s+)?\$([a-zA-Z0-9_]+)", clean)))
        event_details.append(
            {
                "file": rel,
                "class": cls_m.group(1) if cls_m else Path(rel).stem,
                "should_broadcast": "ShouldBroadcast" in clean,
                "broadcast_on": broadcast_on,
                "broadcast_as": bas_m.group(1) if bas_m else None,
                "payload_properties": props,
            }
        )

    event_listener_bindings: list[dict[str, str]] = []
    listener_details: list[dict[str, Any]] = []
    for rel in _list_php_files(source_dir, "app/Listeners"):
        clean = _strip_php_comments(_read_text(source_dir / rel))
        events_handled: list[str] = []
        for am in re.finditer(r"#\[(?:\\?Illuminate\\Events\\Attributes\\)?AsEventListener\s*\(([^)]*)\)\]", clean):
            ev_m = re.search(r"event\s*:\s*([A-Za-z0-9_\\]+)::class", am.group(1))
            if ev_m:
                events_handled.append(ev_m.group(1).split("\\")[-1])
        m = re.search(r"function\s+handle\s*\(\s*([A-Z][A-Za-z0-9_\\|]+)\s+\$", clean)
        if m:
            for ev_part in m.group(1).split("|"):
                ev_clean = ev_part.strip()
                if ev_clean:
                    events_handled.append(ev_clean)
                    event_listener_bindings.append({"listener": rel, "event": ev_clean})
        elif events_handled:
            for ev_clean in events_handled:
                event_listener_bindings.append({"listener": rel, "event": ev_clean})
        lq_m = re.search(r"\$queue\s*=\s*['\"]([^'\"]+)['\"]", clean)
        lt_m = re.search(r"\$tries\s*=\s*(\d+)", clean)
        listener_details.append(
            {
                "file": rel,
                "events": sorted(set(events_handled)),
                "queued": "ShouldQueue" in clean,
                "queue": lq_m.group(1) if lq_m else None,
                "tries": int(lt_m.group(1)) if lt_m else None,
                "after_commit": bool(re.search(r"\$afterCommit\s*=\s*true", clean)),
            }
        )
    for rel in _list_php_files(source_dir, "app/Providers"):
        text = _strip_php_comments(_read_text(source_dir / rel))
        for em in re.finditer(r"Event::listen\s*\(\s*([A-Za-z0-9_\\]+::class)\s*,\s*([A-Za-z0-9_\\]+::class)", text):
            event_listener_bindings.append({"event": em.group(1), "listener": em.group(2)})
        listen_m = re.search(r"\$listen\s*=\s*(?:\[|\barray\s*\()", text, re.IGNORECASE)
        if listen_m:
            is_p = text[listen_m.end() - 1] == "("
            l_end = _find_matching_bracket(text, listen_m.end() - 1, "(" if is_p else "[", ")" if is_p else "]")
            l_block = text[listen_m.end() : l_end - 1]
            for ev_m in re.finditer(r"([A-Za-z0-9_\\]+::class)\s*=>\s*(?:\[([^\]]*)\]|array\s*\(([^)]*)\))", l_block, re.DOTALL | re.IGNORECASE):
                for lst_cls in re.findall(r"([A-Za-z0-9_\\]+::class)", ev_m.group(2) or ev_m.group(3) or ""):
                    event_listener_bindings.append({"event": ev_m.group(1), "listener": lst_cls})

    job_details: list[dict[str, Any]] = []
    for rel in _list_php_files(source_dir, "app/Jobs"):
        clean = _strip_php_comments(_read_text(source_dir / rel))
        tries_m = re.search(r"\$tries\s*=\s*(\d+)", clean)
        timeout_m = re.search(r"\$timeout\s*=\s*(\d+)", clean)
        backoff_m = re.search(r"\$backoff\s*=\s*(\d+|\[[^\]]+\])", clean)
        queue_m = re.search(r"\$queue\s*=\s*['\"]([^'\"]+)['\"]", clean)
        max_exc_m = re.search(r"\$maxExceptions\s*=\s*(\d+)", clean)
        mw_classes: list[str] = []
        mw_m = re.search(r"function\s+middleware\s*\([^)]*\)[^{]*\{", clean)
        if mw_m:
            mwe = _find_matching_bracket(clean, mw_m.end() - 1, "{", "}")
            mw_classes = sorted(set(re.findall(r"new\s+([A-Za-z0-9_\\]+)\s*\(", clean[mw_m.end() : mwe - 1])))
        job_rec: dict[str, Any] = {
            "file": rel,
            "queued": "ShouldQueue" in clean,
            "tries": int(tries_m.group(1)) if tries_m else None,
            "timeout": int(timeout_m.group(1)) if timeout_m else None,
            "backoff": backoff_m.group(1) if backoff_m else None,
            "unique": "ShouldBeUnique" in clean,
            "batchable": "Batchable" in clean,
            "queue": queue_m.group(1) if queue_m else None,
            "after_commit": bool(re.search(r"\$afterCommit\s*=\s*true", clean)),
            "fail_on_timeout": bool(re.search(r"\$failOnTimeout\s*=\s*true", clean)),
        }
        if max_exc_m:
            job_rec["max_exceptions"] = int(max_exc_m.group(1))
        if mw_classes:
            job_rec["middleware"] = [c.split("\\")[-1] for c in mw_classes]
        job_details.append(job_rec)

    channels_file = source_dir / "routes" / "channels.php"
    broadcast_channels: list[str] = []
    if channels_file.is_file():
        broadcast_channels = re.findall(
            r"Broadcast::channel\s*\(\s*['\"]([^'\"]+)['\"]",
            _read_text(channels_file),
        )

    fs_file = source_dir / "config" / "filesystems.php"
    storage_disks = _extract_array_keys(_read_text(fs_file), "disks") if fs_file.is_file() else []

    return {
        "observers": observers,
        "observer_bindings": observer_bindings,
        "event_details": event_details,
        "listener_details": listener_details,
        "event_listener_bindings": event_listener_bindings,
        "job_details": job_details,
        "broadcast_channels": broadcast_channels,
        "storage_disks": storage_disks,
    }


def _scan_php_trees(source_dir: Path, dirs: tuple[str, ...]) -> list[tuple[str, str]]:
    """Return sorted (relative_path, text) pairs across PHP app/routes/config directories."""
    results: list[tuple[str, str]] = []
    for rel_dir in dirs:
        for rel in _list_php_files(source_dir, rel_dir):
            results.append((rel, _read_text(source_dir / rel)))
    return results


def inspect_data_compatibility(
    source_dir: Path,
    database: dict[str, Any],
    model_details: dict[str, Any],
    packages: dict[str, Any],
) -> dict[str, Any]:
    """Audit polymorphic types, encrypted casts, token/hash formats, SoftDeletes, and PHP serialize surfaces."""
    php_trees = _scan_php_trees(source_dir, ("app", "routes", "config", "bootstrap"))
    composer_req = (packages.get("composer") or {}).get("require") or {}
    env_meta = database.get("env_metadata") or {}
    effective_schema = database.get("effective_schema") or {}

    # 1. Polymorphic relations & morphMap (only treat *_type as polymorphic when paired with *_id/*_uuid/*_ulid)
    morph_relations: list[dict[str, str]] = []
    for rel, meta in sorted(model_details.items()):
        text = _read_text(source_dir / rel)
        for kind in re.findall(r"->\s*(morphTo|morphMany|morphOne|morphToMany|morphedByMany)\s*\(", text):
            morph_relations.append({"model": rel, "relation": kind})

    morph_columns: list[dict[str, Any]] = []
    for tbl, tmeta in sorted(effective_schema.items()):
        if tbl.startswith("__") or not isinstance(tmeta, dict):
            continue
        col_names = set((tmeta.get("columns") or {}).keys())
        cols = [
            c for c in col_names
            if c.endswith("_type") and any(f"{c[:-5]}{sfx}" in col_names for sfx in ("_id", "_uuid", "_ulid"))
        ]
        if cols:
            morph_columns.append({"table": tbl, "columns": sorted(cols)})

    enforce_morph_map_files: list[str] = []
    morph_map_only_files: list[str] = []
    morph_map_aliases: dict[str, str] = {}
    for rel, text in php_trees:
        clean_t = _strip_php_comments(text)
        use_imports: dict[str, str] = {}
        for um in re.finditer(r"(?m)^\s*use\s+([A-Za-z0-9_\\]+)(?:\s+as\s+([A-Za-z0-9_]+))?\s*;", clean_t):
            fqcn = um.group(1).lstrip("\\")
            alias_name = um.group(2) or fqcn.split("\\")[-1]
            use_imports[alias_name] = fqcn
        for kind_fn in ("enforceMorphMap", "morphMap"):
            for mm_m in re.finditer(rf"\b{kind_fn}\s*\(\s*(?:\[|\barray\s*\()", clean_t, re.IGNORECASE):
                is_p = clean_t[mm_m.end() - 1] == "("
                arr_end = _find_matching_bracket(clean_t, mm_m.end() - 1, "(" if is_p else "[", ")" if is_p else "]")
                arr_block = clean_t[mm_m.end() : arr_end - 1]
                for k, v in _extract_php_assoc_dict(arr_block).items():
                    raw_target = v.strip()
                    if raw_target.endswith("::class"):
                        cls_ref = raw_target[:-7].strip().lstrip("\\")
                        resolved_target = use_imports.get(cls_ref, cls_ref)
                    else:
                        resolved_target = raw_target.lstrip("\\")
                    morph_map_aliases[k] = resolved_target
                if kind_fn == "enforceMorphMap" and rel not in enforce_morph_map_files:
                    enforce_morph_map_files.append(rel)
                elif kind_fn == "morphMap" and rel not in morph_map_only_files:
                    morph_map_only_files.append(rel)

    has_polymorphic_pkg = any(
        p in composer_req
        for p in ("spatie/laravel-permission", "spatie/laravel-medialibrary", "spatie/laravel-activitylog", "laravel/sanctum")
    )
    uses_php_fqcn_risk = bool((morph_relations or morph_columns or has_polymorphic_pkg) and not enforce_morph_map_files)

    # 2. Encrypted casts & Crypt / encrypt() / decrypt() payloads
    encrypted_fields: list[dict[str, str]] = []
    for rel, meta in sorted(model_details.items()):
        for field, cast_val in sorted((meta.get("casts") or {}).items()):
            if "encrypted" in cast_val.lower():
                encrypted_fields.append({"model": rel, "field": field, "cast": cast_val})

    crypt_call_files = sorted(
        rel
        for rel, text in php_trees
        if re.search(r"\bCrypt::(?:encrypt|decrypt)|(?<![>:A-Za-z0-9_])(?:encrypt|decrypt)\s*\(", _strip_php_comments(text))
    )

    # 3. Password hashes (resolve config/hashing.php driver cleanly instead of matching `'argon' => [...]` section key!)
    hash_hints: set[str] = set()
    signed_url_files: list[str] = []
    hashing_cfg_path = source_dir / "config" / "hashing.php"
    if hashing_cfg_path.is_file():
        h_drv, _ = _evaluate_php_config_driver(_read_text(hashing_cfg_path), ("driver",), env_meta)
        h_drv_l = h_drv.lower()
        if h_drv_l == "bcrypt":
            hash_hints.add("bcrypt ($2y$)")
        elif h_drv_l == "argon2id":
            hash_hints.add("argon2id")
        elif h_drv_l in ("argon", "argon2i"):
            hash_hints.add("argon2i")

    for rel, text in php_trees:
        clean_t = _strip_php_comments(text)
        if re.search(r"(?:\bbcrypt\s*\(|Hash::make|Hash::check|PASSWORD_BCRYPT)", clean_t):
            hash_hints.add("bcrypt ($2y$)")
        if "argon2id" in clean_t.lower() or "PASSWORD_ARGON2ID" in clean_t:
            hash_hints.add("argon2id")
        if re.search(r"(?:\bargon2i\b|PASSWORD_ARGON2I|Hash::driver\s*\(\s*['\"]argon['\"])", clean_t, re.IGNORECASE):
            hash_hints.add("argon2i")
        if re.search(r"(URL::temporarySignedRoute|URL::signedRoute|hasValidSignature)", clean_t):
            signed_url_files.append(rel)
    if not hash_hints:
        hash_hints.add("bcrypt ($2y$) [Laravel default]")

    passport_detected = "laravel/passport" in composer_req
    sanctum_detected = "laravel/sanctum" in composer_req or any(
        "Laravel\\Sanctum\\HasApiTokens" in text or ("HasApiTokens" in text and "Laravel\\Passport" not in text)
        for _, text in php_trees
    )

    # 4. SoftDeletes consistency
    soft_delete_models = sorted(rel for rel, meta in model_details.items() if meta.get("soft_deletes"))
    soft_delete_tables = sorted(
        tbl
        for tbl, tmeta in effective_schema.items()
        if not tbl.startswith("__") and isinstance(tmeta, dict) and "deleted_at" in (tmeta.get("columns") or {})
    )

    # 5. PHP serialize() surfaces & resolved runtime drivers
    php_serialize_files = sorted(
        rel for rel, text in php_trees if re.search(r"\b(?:serialize|unserialize)\s*\(", text)
    )
    queue_driver, _, _, _ = _resolve_laravel_runtime_driver_with_status(
        source_dir, env_meta, ("QUEUE_CONNECTION",), "config/queue.php", ("default",), "sync"
    )
    session_driver, _, _, _ = _resolve_laravel_runtime_driver_with_status(
        source_dir, env_meta, ("SESSION_DRIVER",), "config/session.php", ("driver",), "file"
    )
    cache_driver, _, _, _ = _resolve_laravel_runtime_driver_with_status(
        source_dir, env_meta, ("CACHE_STORE", "CACHE_DRIVER"), "config/cache.php", ("default",), "file"
    )
    cutover_drain_required = queue_driver not in ("sync", "") or bool(php_serialize_files)

    warnings: list[str] = []
    if uses_php_fqcn_risk:
        warnings.append(
            "Polymorphic *_type columns or packages detected without Relation::enforceMorphMap; Go/Rust must preserve literal PHP FQCN discriminators (e.g. App\\\\Models\\\\User) on read/write."
        )
    if encrypted_fields or crypt_call_files:
        warnings.append(
            "Laravel encrypted casts or Crypt calls detected; target must support Laravel AES-256-CBC/GCM JSON {iv,value,mac,tag} payloads with APP_KEY."
        )
    if sanctum_detected:
        warnings.append(
            "Sanctum tokens detected; preserve {id}|{plainText} SHA-256 hashing and personal_access_tokens.tokenable_type."
        )
    if passport_detected:
        warnings.append(
            "Laravel Passport OAuth2 detected; preserve oauth_* tables and RSA private/public keys."
        )
    if signed_url_files:
        warnings.append(
            "Signed URLs detected (URL::temporarySignedRoute / hasValidSignature); match HMAC-SHA256 canonical URL + expires query signing."
        )
    if soft_delete_models or soft_delete_tables:
        warnings.append(
            "SoftDeletes detected; ensure Go/Rust queries filter `deleted_at IS NULL` by default on these models/tables."
        )
    if cutover_drain_required:
        warnings.append(
            f"Queue/session serialization surface (QUEUE_CONNECTION={queue_driver}, SESSION_DRIVER={session_driver}); drain PHP-serialized queues or plan session cutover."
        )

    return {
        "morph_map": morph_map_aliases,
        "polymorphic": {
            "relations": morph_relations,
            "morph_columns": morph_columns,
            "enforce_morph_map_files": sorted(set(enforce_morph_map_files)),
            "morph_map_aliases": morph_map_aliases,
            "uses_php_fqcn_risk": uses_php_fqcn_risk,
        },
        "encryption": {
            "encrypted_model_fields": encrypted_fields,
            "crypt_call_files": crypt_call_files,
            "cipher_format": "laravel-app-key-json-mac" if (encrypted_fields or crypt_call_files) else None,
        },
        "auth_tokens": {
            "hash_algorithm_hints": sorted(hash_hints),
            "sanctum_detected": sanctum_detected,
            "passport_detected": passport_detected,
            "signed_url_files": sorted(set(signed_url_files)),
        },
        "soft_deletes": {
            "models": soft_delete_models,
            "tables": soft_delete_tables,
        },
        "serialization_surfaces": {
            "php_serialize_files": php_serialize_files,
            "queue_driver": queue_driver,
            "session_driver": session_driver,
            "cache_driver": cache_driver,
            "cutover_drain_required": cutover_drain_required,
        },
        "warnings": warnings,
    }


def _extract_array_keys(text: str, section_key: str) -> list[str]:
    clean = _strip_php_comments(text)
    m = re.search(rf"['\"]{re.escape(section_key)}['\"]\s*=>\s*(?:\[|\barray\s*\()", clean)
    if not m:
        return []
    open_ch = clean[m.end() - 1]
    close_ch = ")" if open_ch == "(" else "]"
    end_p = _find_matching_bracket(clean, m.end() - 1, open_ch, close_ch)
    inner = clean[m.end() : end_p - 1]
    pos = 0
    n = len(inner)
    b_depth = 0
    p_depth = 0
    keys: list[str] = []
    key_re = re.compile(r"['\"]([a-zA-Z0-9_.-]+)['\"]\s*=>")
    while pos < n:
        ch = inner[pos]
        if ch in ("[", "("):
            if ch == "[":
                b_depth += 1
            else:
                p_depth += 1
            pos += 1
        elif ch in ("]", ")"):
            if ch == "]":
                b_depth = max(0, b_depth - 1)
            else:
                p_depth = max(0, p_depth - 1)
            pos += 1
        elif b_depth == 0 and p_depth == 0 and ch in ("'", '"'):
            km = key_re.match(inner, pos)
            if km:
                keys.append(km.group(1))
                pos = km.end()
            else:
                j = pos + 1
                while j < n and inner[j] != ch:
                    if inner[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    j += 1
                pos = j + 1
        else:
            pos += 1
    return sorted(set(keys))


def _extract_top_level_return_keys(text: str) -> list[str]:
    clean = _strip_php_comments(text)
    m = re.search(r"return\s*(?:\[|\barray\s*\()", clean)
    if not m:
        return []
    open_ch = clean[m.end() - 1]
    close_ch = ")" if open_ch == "(" else "]"
    end_p = _find_matching_bracket(clean, m.end() - 1, open_ch, close_ch)
    inner = clean[m.end() : end_p - 1]
    # Wrap as synthetic section to reuse depth-0 key extractor
    return _extract_array_keys(f"'_top' => [{inner}]", "_top")


def inspect_config_frontend_and_queries(
    source_dir: Path,
    packages: dict[str, Any],
    blade_views: list[str],
    env_meta: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Audit config/*.php, bootstrap/app.php, middleware, RateLimiters, frontend stack, seeders, lang/, concurrency, and raw SQL."""
    composer_req = (packages.get("composer") or {}).get("require") or {}
    npm_deps = (packages.get("npm") or {}).get("dependencies") or {}
    env_vals = env_meta or {}

    def _cfg_text(name: str) -> str:
        p = source_dir / "config" / f"{name}.php"
        return _read_text(p) if p.is_file() else ""

    app_cfg_text = _cfg_text("app")
    auth_text = _cfg_text("auth")
    queue_text = _cfg_text("queue")
    cors_text = _cfg_text("cors")
    sanctum_text = _cfg_text("sanctum")
    session_text = _cfg_text("session")
    cache_text = _cfg_text("cache")
    mail_text = _cfg_text("mail")
    broadcasting_text = _cfg_text("broadcasting")
    permission_text = _cfg_text("permission")
    fortify_text = _cfg_text("fortify")
    cashier_text = _cfg_text("cashier")
    services_text = _cfg_text("services")

    services_configured = _extract_top_level_return_keys(services_text) if services_text else []

    kernel_file = source_dir / "app" / "Http" / "Kernel.php"
    kernel_text = _strip_php_comments(_read_text(kernel_file)) if kernel_file.is_file() else ""
    kernel_aliases: dict[str, str] = {}
    middleware_groups: dict[str, list[str]] = {}
    global_middleware: list[str] = []

    if kernel_text:
        for alias_prop in ("routeMiddleware", "middlewareAliases"):
            am = re.search(rf"\${alias_prop}\s*=\s*(?:\[|\barray\s*\()", kernel_text, re.IGNORECASE)
            if am:
                is_p = kernel_text[am.end() - 1] == "("
                a_end = _find_matching_bracket(kernel_text, am.end() - 1, "(" if is_p else "[", ")" if is_p else "]")
                kernel_aliases.update(_extract_php_assoc_dict(kernel_text[am.end() : a_end - 1]))
        gm_prop = re.search(r"\$middleware\s*=\s*(?:\[|\barray\s*\()", kernel_text, re.IGNORECASE)
        if gm_prop:
            is_p = kernel_text[gm_prop.end() - 1] == "("
            g_end = _find_matching_bracket(kernel_text, gm_prop.end() - 1, "(" if is_p else "[", ")" if is_p else "]")
            global_middleware.extend(_extract_mw_tokens(kernel_text[gm_prop.end() : g_end - 1]))
        mg_prop = re.search(r"\$middlewareGroups\s*=\s*(?:\[|\barray\s*\()", kernel_text, re.IGNORECASE)
        if mg_prop:
            is_p = kernel_text[mg_prop.end() - 1] == "("
            mg_end = _find_matching_bracket(kernel_text, mg_prop.end() - 1, "(" if is_p else "[", ")" if is_p else "]")
            for item in _split_top_level_args(kernel_text[mg_prop.end() : mg_end - 1]):
                km = re.match(r"^\s*['\"]([^'\"]+)['\"]\s*=>\s*(.+)$", item, re.DOTALL)
                if km:
                    middleware_groups[km.group(1)] = _extract_mw_tokens(km.group(2))

    bootstrap_app = source_dir / "bootstrap" / "app.php"
    bootstrap_text = _strip_php_comments(_read_text(bootstrap_app)) if bootstrap_app.is_file() else ""
    for b_am in re.finditer(r"\$middleware->alias\s*\(\s*(?:\[|\barray\s*\()", bootstrap_text, re.IGNORECASE):
        is_p = bootstrap_text[b_am.end() - 1] == "("
        ba_end = _find_matching_bracket(bootstrap_text, b_am.end() - 1, "(" if is_p else "[", ")" if is_p else "]")
        kernel_aliases.update(_extract_php_assoc_dict(bootstrap_text[b_am.end() : ba_end - 1]))
    for b_grp in ("web", "api"):
        for bgm in re.finditer(rf"\$middleware->{b_grp}\s*\(", bootstrap_text):
            be = _find_matching_bracket(bootstrap_text, bgm.end() - 1, "(", ")")
            toks = _extract_mw_tokens(bootstrap_text[bgm.end() : be - 1])
            if toks:
                middleware_groups.setdefault(b_grp, []).extend(toks)
    for bg_glob in re.finditer(r"\$middleware->(?:append|prepend|use)\s*\(", bootstrap_text):
        be = _find_matching_bracket(bootstrap_text, bg_glob.end() - 1, "(", ")")
        for t in _extract_mw_tokens(bootstrap_text[bg_glob.end() : be - 1]):
            if t not in global_middleware:
                global_middleware.append(t)
    l11_stateful_api = bool(re.search(r"\$middleware->statefulApi\s*\(", bootstrap_text))
    l11_throttle_redis = bool(re.search(r"\$middleware->throttleWithRedis\s*\(", bootstrap_text))

    clean_cors = _strip_php_comments(cors_text)
    def _extract_cors_list(key_name: str) -> list[str]:
        cm = re.search(rf"['\"]{re.escape(key_name)}['\"]\s*=>\s*(?:\[|\barray\s*\()", clean_cors, re.IGNORECASE)
        if cm:
            is_p = clean_cors[cm.end() - 1] == "("
            c_end = _find_matching_bracket(clean_cors, cm.end() - 1, "(" if is_p else "[", ")" if is_p else "]")
            return re.findall(r"['\"]([^'\"]+)['\"]", clean_cors[cm.end() : c_end - 1])
        exp_m = re.search(rf"['\"]{re.escape(key_name)}['\"]\s*=>\s*explode\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*env\s*\(\s*['\"]([A-Z0-9_]+)['\"](?:\s*,\s*['\"]([^'\"]*)['\"])?\s*\)\s*\)", clean_cors)
        if exp_m:
            raw_v = env_vals.get(exp_m.group(2)) if exp_m.group(2) in env_vals else (exp_m.group(3) or "")
            return [p.strip() for p in str(raw_v).split(exp_m.group(1)) if p.strip()]
        return []

    cors_cred_val, _ = _evaluate_php_config_driver(clean_cors, ("supports_credentials",), env_vals) if clean_cors else ("", "not_resolved")
    cors_supports_creds = str(cors_cred_val).lower() == "true"
    has_default_cors = bool(cors_text) or (source_dir / "routes" / "api.php").is_file()
    cors_policy = {
        "configured": bool(cors_text) or has_default_cors,
        "supports_credentials": cors_supports_creds,
        "paths": _extract_cors_list("paths") or (["api/*", "sanctum/csrf-cookie"] if not cors_text and has_default_cors else []),
        "allowed_origins": _extract_cors_list("allowed_origins") or (["*"] if not cors_text and has_default_cors else []),
        "allowed_methods": _extract_cors_list("allowed_methods") or (["*"] if not cors_text and has_default_cors else []),
        "allowed_headers": _extract_cors_list("allowed_headers") or (["*"] if not cors_text and has_default_cors else []),
        "exposed_headers": _extract_cors_list("exposed_headers"),
    }

    app_tz, _ = _evaluate_php_config_driver(app_cfg_text, ("timezone",), env_vals) if app_cfg_text else ("", "not_resolved")
    app_loc, _ = _evaluate_php_config_driver(app_cfg_text, ("locale",), env_vals) if app_cfg_text else ("", "not_resolved")
    app_fb_loc, _ = _evaluate_php_config_driver(app_cfg_text, ("fallback_locale",), env_vals) if app_cfg_text else ("", "not_resolved")
    app_cipher, _ = _evaluate_php_config_driver(app_cfg_text, ("cipher",), env_vals) if app_cfg_text else ("", "not_resolved")
    db_cfg_text = _cfg_text("database")

    json_without_wrapping = False
    policy_mappings: dict[str, str] = {}
    default_string_len: int | None = None
    folio_paths: list[str] = []
    for p_rel in _list_php_files(source_dir, "app/Providers"):
        p_txt = _strip_php_comments(_read_text(source_dir / p_rel))
        if "withoutWrapping" in p_txt:
            json_without_wrapping = True
        for gp_m in re.finditer(r"Gate::policy\s*\(\s*([A-Za-z0-9_\\]+)::class\s*,\s*([A-Za-z0-9_\\]+)::class\s*\)", p_txt):
            policy_mappings[gp_m.group(1).split("\\")[-1]] = gp_m.group(2).split("\\")[-1]
        pol_m = re.search(r"\$policies\s*=\s*(?:\[|\barray\s*\()", p_txt, re.IGNORECASE)
        if pol_m:
            is_p = p_txt[pol_m.end() - 1] == "("
            pe = _find_matching_bracket(p_txt, pol_m.end() - 1, "(" if is_p else "[", ")" if is_p else "]")
            for mp, pp in re.findall(r"([A-Za-z0-9_\\]+)::class\s*=>\s*([A-Za-z0-9_\\]+)::class", p_txt[pol_m.end() : pe - 1]):
                policy_mappings[mp.split("\\")[-1]] = pp.split("\\")[-1]
        sl_m = re.search(r"Schema::defaultStringLength\s*\(\s*(\d+)\s*\)", p_txt)
        if sl_m:
            default_string_len = int(sl_m.group(1))
        for fp_m in re.finditer(r"Folio::path\s*\(\s*([^)]+)\)", p_txt):
            folio_paths.append(fp_m.group(1).strip())
    for m_rel in _list_php_files(source_dir, "app/Models"):
        m_txt = _read_text(source_dir / m_rel)
        up_m = re.search(r"#\[UsePolicy\s*\(\s*([A-Za-z0-9_\\]+)::class\s*\)\]", m_txt)
        if up_m:
            policy_mappings[Path(m_rel).stem] = up_m.group(1).split("\\")[-1]

    sanctum_clean = _strip_php_comments(sanctum_text) if sanctum_text else ""
    clean_auth_txt = _strip_php_comments(auth_text) if auth_text else ""

    def _extract_named_cfg_blocks(cfg_txt: str, section: str) -> dict[str, dict[str, str]]:
        out_sec: dict[str, dict[str, str]] = {}
        sm = re.search(rf"['\"]{re.escape(section)}['\"]\s*=>\s*(?:\[|\barray\s*\()", cfg_txt, re.IGNORECASE)
        if not sm:
            return out_sec
        is_p = cfg_txt[sm.end() - 1] == "("
        s_end = _find_matching_bracket(cfg_txt, sm.end() - 1, "(" if is_p else "[", ")" if is_p else "]")
        sec_inner = cfg_txt[sm.end() : s_end - 1]
        for sub_k in _extract_array_keys(cfg_txt, section):
            km = re.search(rf"['\"]{re.escape(sub_k)}['\"]\s*=>\s*(?:\[|\barray\s*\()", sec_inner, re.IGNORECASE)
            if not km:
                continue
            kp = sec_inner[km.end() - 1] == "("
            ke = _find_matching_bracket(sec_inner, km.end() - 1, "(" if kp else "[", ")" if kp else "]")
            sub_body = sec_inner[km.end() : ke - 1]
            sub_kv: dict[str, str] = {}
            for sk, sv in _extract_php_assoc_dict(sub_body).items():
                clean_sv = sv.strip()
                if clean_sv.endswith("::class"):
                    clean_sv = clean_sv[:-7].strip().lstrip("\\")
                else:
                    toks_sv = _tokenize_php_config(clean_sv)
                    if toks_sv:
                        eval_sv, _, eval_st = _eval_php_expr(toks_sv, 0, env_vals)
                        if eval_st != "unsupported_expression" and eval_sv is not None and str(eval_sv).strip():
                            clean_sv = str(eval_sv).strip()
                sub_kv[sk] = clean_sv
            out_sec[sub_k] = sub_kv
        return out_sec

    auth_defaults: dict[str, str] = {}
    if clean_auth_txt:
        def_m = re.search(r"['\"]defaults['\"]\s*=>\s*(?:\[|\barray\s*\()", clean_auth_txt, re.IGNORECASE)
        if def_m:
            is_dp = clean_auth_txt[def_m.end() - 1] == "("
            d_end = _find_matching_bracket(clean_auth_txt, def_m.end() - 1, "(" if is_dp else "[", ")" if is_dp else "]")
            for dk, dv in _extract_php_assoc_dict(clean_auth_txt[def_m.end() : d_end - 1]).items():
                toks_dv = _tokenize_php_config(dv.strip())
                eval_dv, _, eval_dst = _eval_php_expr(toks_dv, 0, env_vals) if toks_dv else (None, 0, "not_resolved")
                auth_defaults[dk] = str(eval_dv).strip() if (eval_dst != "unsupported_expression" and eval_dv is not None) else dv.strip()
    auth_guard_details = _extract_named_cfg_blocks(clean_auth_txt, "guards") if clean_auth_txt else {}
    auth_provider_details = _extract_named_cfg_blocks(clean_auth_txt, "providers") if clean_auth_txt else {}
    auth_password_details = _extract_named_cfg_blocks(clean_auth_txt, "passwords") if clean_auth_txt else {}

    redis_prefix_val = ""
    if db_cfg_text:
        clean_db_txt = _strip_php_comments(db_cfg_text)
        rm = re.search(r"['\"]redis['\"]\s*=>\s*(?:\[|\barray\s*\()", clean_db_txt, re.IGNORECASE)
        if rm:
            is_rp = clean_db_txt[rm.end() - 1] == "("
            re_end = _find_matching_bracket(clean_db_txt, rm.end() - 1, "(" if is_rp else "[", ")" if is_rp else "]")
            r_block = clean_db_txt[rm.end() : re_end - 1]
            rp_val, _ = _evaluate_php_config_driver(f"return [{r_block}];", ("prefix",), env_vals)
            redis_prefix_val = rp_val or env_vals.get("REDIS_PREFIX") or ""
    elif env_vals.get("REDIS_PREFIX"):
        redis_prefix_val = env_vals["REDIS_PREFIX"]

    config_policies: dict[str, Any] = {
        "auth_guards": _extract_array_keys(auth_text, "guards"),
        "auth_providers": _extract_array_keys(auth_text, "providers"),
        "auth_passwords": _extract_array_keys(auth_text, "passwords"),
        "auth_config": {
            "default_guard": auth_defaults.get("guard") or env_vals.get("AUTH_GUARD") or "web",
            "default_passwords": auth_defaults.get("passwords") or env_vals.get("AUTH_PASSWORD_BROKER") or "users",
            "guards": auth_guard_details,
            "providers": auth_provider_details,
            "passwords": auth_password_details,
        },
        "queue_connections": _extract_array_keys(queue_text, "connections"),
        "cors_configured": bool(cors_policy["configured"]),
        "cors_supports_credentials": cors_supports_creds,
        "cors_policy": cors_policy,
        "sanctum_stateful_configured": bool(re.search(r"['\"]stateful['\"]\s*=>", sanctum_clean)) or l11_stateful_api,
        "laravel11_stateful_api": l11_stateful_api,
        "throttle_with_redis": l11_throttle_redis,
        "session_configured": bool(session_text),
        "external_services": services_configured,
        "http_kernel_present": bool(kernel_text),
        "middleware_aliases": kernel_aliases,
        "middleware_groups": middleware_groups,
        "global_middleware": global_middleware,
        "app_timezone": app_tz or env_vals.get("APP_TIMEZONE") or "UTC",
        "app_locale": app_loc or env_vals.get("APP_LOCALE") or "en",
        "app_fallback_locale": app_fb_loc or env_vals.get("APP_FALLBACK_LOCALE") or "en",
        "app_cipher": app_cipher or "AES-256-CBC",
        "redis_prefix": redis_prefix_val,
        "json_without_wrapping": json_without_wrapping,
        "policy_mappings": policy_mappings,
        "default_string_length": default_string_len,
    }
    if session_text:
        s_drv, _ = _evaluate_php_config_driver(session_text, ("driver",), env_vals)
        s_lt, _ = _evaluate_php_config_driver(session_text, ("lifetime",), env_vals)
        s_enc, _ = _evaluate_php_config_driver(session_text, ("encrypt",), env_vals)
        s_http, _ = _evaluate_php_config_driver(session_text, ("http_only",), env_vals)
        s_same, _ = _evaluate_php_config_driver(session_text, ("same_site",), env_vals)
        s_cookie, _ = _evaluate_php_config_driver(session_text, ("cookie",), env_vals)
        s_dom, _ = _evaluate_php_config_driver(session_text, ("domain",), env_vals)
        s_path, _ = _evaluate_php_config_driver(session_text, ("path",), env_vals)
        s_ser, _ = _evaluate_php_config_driver(session_text, ("serialization",), env_vals)
        config_policies["session_config"] = {
            "driver": s_drv or "file",
            "lifetime": s_lt or "120",
            "encrypt": str(s_enc).lower() == "true",
            "http_only": str(s_http).lower() != "false",
            "same_site": s_same or "lax",
            "cookie": s_cookie or env_vals.get("SESSION_COOKIE") or "laravel_session",
            "domain": s_dom or env_vals.get("SESSION_DOMAIN") or None,
            "path": s_path or "/",
            "serialization": s_ser or "php",
        }
    if cache_text:
        c_def, _ = _evaluate_php_config_driver(cache_text, ("default",), env_vals)
        c_pref, _ = _evaluate_php_config_driver(cache_text, ("prefix",), env_vals)
        config_policies["cache_config"] = {
            "default": c_def or "file",
            "prefix": c_pref or env_vals.get("CACHE_PREFIX") or "",
            "stores": _extract_array_keys(cache_text, "stores"),
        }
    if mail_text:
        m_def, _ = _evaluate_php_config_driver(mail_text, ("default",), env_vals)
        config_policies["mail_config"] = {
            "default": m_def or "smtp",
            "mailers": _extract_array_keys(mail_text, "mailers"),
        }
    if broadcasting_text:
        b_def, _ = _evaluate_php_config_driver(broadcasting_text, ("default",), env_vals)
        config_policies["broadcasting_config"] = {
            "default": b_def or "log",
            "connections": _extract_array_keys(broadcasting_text, "connections"),
        }
    if permission_text:
        p_teams, _ = _evaluate_php_config_driver(permission_text, ("teams",), env_vals)
        p_wild, _ = _evaluate_php_config_driver(permission_text, ("enable_wildcard_permission",), env_vals)
        config_policies["permission_config"] = {
            "teams": str(p_teams).lower() == "true",
            "wildcard": str(p_wild).lower() == "true",
            "table_names": _extract_array_keys(permission_text, "table_names"),
        }
    if fortify_text:
        f_guard, _ = _evaluate_php_config_driver(fortify_text, ("guard",), env_vals)
        f_feats = re.findall(r"Features::([a-zA-Z0-9_]+)\s*\(", _strip_php_comments(fortify_text))
        config_policies["fortify_config"] = {"guard": f_guard or "web", "features": sorted(set(f_feats))}
    if cashier_text:
        ca_cur, _ = _evaluate_php_config_driver(cashier_text, ("currency",), env_vals)
        ca_tol, _ = _evaluate_php_config_driver(cashier_text, ("tolerance",), env_vals)
        config_policies["cashier_config"] = {"currency": ca_cur or "usd", "webhook_tolerance": ca_tol or "300"}

    # Custom HTTP middleware inspection
    middleware_details: list[dict[str, Any]] = []
    for mw_rel in _list_php_files(source_dir, "app/Http/Middleware"):
        mw_clean = _strip_php_comments(_read_text(source_dir / mw_rel))
        cls_m = re.search(r"class\s+([A-Za-z0-9_]+)", mw_clean)
        behaviors: list[str] = []
        if re.search(r"->header\s*\(|headers->set\s*\(", mw_clean):
            behaviors.append("mutates_headers")
        if re.search(r"\babort\s*\(|response\s*\([^)]*\)\s*->\s*json\s*\(", mw_clean):
            behaviors.append("early_abort_or_json")
        if re.search(r"\bredirect\s*\(", mw_clean):
            behaviors.append("redirects")
        if re.search(r"auth\s*\(\s*\)|\$request->user\s*\(", mw_clean):
            behaviors.append("auth_check")
        if re.search(r"tenant|organization|workspace", mw_clean, re.IGNORECASE):
            behaviors.append("tenant_context")
        middleware_details.append(
            {
                "file": mw_rel,
                "class": cls_m.group(1) if cls_m else Path(mw_rel).stem,
                "behaviors": behaviors,
            }
        )

    # 2. Bootstrap & Rate Limiters & Exceptions
    handler_file = source_dir / "app" / "Exceptions" / "Handler.php"
    handler_text = _strip_php_comments(_read_text(handler_file)) if handler_file.is_file() else ""
    custom_exc_files = [r for r in _list_php_files(source_dir, "app/Exceptions") if not r.endswith("/Handler.php")]
    has_custom_exception_handler = bool(
        "withExceptions(" in bootstrap_text
        or handler_file.is_file()
        or custom_exc_files
    )
    exception_handler_meta: dict[str, Any] = {
        "handler_file": "app/Exceptions/Handler.php" if handler_file.is_file() else ("bootstrap/app.php" if "withExceptions(" in bootstrap_text else None),
        "custom_exception_files": custom_exc_files,
        "dont_report": _extract_php_string_list(_read_text(handler_file), "dontReport") if handler_file.is_file() else [],
        "dont_flash": _extract_php_string_list(_read_text(handler_file), "dontFlash") if handler_file.is_file() else [],
        "uses_with_exceptions": "withExceptions(" in bootstrap_text,
    }

    php_trees = _scan_php_trees(source_dir, ("app", "routes", "bootstrap"))
    rate_limiters: list[dict[str, str]] = []
    for rel, text in php_trees:
        for rl_name in re.findall(r"RateLimiter::for\s*\(\s*['\"]([^'\"]+)['\"]", text):
            rate_limiters.append({"name": rl_name, "file": rel})

    # Concurrency & locking primitives
    concurrency_and_locks: list[dict[str, Any]] = []
    for rel, text in php_trees:
        clean_t = _strip_php_comments(text)
        found_prims: list[str] = []
        if re.search(r"\bDB::transaction\s*\(", clean_t):
            found_prims.append("DB::transaction")
        if re.search(r"\bDB::beginTransaction\s*\(", clean_t):
            found_prims.append("DB::beginTransaction")
        if re.search(r"->\s*lockForUpdate\s*\(", clean_t):
            found_prims.append("lockForUpdate")
        if re.search(r"->\s*sharedLock\s*\(", clean_t):
            found_prims.append("sharedLock")
        if re.search(r"\bCache::lock\s*\(", clean_t):
            found_prims.append("Cache::lock")
        if re.search(r"\bRedis::lock\s*\(", clean_t):
            found_prims.append("Redis::lock")
        if re.search(r"\bCache::atomic\s*\(", clean_t):
            found_prims.append("Cache::atomic")
        if found_prims:
            concurrency_and_locks.append({"file": rel, "primitives": found_prims})

    # 3. Frontend stack (Inertia + shared props + SSR, Livewire/Volt, Folio, Vite, Mix, Blade)
    inertia_files = sorted(
        rel for rel, text in php_trees if "Inertia::render" in text or "inertia(" in text or "HandleInertiaRequests" in text
    )
    inertia_shared_props: list[str] = []
    for rel in inertia_files:
        if "HandleInertiaRequests" in rel or "HandleInertiaRequests" in _read_text(source_dir / rel):
            h_clean = _strip_php_comments(_read_text(source_dir / rel))
            sh_m = re.search(r"function\s+share\s*\([^)]*\)[^{]*\{", h_clean)
            if sh_m:
                sh_end = _find_matching_bracket(h_clean, sh_m.end() - 1, "{", "}")
                sk, _ = _extract_return_array_top_keys(h_clean[sh_m.end() : sh_end - 1])
                inertia_shared_props.extend(sk)
    uses_inertia = "inertiajs/inertia-laravel" in composer_req or bool(inertia_files) or any(
        k.startswith("@inertiajs/") for k in npm_deps
    )
    inertia_ssr = bool(
        (source_dir / "bootstrap" / "ssr").is_dir()
        or (source_dir / "config" / "inertia.php").is_file()
        or any((source_dir / vf).is_file() and "ssr" in _read_text(source_dir / vf) for vf in ("vite.config.js", "vite.config.ts", "vite.config.mjs"))
    )
    livewire_php = _list_php_files(source_dir, "app/Livewire") + _list_php_files(source_dir, "app/Http/Livewire")
    blade_texts = {bv: _read_text(source_dir / bv) for bv in blade_views}
    livewire_blade = [
        bv for bv, bt in blade_texts.items() if "<livewire:" in bt or "@livewire(" in bt or "@volt" in bt
    ]
    volt_files = sorted(
        {bv for bv, bt in blade_texts.items() if "@volt" in bt or "Livewire\\Volt" in bt or "Volt\\state" in bt}
        | {rel for rel, text in php_trees if "Volt::route" in text}
    )
    uses_volt = "livewire/volt" in composer_req or bool(volt_files)
    folio_pages = sorted(
        bv for bv in blade_views if bv.startswith("resources/views/pages/") and not any(p in bv.lower() for p in ("/mail/", "/emails/"))
    )
    uses_folio = "laravel/folio" in composer_req or bool(folio_paths)
    uses_livewire = "livewire/livewire" in composer_req or bool(livewire_php) or bool(livewire_blade) or uses_volt
    vite_config = any((source_dir / f).is_file() for f in ("vite.config.js", "vite.config.ts", "vite.config.mjs", "vite.config.cjs", "vite.config.mts"))
    vite_manifest = (source_dir / "public" / "build" / "manifest.json").is_file()
    mix_configured = (source_dir / "webpack.mix.js").is_file() or (source_dir / "public" / "mix-manifest.json").is_file()

    non_mail_blades = [bv for bv in blade_views if not any(p in bv.lower() for p in ("/mail/", "/emails/", "/pdf/", "/notifications/"))]
    if uses_livewire:
        primary_stack = "livewire"
    elif uses_inertia:
        primary_stack = "inertia"
    elif non_mail_blades or (blade_views and not (source_dir / "routes" / "api.php").is_file()):
        primary_stack = "blade"
    else:
        primary_stack = "api_only"

    blade_features = {
        "uses_csrf": any("@csrf" in bt or "csrf_field" in bt for bt in blade_texts.values()),
        "uses_method_spoofing": any("@method(" in bt for bt in blade_texts.values()),
        "uses_validation_errors": any("$errors" in bt or "@error(" in bt for bt in blade_texts.values()),
        "uses_components": any("<x-" in bt for bt in blade_texts.values()) or (source_dir / "app" / "View" / "Components").is_dir(),
    }

    frontend_stack: dict[str, Any] = {
        "primary_stack": primary_stack,
        "uses_inertia": uses_inertia,
        "inertia_files": inertia_files,
        "inertia_ssr": inertia_ssr,
        "uses_livewire": uses_livewire,
        "livewire_components": sorted(set(livewire_php)),
        "livewire_blade_refs": sorted(set(livewire_blade)),
        "uses_volt": uses_volt,
        "volt_files": volt_files,
        "uses_folio": uses_folio,
        "folio_pages": folio_pages if uses_folio else [],
        "uses_vite": vite_config or vite_manifest,
        "has_vite_manifest": vite_manifest,
        "uses_mix": mix_configured,
        "blade_view_count": len(blade_views),
        "blade_features": blade_features,
    }
    if inertia_shared_props:
        frontend_stack["inertia_shared_props"] = sorted(set(inertia_shared_props))

    # 4. Seeders classification & localization
    seeder_details: list[dict[str, Any]] = []
    for rel in _list_php_files(source_dir, "database/seeders"):
        text = _read_text(source_dir / rel)
        tables = sorted(set(re.findall(r"DB::table\s*\(\s*['\"]([^'\"]+)['\"]", text)))
        models = sorted(set(re.findall(r"\b([A-Z][A-Za-z0-9_]+)::(?:create|firstOrCreate|updateOrCreate|upsert)\s*\(", text)))
        called = sorted(set(re.findall(r"([A-Za-z0-9_]+)::class", text)))
        stem_l = Path(rel).stem.lower()
        has_faker_or_factory = "fake" in text.lower() or "::factory(" in text
        is_reference = (
            any(tok in stem_l for tok in ("role", "permission", "lookup", "country", "plan", "setting", "currency", "status"))
            and not has_faker_or_factory
        )
        seeder_details.append(
            {
                "file": rel,
                "kind": "reference" if is_reference else "general_or_factory",
                "tables": tables,
                "models": models,
                "calls": called,
            }
        )

    lang_dir = source_dir / "lang"
    if not lang_dir.is_dir():
        lang_dir = source_dir / "resources" / "lang"
    locales: list[str] = []
    validation_lang_files: list[str] = []
    if lang_dir.is_dir():
        for entry in sorted(lang_dir.iterdir()):
            if entry.is_dir() and entry.name != "vendor":
                locales.append(entry.name)
                val_php = entry / "validation.php"
                if val_php.is_file():
                    validation_lang_files.append(val_php.relative_to(source_dir).as_posix())
            elif entry.is_file() and entry.suffix == ".json":
                locales.append(entry.stem)

    # 5. Raw SQL & DB views/triggers/procedures/functions/materialized views
    raw_sql_findings: list[dict[str, Any]] = []
    for rel, text in _scan_php_trees(source_dir, ("app", "routes", "config", "database/migrations", "database/seeders")):
        patterns = re.findall(
            r"\b(DB::(?:raw|statement|unprepared|select|insert|update|delete)|whereRaw|havingRaw|groupByRaw|fromRaw|joinRaw|selectRaw|orderByRaw|CREATE\s+TRIGGER|CREATE\s+(?:OR\s+REPLACE\s+)?(?:MATERIALIZED\s+)?VIEW|CREATE\s+PROCEDURE|CREATE\s+FUNCTION|CREATE\s+TYPE|CREATE\s+INDEX\s+CONCURRENTLY)\b",
            text,
            re.IGNORECASE,
        )
        if patterns:
            raw_sql_findings.append({"file": rel, "patterns": sorted({p.upper() if p.lower().startswith("create") else p for p in patterns})})

    return {
        "config_policies": config_policies,
        "middleware_details": middleware_details,
        "has_custom_exception_handler": has_custom_exception_handler,
        "exception_handler": exception_handler_meta,
        "custom_exception_files": custom_exc_files,
        "rate_limiters": rate_limiters,
        "concurrency_and_locks": concurrency_and_locks,
        "frontend_stack": frontend_stack,
        "seeder_details": seeder_details,
        "localization": {
            "locales": sorted(set(locales)),
            "validation_files": validation_lang_files,
            "has_custom_validation_lang": bool(validation_lang_files),
        },
        "raw_sql_and_db_objects": raw_sql_findings,
    }


def _extract_database_connection_settings(
    clean_db_cfg: str,
    conn_name: str,
    env_meta: dict[str, str],
) -> dict[str, str]:
    """Extract driver, table prefix, and PostgreSQL schema/search_path for a named config/database.php connection."""
    out: dict[str, str] = {}
    if not clean_db_cfg or not conn_name:
        return out
    c_m = re.search(rf"['\"]{re.escape(conn_name)}['\"]\s*=>\s*(?:\[|\barray\s*\()", clean_db_cfg)
    if not c_m:
        return out
    is_p = clean_db_cfg[c_m.end() - 1] == "("
    c_end = _find_matching_bracket(clean_db_cfg, c_m.end() - 1, "(" if is_p else "[", ")" if is_p else "]")
    block = clean_db_cfg[c_m.end() : c_end - 1]
    for cfg_k in ("driver", "prefix", "search_path", "schema"):
        km = re.search(rf"['\"]{cfg_k}['\"]\s*=>\s*([^,\n\]]+)", block)
        if not km:
            continue
        raw_expr = km.group(1).strip()
        toks = _tokenize_php_config(raw_expr)
        val, _, st = _eval_php_expr(toks, 0, env_meta) if toks else (None, 0, "not_resolved")
        if st != "unsupported_expression" and val is not None:
            s_val = str(val).strip()
            if s_val:
                out[cfg_k] = s_val
    return out


def inspect_tenancy_and_connections(
    source_dir: Path,
    packages: dict[str, Any],
    database: dict[str, Any],
) -> dict[str, Any]:
    """Inspect config/database.php multi-DB/read-write connections and multi-tenancy scoping."""
    composer_req = (packages.get("composer") or {}).get("require") or {}
    db_cfg_path = source_dir / "config" / "database.php"
    db_cfg_text = _read_text(db_cfg_path) if db_cfg_path.is_file() else ""
    clean_db_cfg = _strip_php_comments(db_cfg_text)
    configured_connections = _extract_array_keys(db_cfg_text, "connections")
    env_meta = database.get("env_metadata") or {}
    default_conn = str(database.get("default_connection") or env_meta.get("DB_CONNECTION") or "").strip()
    if not default_conn and db_cfg_text:
        default_conn = _extract_php_config_driver(db_cfg_text, ("default",), env_meta)
    default_conn_settings = _extract_database_connection_settings(clean_db_cfg, default_conn, env_meta)
    raw_driver = (default_conn_settings.get("driver") or database.get("driver") or default_conn).strip().lower()
    norm_driver = {"postgres": "postgresql", "pgsql": "postgresql", "mariadb": "mysql"}.get(raw_driver, raw_driver)
    read_write_split = bool(
        re.search(r"['\"]read['\"]\s*=>\s*\[", clean_db_cfg)
        and re.search(r"['\"]write['\"]\s*=>\s*\[", clean_db_cfg)
    )

    php_trees = _scan_php_trees(source_dir, ("app", "routes", "bootstrap"))
    db_connection_calls: list[dict[str, str]] = []
    model_connection_overrides: list[dict[str, str]] = []
    tenancy_files: set[str] = set()

    for rel, text in php_trees:
        for conn in sorted(set(re.findall(r"(?:DB|Schema)::connection\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", text))):
            db_connection_calls.append({"file": rel, "connection": conn})
        if rel.startswith("app/Models/") or (rel.count("/") == 1 and rel.startswith("app/")):
            conn_m = re.search(r"\$connection\s*=\s*['\"]([^'\"]+)['\"]", _strip_php_comments(text))
            if conn_m:
                model_connection_overrides.append({"model": rel, "connection": conn_m.group(1)})
        if re.search(r"(BelongsToTenant|TenantScope|InitializeTenancy|IdentifyTenant|NeedsTenant)", text):
            tenancy_files.add(rel)

    tenancy_packages = [
        p
        for p in ("stancl/tenancy", "spatie/laravel-multitenancy", "tenancy/tenancy")
        if p in composer_req
    ]
    effective_schema = database.get("effective_schema") or {}
    tenant_scoped_tables = sorted(
        tbl
        for tbl, tmeta in effective_schema.items()
        if not tbl.startswith("__") and isinstance(tmeta, dict) and any(col in (tmeta.get("columns") or {}) for col in ("tenant_id", "organization_id", "workspace_id"))
    )
    tenancy_detected = bool(tenancy_packages or tenancy_files or tenant_scoped_tables)

    return {
        "default_connection": default_conn or None,
        "default_driver": norm_driver or None,
        "table_prefix": default_conn_settings.get("prefix") or database.get("table_prefix") or "",
        "schema": default_conn_settings.get("search_path") or default_conn_settings.get("schema") or database.get("schema") or "",
        "database_connections": {
            "configured_connections": configured_connections,
            "read_write_split_detected": read_write_split,
            "db_connection_calls": db_connection_calls,
            "model_connection_overrides": model_connection_overrides,
        },
        "multi_tenancy": {
            "detected": tenancy_detected,
            "packages": tenancy_packages,
            "tenancy_files": sorted(tenancy_files),
            "tenant_scoped_tables": tenant_scoped_tables,
        },
    }


def inspect_test_cases(source_dir: Path) -> list[dict[str, Any]]:
    """Extract individual PHPUnit and Pest test cases from tests/Feature and tests/Unit."""
    cases: list[dict[str, Any]] = []
    assert_patterns = (
        "actingAs",
        "assertStatus",
        "assertOk",
        "assertCreated",
        "assertRedirect",
        "assertJson",
        "assertDatabaseHas",
        "Queue::fake",
        "Mail::fake",
        "Notification::fake",
        "Event::fake",
        "Storage::fake",
    )
    for suite_name, rel_dir in (("feature", "tests/Feature"), ("unit", "tests/Unit")):
        for rel in _list_php_files(source_dir, rel_dir):
            text = _read_text(source_dir / rel)
            found_names: list[tuple[str, str]] = []
            # PHPUnit explicit test_* methods
            for m in re.finditer(r"public\s+function\s+(test_[A-Za-z0-9_]+)\s*\(", text):
                found_names.append((m.group(1), "phpunit"))
            # PHPUnit #[Test] or /** @test */ docblock methods (even across */ or extra attributes)
            for m in re.finditer(
                r"(?:#\[(?:\\?PHPUnit\\Framework\\Attributes\\)?Test\]|@test\b[\s\S]{0,120}?\*/)(?:\s*#\[[^\]]+\])*\s*(?:public\s+)?function\s+([A-Za-z0-9_]+)\s*\(",
                text,
            ):
                if not m.group(1).startswith("test_"):
                    found_names.append((m.group(1), "phpunit"))
            # Pest it('...') / test('...')
            for m in re.finditer(r"\b(?:it|test)\s*\(\s*['\"]([^'\"]+)['\"]", text):
                found_names.append((m.group(1), "pest"))

            signals = [sig for sig in assert_patterns if sig in text]
            for rm in re.finditer(r"->(?:get|post|put|patch|delete|json|getJson|postJson|putJson|patchJson|deleteJson)\s*\(\s*(?:[^,]+,\s*)?['\"](/[^'\"]*)['\"]", text):
                if rm.group(1) not in signals:
                    signals.append(rm.group(1))
            seen_local: set[str] = set()
            for name, framework in found_names:
                if name in seen_local:
                    continue
                seen_local.add(name)
                cases.append(
                    {
                        "suite": suite_name,
                        "file": rel,
                        "name": name,
                        "framework": framework,
                        "signals": signals,
                    }
                )
    return cases


def _extract_up_body(text: str) -> str:
    """Return only the forward up() migration body (comment/string-aware) so down() never pollutes schema."""
    up_m = re.search(r"function\s+up\s*\([^)]*\)[^{]*\{", text)
    if not up_m:
        down_m = re.search(r"function\s+down\s*\(", text)
        return text[: down_m.start()] if down_m else text
    end_p = _find_matching_bracket(text, up_m.end() - 1, "{", "}")
    return text[up_m.end() : end_p - 1]


def _split_php_statements(block: str) -> list[str]:
    """Split PHP block statements by ';' outside quotes, heredocs, comments, and #[...] attributes."""
    stmts: list[str] = []
    cur: list[str] = []
    in_q: str | None = None
    i = 0
    n = len(block)
    while i < n:
        ch = block[i]
        if in_q:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                cur.append(block[i])
            elif ch == in_q:
                in_q = None
        else:
            if block.startswith("//", i) or (ch == "#" and not block.startswith("#[", i)):
                nl = block.find("\n", i)
                i = n if nl == -1 else nl + 1
                continue
            if block.startswith("/*", i):
                end = block.find("*/", i + 2)
                i = n if end == -1 else end + 2
                continue
            if block.startswith("<<<", i):
                h_end = _consume_heredoc(block, i)
                if h_end is not None:
                    cur.append(block[i:h_end])
                    i = h_end
                    continue
            if ch in ("'", '"'):
                in_q = ch
                cur.append(ch)
            elif ch == ";":
                s = "".join(cur).strip()
                if s:
                    stmts.append(s)
                cur = []
            else:
                cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        stmts.append(tail)
    return stmts


def _pluralize_table(snake: str) -> str:
    low = snake.lower()
    if low in _IRREGULAR_PLURALS:
        return _IRREGULAR_PLURALS[low]
    if low.endswith("y") and len(snake) > 1 and low[-2] not in "aeiou":
        return snake[:-1] + "ies"
    if low.endswith(("s", "x", "z", "ch", "sh")):
        return snake + "es"
    return snake + "s"


def _parse_fk_actions(stmt: str) -> tuple[str, str]:
    on_del = "NO ACTION"
    on_upd = "NO ACTION"
    if "->cascadeOnDelete()" in stmt:
        on_del = "CASCADE"
    elif "->nullOnDelete()" in stmt:
        on_del = "SET NULL"
    elif "->restrictOnDelete()" in stmt:
        on_del = "RESTRICT"
    elif dm := re.search(r"->onDelete\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", stmt):
        on_del = dm.group(1).upper()
    if "->cascadeOnUpdate()" in stmt:
        on_upd = "CASCADE"
    elif "->nullOnUpdate()" in stmt:
        on_upd = "SET NULL"
    elif "->restrictOnUpdate()" in stmt:
        on_upd = "RESTRICT"
    elif um := re.search(r"->onUpdate\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", stmt):
        on_upd = um.group(1).upper()
    return on_del, on_upd


def _strip_blueprint_comments(stmt: str) -> str:
    """Remove `->comment(...)` calls from a Blueprint statement before modifier scanning."""
    out: list[str] = []
    pos = 0
    for m in re.finditer(r"->comment\s*\(", stmt):
        if m.start() < pos:
            continue
        out.append(stmt[pos : m.start()])
        end_p = _find_matching_bracket(stmt, m.end() - 1, "(", ")")
        pos = end_p
    out.append(stmt[pos:])
    return "".join(out)


def _parse_constrained_target(stmt: str, default_tbl: str) -> tuple[str, str]:
    """Parse `->constrained('users', 'user_id')` or named `table:/column:` args."""
    cm = re.search(r"->constrained\s*\(", stmt)
    if not cm:
        return default_tbl, "id"
    end_p = _find_matching_bracket(stmt, cm.end() - 1, "(", ")")
    inner = stmt[cm.end() : end_p - 1].strip()
    if not inner:
        return default_tbl, "id"
    args = _split_top_level_args(inner)
    tbl: str | None = None
    col: str = "id"
    pos_idx = 0
    for a in args:
        nm_t = re.match(r"^(?:table\s*:\s*)?['\"]([^'\"]+)['\"]$", a)
        nm_c = re.match(r"^column\s*:\s*['\"]([^'\"]+)['\"]$", a)
        if re.match(r"^table\s*:", a) and nm_t:
            tbl = nm_t.group(1)
        elif nm_c:
            col = nm_c.group(1)
        elif nm_t:
            if pos_idx == 0:
                tbl = nm_t.group(1)
            elif pos_idx == 1:
                col = nm_t.group(1)
            pos_idx += 1
        elif a.lower() == "null" and pos_idx == 0:
            pos_idx += 1
    return tbl or default_tbl, col


def _extract_precision_arg(extra: str | None) -> str | None:
    if not extra:
        return None
    pm = re.search(r"precision\s*:\s*(\d+)", extra)
    if pm:
        return pm.group(1)
    args = _split_top_level_args(extra)
    if args and re.match(r"^\d+$", args[0].strip()):
        return args[0].strip()
    return None


def _parse_blueprint_operations(
    block: str,
    *,
    default_str_len: int | None = None,
    allow_unsigned: bool = True,
    enums_map: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Extract ordered column/index/FK/collation operations from a Blueprint closure."""
    ops: list[dict[str, Any]] = []
    str_len_default = str(default_str_len or 255)
    u_sfx = " UNSIGNED" if allow_unsigned else ""
    bp_charset_m = re.search(r"\$table->charset\s*=\s*['\"]([^'\"]+)['\"]", block)
    bp_coll_m = re.search(r"\$table->collation\s*=\s*['\"]([^'\"]+)['\"]", block)
    if bp_charset_m or bp_coll_m:
        ops.append(
            {
                "op": "table_collation",
                "charset": bp_charset_m.group(1) if bp_charset_m else None,
                "collation": bp_coll_m.group(1) if bp_coll_m else None,
            }
        )

    for raw_stmt in _split_php_statements(block):
        if "->" not in raw_stmt:
            continue
        # Normalize variable names like $t-> or $blueprint-> into $table->
        stmt = re.sub(r"\$(?:t|blueprint|table)\s*->", "$table->", raw_stmt)
        if "$table->" not in stmt:
            continue
        stmt = _strip_blueprint_comments(stmt)

        if m := re.search(r"\$table->id\s*\(\s*(?:['\"]([^'\"]+)['\"])?\s*\)", stmt):
            ops.append({"op": "add_column", "name": m.group(1) or "id", "type": f"BIGINT{u_sfx}", "pk": True, "notnull": True})
            continue
        if m := re.search(r"\$table->(bigIncrements|increments|mediumIncrements|smallIncrements|tinyIncrements)\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", stmt):
            inc_kind, inc_col = m.groups()
            inc_type = (
                f"BIGINT{u_sfx}"
                if inc_kind == "bigIncrements"
                else (
                    f"TINYINT{u_sfx}"
                    if inc_kind == "tinyIncrements"
                    else (f"SMALLINT{u_sfx}" if inc_kind == "smallIncrements" else f"INTEGER{u_sfx}")
                )
            )
            ops.append({"op": "add_column", "name": inc_col, "type": inc_type, "pk": True, "notnull": True})
            continue
        if m := re.search(r"\$table->(timestampsTz|timestamps|nullableTimestampsTz|nullableTimestamps|datetimes)\s*\(([^)]*)\)", stmt):
            ts_fn, ts_args = m.group(1), m.group(2).strip()
            base_ts = "TIMESTAMPTZ" if ts_fn.endswith("Tz") else "TIMESTAMP"
            prec = _extract_precision_arg(ts_args)
            ts_sql = f"{base_ts}({prec})" if prec else base_ts
            ops.append({"op": "add_column", "name": "created_at", "type": ts_sql, "notnull": False})
            ops.append({"op": "add_column", "name": "updated_at", "type": ts_sql, "notnull": False})
            continue
        if re.search(r"\$table->dropTimestamps(?:Tz)?\s*\(", stmt):
            ops.append({"op": "drop_column", "name": "created_at"})
            ops.append({"op": "drop_column", "name": "updated_at"})
            continue
        if m := re.search(r"\$table->(softDeletesTz|softDeletes)\s*\(([^)]*)\)", stmt):
            sd_fn, sd_args = m.group(1), m.group(2).strip()
            sd_parts = _split_top_level_args(sd_args) if sd_args else []
            sd_col = "deleted_at"
            sd_prec = None
            for sp in sd_parts:
                cm_s = re.match(r"^(?:column\s*:\s*)?['\"]([^'\"]+)['\"]$", sp)
                pm_s = re.match(r"^(?:precision\s*:\s*)?(\d+)$", sp)
                if cm_s:
                    sd_col = cm_s.group(1)
                elif pm_s:
                    sd_prec = pm_s.group(1)
            base_ts = "TIMESTAMPTZ" if sd_fn.endswith("Tz") else "TIMESTAMP"
            sd_sql = f"{base_ts}({sd_prec})" if sd_prec else base_ts
            ops.append({"op": "add_column", "name": sd_col, "type": sd_sql, "notnull": False})
            continue
        if m := re.search(r"\$table->dropSoftDeletes(?:Tz)?\s*\(\s*(?:['\"]([^'\"]+)['\"])?\s*\)", stmt):
            ops.append({"op": "drop_column", "name": m.group(1) or "deleted_at"})
            continue
        if m := re.search(r"\$table->rememberToken\s*\(", stmt):
            ops.append({"op": "add_column", "name": "remember_token", "type": "VARCHAR(100)", "notnull": False})
            continue
        if re.search(r"\$table->dropRememberToken\s*\(", stmt):
            ops.append({"op": "drop_column", "name": "remember_token"})
            continue
        if m := re.search(r"\$table->(nullable)?(Uuid|Ulid)?[Mm]orphs\s*\(\s*['\"]([^'\"]+)['\"]", stmt):
            is_nullable, id_kind, prefix = m.groups()
            id_type = "UUID" if id_kind == "Uuid" else ("CHAR(26)" if id_kind == "Ulid" else f"BIGINT{u_sfx}")
            notnull = not bool(is_nullable)
            ops.append({"op": "add_column", "name": f"{prefix}_type", "type": f"VARCHAR({str_len_default})", "notnull": notnull})
            ops.append({"op": "add_column", "name": f"{prefix}_id", "type": id_type, "notnull": notnull})
            ops.append({"op": "add_index", "kind": "index", "columns": [f"{prefix}_type", f"{prefix}_id"]})
            continue
        if m := re.search(r"\$table->dropMorphs\s*\(\s*['\"]([^'\"]+)['\"]", stmt):
            prefix = m.group(1)
            ops.append({"op": "drop_column", "name": f"{prefix}_type"})
            ops.append({"op": "drop_column", "name": f"{prefix}_id"})
            continue
        if m := re.search(r"\$table->foreignIdFor\s*\(\s*([A-Za-z0-9_\\]+)::class(?:\s*,\s*['\"]([^'\"]+)['\"])?\s*\)", stmt):
            cls_short = m.group(1).split("\\")[-1]
            snake = re.sub(r"(?<!^)(?=[A-Z])", "_", cls_short).lower()
            col_n = m.group(2) or (snake + "_id")
            null_m = re.search(r"->nullable\s*\(\s*(true|false)?\s*\)", stmt, re.IGNORECASE)
            notnull = not (null_m and (null_m.group(1) is None or null_m.group(1).lower() == "true"))
            ops.append({"op": "add_column", "name": col_n, "type": f"BIGINT{u_sfx}", "notnull": notnull})
            if "->index(" in stmt:
                ops.append({"op": "add_index", "kind": "index", "columns": [col_n]})
            if "->constrained" in stmt:
                default_tbl = _pluralize_table(col_n[:-3] if col_n.endswith("_id") else snake)
                inferred_tbl, ref_col = _parse_constrained_target(stmt, default_tbl)
                on_del, on_upd = _parse_fk_actions(stmt)
                ops.append(
                    {
                        "op": "add_fk",
                        "columns": [col_n],
                        "references": [ref_col],
                        "referenced_columns": [ref_col],
                        "from": col_n,
                        "to": ref_col,
                        "table": inferred_tbl,
                        "on_delete": on_del,
                        "on_update": on_upd,
                    }
                )
            continue
        if m := re.search(r"\$table->dropConstrainedForeignId(?:For)?\s*\(\s*(?:['\"]([^'\"]+)['\"]|([A-Za-z0-9_\\]+)::class)\s*\)", stmt):
            col_n = m.group(1) or (re.sub(r"(?<!^)(?=[A-Z])", "_", m.group(2).split("\\")[-1]).lower() + "_id")
            ops.append({"op": "drop_fk", "targets": [col_n]})
            ops.append({"op": "drop_column", "name": col_n})
            continue
        if m := re.search(r"\$table->dropColumns?\s*\(", stmt):
            d_end = _find_matching_bracket(stmt, m.end() - 1, "(", ")")
            cols = re.findall(r"['\"]([^'\"]+)['\"]", stmt[m.end() : d_end - 1])
            for col in cols:
                ops.append({"op": "drop_column", "name": col})
            continue
        if m := re.search(r"\$table->renameColumn\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", stmt):
            ops.append({"op": "rename_column", "from": m.group(1), "to": m.group(2)})
            continue
        if m := re.search(r"\$table->dropForeign\s*\(\s*(\[[^\]]+\]|array\s*\([^)]+\)|['\"][^'\"]+['\"])\s*\)", stmt, re.IGNORECASE):
            cols_or_name = re.findall(r"['\"]([^'\"]+)['\"]", m.group(1))
            ops.append({"op": "drop_fk", "targets": cols_or_name})
            continue
        if m := re.search(r"\$table->(dropIndex|dropUnique|dropPrimary|dropFullText|dropSpatialIndex)\s*\(\s*(\[[^\]]+\]|array\s*\([^)]+\)|['\"][^'\"]+['\"])\s*\)", stmt, re.IGNORECASE):
            cols_or_name = re.findall(r"['\"]([^'\"]+)['\"]", m.group(2))
            ops.append({"op": "drop_index", "kind": m.group(1), "targets": cols_or_name})
            continue
        if m := re.search(r"\$table->renameIndex\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", stmt):
            ops.append({"op": "rename_index", "from": m.group(1), "to": m.group(2)})
            continue
        if m := re.search(r"\$table->(index|unique|primary|fullText|spatialIndex)\s*\(", stmt):
            ix_kind = m.group(1).lower()
            p_open = m.end() - 1
            p_end = _find_matching_bracket(stmt, p_open, "(", ")")
            ix_args = _split_top_level_args(stmt[p_open + 1 : p_end - 1])
            if ix_args:
                cols_arg = ix_args[0].strip()
                raw_inner = _unwrap_php_array_literal(cols_arg)
                item_exprs = _split_top_level_args(raw_inner) if raw_inner is not None else [cols_arg]
                cols: list[str] = []
                expr_parts: list[str] = []
                for idx_e_i, it in enumerate(item_exprs):
                    raw_m = re.match(r"DB::raw\s*\(\s*['\"](.+?)['\"]\s*\)$", it.strip(), re.DOTALL)
                    if raw_m:
                        expr_sql = re.sub(r"\s+", " ", raw_m.group(1).strip())
                        expr_parts.append(expr_sql)
                        cols.append(f"__expr_{idx_e_i}")
                    else:
                        str_m = re.match(r"^['\"]([^'\"]+)['\"]$", it.strip())
                        if str_m:
                            cols.append(str_m.group(1))
                idx_op: dict[str, Any] = {"op": "add_index", "kind": ix_kind, "columns": cols}
                if expr_parts:
                    idx_op["expression"] = ", ".join(expr_parts)
                if len(ix_args) > 1:
                    nm_m = re.match(r"^(?:name\s*:\s*)?['\"]([^'\"]+)['\"]$", ix_args[1].strip())
                    if nm_m:
                        idx_op["name"] = nm_m.group(1)
                tail_s = stmt[p_end:]
                wh_m = re.search(r"->where\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", tail_s)
                if wh_m:
                    idx_op["where"] = wh_m.group(1)
                alg_m = re.search(r"->algorithm\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", tail_s)
                if alg_m:
                    idx_op["method"] = alg_m.group(1).lower()
                ops.append(idx_op)
                continue
        if m := re.search(
            r"\$table->foreign\s*\(\s*(\[[^\]]+\]|array\s*\([^)]+\)|['\"][^'\"]+['\"])(?:\s*,\s*['\"]([^'\"]+)['\"])?\s*\)",
            stmt,
            re.IGNORECASE,
        ):
            ref_m = re.search(r"->references\s*\(\s*(\[[^\]]+\]|array\s*\([^)]+\)|['\"][^'\"]+['\"])\s*\)", stmt, re.IGNORECASE)
            on_m = re.search(r"->on\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", stmt, re.IGNORECASE)
            if ref_m and on_m:
                from_cols = re.findall(r"['\"]([^'\"]+)['\"]", m.group(1))
                fk_name = m.group(2)
                if not fk_name:
                    nm_m = re.search(r"->name\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", stmt, re.IGNORECASE)
                    if nm_m:
                        fk_name = nm_m.group(1)
                to_cols = re.findall(r"['\"]([^'\"]+)['\"]", ref_m.group(1))
                on_del, on_upd = _parse_fk_actions(stmt)
                fk_rec: dict[str, Any] = {
                    "op": "add_fk",
                    "columns": from_cols,
                    "references": to_cols,
                    "referenced_columns": to_cols,
                    "from": from_cols[0] if len(from_cols) == 1 else "",
                    "to": to_cols[0] if len(to_cols) == 1 else "",
                    "table": on_m.group(1),
                    "on_delete": on_del,
                    "on_update": on_upd,
                    "deferrable": "->deferrable(" in stmt,
                }
                if fk_name:
                    fk_rec["name"] = fk_name
                ops.append(fk_rec)
                continue

        col_head_m = re.search(
            r"\$table->(foreignId|foreignUuid|foreignUlid|uuid|ulid|string|char|text|tinyText|mediumText|longText|integer|bigInteger|mediumInteger|unsignedBigInteger|unsignedInteger|unsignedMediumInteger|unsignedSmallInteger|unsignedTinyInteger|smallInteger|tinyInteger|decimal|unsignedDecimal|float|double|boolean|json|jsonb|dateTimeTz|dateTime|date|timestampTz|timestamp|timeTz|time|year|ipAddress|macAddress|binary|enum|set|geometry|point|geography|vector)\s*\(",
            stmt,
        )
        if col_head_m:
            lar_type = col_head_m.group(1)
            p_open = col_head_m.end() - 1
            p_end = _find_matching_bracket(stmt, p_open, "(", ")")
            call_args = stmt[p_open + 1 : p_end - 1].strip()
            arg_m = re.match(r"(?:column\s*:\s*)?['\"]([^'\"]+)['\"](?:\s*,\s*(.+))?$", call_args, re.DOTALL)
            if not arg_m:
                continue
            col_name = arg_m.group(1)
            extra = arg_m.group(2).strip() if arg_m.group(2) else None
            null_m = re.search(r"->nullable\s*\(\s*(true|false)?\s*\)", stmt, re.IGNORECASE)
            notnull = not (null_m and (null_m.group(1) is None or null_m.group(1).lower() == "true"))
            is_unsigned = allow_unsigned and (lar_type.startswith("unsigned") or "->unsigned()" in stmt)

            enum_sql = f"VARCHAR({str_len_default})"
            if lar_type in ("enum", "set") and extra:
                enum_expr = re.sub(r"^\s*allowed\s*:\s*", "", extra.strip())
                arr_inner = _unwrap_php_array_literal(enum_expr)
                if arr_inner is not None:
                    enum_vals = re.findall(r"['\"]([^'\"]+)['\"]", arr_inner)
                    if enum_vals:
                        enum_sql = ("SET(" if lar_type == "set" else "ENUM(") + ",".join(f"'{v}'" for v in enum_vals) + ")"
                else:
                    en_ref = re.search(r"([A-Za-z0-9_\\]+)::(?:cases|values)\s*\(", extra)
                    if en_ref and enums_map:
                        en_short = en_ref.group(1).split("\\")[-1]
                        if en_short in enums_map and enums_map[en_short].get("values"):
                            vals_list = enums_map[en_short]["values"]
                            enum_sql = ("SET(" if lar_type == "set" else "ENUM(") + ",".join(f"'{v}'" for v in vals_list) + ")"

            # Support PHP 8 named args like `length: 32` or `places: 4, total: 12` in either order
            len_arg = None
            if extra:
                nm_len = re.search(r"(?:length\s*:\s*)?(\d+)", extra)
                if nm_len:
                    len_arg = nm_len.group(1)
            dec_spec = "8,2"
            if lar_type in ("decimal", "unsignedDecimal") and extra:
                tot_m = re.search(r"(?:total|precision)\s*:\s*(\d+)", extra)
                plc_m = re.search(r"(?:places|scale)\s*:\s*(\d+)", extra)
                if tot_m or plc_m:
                    tot_v = tot_m.group(1) if tot_m else "8"
                    plc_v = plc_m.group(1) if plc_m else "2"
                    dec_spec = f"{tot_v},{plc_v}"
                else:
                    nums = [a.strip() for a in _split_top_level_args(extra) if re.match(r"^\d+$", a.strip())]
                    if len(nums) >= 2:
                        dec_spec = f"{nums[0]},{nums[1]}"
                    elif len(nums) == 1:
                        dec_spec = f"{nums[0]},2"

            prec_arg = _extract_precision_arg(extra) if lar_type in ("dateTime", "dateTimeTz", "timestamp", "timestampTz", "time", "timeTz") else None
            dt_sql = f"TIMESTAMP({prec_arg})" if prec_arg else "TIMESTAMP"
            dt_tz_sql = f"TIMESTAMPTZ({prec_arg})" if prec_arg else "TIMESTAMPTZ"
            tm_sql = f"TIME({prec_arg})" if prec_arg else "TIME"
            tm_tz_sql = f"TIMETZ({prec_arg})" if prec_arg else "TIMETZ"

            type_map = {
                "foreignId": f"BIGINT{u_sfx}",
                "bigInteger": f"BIGINT{u_sfx}" if is_unsigned else "BIGINT",
                "unsignedBigInteger": f"BIGINT{u_sfx}",
                "integer": f"INTEGER{u_sfx}" if is_unsigned else "INTEGER",
                "mediumInteger": f"INTEGER{u_sfx}" if is_unsigned else "INTEGER",
                "unsignedInteger": f"INTEGER{u_sfx}",
                "unsignedMediumInteger": f"INTEGER{u_sfx}",
                "smallInteger": f"SMALLINT{u_sfx}" if is_unsigned else "SMALLINT",
                "unsignedSmallInteger": f"SMALLINT{u_sfx}",
                "tinyInteger": f"TINYINT{u_sfx}" if is_unsigned else "TINYINT",
                "unsignedTinyInteger": f"TINYINT{u_sfx}",
                "string": f"VARCHAR({len_arg or str_len_default})",
                "char": f"CHAR({len_arg or str_len_default})",
                "text": "TEXT",
                "tinyText": "TEXT",
                "mediumText": "TEXT",
                "longText": "TEXT",
                "boolean": "BOOLEAN",
                "json": "JSON",
                "jsonb": "JSONB",
                "date": "DATE",
                "dateTime": dt_sql,
                "dateTimeTz": dt_tz_sql,
                "timestamp": dt_sql,
                "timestampTz": dt_tz_sql,
                "time": tm_sql,
                "timeTz": tm_tz_sql,
                "year": "SMALLINT",
                "ipAddress": "VARCHAR(45)",
                "macAddress": "VARCHAR(17)",
                "binary": "BYTEA",
                "uuid": "UUID",
                "foreignUuid": "UUID",
                "ulid": "CHAR(26)",
                "foreignUlid": "CHAR(26)",
                "decimal": f"NUMERIC({dec_spec})",
                "unsignedDecimal": f"NUMERIC({dec_spec})",
                "float": "DOUBLE PRECISION",
                "double": "DOUBLE PRECISION",
                "enum": enum_sql,
                "set": enum_sql,
                "geometry": "GEOMETRY",
                "point": "POINT",
                "geography": "GEOGRAPHY",
                "vector": "VECTOR",
            }
            default_val: str | None = None
            if "->useCurrent()" in stmt:
                default_val = "CURRENT_TIMESTAMP"
            elif (d_idx := stmt.find("->default(")) != -1:
                d_open = stmt.find("(", d_idx)
                d_end = _find_matching_bracket(stmt, d_open, "(", ")")
                raw_def = stmt[d_open + 1 : d_end - 1].strip()
                raw_inner_m = re.match(r"DB::raw\s*\(\s*['\"]([^'\"]+)['\"]\s*\)$", raw_def)
                default_val = raw_inner_m.group(1).strip() if raw_inner_m else raw_def

            stored_as_m = re.search(r"->storedAs\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", stmt)
            virtual_as_m = re.search(r"->virtualAs\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", stmt)
            col_charset_m = re.search(r"->charset\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", stmt)
            col_coll_m = re.search(r"->collation\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", stmt)
            uq_m = re.search(r"->unique\s*\(\s*(?:['\"]([^'\"]+)['\"])?\s*\)", stmt)
            ix_m = re.search(r"->index\s*\(\s*(?:['\"]([^'\"]+)['\"])?\s*\)", stmt)
            col_op: dict[str, Any] = {
                "op": "modify_column" if "->change()" in stmt else "add_column",
                "name": col_name,
                "type": type_map.get(lar_type, lar_type.upper()),
                "notnull": notnull,
                "unique": bool(uq_m),
                "pk": "->primary()" in stmt,
            }
            if ix_m:
                col_op["index"] = True
                if ix_m.group(1):
                    col_op["index_name"] = ix_m.group(1)
            if uq_m and uq_m.group(1):
                col_op["unique_name"] = uq_m.group(1)
            if default_val is not None:
                col_op["default"] = default_val
            if stored_as_m:
                col_op["stored_as"] = stored_as_m.group(1)
            if virtual_as_m:
                col_op["virtual_as"] = virtual_as_m.group(1)
            if col_charset_m:
                col_op["charset"] = col_charset_m.group(1)
            if col_coll_m:
                col_op["collation"] = col_coll_m.group(1)
            ops.append(col_op)
            if lar_type in ("foreignId", "foreignUuid", "foreignUlid") and "->constrained" in stmt:
                default_tbl = _pluralize_table(col_name[:-3] if col_name.endswith("_id") else col_name)
                inferred_tbl, ref_col = _parse_constrained_target(stmt, default_tbl)
                on_del, on_upd = _parse_fk_actions(stmt)
                ops.append(
                    {
                        "op": "add_fk",
                        "columns": [col_name],
                        "references": [ref_col],
                        "referenced_columns": [ref_col],
                        "from": col_name,
                        "to": ref_col,
                        "table": inferred_tbl,
                        "on_delete": on_del,
                        "on_update": on_upd,
                    }
                )
    return ops


def _normalize_fk_record(fk: dict[str, Any]) -> dict[str, Any]:
    """Ensure every FK dict carries both `references` and `referenced_columns` cleanly."""
    rec = dict(fk)
    ref_cols = list(rec.get("referenced_columns") or rec.get("references") or ([rec["to"]] if rec.get("to") else []))
    if ref_cols:
        rec["references"] = ref_cols
        rec["referenced_columns"] = list(ref_cols)
    return rec


def _filter_driver_conditionals(up_body: str, db_conn: str = "") -> str:
    """Resolve `if (DB::getDriverName() === 'pgsql') { ... } else { ... }` so only the active branch executes."""
    norm_conn = {"postgres": "pgsql", "postgresql": "pgsql", "mariadb": "mysql"}.get(db_conn.lower(), db_conn.lower())
    drv_if_re = re.compile(
        r"\bif\s*\(\s*(?:[^)]*(?:getDriverName\s*\(\s*\)|config\s*\(\s*['\"]database\.default['\"]\s*\))[^)]*)\)\s*\{",
        re.IGNORECASE,
    )
    out: list[str] = []
    pos = 0
    while True:
        m = drv_if_re.search(up_body, pos)
        if not m:
            out.append(up_body[pos:])
            break
        out.append(up_body[pos : m.start()])
        branches: list[tuple[str | None, str]] = []
        cond_text = m.group(0)
        b_end = _find_matching_bracket(up_body, m.end() - 1, "{", "}")
        branches.append((cond_text, up_body[m.end() : b_end - 1]))
        cur = b_end
        while True:
            elseif_m = re.match(r"\s*elseif\s*\(([^)]+)\)\s*\{", up_body[cur:], re.IGNORECASE)
            if elseif_m:
                eb_open = cur + elseif_m.end() - 1
                eb_end = _find_matching_bracket(up_body, eb_open, "{", "}")
                branches.append((elseif_m.group(1), up_body[eb_open + 1 : eb_end - 1]))
                cur = eb_end
                continue
            else_m = re.match(r"\s*else\s*\{", up_body[cur:], re.IGNORECASE)
            if else_m:
                eb_open = cur + else_m.end() - 1
                eb_end = _find_matching_bracket(up_body, eb_open, "{", "}")
                branches.append((None, up_body[eb_open + 1 : eb_end - 1]))
                cur = eb_end
            break

        chosen_body = branches[0][1]
        if norm_conn:
            matched = False
            for cond_s, b_body in branches:
                if cond_s is None:
                    chosen_body = b_body
                    matched = True
                    break
                if re.search(rf"['\"]{re.escape(norm_conn)}['\"]", cond_s, re.IGNORECASE) and "!==" not in cond_s and "!=" not in cond_s:
                    chosen_body = b_body
                    matched = True
                    break
                if ("!==" in cond_s or "!=" in cond_s) and not re.search(rf"['\"]{re.escape(norm_conn)}['\"]", cond_s, re.IGNORECASE):
                    chosen_body = b_body
                    matched = True
                    break
            if not matched and branches[-1][0] is None:
                chosen_body = branches[-1][1]
        out.append(chosen_body)
        pos = cur
    return "".join(out)


def _extract_raw_sql_string(expr: str) -> str:
    """Extract raw SQL text from a PHP string literal or heredoc/nowdoc."""
    s = expr.strip()
    if s.startswith("<<<"):
        nl = s.find("\n")
        if nl != -1:
            hdr = s[3:nl].strip().strip("'\"")
            end_m = re.search(rf"^[ \t]*{re.escape(hdr)}\b", s[nl + 1 :], re.MULTILINE)
            return s[nl + 1 : nl + 1 + end_m.start()].strip() if end_m else s[nl + 1 :].strip()
    if (s.startswith("'") and s.endswith("'")) or (s.startswith('"') and s.endswith('"')):
        return s[1:-1]
    return s


def _apply_raw_sql_ddl(sql_str: str, effective_schema: dict[str, Any]) -> None:
    """Parse raw SQL DDL from DB::statement / DB::unprepared into effective_schema."""
    objs = effective_schema.setdefault("__objects__", {"views": {}, "triggers": {}, "procedures": {}, "unsupported": []})
    for vm in re.finditer(r"CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+[`\"]?([A-Za-z0-9_.]+)[`\"]?\s+AS\s+(.+?)(?:;|$)", sql_str, re.IGNORECASE | re.DOTALL):
        objs.setdefault("views", {})[vm.group(1).strip("`\"")] = re.sub(r"\s+", " ", vm.group(2).strip())
    for mvm in re.finditer(r"CREATE\s+MATERIALIZED\s+VIEW\s+[`\"]?([A-Za-z0-9_.]+)[`\"]?", sql_str, re.IGNORECASE):
        objs.setdefault("unsupported", []).append({"kind": "materialized view", "name": mvm.group(1).strip("`\"")})
    for tm in re.finditer(r"CREATE\s+(?:OR\s+REPLACE\s+)?TRIGGER\s+[`\"]?([A-Za-z0-9_.]+)[`\"]?\s+(.+?)(?:;|$)", sql_str, re.IGNORECASE | re.DOTALL):
        objs.setdefault("triggers", {})[tm.group(1).strip("`\"")] = re.sub(r"\s+", " ", tm.group(2).strip())
    for im in re.finditer(
        r"CREATE\s+(UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?[`\"]?([A-Za-z0-9_]+)[`\"]?\s+ON\s+[`\"]?([A-Za-z0-9_]+)[`\"]?\s*\((.+?)\)(?:\s+WHERE\s+([^;]+?))?(?:;|$)",
        sql_str,
        re.IGNORECASE | re.DOTALL,
    ):
        is_uniq = bool(im.group(1))
        idx_name = im.group(2)
        tbl = im.group(3)
        raw_cols = im.group(4).strip()
        where_p = re.sub(r"\s+", " ", im.group(5).strip()) if im.group(5) else None
        tbl_state = effective_schema.setdefault(
            tbl, {"columns": {}, "primary_key": [], "foreign_keys": [], "indexes": [], "checks": [], "check_constraints": []}
        )
        cols = [c.strip().strip("`\"") for c in _split_top_level_args(raw_cols) if c.strip()]
        ix_entry: dict[str, Any] = {
            "kind": "unique" if is_uniq else "index",
            "unique": is_uniq,
            "name": idx_name,
            "columns": ["__expr_0"] if "(" in raw_cols else cols,
        }
        if "(" in raw_cols:
            ix_entry["expression"] = re.sub(r"\s+", " ", raw_cols)
        if where_p:
            ix_entry["where"] = where_p
        if ix_entry not in tbl_state["indexes"]:
            tbl_state["indexes"].append(ix_entry)
    for fk_m in re.finditer(
        r"ALTER\s+TABLE\s+[`\"]?([A-Za-z0-9_]+)[`\"]?\s+ADD\s+CONSTRAINT\s+[`\"]?([A-Za-z0-9_]+)[`\"]?\s+FOREIGN\s+KEY\s*\(([^)]+)\)\s+REFERENCES\s+[`\"]?([A-Za-z0-9_]+)[`\"]?\s*\(([^)]+)\)",
        sql_str,
        re.IGNORECASE,
    ):
        tbl, fk_name, f_cols, ref_tbl, r_cols = fk_m.groups()
        from_l = [c.strip().strip("`\"") for c in f_cols.split(",") if c.strip()]
        to_l = [c.strip().strip("`\"") for c in r_cols.split(",") if c.strip()]
        tbl_state = effective_schema.setdefault(
            tbl, {"columns": {}, "primary_key": [], "foreign_keys": [], "indexes": [], "checks": [], "check_constraints": []}
        )
        fk_rec = _normalize_fk_record(
            {
                "name": fk_name,
                "table": ref_tbl,
                "columns": from_l,
                "references": to_l,
                "referenced_columns": to_l,
                "from": from_l[0] if len(from_l) == 1 else "",
                "to": to_l[0] if len(to_l) == 1 else "",
                "on_delete": "NO ACTION",
                "on_update": "NO ACTION",
            }
        )
        if fk_rec not in tbl_state["foreign_keys"]:
            tbl_state["foreign_keys"].append(fk_rec)
    for ren_m in re.finditer(
        r"ALTER\s+TABLE\s+[`\"]?([A-Za-z0-9_]+)[`\"]?\s+RENAME\s+COLUMN\s+[`\"]?([A-Za-z0-9_]+)[`\"]?\s+TO\s+[`\"]?([A-Za-z0-9_]+)[`\"]?",
        sql_str,
        re.IGNORECASE,
    ):
        tbl, old_c, new_c = ren_m.groups()
        if tbl in effective_schema and isinstance(effective_schema[tbl], dict):
            _cascade_rename_column(effective_schema[tbl], old_c, new_c)
    for chk_m in re.finditer(
        r"ALTER\s+TABLE\s+[`\"]?([A-Za-z0-9_]+)[`\"]?\s+ADD\s+CONSTRAINT\s+[`\"]?([A-Za-z0-9_]+)[`\"]?\s+CHECK\s*\(",
        sql_str,
        re.IGNORECASE,
    ):
        c_tbl, c_name = chk_m.groups()
        c_end = _find_matching_bracket(sql_str, chk_m.end() - 1, "(", ")")
        c_cond = sql_str[chk_m.end() : c_end - 1]
        norm_cond = re.sub(r"\s+", " ", c_cond.strip())
        tbl_state = effective_schema.setdefault(
            c_tbl, {"columns": {}, "primary_key": [], "foreign_keys": [], "indexes": [], "checks": [], "check_constraints": []}
        )
        chk_rec = {"name": c_name.strip(), "condition": norm_cond}
        if chk_rec not in tbl_state["checks"]:
            tbl_state["checks"].append(chk_rec)
        if norm_cond and norm_cond not in tbl_state["check_constraints"]:
            tbl_state["check_constraints"].append(norm_cond)


def _cascade_rename_column(tbl_state: dict[str, Any], old_col: str, new_col: str) -> None:
    """Rename column across columns, primary_key, indexes, and foreign_keys."""
    if old_col in tbl_state["columns"]:
        tbl_state["columns"][new_col] = tbl_state["columns"].pop(old_col)
    tbl_state["primary_key"] = [new_col if c == old_col else c for c in tbl_state.get("primary_key") or []]
    for ix in tbl_state.get("indexes") or []:
        if isinstance(ix, dict) and ix.get("columns"):
            ix["columns"] = [new_col if c == old_col else c for c in ix["columns"]]
    for fk in tbl_state.get("foreign_keys") or []:
        if isinstance(fk, dict):
            if fk.get("from") == old_col:
                fk["from"] = new_col
            if fk.get("columns"):
                fk["columns"] = [new_col if c == old_col else c for c in fk["columns"]]


def parse_migration_timeline(
    source_dir: Path,
    migrations: list[str],
    initial_schema: dict[str, Any] | None = None,
    *,
    default_str_len: int | None = None,
    allow_unsigned: bool = True,
    db_conn: str = "",
    enums_map: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse PHP migrations chronologically (optionally seeded from schema/*.sql dumps) into history and effective schema."""
    timeline: list[dict[str, Any]] = []
    effective_schema: dict[str, Any] = {}
    for tbl, meta in (initial_schema or {}).items():
        if tbl.startswith("__"):
            effective_schema[tbl] = meta
        elif isinstance(meta, dict):
            chk_strs = list(meta.get("check_constraints") or [])
            chk_objs = list(meta.get("checks") or [])
            for cs in chk_strs:
                if not any(isinstance(co, dict) and co.get("condition") == cs for co in chk_objs):
                    chk_objs.append({"name": "", "condition": str(cs)})
            for co in chk_objs:
                if isinstance(co, dict) and co.get("condition") and co["condition"] not in chk_strs:
                    chk_strs.append(str(co["condition"]))
            effective_schema[tbl] = {
                "columns": dict(meta.get("columns") or {}),
                "primary_key": list(meta.get("primary_key") or []),
                "foreign_keys": [_normalize_fk_record(fk) for fk in (meta.get("foreign_keys") or []) if isinstance(fk, dict)],
                "indexes": list(meta.get("indexes") or []),
                "checks": chk_objs,
                "check_constraints": chk_strs,
            }

    schema_stmt_re = re.compile(
        r"(?:Schema|\$schema)::(?:connection\s*\(\s*['\"]([^'\"]+)['\"]\s*\)\s*->\s*)?(create|table|dropIfExists|drop|rename)\s*\(\s*['\"]([^'\"]+)['\"](?:\s*,\s*(?:['\"]([^'\"]+)['\"]|(?:static\s+)?function\s*\([^)]*\)[^{]*\{))?",
        re.IGNORECASE,
    )
    db_stmt_re = re.compile(r"DB::(?:statement|unprepared)\s*\(", re.IGNORECASE)
    alter_check_re = re.compile(
        r'ALTER\s+TABLE\s+[`"]?([A-Za-z0-9_]+)[`"]?\s+ADD\s+CONSTRAINT\s+[`"]?([A-Za-z0-9_]+)[`"]?\s+CHECK\s*\(',
        re.IGNORECASE,
    )

    ordered_migs = sorted(migrations, key=lambda r: (Path(r).stem, r))
    for rel in ordered_migs:
        text = _read_text(source_dir / rel)
        raw_up = _strip_php_comments(_extract_up_body(text))
        up_body = _filter_driver_conditionals(raw_up, db_conn=db_conn)
        mig_id = Path(rel).stem
        ts_m = re.match(r"^(\d{4}_\d{2}_\d{2}_\d+)_(.+)$", mig_id)
        mig_ops: list[dict[str, Any]] = []

        # Collect closure variable assignments like `$cb = function ($table) { ... };`
        closure_vars: dict[str, str] = {}
        for cv_m in re.finditer(r"(\$[A-Za-z0-9_]+)\s*=\s*(?:static\s+)?function\s*\([^)]*\)[^{]*\{", up_body):
            cb_end = _find_matching_bracket(up_body, cv_m.end() - 1, "{", "}")
            closure_vars[cv_m.group(1)] = up_body[cv_m.end() : cb_end - 1]

        pos = 0
        while True:
            m_schema = schema_stmt_re.search(up_body, pos)
            m_db = db_stmt_re.search(up_body, pos)
            m_chk = alter_check_re.search(up_body, pos)
            candidates = [(c.start(), kind, c) for kind, c in (("schema", m_schema), ("db", m_db), ("chk", m_chk)) if c is not None]
            if not candidates:
                break
            _, earliest_kind, m = min(candidates, key=lambda x: x[0])

            if earliest_kind == "db":
                d_end = _find_matching_bracket(up_body, m.end() - 1, "(", ")")
                raw_sql = _extract_raw_sql_string(up_body[m.end() : d_end - 1])
                if raw_sql:
                    _apply_raw_sql_ddl(raw_sql, effective_schema)
                    mig_ops.append({"action": "raw_sql", "sql": re.sub(r"\s+", " ", raw_sql.strip())[:240]})
                pos = d_end
                continue

            if earliest_kind == "chk":
                c_tbl, c_name = m.groups()
                c_end = _find_matching_bracket(up_body, m.end() - 1, "(", ")")
                c_cond = up_body[m.end() : c_end - 1]
                norm_cond = re.sub(r"\s+", " ", c_cond.strip())
                tbl_state = effective_schema.setdefault(
                    c_tbl, {"columns": {}, "primary_key": [], "foreign_keys": [], "indexes": [], "checks": [], "check_constraints": []}
                )
                chk_rec = {"name": c_name.strip(), "condition": norm_cond}
                if chk_rec not in tbl_state["checks"]:
                    tbl_state["checks"].append(chk_rec)
                if norm_cond and norm_cond not in tbl_state["check_constraints"]:
                    tbl_state["check_constraints"].append(norm_cond)
                pos = c_end
                continue

            conn_name, action, tbl, rename_to = m.group(1), m.group(2).lower(), m.group(3), m.group(4)
            pos = m.end()

            if action in ("dropifexists", "drop"):
                effective_schema.pop(tbl, None)
                op_drop: dict[str, Any] = {"action": "drop_table", "table": tbl}
                if conn_name:
                    op_drop["connection"] = conn_name
                mig_ops.append(op_drop)
                continue
            if action == "rename" and rename_to:
                if tbl in effective_schema:
                    effective_schema[rename_to] = effective_schema.pop(tbl)
                op_ren: dict[str, Any] = {"action": "rename_table", "from": tbl, "to": rename_to}
                if conn_name:
                    op_ren["connection"] = conn_name
                mig_ops.append(op_ren)
                continue

            if up_body[m.end() - 1 : m.end()] == "{":
                i = _find_matching_bracket(up_body, m.end() - 1, "{", "}")
                closure_body = up_body[m.end() : i - 1]
                pos = i
            else:
                stmt_end = _find_route_statement_end(up_body, m.end())
                call_tail = up_body[m.end() : stmt_end]
                var_m = re.search(r"(\$[A-Za-z0-9_]+)", call_tail)
                closure_body = closure_vars.get(var_m.group(1), "") if var_m else ""
                pos = stmt_end

            bp_ops = _parse_blueprint_operations(
                closure_body,
                default_str_len=default_str_len,
                allow_unsigned=allow_unsigned,
                enums_map=enums_map,
            )
            mig_op_entry: dict[str, Any] = {"action": action, "table": tbl, "operations": bp_ops}
            if conn_name:
                mig_op_entry["connection"] = conn_name
            mig_ops.append(mig_op_entry)

            tbl_state = effective_schema.setdefault(
                tbl, {"columns": {}, "primary_key": [], "foreign_keys": [], "indexes": [], "checks": [], "check_constraints": []}
            )
            if conn_name and not tbl_state.get("connection"):
                tbl_state["connection"] = conn_name
            for op in bp_ops:
                kind = op["op"]
                if kind == "table_collation":
                    if op.get("charset"):
                        tbl_state["charset"] = op["charset"]
                    if op.get("collation"):
                        tbl_state["collation"] = op["collation"]
                elif kind in ("add_column", "modify_column"):
                    col_name = op["name"]
                    prev_col = tbl_state["columns"].get(col_name, {}) if kind == "modify_column" else {}
                    col_rec: dict[str, Any] = {
                        **prev_col,
                        "type": op["type"],
                        "notnull": bool(op.get("notnull", prev_col.get("notnull", True))),
                        "pk": 1 if op.get("pk") else prev_col.get("pk", 0),
                    }
                    if op.get("default") is not None:
                        col_rec["default"] = op["default"]
                    if op.get("stored_as"):
                        col_rec["stored_as"] = op["stored_as"]
                    if op.get("virtual_as"):
                        col_rec["virtual_as"] = op["virtual_as"]
                    if op.get("charset"):
                        col_rec["charset"] = op["charset"]
                    if op.get("collation"):
                        col_rec["collation"] = op["collation"]
                    tbl_state["columns"][col_name] = col_rec
                    if op.get("pk") and col_name not in tbl_state["primary_key"]:
                        tbl_state["primary_key"].append(col_name)
                    if op.get("unique"):
                        uq_entry: dict[str, Any] = {
                            "kind": "unique",
                            "unique": True,
                            "columns": [col_name],
                            "name": op.get("unique_name") or f"{tbl}_{col_name}_unique",
                        }
                        if uq_entry not in tbl_state["indexes"]:
                            tbl_state["indexes"].append(uq_entry)
                    if op.get("index"):
                        ix_entry: dict[str, Any] = {
                            "kind": "index",
                            "columns": [col_name],
                            "name": op.get("index_name") or f"{tbl}_{col_name}_index",
                        }
                        if ix_entry not in tbl_state["indexes"]:
                            tbl_state["indexes"].append(ix_entry)
                elif kind == "drop_column":
                    dc = op["name"]
                    tbl_state["columns"].pop(dc, None)
                    tbl_state["primary_key"] = [c for c in tbl_state["primary_key"] if c != dc]
                    tbl_state["indexes"] = [ix for ix in tbl_state["indexes"] if dc not in (ix.get("columns") or [])]
                    tbl_state["foreign_keys"] = [
                        fk for fk in tbl_state["foreign_keys"]
                        if fk.get("from") != dc and dc not in (fk.get("columns") or [])
                    ]
                elif kind == "rename_column":
                    _cascade_rename_column(tbl_state, op["from"], op["to"])
                elif kind == "add_fk":
                    col_for_name = op.get("from") or "_".join(op.get("columns") or [])
                    fk: dict[str, Any] = {
                        "table": op["table"],
                        "on_delete": op.get("on_delete", "NO ACTION"),
                        "on_update": op.get("on_update", "NO ACTION"),
                        "name": op.get("name") or f"{tbl}_{col_for_name}_foreign",
                    }
                    if op.get("columns"):
                        fk["columns"] = list(op["columns"])
                    if op.get("references") or op.get("referenced_columns"):
                        ref_list = list(op.get("referenced_columns") or op.get("references") or [])
                        fk["references"] = ref_list
                        fk["referenced_columns"] = list(ref_list)
                    if op.get("from"):
                        fk["from"] = op["from"]
                    if op.get("to"):
                        fk["to"] = op["to"]
                        if "references" not in fk:
                            fk["references"] = [op["to"]]
                            fk["referenced_columns"] = [op["to"]]
                    if op.get("deferrable"):
                        fk["deferrable"] = True
                    if fk not in tbl_state["foreign_keys"]:
                        tbl_state["foreign_keys"].append(fk)
                elif kind == "drop_fk":
                    targets = set(op.get("targets") or [])
                    conv_targets = targets | {f"{tbl}_{t}_foreign" for t in targets}
                    tbl_state["foreign_keys"] = [
                        fk
                        for fk in tbl_state["foreign_keys"]
                        if fk.get("name") not in conv_targets
                        and fk.get("from") not in targets
                        and tuple(fk.get("columns") or []) != tuple(op.get("targets") or [])
                    ]
                elif kind == "drop_index":
                    targets = set(op.get("targets") or [])
                    conv_ix = targets | {f"{tbl}_{t}_index" for t in targets} | {f"{tbl}_{t}_unique" for t in targets}
                    if op.get("kind") == "dropPrimary":
                        tbl_state["primary_key"] = []
                    else:
                        tbl_state["indexes"] = [
                            ix
                            for ix in tbl_state["indexes"]
                            if ix.get("name") not in conv_ix
                            and tuple(ix.get("columns") or []) != tuple(op.get("targets") or [])
                            and not (len(ix.get("columns") or []) == 1 and ix["columns"][0] in targets and len(targets) == 1)
                        ]
                elif kind == "rename_index":
                    for ix in tbl_state["indexes"]:
                        if ix.get("name") == op.get("from"):
                            ix["name"] = op.get("to")
                elif kind == "add_index":
                    if op["kind"] == "primary":
                        for pk_c in op["columns"]:
                            if pk_c not in tbl_state["primary_key"]:
                                tbl_state["primary_key"].append(pk_c)
                            if pk_c in tbl_state["columns"]:
                                tbl_state["columns"][pk_c]["pk"] = 1
                    else:
                        idx_cols = "_".join(op["columns"])
                        idx_entry = {
                            "kind": op["kind"],
                            "unique": op["kind"] == "unique",
                            "columns": op["columns"],
                            "name": op.get("name") or f"{tbl}_{idx_cols}_{op['kind']}",
                        }
                        if op.get("expression"):
                            idx_entry["expression"] = op["expression"]
                        if op.get("where"):
                            idx_entry["where"] = op["where"]
                        if op.get("method"):
                            idx_entry["method"] = op["method"]
                        if idx_entry not in tbl_state["indexes"]:
                            tbl_state["indexes"].append(idx_entry)

        timeline.append(
            {
                "file": rel,
                "migration_id": mig_id,
                "timestamp_prefix": ts_m.group(1) if ts_m else None,
                "actions": mig_ops,
            }
        )

    return timeline, effective_schema


def _parse_schema_dump_migrations(sql_text: str, dump_rel: str) -> list[dict[str, Any]]:
    """Extract squashed INSERT/COPY migration rows from database/schema/*.sql dumps."""
    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _add_entry(mig_name: str, batch_raw: Any) -> None:
        stem = Path(str(mig_name).strip()).stem
        if not stem or stem in seen_ids:
            return
        seen_ids.add(stem)
        try:
            batch_val: int | None = int(str(batch_raw).strip()) if batch_raw is not None else None
        except ValueError:
            batch_val = None
        ts_m = re.match(r"^(\d{4}_\d{2}_\d{2}_\d+)_(.+)$", stem)
        entries.append(
            {
                "file": dump_rel,
                "migration_id": stem,
                "batch": batch_val,
                "timestamp_prefix": ts_m.group(1) if ts_m else None,
                "actions": [],
                "squashed": True,
            }
        )

    ins_re = re.compile(
        r"INSERT\s+INTO\s+(?:[`\"]?[A-Za-z0-9_]+[`\"]?\s*\.\s*)?[`\"]?migrations[`\"]?\s*(?:\(([^)]*)\)\s*)?VALUES\s*(.+?);",
        re.IGNORECASE | re.DOTALL,
    )
    for m in ins_re.finditer(sql_text):
        col_hdr = m.group(1)
        cols = [c.strip().strip("`\"") .lower() for c in col_hdr.split(",")] if col_hdr else []
        mig_idx = cols.index("migration") if "migration" in cols else (1 if not cols or len(cols) >= 2 else 0)
        batch_idx = cols.index("batch") if "batch" in cols else (2 if not cols or len(cols) >= 3 else -1)
        vals_str = m.group(2)
        pos = 0
        while pos < len(vals_str):
            open_i = vals_str.find("(", pos)
            if open_i == -1:
                break
            close_i = _find_matching_bracket(vals_str, open_i, "(", ")")
            tup_inner = vals_str[open_i + 1 : close_i - 1]
            parts = _split_top_level_args(tup_inner)
            if 0 <= mig_idx < len(parts):
                raw_m = parts[mig_idx].strip().strip("'\"")
                raw_b = parts[batch_idx].strip().strip("'\"") if 0 <= batch_idx < len(parts) else None
                _add_entry(raw_m, raw_b)
            pos = close_i

    copy_re = re.compile(
        r"COPY\s+(?:[A-Za-z0-9_\"]+\.)?\"?migrations\"?\s*\(([^)]*)\)\s+FROM\s+stdin;\s*\n(.*?)\n\\\.",
        re.IGNORECASE | re.DOTALL,
    )
    for cm in copy_re.finditer(sql_text):
        cols = [c.strip().strip("\"`").lower() for c in cm.group(1).split(",")]
        mig_idx = cols.index("migration") if "migration" in cols else 1
        batch_idx = cols.index("batch") if "batch" in cols else 2
        for line in cm.group(2).splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            if 0 <= mig_idx < len(parts):
                _add_entry(parts[mig_idx], parts[batch_idx] if 0 <= batch_idx < len(parts) else None)

    return entries


def inspect_database(source_dir: Path, enums_map: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    env_example = source_dir / ".env.example"
    env_live = source_dir / ".env"
    env_source = env_live if env_live.is_file() else env_example

    db_meta: dict[str, str] = {}
    env_keys: list[str] = []
    if env_source.is_file():
        for raw_line in _read_text(env_source).splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val_raw = line.split("=", 1)
            key = key.strip()
            v_strip = val_raw.strip()
            if v_strip.startswith(("'", '"')) and len(v_strip) >= 2 and v_strip[-1] == v_strip[0]:
                val = v_strip[1:-1]
            else:
                # Strip inline `# comment` on unquoted values
                val = v_strip.split(" #", 1)[0].strip()
            env_keys.append(key)
            if not SECRET_ENV_PATTERNS.search(key):
                db_meta[key] = val

    migrations = _list_php_files(source_dir, "database/migrations")
    raw_created_tables: list[str] = []
    altered_tables: list[str] = []
    for mig in migrations:
        up_txt = _strip_php_comments(_extract_up_body(_read_text(source_dir / mig)))
        raw_created_tables.extend(SCHEMA_CREATE_RE.findall(up_txt))
        altered_tables.extend(SCHEMA_TABLE_RE.findall(up_txt))

    default_str_len = None
    for p_rel in _list_php_files(source_dir, "app/Providers"):
        sl_m = re.search(r"Schema::defaultStringLength\s*\(\s*(\d+)\s*\)", _read_text(source_dir / p_rel))
        if sl_m:
            default_str_len = int(sl_m.group(1))

    db_cfg_path = source_dir / "config" / "database.php"
    db_cfg_txt = _read_text(db_cfg_path) if db_cfg_path.is_file() else ""
    clean_db_cfg = _strip_php_comments(db_cfg_txt)
    default_conn = str(db_meta.get("DB_CONNECTION") or "").strip()
    if not default_conn and db_cfg_txt:
        default_conn = _extract_php_config_driver(db_cfg_txt, ("default",), db_meta)
    conn_settings = _extract_database_connection_settings(clean_db_cfg, default_conn, db_meta)
    db_driver = (conn_settings.get("driver") or default_conn or "").strip().lower()
    norm_driver = {"postgres": "postgresql", "pgsql": "postgresql", "mariadb": "mysql"}.get(db_driver, db_driver)

    schema_dir = source_dir / "database" / "schema"
    schema_dumps = (
        sorted(p.relative_to(source_dir).as_posix() for p in schema_dir.glob("*.sql") if p.is_file())
        if schema_dir.is_dir()
        else []
    )
    dump_seed_schema: dict[str, Any] = {}
    squashed_migrations: list[dict[str, Any]] = []
    if schema_dumps and parse_sql_ddl_schema is not None:
        conn_hint = str(db_driver or db_meta.get("DB_CONNECTION") or "").lower()
        for dump_rel in schema_dumps:
            dump_txt = _read_text(source_dir / dump_rel)
            no_cmt_sql = re.sub(r"--[^\n]*", "", dump_txt)
            if "sqlite" in dump_rel.lower() or conn_hint == "sqlite" or "AUTOINCREMENT" in no_cmt_sql.upper():
                dialect = "sqlite"
            elif "mysql" in dump_rel.lower() or conn_hint in ("mysql", "mariadb") or "`" in no_cmt_sql:
                dialect = "mysql"
            else:
                dialect = "pgsql"
            parsed_dump = parse_sql_ddl_schema(dump_txt, dialect=dialect)
            if isinstance(parsed_dump, dict):
                for tbl_k, tbl_v in parsed_dump.items():
                    if tbl_k == "__objects__" and isinstance(tbl_v, dict):
                        cur_objs = dump_seed_schema.setdefault(
                            "__objects__", {"views": {}, "triggers": {}, "procedures": {}, "unsupported": []}
                        )
                        for okind in ("views", "triggers", "procedures"):
                            if isinstance(tbl_v.get(okind), dict):
                                cur_objs.setdefault(okind, {}).update(tbl_v[okind])
                        if isinstance(tbl_v.get("unsupported"), list):
                            cur_objs.setdefault("unsupported", []).extend(tbl_v["unsupported"])
                    elif tbl_k == "__sequences__" and isinstance(tbl_v, dict):
                        dump_seed_schema.setdefault("__sequences__", {}).update(tbl_v)
                    elif not tbl_k.startswith("__"):
                        dump_seed_schema[tbl_k] = tbl_v
                raw_created_tables.extend(k for k in parsed_dump.keys() if not k.startswith("__"))
            squashed_migrations.extend(_parse_schema_dump_migrations(dump_txt, dump_rel))

    db_conn = str(db_driver or db_meta.get("DB_CONNECTION") or "").strip().lower()
    php_migration_history, effective_schema = parse_migration_timeline(
        source_dir,
        migrations,
        initial_schema=dump_seed_schema,
        default_str_len=default_str_len,
        allow_unsigned=db_conn not in ("pgsql", "postgres", "postgresql"),
        db_conn=db_conn,
        enums_map=enums_map,
    )
    php_ids = {m.get("migration_id") for m in php_migration_history if isinstance(m, dict)}
    migration_history = [m for m in squashed_migrations if m.get("migration_id") not in php_ids] + php_migration_history
    dropped_or_renamed: set[str] = set()
    for hist_item in php_migration_history:
        for act in hist_item.get("actions") or []:
            if act.get("action") == "drop_table" and act.get("table"):
                dropped_or_renamed.add(str(act["table"]))
            elif act.get("action") == "rename_table" and act.get("from"):
                dropped_or_renamed.add(str(act["from"]))
    active_tables = {
        *(t for t in raw_created_tables if t not in dropped_or_renamed),
        *(k for k in effective_schema.keys() if not k.startswith("__")),
    }

    models = sorted(set(_list_php_files(source_dir, "app/Models")) | {
        p.relative_to(source_dir).as_posix()
        for p in (source_dir / "app").glob("*.php")
        if p.is_file()
    }) if (source_dir / "app").is_dir() else []
    model_tables: dict[str, str] = {}
    for model in models:
        text = _read_text(source_dir / model)
        match = MODEL_TABLE_RE.search(text)
        if match:
            model_tables[model] = match.group(1)

    return {
        "env_metadata": db_meta,
        "env_keys_present": sorted(set(env_keys)),
        "default_connection": default_conn or None,
        "driver": norm_driver or None,
        "table_prefix": conn_settings.get("prefix") or "",
        "schema": conn_settings.get("search_path") or conn_settings.get("schema") or "",
        "migration_count": len(migrations),
        "migrations": migrations,
        "migration_history": migration_history,
        "schema_dumps": schema_dumps,
        "schema_dump_migrations": squashed_migrations,
        "schema_dump_tables": sorted(k for k in dump_seed_schema.keys() if not k.startswith("__")),
        "effective_schema": effective_schema,
        "created_tables": sorted(active_tables),
        "all_created_tables": sorted(set(raw_created_tables)),
        "altered_tables": sorted(set(altered_tables)),
        "explicit_model_tables": model_tables,
        "seeders": _list_php_files(source_dir, "database/seeders"),
        "factories": _list_php_files(source_dir, "database/factories"),
    }


def inspect_runtime_artisan(source_dir: Path, run_artisan: bool = False) -> dict[str, Any]:
    """Optional opt-in runtime Laravel discovery using sanitized disposable env vars."""
    runtime: dict[str, Any] = {
        "executed": False,
        "status": "not_run",
        "commands": {},
        "about": None,
        "routes": None,
        "schedules": None,
        "events": None,
        "locked_packages": None,
        "errors": [],
    }
    if not run_artisan:
        return runtime

    sanitized_env = _sanitized_artisan_env()

    php_exe = shutil.which("php")
    if php_exe and (source_dir / "artisan").is_file() and (source_dir / "vendor").is_dir():
        runtime["executed"] = True
        passed_cnt = 0
        cmd_specs = (
            ("routes", ["route:list", "--json"]),
            ("about", ["about", "--json"]),
            ("schedules", ["schedule:list", "--json"]),
            ("events", ["event:list", "--json"]),
        )
        for sub_key, args in cmd_specs:
            cmd_str = "php artisan " + " ".join(args)
            proc = subprocess.run(
                [php_exe, "artisan", *args],
                cwd=str(source_dir),
                env=sanitized_env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                try:
                    runtime[sub_key] = json.loads(proc.stdout)
                    runtime["commands"][sub_key] = {"command": cmd_str, "exit_code": 0, "status": "completed"}
                    passed_cnt += 1
                except json.JSONDecodeError:
                    runtime[sub_key] = proc.stdout.strip().splitlines()
                    runtime["commands"][sub_key] = {"command": cmd_str, "exit_code": 0, "status": "partial"}
                    passed_cnt += 1
            else:
                runtime["commands"][sub_key] = {"command": cmd_str, "exit_code": proc.returncode, "status": "failed"}
                runtime["errors"].append(f"artisan {' '.join(args)} exit={proc.returncode}")

        if passed_cnt == len(cmd_specs):
            runtime["status"] = "completed"
        elif passed_cnt > 0:
            runtime["status"] = "partial"
        else:
            runtime["status"] = "failed"
    else:
        runtime["status"] = "unsupported"

    composer_exe = shutil.which("composer")
    if composer_exe and (source_dir / "composer.lock").is_file():
        c_proc = subprocess.run(
            [composer_exe, "show", "--locked", "--format=json"],
            cwd=str(source_dir),
            env=sanitized_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if c_proc.returncode == 0 and c_proc.stdout.strip():
            try:
                runtime["locked_packages"] = json.loads(c_proc.stdout).get("locked")
                runtime["commands"]["composer_locked"] = {"command": "composer show --locked --format=json", "exit_code": 0, "status": "completed"}
            except json.JSONDecodeError:
                runtime["commands"]["composer_locked"] = {"command": "composer show --locked --format=json", "exit_code": 0, "status": "partial"}
        else:
            runtime["commands"]["composer_locked"] = {"command": "composer show --locked --format=json", "exit_code": c_proc.returncode, "status": "failed"}
    return runtime


def _norm_route_uri_shape(uri: str) -> str:
    return re.sub(r"\{[A-Za-z0-9_?]+\}", "{param}", "/" + str(uri or "").lstrip("/"))


def reconcile_source_and_runtime(
    static_routes: list[dict[str, Any]],
    runtime_info: dict[str, Any],
    test_cases: list[dict[str, Any]],
) -> dict[str, Any]:
    """Classify discovered routes by provenance: discovered_from_source, registered_at_runtime, observed_in_execution, not_resolved."""
    src_keys = {(str(r.get("method") or "get").upper(), str(r.get("uri") or "/")) for r in static_routes}
    src_norm = {(m, _norm_route_uri_shape(u)) for m, u in src_keys}
    test_uris: set[str] = set()
    test_norm_uris: set[str] = set()
    for tc in test_cases or []:
        for u in tc.get("signals") or []:
            if isinstance(u, str) and u.startswith("/"):
                test_uris.add(u)
                test_norm_uris.add(_norm_route_uri_shape(u))

    rt_raw = runtime_info.get("routes") if isinstance(runtime_info.get("routes"), list) else []
    rt_keys: set[tuple[str, str]] = set()
    rt_norm: set[tuple[str, str]] = set()
    for row in rt_raw:
        if isinstance(row, dict):
            raw_ms = [x.upper() for x in str(row.get("method", "GET")).split("|") if x.upper() != "HEAD"]
            u = "/" + str(row.get("uri", "")).lstrip("/")
            for m in (raw_ms or ["GET"]):
                rt_keys.add((m, u))
                rt_norm.add((m, _norm_route_uri_shape(u)))

    runtime_only = sorted(f"{m} {u}" for m, u in rt_keys if (m, _norm_route_uri_shape(u)) not in src_norm)
    source_only = sorted(f"{m} {u}" for m, u in src_keys if (m, _norm_route_uri_shape(u)) not in rt_norm) if rt_keys else []
    observed = sorted(u for _, u in src_keys if u in test_uris or _norm_route_uri_shape(u) in test_norm_uris)
    return {
        "discovered_from_source": sorted(f"{m} {u}" for m, u in src_keys),
        "registered_at_runtime": sorted(f"{m} {u}" for m, u in rt_keys),
        "observed_in_execution": observed,
        "not_resolved": sorted(set(runtime_only + source_only)),
        "runtime_executed": bool(runtime_info.get("executed")),
    }


def inspect_external_integrations(
    source_dir: Path,
    packages: dict[str, Any],
    env_keys: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Inventory external payment/email/SMS/OAuth/storage/search/webhook integrations with sandbox/retry/idempotency hints."""
    req_pkgs = set((packages.get("composer") or {}).get("require", {}).keys())
    all_scan = _scan_php_trees(source_dir, ("app", "config", "routes", "services"))
    catalog_specs = (
        ("payment", "stripe_cashier", ("laravel/cashier", "stripe/stripe-php"), r"\b(?:Stripe|Cashier|PaymentIntent|checkout\.sessions)\b"),
        ("email", "mail_provider", ("symfony/mailgun-mailer", "symfony/postmark-mailer", "aws/aws-sdk-php"), r"\b(?:Mailgun|Postmark|SesClient|Resend)\b"),
        ("sms", "twilio_vonage", ("twilio/sdk", "laravel/vonage-notification-channel"), r"\b(?:Twilio|VonageClient)\b"),
        ("oauth", "socialite", ("laravel/socialite",), r"\bSocialite::"),
        ("storage", "cloud_storage", ("league/flysystem-aws-s3-v3",), r"Storage::disk\s*\(\s*['\"](?:s3|gcs|r2)"),
        ("search", "search_engine", ("laravel/scout", "meilisearch/meilisearch-php", "algolia/algoliasearch-client-php"), r"\b(?:MeiliSearch|Algolia|Scout)\b"),
    )
    integrations: list[dict[str, Any]] = []
    for category, provider, pkg_hints, code_pat in catalog_specs:
        matched_pkgs = sorted(req_pkgs & set(pkg_hints))
        matched_files: list[str] = []
        has_timeout_retry = False
        has_idempotency = False
        has_sandbox = False
        for rel, text in all_scan:
            if re.search(code_pat, text):
                matched_files.append(rel)
                if re.search(r"timeout|retry|backoff", text, re.IGNORECASE):
                    has_timeout_retry = True
                if re.search(r"idempoten|Idempotency-Key", text, re.IGNORECASE):
                    has_idempotency = True
                if re.search(r"sandbox|test_mode|STRIPE_TEST|sk_test_", text, re.IGNORECASE):
                    has_sandbox = True
        if matched_pkgs or matched_files:
            integrations.append(
                {
                    "category": category,
                    "provider": provider,
                    "packages": matched_pkgs,
                    "files": sorted(set(matched_files)),
                    "timeout_retry_configured": has_timeout_retry,
                    "idempotency_hint": has_idempotency,
                    "sandbox_mode_hint": has_sandbox,
                }
            )

    # Detect custom HTTP client integrations (Laravel Http:: facade & GuzzleHttp\Client)
    http_files: list[str] = []
    http_base_urls: list[str] = []
    http_timeout_retry = False
    http_idempotency = False
    for rel, text in all_scan:
        clean_t = _strip_php_comments(text)
        if re.search(r"\bHttp::(?:withToken|withHeaders|withBasicAuth|baseUrl|retry|timeout|get|post|put|patch|delete|send)\s*\(|GuzzleHttp\\Client", clean_t):
            http_files.append(rel)
            for bm in re.finditer(r"(?:baseUrl|base_uri['\"]\s*=>)\s*\(?\s*['\"]([^'\"]+)['\"]", clean_t):
                if bm.group(1) not in http_base_urls:
                    http_base_urls.append(bm.group(1))
            if re.search(r"timeout|retry|backoff", clean_t, re.IGNORECASE):
                http_timeout_retry = True
            if re.search(r"idempoten|Idempotency-Key", clean_t, re.IGNORECASE):
                http_idempotency = True
    if http_files or "guzzlehttp/guzzle" in req_pkgs:
        http_entry: dict[str, Any] = {
            "category": "http_client",
            "provider": "laravel_http_or_guzzle",
            "packages": sorted(req_pkgs & {"guzzlehttp/guzzle"}),
            "files": sorted(set(http_files)),
            "timeout_retry_configured": http_timeout_retry,
            "idempotency_hint": http_idempotency,
            "sandbox_mode_hint": False,
        }
        if http_base_urls:
            http_entry["base_urls"] = http_base_urls
        integrations.append(http_entry)

    return integrations


def _tokenize_php_config(txt: str) -> list[tuple[str, str]]:
    """Tokenize a PHP configuration file into strings, identifiers, operators, and punctuation."""
    tokens: list[tuple[str, str]] = []
    i = 0
    n = len(txt)
    while i < n:
        ch = txt[i]
        if ch.isspace():
            i += 1
            continue
        if txt.startswith("//", i) or (ch == "#" and not txt.startswith("#[", i)):
            nl = txt.find("\n", i)
            i = n if nl == -1 else nl + 1
            continue
        if txt.startswith("/*", i):
            end = txt.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            buf: list[str] = []
            while i < n:
                c = txt[i]
                if c == "\\" and i + 1 < n:
                    buf.append(txt[i + 1])
                    i += 2
                    continue
                if c == quote:
                    i += 1
                    break
                buf.append(c)
                i += 1
            tokens.append(("STR", "".join(buf)))
            continue
        if txt.startswith("=>", i) or txt.startswith("??", i):
            tokens.append(("OP", txt[i : i + 2]))
            i += 2
            continue
        if ch in "(){}[],;?.:\\":
            tokens.append(("PUNCT", ch))
            i += 1
            continue
        if txt.startswith("===", i) or txt.startswith("!==", i):
            tokens.append(("OP", txt[i : i + 3]))
            i += 3
            continue
        if txt.startswith("==", i) or txt.startswith("!=", i) or txt.startswith("&&", i) or txt.startswith("||", i):
            tokens.append(("OP", txt[i : i + 2]))
            i += 2
            continue
        if ch.isalpha() or ch in ("_", "$"):
            j = i + 1
            while j < n and (txt[j].isalnum() or txt[j] == "_"):
                j += 1
            tokens.append(("IDENT", txt[i:j]))
            i = j
            continue
        if ch.isdigit():
            j = i + 1
            while j < n and (txt[j].isdigit() or txt[j] == "."):
                j += 1
            tokens.append(("NUM", txt[i:j]))
            i = j
            continue
        i += 1
    return tokens


def _eval_php_expr(tokens: list[tuple[str, str]], pos: int, env_meta: dict[str, str]) -> tuple[str | None, int, str]:
    """Recursively evaluate constrained PHP config expressions returning (value, next_pos, resolution_status)."""
    n = len(tokens)

    def _skip_parens(idx: int) -> int:
        depth = 0
        while idx < n:
            if tokens[idx] == ("PUNCT", "("):
                depth += 1
            elif tokens[idx] == ("PUNCT", ")"):
                depth -= 1
                if depth == 0:
                    return idx + 1
            idx += 1
        return idx

    def _apply_php_cast(cast_type: str, val: str | None) -> str | None:
        ct = cast_type.lower()
        if ct in ("bool", "boolean"):
            if val is None:
                return "false"
            s_low = str(val).strip().lower()
            return "false" if s_low in ("", "0", "false", "null", "(false)") else "true"
        if ct in ("int", "integer"):
            try:
                return str(int(float(str(val or "0"))))
            except ValueError:
                return "0"
        if ct in ("float", "double"):
            try:
                return str(float(str(val or "0")))
            except ValueError:
                return "0.0"
        if ct == "string":
            return "" if val is None else str(val)
        return val

    def _parse_atom(idx: int) -> tuple[str | None, int, str]:
        if idx >= n:
            return None, idx, "not_resolved"
        kind, val = tokens[idx]
        if kind in ("STR", "NUM"):
            return val, idx + 1, "resolved"
        if kind == "IDENT":
            low = val.lower()
            if low == "null":
                return None, idx + 1, "resolved"
            if low in ("true", "false"):
                return low, idx + 1, "resolved"
            if low == "match" or val.startswith("$"):
                cur = idx + 1
                if cur < n and tokens[cur] == ("PUNCT", "("):
                    cur = _skip_parens(cur)
                if cur < n and tokens[cur] == ("PUNCT", "{"):
                    b_d = 1
                    cur += 1
                    while cur < n and b_d > 0:
                        if tokens[cur] == ("PUNCT", "{"):
                            b_d += 1
                        elif tokens[cur] == ("PUNCT", "}"):
                            b_d -= 1
                        cur += 1
                return None, cur, "unsupported_expression"
            if idx + 1 < n and tokens[idx + 1] == ("PUNCT", "("):
                arg_vals: list[tuple[str | None, str]] = []
                cur = idx + 2
                while cur < n and tokens[cur] != ("PUNCT", ")"):
                    av, cur, ast = _eval_php_expr(tokens, cur, env_meta)
                    arg_vals.append((av, ast))
                    while cur < n and tokens[cur] not in (("PUNCT", ","), ("PUNCT", ")")):
                        if tokens[cur] == ("PUNCT", "("):
                            cur = _skip_parens(cur)
                        else:
                            cur += 1
                    if cur < n and tokens[cur] == ("PUNCT", ","):
                        cur += 1
                if cur < n and tokens[cur] == ("PUNCT", ")"):
                    cur += 1
                if low in ("env", "getenv") and arg_vals:
                    env_key = str(arg_vals[0][0] or "").strip()
                    if env_key and env_key in env_meta:
                        return str(env_meta[env_key]).strip(), cur, "resolved"
                    if len(arg_vals) > 1:
                        def_val, def_st = arg_vals[1]
                        return def_val, cur, def_st
                    return None, cur, "partially_resolved"
                if low == "config" and len(arg_vals) > 1:
                    return arg_vals[1][0], cur, arg_vals[1][1]
                return None, cur, "unsupported_expression"
            # Bare PHP constant (e.g. DB_CONNECTION) or class::const is unresolved statically
            return None, idx + 1, "unsupported_expression"
        if tokens[idx] == ("PUNCT", "("):
            if (
                idx + 2 < n
                and tokens[idx + 1][0] == "IDENT"
                and tokens[idx + 1][1].lower() in ("bool", "boolean", "int", "integer", "float", "double", "string")
                and tokens[idx + 2] == ("PUNCT", ")")
            ):
                cast_t = tokens[idx + 1][1]
                inner, cur, st = _eval_php_expr(tokens, idx + 3, env_meta)
                if st == "unsupported_expression":
                    return None, cur, st
                return _apply_php_cast(cast_t, inner), cur, st
            inner, cur, st = _eval_php_expr(tokens, idx + 1, env_meta)
            if cur < n and tokens[cur] == ("PUNCT", ")"):
                cur += 1
            return inner, cur, st
        return None, idx + 1, "unsupported_expression"

    lhs, pos, status = _parse_atom(pos)
    while pos < n:
        if tokens[pos] in (("OP", "==="), ("OP", "=="), ("OP", "!=="), ("OP", "!=")):
            op_s = tokens[pos][1]
            rhs, pos, rhs_st = _parse_atom(pos + 1)
            if status == "unsupported_expression" or rhs_st == "unsupported_expression":
                return None, pos, "unsupported_expression"
            eq = str(lhs or "") == str(rhs or "")
            lhs = "true" if (eq if op_s.startswith("=") else (not eq)) else "false"
            status = "resolved"
            continue
        if tokens[pos] == ("PUNCT", "."):
            rhs, pos, rhs_st = _parse_atom(pos + 1)
            if status == "unsupported_expression" or rhs_st == "unsupported_expression":
                return None, pos, "unsupported_expression"
            if lhs is not None and rhs is not None:
                lhs = lhs + rhs
            elif rhs is not None:
                lhs = rhs
            continue
        if tokens[pos] == ("OP", "??"):
            rhs, pos, rhs_st = _eval_php_expr(tokens, pos + 1, env_meta)
            if lhs is not None and str(lhs) != "":
                continue
            lhs, status = rhs, rhs_st
            continue
        if tokens[pos] == ("PUNCT", "?"):
            if pos + 1 < n and tokens[pos + 1] == ("PUNCT", ":"):
                # Elvis operator `lhs ?: rhs`
                rhs, pos, rhs_st = _eval_php_expr(tokens, pos + 2, env_meta)
                if lhs is not None and str(lhs) not in ("", "false", "0"):
                    continue
                lhs, status = rhs, rhs_st
                continue
            t_val, pos, t_st = _eval_php_expr(tokens, pos + 1, env_meta)
            if pos < n and tokens[pos] == ("PUNCT", ":"):
                f_val, pos, f_st = _eval_php_expr(tokens, pos + 1, env_meta)
            else:
                f_val, f_st = None, "not_resolved"
            if lhs is not None and str(lhs) not in ("", "false", "0"):
                lhs, status = t_val, t_st
            else:
                lhs, status = f_val, f_st
            continue
        break
    return lhs, pos, status


def _evaluate_php_config_driver(txt: str, config_keys: tuple[str, ...], env_meta: dict[str, str]) -> tuple[str, str]:
    """Resolve top-level config key expressions, returning (value, resolution_status)."""
    tokens = _tokenize_php_config(txt)
    n = len(tokens)
    for target_depth in (1, None):
        bracket_depth = 0
        paren_depth = 0
        for i in range(n - 2):
            kind, val = tokens[i]
            if tokens[i] == ("PUNCT", "["):
                bracket_depth += 1
            elif tokens[i] == ("PUNCT", "]"):
                bracket_depth = max(0, bracket_depth - 1)
            elif tokens[i] == ("PUNCT", "("):
                paren_depth += 1
            elif tokens[i] == ("PUNCT", ")"):
                paren_depth = max(0, paren_depth - 1)
            if target_depth is not None and (bracket_depth != target_depth or paren_depth != 0):
                continue
            if kind == "STR" and val in config_keys and tokens[i + 1] == ("OP", "=>"):
                resolved, _, res_status = _eval_php_expr(tokens, i + 2, env_meta)
                if res_status == "unsupported_expression":
                    return "", "unsupported_expression"
                if resolved is not None and str(resolved).strip():
                    return str(resolved).strip(), res_status
                return "", res_status
    return "", "not_resolved"


def _extract_php_config_driver(txt: str, config_keys: tuple[str, ...], env_meta: dict[str, str]) -> str:
    """Resolve top-level config key expressions (supporting nested env(), config(), getenv(), ?:, ??, ternary, comments)."""
    val, _ = _evaluate_php_config_driver(txt, config_keys, env_meta)
    return val


def _resolve_laravel_runtime_driver_with_status(
    source_dir: Path,
    env_meta: dict[str, str],
    env_keys: tuple[str, ...],
    config_file: str,
    config_keys: tuple[str, ...],
    fallback: str,
    runtime_about: dict[str, Any] | None = None,
    about_driver_key: str = "",
) -> tuple[str, str, str, str]:
    """Resolve driver, provenance tier, and explicit config resolution status."""
    drivers_about = (runtime_about or {}).get("drivers") if isinstance(runtime_about, dict) else None
    runtime_val = str(drivers_about.get(about_driver_key) or "").strip() if isinstance(drivers_about, dict) and about_driver_key else ""

    env_val = ""
    for ek in env_keys:
        v = (env_meta.get(ek) or "").strip()
        if v:
            env_val = v
            break

    static_val = ""
    static_status = "not_resolved"
    cfg_path = source_dir / config_file
    if cfg_path.is_file():
        txt = _read_text(cfg_path)
        static_val, static_status = _evaluate_php_config_driver(txt, config_keys, env_meta)

    if runtime_val:
        prov = "effective_config_confirmed" if (not env_val or runtime_val == env_val) else "runtime_config_observed"
        return runtime_val, f"artisan about ({about_driver_key})", prov, "runtime_only" if not env_val and not static_val else "resolved"
    if env_val:
        return env_val, ".env", "environment_config_detected", "resolved"
    if static_val:
        return static_val, config_file, "static_config_detected", static_status
    if static_status == "unsupported_expression":
        return "unknown", config_file, "not_resolved", "unsupported_expression"
    return fallback, "default_fallback", "not_resolved", static_status


def _resolve_laravel_runtime_driver(
    source_dir: Path,
    env_meta: dict[str, str],
    env_keys: tuple[str, ...],
    config_file: str,
    config_keys: tuple[str, ...],
    fallback: str,
    runtime_about: dict[str, Any] | None = None,
    about_driver_key: str = "",
) -> tuple[str, str, str]:
    """Resolve driver and explicit provenance tier without overstating static hints as effective runtime config."""
    val, src, prov, _ = _resolve_laravel_runtime_driver_with_status(
        source_dir, env_meta, env_keys, config_file, config_keys, fallback, runtime_about, about_driver_key
    )
    return val, src, prov


def classify_state_boundaries(
    source_dir: Path,
    database: dict[str, Any],
    data_compatibility: dict[str, Any],
    deep_context: dict[str, Any],
    async_and_infra: dict[str, Any],
    webhooks: dict[str, Any],
    external_integrations: list[dict[str, Any]],
    runtime_info: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Classify persistent state boundaries, driver provenance tiers, rollback rules, and M37 statuses."""
    env_meta = database.get("env_metadata") or {}
    about = (runtime_info or {}).get("about") if isinstance(runtime_info, dict) else None
    db_driver, db_src, db_prov, db_res = _resolve_laravel_runtime_driver_with_status(
        source_dir, env_meta, ("DB_CONNECTION",), "config/database.php", ("default",), "unknown", about, "database"
    )
    session_driver, sess_src, sess_prov, sess_res = _resolve_laravel_runtime_driver_with_status(
        source_dir, env_meta, ("SESSION_DRIVER",), "config/session.php", ("driver",), "file", about, "session"
    )
    queue_driver, q_src, q_prov, q_res = _resolve_laravel_runtime_driver_with_status(
        source_dir, env_meta, ("QUEUE_CONNECTION",), "config/queue.php", ("default",), "sync", about, "queue"
    )
    cache_driver, cache_src, cache_prov, cache_res = _resolve_laravel_runtime_driver_with_status(
        source_dir, env_meta, ("CACHE_STORE", "CACHE_DRIVER"), "config/cache.php", ("default",), "file", about, "cache"
    )

    def _with_gate_fields(item: dict[str, Any], approval_req: bool) -> dict[str, Any]:
        return {
            **item,
            "detected": True,
            "strategy_selected": item["strategy"],
            "approval_required": approval_req,
            "implementation_status": "pending",
            "verification_status": "unverified",
            "rollback_verified": False,
        }

    boundaries: list[dict[str, Any]] = [
        _with_gate_fields(
            {
                "boundary_id": "state.database_records",
                "category": "database_records",
                "config_source": db_src,
                "config_provenance": db_prov,
                "config_resolution_status": db_res,
                "source_format": f"{db_driver}_tables_and_migrations",
                "source_location": "database/migrations",
                "target_format": f"{db_driver}_tables_and_migrations",
                "target_reads_old": True,
                "old_reads_new": True,
                "strategy": "preserve",
                "rollback_implication": "Schema rollback must preserve backward-compatible columns during rolling expand-contract cutover.",
                "verification_test": "compare_schemas + compute_delta + check_sequence_continuity",
                "cutover_requirement": "Sequences synced >= source and zero unapproved schema/row diffs",
            },
            approval_req=False,
        )
    ]

    if session_driver not in ("sync", "array"):
        target_reads_old = session_driver in ("cookie", "jwt")
        strat = "bridge" if session_driver in ("database", "redis") else "invalidate_with_approval"
        boundaries.append(
            _with_gate_fields(
                {
                    "boundary_id": "state.sessions_and_auth",
                    "category": "sessions_and_auth",
                    "config_source": sess_src,
                    "config_provenance": sess_prov,
                    "config_resolution_status": sess_res,
                    "source_format": f"laravel_session_{session_driver}_php_serialize",
                    "source_location": "config/session.php",
                    "target_format": "target_session_or_token_store",
                    "target_reads_old": target_reads_old,
                    "old_reads_new": False,
                    "strategy": strat,
                    "rollback_implication": "Users with target-only sessions lose session state on rollback unless shared store/bridge reads both formats.",
                    "verification_test": "authenticated workflow + signed/Sanctum token parity probe",
                    "cutover_requirement": "Either dual-read session bridge verified or session invalidation approved",
                },
                approval_req=True,
            )
        )

    jobs = async_and_infra.get("job_details") or []
    if jobs or queue_driver != "sync":
        boundaries.append(
            _with_gate_fields(
                {
                    "boundary_id": "state.queues_and_events",
                    "category": "queues_and_events",
                    "config_source": q_src,
                    "config_provenance": q_prov,
                    "config_resolution_status": q_res,
                    "source_format": f"laravel_queue_{queue_driver}_php_serialize",
                    "source_location": "app/Jobs",
                    "target_format": "target_json_job_payload",
                    "target_reads_old": False,
                    "old_reads_new": False,
                    "strategy": "drain",
                    "rollback_implication": "Target-enqueued JSON jobs cannot be unserialized by legacy PHP workers during rollback without a bridge.",
                    "verification_test": "inspect_php_serialized_payload + verify_cutover_rehearsal(pending_php_jobs=0)",
                    "cutover_requirement": "Drain pending PHP serialized jobs to 0 or enable explicit queue bridge",
                },
                approval_req=True,
            )
        )

    dc_warnings = " ".join(str(w) for w in (data_compatibility.get("warnings") or []))
    if "Crypt" in dc_warnings or "encrypted" in dc_warnings.lower():
        boundaries.append(
            _with_gate_fields(
                {
                    "boundary_id": "state.crypt_encrypted_fields",
                    "category": "database_records",
                    "config_source": ".env",
                    "config_provenance": "environment_config_detected",
                    "source_format": "laravel_crypt_aes_cbc_or_gcm_envelope",
                    "source_location": "APP_KEY / APP_PREVIOUS_KEYS",
                    "target_format": "compatible_crypt_envelope",
                    "target_reads_old": True,
                    "old_reads_new": True,
                    "strategy": "preserve",
                    "rollback_implication": "Re-encrypted rows with a target-only key break PHP rollback unless shared via APP_PREVIOUS_KEYS.",
                    "verification_test": "verify_laravel_crypt_envelope (bidirectional PHP & target keys)",
                    "cutover_requirement": "Share active & previous APP_KEY secrets identically across both runtimes",
                },
                approval_req=True,
            )
        )

    if cache_driver != "array":
        boundaries.append(
            _with_gate_fields(
                {
                    "boundary_id": "state.cache_and_redis",
                    "category": "cache_and_redis",
                    "config_source": cache_src,
                    "config_provenance": cache_prov,
                    "config_resolution_status": cache_res,
                    "source_format": f"laravel_cache_{cache_driver}",
                    "source_location": "config/cache.php",
                    "target_format": "target_json_cache",
                    "target_reads_old": False,
                    "old_reads_new": False,
                    "strategy": "invalidate_with_approval",
                    "rollback_implication": "Cache keys using PHP serialize() cause decode errors on rollback if key prefix collides.",
                    "verification_test": "namespace_prefix_isolation_check",
                    "cutover_requirement": "Use distinct target cache key prefix or flush cache at cutover",
                },
                approval_req=True,
            )
        )

    disks = async_and_infra.get("storage_disks") or []
    if disks:
        boundaries.append(
            _with_gate_fields(
                {
                    "boundary_id": "state.files_and_object_storage",
                    "category": "files_and_object_storage",
                    "config_source": "config/filesystems.php",
                    "config_provenance": "static_config_detected",
                    "source_format": "flysystem_disk_paths",
                    "source_location": "config/filesystems.php",
                    "target_format": "shared_local_or_s3_paths",
                    "target_reads_old": True,
                    "old_reads_new": True,
                    "strategy": "preserve",
                    "rollback_implication": "Uploaded objects in target remain readable by PHP as long as object key paths stay identical.",
                    "verification_test": "upload/download parity + path preservation check",
                    "cutover_requirement": "Preserve disk roots/buckets and signed download paths",
                },
                approval_req=False,
            )
        )

    if external_integrations or (webhooks.get("inbound_routes") or []):
        boundaries.append(
            _with_gate_fields(
                {
                    "boundary_id": "state.external_integrations",
                    "category": "external_integrations",
                    "config_source": "config/services.php",
                    "config_provenance": "static_config_detected",
                    "source_format": "webhook_hmac_and_provider_callbacks",
                    "source_location": "config/services.php",
                    "target_format": "constant_time_hmac_and_idempotent_callbacks",
                    "target_reads_old": True,
                    "old_reads_new": True,
                    "strategy": "preserve",
                    "rollback_implication": "Duplicate webhook/payment callbacks during cutover require idempotency key preservation.",
                    "verification_test": "webhook HMAC signature + idempotent replay contract",
                    "cutover_requirement": "Sandbox credentials tested and webhook secrets unchanged",
                },
                approval_req=False,
            )
        )

    return boundaries


def _collect_modular_source_dirs_and_files(src: Path) -> tuple[list[str], list[str], list[str]]:
    """Discover modular PHP files and custom PSR-4 source directories outside standard Laravel roots."""
    modular_files: list[str] = []
    custom_source_dirs: list[str] = []
    std_prefixes = ("app/", "database/factories", "database/seeders", "tests/", "vendor/")
    candidate_dirs: list[str] = []
    for fixed_dir in ("Modules", "packages", "src", "domain"):
        if (src / fixed_dir).is_dir():
            candidate_dirs.append(fixed_dir)

    composer = _read_json(src / "composer.json") or {}
    psr4 = (composer.get("autoload") or {}).get("psr-4") or {}
    for raw_paths in psr4.values():
        path_list = [raw_paths] if isinstance(raw_paths, str) else list(raw_paths or [])
        for p in path_list:
            norm = str(p).strip().strip("/")
            if norm and not norm.startswith(std_prefixes) and norm not in ("app", "database", "tests"):
                if (src / norm).is_dir() and norm not in candidate_dirs:
                    candidate_dirs.append(norm)

    for rel_dir in candidate_dirs:
        if rel_dir not in custom_source_dirs:
            custom_source_dirs.append(rel_dir)
        for rel in _list_php_files(src, rel_dir):
            if rel not in modular_files:
                modular_files.append(rel)

    extra_patterns = [f"{d.rstrip('/')}/**/*.php" for d in sorted(set(custom_source_dirs))]
    return sorted(set(modular_files)), sorted(set(custom_source_dirs)), extra_patterns


def audit_laravel_app(
    source_dir: Path,
    output_dir: Path | None = None,
    run_artisan: bool = False,
    check_versions: bool = False,
    discover_packages: bool = False,
) -> dict[str, Any]:
    """Perform complete read-only audit of a Laravel PHP project."""
    src = source_dir.resolve()
    if not (src / "composer.json").is_file():
        raise FileNotFoundError(f"composer.json not found in {src}")

    packages = inspect_packages(src)
    package_recommendations = assess_packages(
        packages,
        source_dir=src,
        check_versions=check_versions,
        discover=discover_packages,
    )
    enums_map, custom_rules_list = inspect_enums_and_rules(src)
    controller_info = inspect_controller_actions(src, enums_map=enums_map)
    static_routes = inspect_routes_static(src, controller_actions=controller_info.get("controllers") or {})
    runtime_info = inspect_runtime_artisan(src, run_artisan=run_artisan)
    if run_artisan and isinstance(runtime_info.get("routes"), list):
        routes, route_source = inspect_routes(
            src,
            run_artisan=True,
            controller_actions=controller_info.get("controllers") or {},
            static_routes=static_routes,
        )
    else:
        routes, route_source = static_routes, "static"
    database = inspect_database(src, enums_map=enums_map)
    request_rules, policy_abilities, model_details, request_metadata = inspect_requests_and_policies(
        src, enums_map=enums_map
    )
    for c_rel, c_rules in (controller_info.get("inline_request_rules") or {}).items():
        request_rules.setdefault(c_rel, c_rules)
    resource_details = inspect_api_resources(src)
    command_details, schedules = inspect_console_and_schedules(src)
    mail_details, notification_details, blade_views = inspect_mail_and_notifications(src)
    roles_permissions, webhooks = inspect_gates_roles_and_webhooks(src, routes)
    async_and_infra = inspect_events_observers_channels_storage(src)
    data_compatibility = inspect_data_compatibility(src, database, model_details, packages)
    deep_context = inspect_config_frontend_and_queries(src, packages, blade_views, env_meta=database.get("env_metadata"))
    tenancy_and_databases = inspect_tenancy_and_connections(src, packages, database)
    test_cases = inspect_test_cases(src)
    runtime_reconciliation = reconcile_source_and_runtime(static_routes, runtime_info, test_cases)
    external_integrations = inspect_external_integrations(src, packages, database.get("env_keys_present"))
    state_compatibility = classify_state_boundaries(
        src, database, data_compatibility, deep_context, async_and_infra, webhooks, external_integrations, runtime_info=runtime_info
    )
    modular_files, custom_source_dirs, extra_fingerprint_patterns = _collect_modular_source_dirs_and_files(src)

    feature_tests = _list_php_files(src, "tests/Feature")
    unit_tests = _list_php_files(src, "tests/Unit")
    tests_info: dict[str, Any] = {
        "feature": feature_tests,
        "unit": unit_tests,
        "cases": test_cases,
    }
    exceptions_list = sorted(
        set(deep_context["custom_exception_files"])
        | ({"app/Exceptions/Handler.php"} if (src / "app" / "Exceptions" / "Handler.php").is_file() else set())
    )

    inventory: dict[str, Any] = {
        "source_path": str(src),
        "app_name": src.name,
        "route_discovery_mode": route_source,
        "routes": routes,
        "controllers": controller_info.get("controller_files") or _list_php_files(src, "app/Http/Controllers"),
        "controller_actions": controller_info.get("controllers") or {},
        "controller_method_rules": controller_info.get("method_request_rules") or {},
        "requests": _collect_modular_dirs(src, "Requests", "app/Http/Requests"),
        "request_rules": request_rules,
        "request_metadata": request_metadata,
        "rules": [r["file"] for r in custom_rules_list],
        "rule_details": custom_rules_list,
        "enums": enums_map,
        "resources": [r["file"] for r in resource_details],
        "resource_details": resource_details,
        "middleware": _list_php_files(src, "app/Http/Middleware"),
        "middleware_details": deep_context["middleware_details"],
        "models": sorted(model_details.keys()),
        "model_details": model_details,
        "casts": _list_php_files(src, "app/Casts"),
        "policies": _collect_modular_dirs(src, "Policies", "app/Policies"),
        "policy_abilities": policy_abilities,
        "roles_permissions": roles_permissions,
        "webhooks": webhooks,
        "services": _list_php_files(src, "app/Services"),
        "actions": controller_info.get("action_files") or _list_php_files(src, "app/Actions"),
        "jobs": _list_php_files(src, "app/Jobs"),
        "job_details": async_and_infra["job_details"],
        "events": _list_php_files(src, "app/Events"),
        "event_details": async_and_infra["event_details"],
        "listeners": _list_php_files(src, "app/Listeners"),
        "listener_details": async_and_infra["listener_details"],
        "observers": async_and_infra["observers"],
        "observer_bindings": async_and_infra["observer_bindings"],
        "event_listener_bindings": async_and_infra["event_listener_bindings"],
        "mail": _list_php_files(src, "app/Mail"),
        "mailables": mail_details,
        "mail_details": mail_details,
        "notifications": _list_php_files(src, "app/Notifications"),
        "notification_details": notification_details,
        "blade_views": blade_views,
        "views": list(blade_views),
        "exceptions": exceptions_list,
        "exception_handler": deep_context["exception_handler"],
        "commands": _list_php_files(src, "app/Console/Commands"),
        "command_details": command_details,
        "schedules": schedules,
        "broadcast_channels": async_and_infra["broadcast_channels"],
        "storage_disks": async_and_infra["storage_disks"],
        "seeders": database["seeders"],
        "factories": database["factories"],
        "modular_files": modular_files,
        "custom_source_dirs": custom_source_dirs,
        "extra_fingerprint_patterns": extra_fingerprint_patterns,
        "concurrency_and_locks": deep_context["concurrency_and_locks"],
        "data_compatibility": data_compatibility,
        "config_policies": deep_context["config_policies"],
        "has_custom_exception_handler": deep_context["has_custom_exception_handler"],
        "rate_limiters": deep_context["rate_limiters"],
        "frontend_stack": deep_context["frontend_stack"],
        "seeder_details": deep_context["seeder_details"],
        "localization": deep_context["localization"],
        "raw_sql_and_db_objects": deep_context["raw_sql_and_db_objects"],
        "tenancy_and_databases": tenancy_and_databases,
        "runtime_info": runtime_info,
        "runtime_reconciliation": runtime_reconciliation,
        "external_integrations": external_integrations,
        "state_compatibility": state_compatibility,
        "tests": tests_info,
        "config_files": _list_php_files(src, "config"),
    }

    summary = {
        "routes_discovered": len(routes),
        "controllers": len(inventory["controllers"]),
        "models": len(inventory["models"]),
        "resources": len(resource_details),
        "policies": len(inventory["policies"]),
        "gates": len(roles_permissions["gates"]),
        "jobs": len(inventory["jobs"]),
        "events": len(inventory["events"]),
        "observers": len(inventory["observers"]),
        "mail": len(inventory["mail"]),
        "notifications": len(inventory["notifications"]),
        "commands": len(inventory["commands"]),
        "schedules": len(schedules),
        "webhooks": len(webhooks["inbound_routes"]),
        "broadcast_channels": len(inventory["broadcast_channels"]),
        "storage_disks": len(inventory["storage_disks"]),
        "migrations": database["migration_count"],
        "tables": len(database["created_tables"]),
        "data_compatibility_warnings": len(data_compatibility["warnings"]),
        "frontend_stack": deep_context["frontend_stack"]["primary_stack"],
        "rate_limiters": len(deep_context["rate_limiters"]),
        "raw_sql_files": len(deep_context["raw_sql_and_db_objects"]),
        "multi_tenancy_detected": tenancy_and_databases["multi_tenancy"]["detected"],
        "database_connections": len(tenancy_and_databases["database_connections"]["configured_connections"]),
        "state_boundaries": len(state_compatibility),
        "feature_tests": len(feature_tests),
        "unit_tests": len(unit_tests),
        "test_cases": len(test_cases),
        "composer_packages": len(packages["composer"]["require"]),
        "npm_packages": len(packages["npm"]["dependencies"]),
    }

    report_lines = [
        f"# Laravel Source Audit Report: {src.name}",
        "",
        f"- **Source Path**: `{src}`",
        f"- **Laravel Constraint**: `{packages['composer']['require'].get('laravel/framework', {}).get('constraint', 'unknown')}`"
        f" (locked: `{packages['composer']['require'].get('laravel/framework', {}).get('locked', 'unknown')}`)",
        f"- **Database Driver**: `{database['env_metadata'].get('DB_CONNECTION', 'unknown')}`",
        "",
        "## Component Inventory",
        "",
        "| Component | Count |",
        "| :--- | ---: |",
        f"| Routes ({route_source}) | {summary['routes_discovered']} |",
        f"| Controllers | {summary['controllers']} |",
        f"| Models | {summary['models']} |",
        f"| Policies / Gates | {summary['policies']} / {summary['gates']} |",
        f"| Jobs / Events / Observers | {summary['jobs']} / {summary['events']} / {summary['observers']} |",
        f"| Mails / Notifications | {summary['mail']} / {summary['notifications']} |",
        f"| Console Commands / Schedules | {summary['commands']} / {summary['schedules']} |",
        f"| Inbound Webhook Routes | {summary['webhooks']} |",
        f"| Broadcast Channels / Storage Disks | {summary['broadcast_channels']} / {summary['storage_disks']} |",
        f"| Migrations | {summary['migrations']} |",
        f"| Tables (`Schema::create`) | {summary['tables']} |",
        f"| Feature / Unit Tests | {summary['feature_tests']} / {summary['unit_tests']} |",
        f"| Composer / NPM Dependencies | {summary['composer_packages']} / {summary['npm_packages']} |",
        "",
        "## Discovered Tables",
        "",
    ]
    if database["created_tables"]:
        report_lines.extend(f"- `{tbl}`" for tbl in database["created_tables"])
    else:
        report_lines.append("- None detected via static `Schema::create` scan.")

    report_lines.extend(
        [
            "",
            "## Third-Party Package Alternatives & Recommendations",
            "",
            "| Package | Classification | Verification | Go Candidate | Rust Candidate | Decision Needed |",
            "| :--- | :--- | :--- | :--- | :--- | :---: |",
        ]
    )
    for item in package_recommendations["packages"]:
        if item["section"] == "require_dev" and not item["requires_developer_decision"]:
            continue
        go_str = ", ".join(
            f"`{a['package']}`" + (f" ({a['latest_version']})" if a.get("latest_version") else "")
            for a in item.get("go_alternatives", [])
        ) or (item.get("recommended_approach") or {}).get("tier") or "Custom / Native"
        rust_str = ", ".join(
            f"`{a['package']}`" + (f" ({a['latest_version']})" if a.get("latest_version") else "")
            for a in item.get("rust_alternatives", [])
        ) or (item.get("recommended_approach") or {}).get("tier") or "Custom / Native"
        dec_flag = "YES" if item["requires_developer_decision"] else "no"
        v_stat = item.get("verification_status", "unverified")
        report_lines.append(
            f"| `{item['package']}` | `{item['classification']}` | `{v_stat}` | {go_str} | {rust_str} | {dec_flag} |"
        )

    report_lines.extend(["", "## Data-Format & Cryptographic Compatibility", ""])
    if data_compatibility["warnings"]:
        report_lines.extend(f"- {w}" for w in data_compatibility["warnings"])
    else:
        report_lines.append("- No special polymorphic, encrypted-column, or serialization risks detected.")

    fs = deep_context["frontend_stack"]
    report_lines.extend(
        [
            "",
            "## Config, Frontend Stack & Query Hazards",
            "",
            f"- **Primary Frontend Stack**: `{fs['primary_stack']}` (Inertia: `{fs['uses_inertia']}`, Livewire: `{fs['uses_livewire']}`, Vite: `{fs['uses_vite']}`)",
            f"- **Auth Guards**: {', '.join(f'`{g}`' for g in deep_context['config_policies']['auth_guards']) or 'default'}",
            f"- **External Services Configured**: {', '.join(f'`{s}`' for s in deep_context['config_policies']['external_services']) or 'none'}",
            f"- **Rate Limiters**: {', '.join(f'`{r['name']}`' for r in deep_context['rate_limiters']) or 'none'}",
            f"- **Locales**: {', '.join(f'`{l}`' for l in deep_context['localization']['locales']) or 'default'}",
            f"- **Raw SQL / DB Views & Triggers Files**: {len(deep_context['raw_sql_and_db_objects'])}",
            f"- **API Resources (`app/Http/Resources`)**: {len(resource_details)}",
            f"- **DB Connections / Read-Write Split**: {', '.join(f'`{c}`' for c in tenancy_and_databases['database_connections']['configured_connections']) or 'default'} (rw_split: `{tenancy_and_databases['database_connections']['read_write_split_detected']}`)",
            f"- **Multi-Tenancy Detected**: `{tenancy_and_databases['multi_tenancy']['detected']}` (tables: {tenancy_and_databases['multi_tenancy']['tenant_scoped_tables']})",
        ]
    )

    report_text = "\n".join(report_lines) + "\n"

    if output_dir:
        out = output_dir.resolve()
        out.mkdir(parents=True, exist_ok=True)
        (out / "inventory.json").write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
        (out / "packages.json").write_text(json.dumps(packages, indent=2) + "\n", encoding="utf-8")
        (out / "package-recommendations.json").write_text(
            json.dumps(package_recommendations, indent=2) + "\n", encoding="utf-8"
        )
        (out / "database.json").write_text(json.dumps(database, indent=2) + "\n", encoding="utf-8")
        (out / "audit-report.md").write_text(report_text, encoding="utf-8")

    return {
        "summary": summary,
        "inventory": inventory,
        "packages": packages,
        "package_recommendations": package_recommendations,
        "database": database,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit a Laravel PHP application read-only.")
    parser.add_argument("--source", required=True, help="Path to the Laravel PHP source directory.")
    parser.add_argument("--output", help="Directory to write audit JSON and Markdown files.")
    parser.add_argument(
        "--run-artisan",
        action="store_true",
        help="Attempt read-only `php artisan route:list --json` when PHP & vendor/ are available.",
    )
    parser.add_argument(
        "--check-versions",
        action="store_true",
        help="Verify candidate packages against proxy.golang.org, crates.io, GitHub, OSV.dev, and ClearlyDefined.",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Discover capability-matched Go/Rust candidates online via pkg.go.dev and crates.io.",
    )
    args = parser.parse_args(argv)

    result = audit_laravel_app(
        Path(args.source),
        Path(args.output) if args.output else None,
        run_artisan=args.run_artisan,
        check_versions=args.check_versions,
        discover_packages=args.discover,
    )
    print(json.dumps(result["summary"], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
