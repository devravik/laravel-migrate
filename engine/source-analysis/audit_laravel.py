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
MODEL_CASTS_RE = re.compile(r"(?:\$casts\s*=\s*\[|function\s+casts\s*\([^)]*\)\s*(?::\s*array)?\s*\{)", re.DOTALL)
RULE_ENTRY_RE = re.compile(r"['\"]([a-zA-Z0-9_.*-]+)['\"]\s*=>\s*([^,\n\]]+)")
POLICY_METHOD_RE = re.compile(r"public\s+function\s+([a-zA-Z0-9_]+)\s*\(")


def _strip_php_comments(text: str) -> str:
    """Strip PHP line/block comments outside quoted strings while preserving string literals."""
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
        elif text.startswith("//", i) or ch == "#":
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
    """Return index right after matching close bracket, respecting quotes, PHP comments, and heredocs."""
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
            if text.startswith("//", i) or ch == "#":
                nl = text.find("\n", i)
                i = n if nl == -1 else nl + 1
                continue
            if text.startswith("/*", i):
                end = text.find("*/", i + 2)
                i = n if end == -1 else end + 2
                continue
            if text.startswith("<<<", i):
                nl = text.find("\n", i)
                if nl != -1:
                    tag = text[i + 3 : nl].strip().strip("'\"")
                    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", tag):
                        end_h = re.search(rf"^\s*{re.escape(tag)};?", text[nl + 1 :], re.MULTILINE)
                        if end_h:
                            i = nl + 1 + end_h.end()
                            continue
            if ch in ("'", '"'):
                in_q = ch
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
        i += 1
    return i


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
        if not in_regex and "".join(cur).strip().lower() == "regex:" and ch in ("/", "#", "~", "%"):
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


def _normalize_php_rule_item(item: str) -> list[str]:
    """Translate a single PHP array-rule item (string literal or Rule:: helper) into pipe rule tokens."""
    tok = item.strip().strip(",").strip()
    if not tok:
        return []
    if (tok.startswith("'") and tok.endswith("'")) or (tok.startswith('"') and tok.endswith('"')):
        inner = tok[1:-1].strip()
        return _split_pipe_outside_regex(inner)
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
            tbl = snake + ("es" if snake.endswith(("s", "x", "ch", "sh")) else ("ies"[:-1] if snake.endswith("y") else "s"))
            if snake.endswith("y") and len(snake) > 1 and snake[-2] not in "aeiou":
                tbl = snake[:-1] + "ies"
            col = m_cls.group(2) or "NULL"
        if tbl:
            ign_idx = tok.find("->ignore(")
            if ign_idx != -1:
                open_p = tok.find("(", ign_idx)
                end_p = _find_matching_bracket(tok, open_p, "(", ")")
                ign_arg = tok[open_p + 1 : end_p - 1].strip()
                ign_val = ign_arg.split(",", 1)[0].strip().strip("'\"") or "route_id"
                if "$" in ign_val or "->" in ign_val or "(" in ign_val:
                    ign_val = "route_id"
                return [f"unique:{tbl},{col},{ign_val}"]
            return [f"unique:{tbl},{col}"]
    if tok.startswith("Rule::exists"):
        m_str = re.search(r"Rule::exists\s*\(\s*['\"]([^'\"]+)['\"](?:\s*,\s*['\"]([^'\"]+)['\"])?\s*\)", tok)
        m_cls = None if m_str else re.search(r"Rule::exists\s*\(\s*([A-Za-z0-9_\\]+)::class(?:\s*,\s*['\"]([^'\"]+)['\"])?\s*\)", tok)
        if m_str:
            return [f"exists:{m_str.group(1)}" + (f",{m_str.group(2)}" if m_str.group(2) else "")]
        if m_cls:
            short = m_cls.group(1).split("\\")[-1]
            snake = re.sub(r"(?<!^)(?=[A-Z])", "_", short).lower()
            tbl = (snake[:-1] + "ies") if (snake.endswith("y") and len(snake) > 1 and snake[-2] not in "aeiou") else (snake + "s")
            return [f"exists:{tbl}" + (f",{m_cls.group(2)}" if m_cls.group(2) else "")]
    if tok.startswith("Rule::in"):
        m = re.search(r"Rule::in\s*\(\s*\[([^\]]+)\]\s*\)", tok)
        if m:
            vals = re.findall(r"['\"]([^'\"]+)['\"]", m.group(1))
            if vals:
                return [f"in:{','.join(vals)}"]
        m_enum = re.search(r"Rule::in\s*\(\s*([A-Za-z0-9_\\]+)::cases\(", tok)
        if m_enum:
            return [f"enum:{m_enum.group(1).split(chr(92))[-1]}"]
    if tok.startswith("Rule::notIn"):
        m = re.search(r"Rule::notIn\s*\(\s*\[([^\]]+)\]\s*\)", tok)
        if m:
            vals = re.findall(r"['\"]([^'\"]+)['\"]", m.group(1))
            if vals:
                return [f"not_in:{','.join(vals)}"]
    if tok.startswith("Rule::enum"):
        m_en = re.search(r"Rule::enum\s*\(\s*([A-Za-z0-9_\\]+)::class", tok)
        return [f"enum:{m_en.group(1).split(chr(92))[-1]}"] if m_en else ["string"]
    if "requiredIf" in tok:
        return ["required_if:conditional"]
    if "prohibitedIf" in tok:
        return ["prohibited_if:conditional"]
    if "excludeIf" in tok:
        return ["exclude_if:conditional"]
    if tok.startswith("Password::"):
        pm = re.search(r"Password::min\s*\(\s*(\d+)\s*\)", tok)
        return [f"min:{pm.group(1)}" if pm else "password"]
    if tok.startswith(("File::", "Rule::file")):
        return ["file"]
    return []


def _parse_php_rule_array_block(block: str) -> dict[str, str]:
    """Parse a PHP validation associative array supporting string rules and multiline nested array rules."""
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
        if block[val_start] == "[":
            arr_end = _find_matching_bracket(block, val_start, "[", "]")
            arr_inner = block[val_start + 1 : arr_end - 1]
            # Split array elements respecting quotes and parentheses
            items: list[str] = []
            cur: list[str] = []
            p_depth = 0
            b_depth = 0
            q_char: str | None = None
            idx = 0
            while idx < len(arr_inner):
                ch = arr_inner[idx]
                if q_char:
                    cur.append(ch)
                    if ch == "\\" and idx + 1 < len(arr_inner):
                        idx += 1
                        cur.append(arr_inner[idx])
                    elif ch == q_char:
                        q_char = None
                else:
                    if ch in ("'", '"'):
                        q_char = ch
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
                    elif ch == "," and p_depth == 0 and b_depth == 0:
                        items.append("".join(cur))
                        cur = []
                    else:
                        cur.append(ch)
                idx += 1
            if cur:
                items.append("".join(cur))
            tokens: list[str] = []
            for item in items:
                tokens.extend(_normalize_php_rule_item(item))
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
            # Skip simple variable/expression value until comma/newline
            stmt_end = val_start
            while stmt_end < n and block[stmt_end] not in (",", "\n"):
                stmt_end += 1
            i = stmt_end + 1
    return rules


def _extract_mw_tokens(expr: str) -> list[str]:
    vals: list[str] = []
    for tok in re.findall(r"['\"]([^'\"]+)['\"]|([A-Za-z0-9_\\]+)::class", expr):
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


def inspect_controller_actions(source_dir: Path) -> dict[str, Any]:
    """Extract inline controller validation rules, middleware, views, pagination style, and API Resource usage."""
    actions_by_controller: dict[str, Any] = {}
    inline_rules: dict[str, dict[str, str]] = {}
    for rel in _list_php_files(source_dir, "app/Http/Controllers"):
        text = _read_text(source_dir / rel)
        ctrl_name = Path(rel).stem
        pagination_modes: list[str] = []
        if re.search(r"->paginate\s*\(", text):
            pagination_modes.append("length_aware")
        if re.search(r"->simplePaginate\s*\(", text):
            pagination_modes.append("simple")
        if re.search(r"->cursorPaginate\s*\(", text):
            pagination_modes.append("cursor")
        resources_used = sorted(set(re.findall(r"([A-Za-z0-9_]+Resource)::(?:collection|make)\s*\(|new\s+([A-Za-z0-9_]+Resource)\s*\(", text)))
        flat_res = sorted({a or b for a, b in resources_used if (a or b)})
        form_requests = sorted(set(re.findall(r"\b([A-Za-z0-9_]+Request)\s+\$", text)))
        ctrl_mw = _extract_controller_middleware(text)
        views = sorted(set(re.findall(r"\bview\s*\(\s*['\"]([^'\"]+)['\"]", text)))
        inertia_pages = sorted(set(re.findall(r"(?:Inertia::render|inertia)\s*\(\s*['\"]([^'\"]+)['\"]", text)))
        has_downloads = bool(re.search(r"(?:response\s*\(\s*\)\s*->\s*(?:download|streamDownload)|Storage::(?:disk\([^)]*\)\s*->\s*)?download)\s*\(", text))
        query_filters = sorted(
            {
                m_f.group(1) or m_f.group(2)
                for m_f in re.finditer(
                    r"\$request->(?:query|input|string|integer|boolean|filled|has)\s*\(\s*['\"]([a-zA-Z0-9_.-]+)['\"]|AllowedFilter::(?:exact|partial|scope|callback)?\s*\(\s*['\"]([a-zA-Z0-9_.-]+)['\"]",
                    text,
                )
                if (m_f.group(1) or m_f.group(2)) not in ("page", "per_page", "_token", "_method")
            }
        )
        allowed_sorts = sorted(
            {
                m_s.group(1) or m_s.group(2)
                for m_s in re.finditer(
                    r"->orderBy(?:Desc)?\s*\(\s*['\"]([a-zA-Z0-9_.-]+)['\"]|AllowedSort::field\s*\(\s*['\"]([a-zA-Z0-9_.-]+)['\"]",
                    text,
                )
            }
        )
        eager_loads: set[str] = set()
        for ew in re.finditer(r"->(?:with|load)\s*\(\s*(\[[^\]]+\]|['\"][^'\"]+['\"])\s*\)", text):
            eager_loads.update(re.findall(r"['\"]([a-zA-Z0-9_.-]+)['\"]", ew.group(1)))

        # Inline $request->validate([...]), $request->validateWithBag(..., [...]), and Validator::make($data, [...])
        extracted_inline: dict[str, str] = {}
        for vm in re.finditer(r"(?:->validate|->validateWithBag|Validator::make)\s*\(", text):
            call_open = vm.end() - 1
            call_end = _find_matching_bracket(text, call_open, "(", ")")
            call_inner = text[call_open + 1 : call_end - 1]
            # For Validator::make($data, $rules) or validateWithBag($bag, $rules), rules array is the 2nd arg if >=2 args exist
            is_two_arg = bool(re.search(r"(?:validateWithBag|Validator::make)\s*\($", text[vm.start() : vm.end()]))
            top_arrays: list[str] = []
            idx_a = 0
            while idx_a < len(call_inner):
                if call_inner[idx_a] == "[":
                    end_a = _find_matching_bracket(call_inner, idx_a, "[", "]")
                    top_arrays.append(call_inner[idx_a + 1 : end_a - 1])
                    idx_a = end_a
                else:
                    idx_a += 1
            if top_arrays:
                rules_block = top_arrays[1] if (is_two_arg and len(top_arrays) >= 2) else top_arrays[0]
                parsed = _parse_php_rule_array_block(rules_block)
                extracted_inline.update(parsed)
        if extracted_inline:
            inline_rules[rel] = extracted_inline

        actions_by_controller[ctrl_name] = {
            "file": rel,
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
            "has_inline_validation": bool(extracted_inline),
            "uses_soft_deletes_queries": bool(re.search(r"(?:withTrashed|onlyTrashed|restore|forceDelete)", text)),
            "has_restore_action": bool(re.search(r"function\s+restore\s*\(|->restore\s*\(", text)),
        }
    return {"controllers": actions_by_controller, "inline_request_rules": inline_rules}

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


def _extract_group_blocks(text: str) -> list[dict[str, Any]]:
    """Locate fluent Route::...->group(...) and legacy array Route::group([...], ...) blocks with sorted brace ranges."""
    blocks: list[dict[str, Any]] = []
    # 1. Fluent Route::prefix(...)->middleware(...)->controller(...)->name(...)->domain(...)->group(function () [use (...)] { ... })
    group_re = re.compile(
        r"Route::([^;{}]*?)->group\s*\(\s*function\s*\([^)]*\)(?:\s*use\s*\([^)]*\))?\s*\{",
        re.DOTALL,
    )
    for m in group_re.finditer(text):
        chain = m.group(1)
        prefix_m = re.search(r"prefix\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", chain)
        prefix = prefix_m.group(1) if prefix_m else ""
        middleware: list[str] = []
        for mw_m in re.finditer(r"middleware\s*\(", chain):
            p_open = mw_m.end() - 1
            p_end = _find_matching_bracket(chain, p_open, "(", ")")
            middleware.extend(_extract_mw_tokens(chain[p_open + 1 : p_end - 1]))
        without_mw: list[str] = []
        for wmw_m in re.finditer(r"withoutMiddleware\s*\(", chain):
            p_open = wmw_m.end() - 1
            p_end = _find_matching_bracket(chain, p_open, "(", ")")
            without_mw.extend(_extract_mw_tokens(chain[p_open + 1 : p_end - 1]))
        ctrl_m = re.search(r"controller\s*\(\s*([A-Za-z0-9_\\]+)::class\s*\)", chain)
        ctrl = ctrl_m.group(1).split("\\")[-1] if ctrl_m else ""
        as_m = re.search(r"name\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", chain)
        name_prefix = as_m.group(1) if as_m else ""
        dom_m = re.search(r"domain\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", chain)
        open_brace = m.end() - 1
        end_pos = _find_matching_bracket(text, open_brace, "{", "}")
        blocks.append(
            {
                "start": m.end(),
                "end": end_pos - 1,
                "prefix": prefix,
                "middleware": middleware,
                "without_middleware": without_mw,
                "controller": ctrl,
                "name_prefix": name_prefix,
                "domain": dom_m.group(1) if dom_m else "",
                "scope_bindings": "scopeBindings(" in chain,
            }
        )

    # 2. Legacy Laravel 5-10 array syntax: Route::group(['prefix' => 'v1', 'middleware' => [...]], function () { ... })
    arr_group_re = re.compile(r"Route::group\s*\(\s*\[", re.DOTALL)
    for m in arr_group_re.finditer(text):
        arr_open = m.end() - 1
        arr_end = _find_matching_bracket(text, arr_open, "[", "]")
        arr_body = text[arr_open + 1 : arr_end - 1]
        fn_m = re.match(r"\s*,\s*function\s*\([^)]*\)(?:\s*use\s*\([^)]*\))?\s*\{", text[arr_end:], re.DOTALL)
        if not fn_m:
            continue
        open_brace = arr_end + fn_m.end() - 1
        end_pos = _find_matching_bracket(text, open_brace, "{", "}")
        pref_m = re.search(r"['\"]prefix['\"]\s*=>\s*['\"]([^'\"]+)['\"]", arr_body)
        as_m = re.search(r"['\"]as['\"]\s*=>\s*['\"]([^'\"]+)['\"]", arr_body)
        dom_m = re.search(r"['\"]domain['\"]\s*=>\s*['\"]([^'\"]+)['\"]", arr_body)
        mw_m = re.search(r"['\"]middleware['\"]\s*=>\s*(\[[^\]]+\]|['\"][^'\"]+['\"])", arr_body, re.DOTALL)
        middleware = _extract_mw_tokens(mw_m.group(1)) if mw_m else []
        blocks.append(
            {
                "start": open_brace + 1,
                "end": end_pos - 1,
                "prefix": pref_m.group(1) if pref_m else "",
                "middleware": middleware,
                "without_middleware": [],
                "controller": "",
                "name_prefix": as_m.group(1) if as_m else "",
                "domain": dom_m.group(1) if dom_m else "",
                "scope_bindings": False,
            }
        )
    blocks.sort(key=lambda b: b["start"])
    return blocks


def _find_route_statement_end(text: str, start_pos: int) -> int:
    """Find statement-terminating semicolon respecting nested closures {}, parens (), and quotes."""
    p_depth = 0
    b_depth = 0
    s_depth = 0
    in_q: str | None = None
    i = start_pos
    n = len(text)
    limit = min(n, start_pos + 4000)
    while i < limit:
        ch = text[i]
        if in_q:
            if ch == "\\" and i + 1 < limit:
                i += 2
                continue
            if ch == in_q:
                in_q = None
        else:
            if text.startswith("//", i) or ch == "#":
                nl = text.find("\n", i)
                i = limit if nl == -1 else nl + 1
                continue
            if text.startswith("/*", i):
                end = text.find("*/", i + 2)
                i = limit if end == -1 else end + 2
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
    return limit


def _detect_api_prefix(source_dir: Path) -> str:
    boot_app = source_dir / "bootstrap" / "app.php"
    if boot_app.is_file():
        btxt = _read_text(boot_app)
        m = re.search(r"apiPrefix\s*:\s*['\"]([^'\"]*)['\"]", btxt)
        if m:
            val = m.group(1).strip("/")
            return f"/{val}" if val else ""
    return "/api"


def _collect_route_files(source_dir: Path) -> list[Path]:
    """Collect route PHP files recursively under routes/ plus custom route files registered in bootstrap/providers."""
    files: dict[Path, None] = {}
    routes_dir = source_dir / "routes"
    if routes_dir.is_dir():
        for p in sorted(routes_dir.rglob("*.php")):
            if p.is_file():
                files[p.resolve()] = None

    reg_files = [
        source_dir / "bootstrap" / "app.php",
        source_dir / "app" / "Providers" / "RouteServiceProvider.php",
    ]
    for p_rel in _list_php_files(source_dir, "app"):
        if "ServiceProvider" in p_rel or p_rel.startswith("app/Modules/"):
            reg_files.append(source_dir / p_rel)

    for reg in reg_files:
        if reg.is_file():
            reg_text = _read_text(reg)
            for m in re.finditer(r"base_path\s*\(\s*['\"]([^'\"]+\.php)['\"]\s*\)", reg_text):
                cand = (source_dir / m.group(1).lstrip("/")).resolve()
                if cand.is_file():
                    files[cand] = None
            for m in re.finditer(r"__DIR__\s*\.\s*['\"]([^'\"]+\.php)['\"]", reg_text):
                cand = (reg.parent / m.group(1).lstrip("/")).resolve()
                if not cand.is_file():
                    cand = (source_dir / m.group(1).lstrip("./")).resolve()
                if cand.is_file():
                    files[cand] = None
            for m in re.finditer(r"['\"](routes/[^'\"]+\.php)['\"]", reg_text):
                cand = (source_dir / m.group(1)).resolve()
                if cand.is_file():
                    files[cand] = None

    return sorted(files.keys())


def _merge_controller_middleware_for_route(
    active_mw: list[str],
    controller_hint: str | None,
    controller_actions: dict[str, Any] | None,
) -> list[str]:
    if not controller_hint or not controller_actions:
        return active_mw
    ctrl_name, _, action_name = controller_hint.partition("@")
    ctrl_meta = controller_actions.get(ctrl_name) or {}
    merged = list(active_mw)
    for rule in ctrl_meta.get("constructor_middleware") or []:
        only = rule.get("only") or []
        exc = rule.get("except") or []
        if only and action_name and action_name not in only:
            continue
        if exc and action_name and action_name in exc:
            continue
        merged.extend(str(m) for m in (rule.get("middleware") or []))
    return merged


def inspect_routes_static(
    source_dir: Path,
    controller_actions: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    routes_dir = source_dir / "routes"
    route_files = _collect_route_files(source_dir)
    if not route_files:
        return []

    route_match_re = re.compile(
        r"Route::match\s*\(\s*\[([^\]]+)\]\s*,\s*['\"]([^'\"]+)['\"]",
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
    route_resources_re = re.compile(r"Route::(resources|apiResources)\s*\(\s*\[", re.IGNORECASE)

    api_prefix = _detect_api_prefix(source_dir)
    route_singleton_re = re.compile(
        r"Route::(singleton|apiSingleton)\s*\(\s*['\"]([^'\"]+)['\"]",
        re.IGNORECASE,
    )
    route_fluent_verb_re = re.compile(
        r"Route::(?:middleware|name|prefix|where|domain|withoutMiddleware)\s*\([^;{}]*?->(get|post|put|patch|delete|options|any)\s*\(\s*['\"]([^'\"]+)['\"]",
        re.IGNORECASE | re.DOTALL,
    )

    discovered: list[dict[str, Any]] = []
    for route_file in route_files:
        text = _read_text(route_file)
        try:
            rel = route_file.relative_to(source_dir.resolve()).as_posix()
        except ValueError:
            rel = route_file.name
        is_non_http = route_file.name in ("console.php", "channels.php")
        if is_non_http:
            continue
        is_api = (
            route_file.name == "api.php"
            or route_file.name.startswith("api_")
            or route_file.name.startswith("api-")
            or (routes_dir.is_dir() and "api" in rel.split("/"))
        )
        base_prefix = api_prefix if is_api else ""
        groups = _extract_group_blocks(text)
        global_patterns = {
            gm.group(1): gm.group(2)
            for gm in re.finditer(r"Route::pattern\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", text)
        }

        call_items: list[tuple[int, int, str, str, str | None, dict[str, Any]]] = []
        seen_spans: set[int] = set()
        for match in ROUTE_CALL_RE.finditer(text):
            m_method, raw_uri = match.groups()
            if m_method.lower() == "match":
                continue
            seen_spans.add(match.start())
            call_items.append((match.start(), match.end(), m_method.lower(), raw_uri, None, {}))
        for fm_v in route_fluent_verb_re.finditer(text):
            if fm_v.start() in seen_spans:
                continue
            call_items.append((fm_v.start(), fm_v.end(), fm_v.group(1).lower(), fm_v.group(2), None, {}))
        for sm in route_singleton_re.finditer(text):
            call_items.append((sm.start(), sm.end(), sm.group(1).lower(), sm.group(2), None, {}))
        for mm in route_match_re.finditer(text):
            verbs = [v.lower() for v in re.findall(r"['\"]([a-zA-Z]+)['\"]", mm.group(1))]
            for v in verbs or ["get"]:
                call_items.append((mm.start(), mm.end(), v, mm.group(2), None, {}))
        for vm in route_view_re.finditer(text):
            call_items.append((vm.start(), vm.end(), "get", vm.group(1), vm.group(2), {}))
        for rm in route_redirect_re.finditer(text):
            r_kind, r_from, r_to, r_code = rm.groups()
            sc = 301 if r_kind.lower() == "permanentredirect" else int(r_code or 302)
            call_items.append((rm.start(), rm.end(), "get", r_from, None, {"route_kind": "redirect", "redirect_to": r_to, "status_code": sc}))
        for fm in route_fallback_re.finditer(text):
            call_items.append((fm.start(), fm.end(), "any", "/{fallback}", None, {"route_kind": "fallback"}))
        for rms in route_resources_re.finditer(text):
            r_kind = "apiresource" if rms.group(1).lower() == "apiresources" else "resource"
            b_open = rms.end() - 1
            b_end = _find_matching_bracket(text, b_open, "[", "]")
            for pair_m in re.finditer(r"['\"]([^'\"]+)['\"]\s*=>\s*([A-Za-z0-9_\\]+)::class", text[b_open + 1 : b_end - 1]):
                call_items.append((rms.start(), b_end, r_kind, pair_m.group(1), None, {"batch_controller": pair_m.group(2).split("\\")[-1]}))
        call_items.sort(key=lambda x: x[0])

        for pos, end_pos, method_l, raw_uri, static_view, extra_meta in call_items:
            active_prefixes = [base_prefix] if base_prefix else []
            active_mw: list[str] = ["api"] if is_api else ([] if route_file.name == "webhooks.php" else ["web"])
            removed_mw: set[str] = set()
            group_ctrl = ""
            name_prefixes: list[str] = []
            for g in groups:
                if g["start"] <= pos <= g["end"]:
                    if g["prefix"]:
                        active_prefixes.append(g["prefix"])
                    active_mw.extend(g["middleware"])
                    removed_mw.update(g.get("without_middleware") or [])
                    if g.get("controller"):
                        group_ctrl = g["controller"]
                    if g.get("name_prefix"):
                        name_prefixes.append(g["name_prefix"])

            full_prefix = "/".join(p.strip("/") for p in active_prefixes if p.strip("/"))
            if text[pos:].lstrip().startswith("Route::"):
                stmt_start_prefix = ""
            else:
                stmt_start_prefix = text[max(0, pos - 220) : pos]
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

            for mw_call in re.finditer(r"->middleware\s*\(", full_stmt_ctx):
                p_o = mw_call.end() - 1
                p_e = _find_matching_bracket(full_stmt_ctx, p_o, "(", ")")
                active_mw.extend(_extract_mw_tokens(full_stmt_ctx[p_o + 1 : p_e - 1]))
            for wmw_call in re.finditer(r"->withoutMiddleware\s*\(", full_stmt_ctx):
                p_o = wmw_call.end() - 1
                p_e = _find_matching_bracket(full_stmt_ctx, p_o, "(", ")")
                removed_mw.update(_extract_mw_tokens(full_stmt_ctx[p_o + 1 : p_e - 1]))

            route_name_m = re.search(r"->name\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", full_stmt_ctx)
            route_name = ("".join(name_prefixes) + route_name_m.group(1)) if route_name_m else None

            where_constraints: dict[str, str] = dict(global_patterns)
            for wm in re.finditer(r"->where\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", full_stmt_ctx):
                where_constraints[wm.group(1)] = wm.group(2)
            for wm_arr in re.finditer(r"->where\s*\(\s*\[([^\]]+)\]\s*\)", full_stmt_ctx, re.DOTALL):
                for kp, vp in re.findall(r"['\"]([^'\"]+)['\"]\s*=>\s*['\"]([^'\"]+)['\"]", wm_arr.group(1)):
                    where_constraints[kp] = vp
            for wm_n in re.finditer(r"->whereNumber\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", full_stmt_ctx):
                where_constraints[wm_n.group(1)] = "[0-9]+"
            for wm_u in re.finditer(r"->whereUuid\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", full_stmt_ctx):
                where_constraints[wm_u.group(1)] = "uuid"
            for wm_ul in re.finditer(r"->whereUlid\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", full_stmt_ctx):
                where_constraints[wm_ul.group(1)] = "ulid"
            for wm_a in re.finditer(r"->whereAlpha\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", full_stmt_ctx):
                where_constraints[wm_a.group(1)] = "[a-zA-Z]+"
            for wm_an in re.finditer(r"->whereAlphaNumeric\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", full_stmt_ctx):
                where_constraints[wm_an.group(1)] = "[a-zA-Z0-9]+"

            filtered_base_mw = [m for m in active_mw if m not in removed_mw]

            controller_hint: str | None = None
            cm_arr = re.search(r"\[\s*([A-Za-z0-9_\\]+)::class\s*,\s*['\"]([a-zA-Z0-9_]+)['\"]\s*\]", stmt_tail)
            cm_str = re.search(r"['\"]([A-Za-z0-9_\\]+@[a-zA-Z0-9_]+)['\"]", stmt_tail)
            cm_res = re.search(r",\s*([A-Za-z0-9_\\]+)::class\s*\)", stmt_tail)
            cm_group_act = re.search(r"^\s*,\s*['\"]([a-zA-Z0-9_]+)['\"]\s*\)", stmt_tail) if group_ctrl else None
            if cm_arr:
                controller_hint = f"{cm_arr.group(1).split(chr(92))[-1]}@{cm_arr.group(2)}"
            elif cm_str:
                controller_hint = cm_str.group(1).split("\\")[-1]
            elif cm_res:
                controller_hint = cm_res.group(1).split("\\")[-1]
            elif cm_group_act and group_ctrl:
                controller_hint = f"{group_ctrl}@{cm_group_act.group(1)}"
            elif extra_meta.get("batch_controller"):
                controller_hint = str(extra_meta["batch_controller"])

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
                    if "->creatable(" in stmt_tail:
                        actions = (("get", "/create", "create"), ("post", "", "store"), *actions)
                    if "->destroyable(" in stmt_tail:
                        actions = (*actions, ("delete", "", "destroy"))
                else:
                    actions = API_RESOURCE_ACTIONS if method_l == "apiresource" else RESOURCE_ACTIONS
                only_m = re.search(r"->only\s*\(\s*(\[[^\]]+\]|['\"][^'\"]+['\"])\s*\)", stmt_tail, re.DOTALL)
                exc_m = re.search(r"->except\s*\(\s*(\[[^\]]+\]|['\"][^'\"]+['\"])\s*\)", stmt_tail, re.DOTALL)
                only_actions = set(re.findall(r"['\"]([^'\"]+)['\"]", only_m.group(1))) if only_m else set()
                except_actions = set(re.findall(r"['\"]([^'\"]+)['\"]", exc_m.group(1))) if exc_m else set()
                raw_segs = [s.strip() for s in raw_uri.split(".") if s.strip()]
                if len(raw_segs) > 1:
                    nested_parts: list[str] = []
                    for seg_i, seg in enumerate(raw_segs):
                        nested_parts.append(seg)
                        if seg_i < len(raw_segs) - 1:
                            if seg.endswith("ies") and len(seg) > 3:
                                param_n = seg[:-3] + "y"
                            elif seg.endswith("ses") and len(seg) > 3:
                                param_n = seg[:-2]
                            elif seg.endswith("s") and len(seg) > 1:
                                param_n = seg[:-1]
                            else:
                                param_n = seg
                            nested_parts.append(f"{{{param_n}}}")
                    base_uri = _join_uri(full_prefix, "/".join(nested_parts))
                else:
                    base_uri = _join_uri(full_prefix, raw_uri)
                for http_m, suffix, action_name in actions:
                    if only_actions and action_name not in only_actions:
                        continue
                    if action_name in except_actions:
                        continue
                    c_hint = f"{controller_hint.split('@')[0]}@{action_name}" if controller_hint else None
                    merged_mw = _merge_controller_middleware_for_route(filtered_base_mw, c_hint, controller_actions)
                    entry: dict[str, Any] = {
                        "file": rel,
                        "method": http_m,
                        "uri": f"{base_uri}{suffix}",
                        "action": action_name,
                        "middleware": sorted(set(merged_mw)),
                    }
                    if c_hint:
                        entry["controller"] = c_hint
                    if route_name:
                        entry["name"] = f"{route_name}.{action_name}"
                    discovered.append(entry)
            else:
                full_uri = _join_uri(full_prefix, raw_uri)
                merged_mw = _merge_controller_middleware_for_route(filtered_base_mw, controller_hint, controller_actions)
                rk_bindings = {pm.group(1): pm.group(2) for pm in re.finditer(r"\{([a-zA-Z0-9_]+):([a-zA-Z0-9_]+)\}", full_uri)}
                entry = {
                    "file": rel,
                    "method": method_l,
                    "uri": full_uri,
                    "middleware": sorted(set(merged_mw)),
                }
                if controller_hint:
                    entry["controller"] = controller_hint
                if route_name:
                    entry["name"] = route_name
                if rk_bindings:
                    entry["route_key_bindings"] = rk_bindings
                # Strip unused global patterns to only params present in full_uri
                uri_params = set(re.findall(r"\{([a-zA-Z0-9_]+)(?::[^}]+)?\}", full_uri))
                scoped_where = {k: v for k, v in where_constraints.items() if k in uri_params}
                if scoped_where:
                    entry["where"] = scoped_where
                if view_hint:
                    entry["view"] = view_hint
                if inertia_hint:
                    entry["inertia_component"] = inertia_hint
                if extra_meta.get("route_kind"):
                    entry["route_kind"] = extra_meta["route_kind"]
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
        raw_methods = str(row.get("method", "GET")).split("|")
        method = next((m for m in raw_methods if m.upper() != "HEAD"), raw_methods[0]).lower()
        uri = "/" + str(row.get("uri", "")).lstrip("/")
        normalized.append(
            {
                "file": "artisan:route:list",
                "method": method,
                "uri": uri,
                "name": row.get("name"),
                "action": row.get("action"),
                "middleware": row.get("middleware", []),
            }
        )
    return normalized


def inspect_routes(
    source_dir: Path,
    run_artisan: bool = False,
    controller_actions: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    if run_artisan:
        artisan_routes = _inspect_routes_artisan(source_dir)
        if artisan_routes is not None:
            return artisan_routes, "artisan"
    return inspect_routes_static(source_dir, controller_actions=controller_actions), "static"


def _extract_php_string_list(text: str, prop_name: str) -> list[str]:
    clean = _strip_php_comments(text)
    m = re.search(rf"\${re.escape(prop_name)}\s*=\s*(?:\[|\barray\s*\()", clean)
    if not m:
        return []
    is_paren = clean[m.end() - 1] == "("
    end_p = _find_matching_bracket(clean, m.end() - 1, "(" if is_paren else "[", ")" if is_paren else "]")
    inner = clean[m.end() : end_p - 1]
    return re.findall(r"['\"]([^'\"]+)['\"]", inner)


def inspect_api_resources(source_dir: Path) -> list[dict[str, Any]]:
    """Extract Eloquent JsonResource / ResourceCollection wire keys and conditional relations."""
    resources: list[dict[str, Any]] = []
    for rel in _list_php_files(source_dir, "app/Http/Resources"):
        text = _read_text(source_dir / rel)
        kind = "ResourceCollection" if "ResourceCollection" in text else "JsonResource"
        to_array_m = re.search(r"function\s+toArray\s*\([^)]*\)[^{]*\{", text)
        if to_array_m:
            body_end = _find_matching_bracket(text, to_array_m.end() - 1, "{", "}")
            body = text[to_array_m.end() : body_end - 1]
        else:
            body = text
        wire_keys = sorted(set(re.findall(r"['\"]([a-zA-Z0-9_.-]+)['\"]\s*=>", body)))
        when_loaded = sorted(
            set(re.findall(r"(?:whenLoaded|whenCounted|whenAggregated|whenPivotLoaded)\s*\(\s*['\"]([^'\"]+)['\"]", body))
        )
        has_conditional_when = any(
            tok in body for tok in ("->when(", "$this->when(", "->mergeWhen(", "->whenHas(", "->whenNotNull(")
        )
        wrap_m = re.search(r"public\s+static\s+\$wrap\s*=\s*(null|['\"][^'\"]*['\"])", text)
        with_keys: list[str] = []
        with_m = re.search(r"function\s+with\s*\([^)]*\)[^{]*\{", text)
        if with_m:
            w_end = _find_matching_bracket(text, with_m.end() - 1, "{", "}")
            with_keys = sorted(set(re.findall(r"['\"]([a-zA-Z0-9_.-]+)['\"]\s*=>", text[with_m.end() : w_end - 1])))
        resources.append(
            {
                "file": rel,
                "kind": kind,
                "wire_keys": wire_keys,
                "when_loaded": when_loaded,
                "has_conditional_when": has_conditional_when,
                **({"wrap": wrap_m.group(1).strip("'\"")} if wrap_m else {}),
                **({"with_keys": with_keys} if with_keys else {}),
            }
        )
    return resources


def inspect_requests_and_policies(
    source_dir: Path,
) -> tuple[dict[str, Any], dict[str, list[str]], dict[str, Any], dict[str, Any]]:
    request_rules: dict[str, Any] = {}
    request_metadata: dict[str, Any] = {}
    for rel in _list_php_files(source_dir, "app/Http/Requests"):
        text = _read_text(source_dir / rel)
        parsed_rules: dict[str, str] = {}
        rules_fn_m = re.search(r"function\s+rules\s*\([^)]*\)[^{]*\{", text)
        if rules_fn_m:
            fn_end = _find_matching_bracket(text, rules_fn_m.end() - 1, "{", "}")
            rules_body = _strip_php_comments(text[rules_fn_m.end() : fn_end - 1])
            for ret_m in re.finditer(r"(?:return|\$[A-Za-z0-9_]+\s*=)\s*\[", rules_body):
                arr_open = ret_m.end() - 1
                arr_end = _find_matching_bracket(rules_body, arr_open, "[", "]")
                parsed_rules.update(_parse_php_rule_array_block(rules_body[arr_open + 1 : arr_end - 1]))
        if parsed_rules:
            request_rules[rel] = parsed_rules

        custom_messages: dict[str, str] = {}
        msg_fn_m = re.search(r"function\s+messages\s*\([^)]*\)[^{]*\{", text)
        if msg_fn_m:
            m_fn_end = _find_matching_bracket(text, msg_fn_m.end() - 1, "{", "}")
            m_body = text[msg_fn_m.end() : m_fn_end - 1]
            ret_m = re.search(r"return\s*\[", m_body)
            if ret_m:
                m_open = ret_m.end() - 1
                m_end = _find_matching_bracket(m_body, m_open, "[", "]")
                custom_messages = _parse_php_rule_array_block(m_body[m_open + 1 : m_end - 1])

        custom_attrs: dict[str, str] = {}
        attr_fn_m = re.search(r"function\s+attributes\s*\([^)]*\)[^{]*\{", text)
        if attr_fn_m:
            a_fn_end = _find_matching_bracket(text, attr_fn_m.end() - 1, "{", "}")
            a_body = text[attr_fn_m.end() : a_fn_end - 1]
            ret_a = re.search(r"return\s*\[", a_body)
            if ret_a:
                a_open = ret_a.end() - 1
                a_end = _find_matching_bracket(a_body, a_open, "[", "]")
                custom_attrs = _parse_php_rule_array_block(a_body[a_open + 1 : a_end - 1])

        if (
            custom_messages
            or custom_attrs
            or "prepareForValidation" in text
            or "function authorize" in text
            or "withValidator" in text
            or "$stopOnFirstFailure" in text
        ):
            request_metadata[rel] = {
                "messages": custom_messages,
                "attributes": custom_attrs,
                "has_prepare_for_validation": "prepareForValidation" in text,
                "has_authorize": "function authorize" in text,
                "has_with_validator": "withValidator" in text or "function after(" in text,
                "stop_on_first_failure": bool(re.search(r"\$stopOnFirstFailure\s*=\s*true", text)),
            }

    policy_abilities: dict[str, list[str]] = {}
    for rel in _list_php_files(source_dir, "app/Policies"):
        text = _read_text(source_dir / rel)
        methods = [
            m
            for m in POLICY_METHOD_RE.findall(text)
            if not m.startswith("__") and m not in ("before", "after")
        ]
        if methods:
            policy_abilities[rel] = methods

    model_candidates: list[str] = []
    for rel_m in _list_php_files(source_dir, "app/Models"):
        if "/Concerns/" in rel_m or "/Traits/" in rel_m or "/Enums/" in rel_m or "/Scopes/" in rel_m:
            continue
        txt_m = _read_text(source_dir / rel_m)
        if re.search(r"^\s*(?:trait|interface|enum)\s+[A-Za-z0-9_]+", txt_m, re.MULTILINE):
            continue
        model_candidates.append(rel_m)

    for rel_m in _list_php_files(source_dir, "app"):
        if rel_m in model_candidates or any(part in rel_m for part in ("/Http/", "/Console/", "/Providers/", "/Jobs/", "/Events/", "/Listeners/", "/Mail/", "/Notifications/", "/Policies/", "/Exceptions/", "/Services/", "/Actions/", "/Concerns/", "/Traits/", "/Scopes/")):
            continue
        txt_m = _read_text(source_dir / rel_m)
        if re.search(r"^\s*(?:trait|interface|enum)\s+[A-Za-z0-9_]+", txt_m, re.MULTILINE):
            continue
        if re.search(
            r"\bextends\s+(?:[A-Za-z0-9_\\]+\\)?(?:Model|Authenticatable|Pivot)\b|\buse\s+(?:SoftDeletes|HasFactory|HasApiTokens)\b|\$fillable\s*=|\$table\s*=",
            txt_m,
        ):
            model_candidates.append(rel_m)

    model_details: dict[str, Any] = {}
    for rel in sorted(set(model_candidates)):
        text = _read_text(source_dir / rel)
        clean_text = _strip_php_comments(text)
        tbl_m = MODEL_TABLE_RE.search(clean_text)
        fillable = _extract_php_string_list(text, "fillable")
        dates_prop = _extract_php_string_list(text, "dates")
        guarded_explicit = bool(re.search(r"\$guarded\s*=", clean_text))
        guarded = _extract_php_string_list(text, "guarded")

        casts: dict[str, str] = {}
        casts_prop_m = re.search(r"\$casts\s*=\s*\[", clean_text)
        if casts_prop_m:
            c_end = _find_matching_bracket(clean_text, casts_prop_m.end() - 1, "[", "]")
            c_block = clean_text[casts_prop_m.end() : c_end - 1]
            for ck, cv in re.findall(r"['\"]([a-zA-Z0-9_.*-]+)['\"]\s*=>\s*([^,\n\]]+)", c_block):
                casts[ck] = cv.strip().strip("'\"")
        casts_fn_m = re.search(r"function\s+casts\s*\([^)]*\)[^{]*\{", clean_text)
        if casts_fn_m:
            cf_end = _find_matching_bracket(clean_text, casts_fn_m.end() - 1, "{", "}")
            cf_body = clean_text[casts_fn_m.end() : cf_end - 1]
            for ck, cv in re.findall(r"['\"]([a-zA-Z0-9_.*-]+)['\"]\s*=>\s*([^,\n\]]+)", cf_body):
                casts[ck] = cv.strip().strip("'\"")
        for d_col in dates_prop:
            casts.setdefault(d_col, "datetime")

        pk_m = re.search(r"\$primaryKey\s*=\s*['\"]([^'\"]+)['\"]", clean_text)
        key_type_m = re.search(r"\$keyType\s*=\s*['\"]([^'\"]+)['\"]", clean_text)
        incr_false = bool(re.search(r"\$incrementing\s*=\s*false", clean_text))
        if "HasUuids" in clean_text:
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
        scopes = sorted(set(re.findall(r"function\s+scope([A-Z][A-Za-z0-9_]*)\s*\(", clean_text)))
        acc_mut = sorted(
            {
                m.group(1)
                for m in re.finditer(r"function\s+((?:get|set)[A-Z][A-Za-z0-9_]*Attribute)\s*\(", clean_text)
            }
            | {
                m.group(1)
                for m in re.finditer(r"function\s+([a-zA-Z0-9_]+)\s*\([^)]*\)\s*(?::\s*(?:\\?Illuminate\\Database\\Eloquent\\Casts\\)?Attribute\b)?[^{]*\{\s*return\s+Attribute::(?:make|get|set)\s*\(", clean_text)
            }
        )
        relationships = sorted(
            set(re.findall(r"->\s*(belongsTo|hasMany|hasOne|belongsToMany|hasManyThrough|hasOneThrough|morphTo|morphMany|morphOne|morphToMany|morphedByMany)\s*\(", clean_text))
        )
        observed_by = re.findall(r"#\[ObservedBy\s*\(\s*\[?([A-Za-z0-9_\\,: \n]+)\]?\s*\)\]", clean_text)
        scoped_by = re.findall(r"#\[ScopedBy\s*\(\s*\[?([A-Za-z0-9_\\,: \n]+)\]?\s*\)\]", clean_text)

        model_details[rel] = {
            "table": tbl_m.group(1) if tbl_m else None,
            "primary_key": pk_m.group(1) if pk_m else "id",
            "timestamps": not ts_disabled,
            "fillable": fillable,
            "guarded": guarded,
            "guarded_explicitly_open": guarded_explicit and len(guarded) == 0,
            "casts": casts,
            "dates": dates_prop,
            "hidden": _extract_php_string_list(text, "hidden"),
            "visible": _extract_php_string_list(text, "visible"),
            "appends": _extract_php_string_list(text, "appends"),
            "with": _extract_php_string_list(text, "with"),
            "key_strategy": key_strategy,
            "route_key_name": rk_val,
            "per_page": int(pp_m.group(1)) if pp_m else None,
            "scopes": scopes,
            "accessors_mutators": acc_mut,
            "relationships": relationships,
            "observed_by": observed_by,
            "scoped_by": scoped_by,
            "has_boot_hooks": bool(re.search(r"function\s+boot(?:ed|[A-Z][A-Za-z0-9_]*)?\s*\(|addGlobalScope\s*\(", clean_text)),
            "soft_deletes": "SoftDeletes" in clean_text,
            "has_roles": ("HasRoles" in clean_text or "HasPermissions" in clean_text),
        }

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

    schedules: list[dict[str, Any]] = []
    freq_re = re.compile(
        r"->(every[A-Za-z]+|hourly|hourlyAt|daily|dailyAt|at|twiceDaily|twiceMonthly|quarterly|yearly|weekly|weeklyOn|monthly|monthlyOn|lastDayOfMonth|weekdays|weekends|mondays|tuesdays|wednesdays|thursdays|fridays|saturdays|sundays|timezone|cron)\s*\(([^)]*)\)"
    )
    sched_call_re = re.compile(
        r"(?:Schedule::|\$schedule->)(command|job|exec|call)\s*\(",
    )
    for rel_path in ("routes/console.php", "app/Console/Kernel.php", "bootstrap/app.php"):
        fpath = source_dir / rel_path
        if not fpath.is_file():
            continue
        text = _read_text(fpath)
        for m in sched_call_re.finditer(text):
            kind = m.group(1).lower()
            pos = _find_matching_bracket(text, m.end() - 1, "(", ")")
            raw_target = text[m.end() : pos - 1].strip()
            if kind == "call":
                target = "closure"
            else:
                target_m = re.match(r"['\"]([^'\"]+)['\"]|([A-Za-z0-9_\\]+::class)", raw_target)
                target = (target_m.group(1) or target_m.group(2)) if target_m else raw_target.splitlines()[0][:80]
            stmt_end = _find_route_statement_end(text, pos)
            chain = text[pos:stmt_end] if stmt_end > pos else ""
            freqs = [f"{fm.group(1)}({fm.group(2).strip()})" for fm in freq_re.finditer(chain)]
            schedules.append(
                {
                    "file": rel_path,
                    "kind": kind,
                    "target": target,
                    "frequencies": freqs,
                    "without_overlapping": "withoutOverlapping" in chain,
                    "on_one_server": "onOneServer" in chain,
                }
            )

    return command_details, schedules


def inspect_mail_and_notifications(
    source_dir: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Extract Mailable metadata, Notification channels, and Blade view templates."""
    mails: list[dict[str, Any]] = []
    for rel in _list_php_files(source_dir, "app/Mail"):
        text = _read_text(source_dir / rel)
        subj_m = re.search(r"subject\s*:\s*['\"]([^'\"]+)['\"]|->subject\s*\(\s*['\"]([^'\"]+)['\"]", text)
        view_m = re.search(r"(?:view|markdown)\s*:\s*['\"]([^'\"]+)['\"]|->(?:view|markdown)\s*\(\s*['\"]([^'\"]+)['\"]", text)
        mails.append(
            {
                "file": rel,
                "queued": "ShouldQueue" in text,
                "subject": (subj_m.group(1) or subj_m.group(2)) if subj_m else None,
                "template": (view_m.group(1) or view_m.group(2)) if view_m else None,
            }
        )

    notifications: list[dict[str, Any]] = []
    for rel in _list_php_files(source_dir, "app/Notifications"):
        text = _read_text(source_dir / rel)
        via_m = re.search(r"function\s+via\s*\([^)]*\)[^{]*\{", text)
        via_body = ""
        if via_m:
            v_end = _find_matching_bracket(text, via_m.end() - 1, "{", "}")
            via_body = text[via_m.end() : v_end - 1]
        channels = re.findall(r"['\"](mail|database|broadcast|slack|vonage|nexmo|[a-z0-9_]+)['\"]|([A-Za-z0-9_\\]+)::class", via_body)
        flat_channels = sorted({(a or b.split("\\")[-1]) for a, b in channels if (a or b)})
        notifications.append(
            {
                "file": rel,
                "queued": "ShouldQueue" in text,
                "channels": flat_channels,
            }
        )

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
    """Extract Gate definitions, role/permission usage, and inbound/outbound webhook hints."""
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

    roles_permissions = {
        "gates": gates_defined,
        "has_gate_before": has_gate_before,
        "role_permission_files": role_files,
        "route_authorization_middleware": inline_can_middleware,
        "csrf_except": sorted(set(csrf_except)),
    }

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
    """Map observers, event-listener bindings, broadcast channels, jobs, and storage disks."""
    observers = _list_php_files(source_dir, "app/Observers")
    event_listener_bindings: list[dict[str, str]] = []
    for rel in _list_php_files(source_dir, "app/Listeners"):
        text = _read_text(source_dir / rel)
        m = re.search(r"function\s+handle\s*\(\s*([A-Z][A-Za-z0-9_\\|]+)\s+\$", text)
        if m:
            event_listener_bindings.append({"listener": rel, "event": m.group(1)})
    for rel in _list_php_files(source_dir, "app/Providers"):
        text = _strip_php_comments(_read_text(source_dir / rel))
        for em in re.finditer(r"Event::listen\s*\(\s*([A-Za-z0-9_\\]+::class)\s*,\s*([A-Za-z0-9_\\]+::class)", text):
            event_listener_bindings.append({"event": em.group(1), "listener": em.group(2)})
        listen_m = re.search(r"\$listen\s*=\s*\[", text)
        if listen_m:
            l_end = _find_matching_bracket(text, listen_m.end() - 1, "[", "]")
            l_block = text[listen_m.end() : l_end - 1]
            for ev_m in re.finditer(r"([A-Za-z0-9_\\]+::class)\s*=>\s*\[([^\]]*)\]", l_block, re.DOTALL):
                for lst_cls in re.findall(r"([A-Za-z0-9_\\]+::class)", ev_m.group(2)):
                    event_listener_bindings.append({"event": ev_m.group(1), "listener": lst_cls})

    job_details: list[dict[str, Any]] = []
    for rel in _list_php_files(source_dir, "app/Jobs"):
        text = _read_text(source_dir / rel)
        tries_m = re.search(r"\$tries\s*=\s*(\d+)", text)
        timeout_m = re.search(r"\$timeout\s*=\s*(\d+)", text)
        backoff_m = re.search(r"\$backoff\s*=\s*(\d+|\[[^\]]+\])", text)
        queue_m = re.search(r"\$queue\s*=\s*['\"]([^'\"]+)['\"]", text)
        job_details.append(
            {
                "file": rel,
                "queued": "ShouldQueue" in text,
                "tries": int(tries_m.group(1)) if tries_m else None,
                "timeout": int(timeout_m.group(1)) if timeout_m else None,
                "backoff": backoff_m.group(1) if backoff_m else None,
                "unique": "ShouldBeUnique" in text,
                "batchable": "Batchable" in text,
                "queue": queue_m.group(1) if queue_m else None,
            }
        )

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

    # 1. Polymorphic relations & morphMap
    morph_relations: list[dict[str, str]] = []
    for rel, meta in sorted(model_details.items()):
        text = _read_text(source_dir / rel)
        for kind in re.findall(r"->\s*(morphTo|morphMany|morphOne|morphToMany|morphedByMany)\s*\(", text):
            morph_relations.append({"model": rel, "relation": kind})

    morph_columns: list[dict[str, Any]] = []
    for tbl, tmeta in sorted(effective_schema.items()):
        cols = [c for c in (tmeta.get("columns") or {}) if c.endswith("_type")]
        if cols:
            morph_columns.append({"table": tbl, "columns": sorted(cols)})

    enforce_morph_map_files: list[str] = []
    morph_map_only_files: list[str] = []
    morph_map_aliases: dict[str, str] = {}
    for rel, text in php_trees:
        clean_t = _strip_php_comments(text)
        for kind_fn in ("enforceMorphMap", "morphMap"):
            for mm_m in re.finditer(rf"\b{kind_fn}\s*\(\s*\[", clean_t):
                arr_end = _find_matching_bracket(clean_t, mm_m.end() - 1, "[", "]")
                arr_block = clean_t[mm_m.end() : arr_end - 1]
                for k, v in re.findall(r"['\"]([a-zA-Z0-9_.-]+)['\"]\s*=>\s*([^,\n\]]+)", arr_block):
                    morph_map_aliases[k] = v.strip()
                if kind_fn == "enforceMorphMap" and rel not in enforce_morph_map_files:
                    enforce_morph_map_files.append(rel)
                elif kind_fn == "morphMap" and rel not in morph_map_only_files:
                    morph_map_only_files.append(rel)

    has_polymorphic_pkg = any(
        p in composer_req
        for p in ("spatie/laravel-permission", "spatie/laravel-medialibrary", "spatie/laravel-activitylog", "laravel/sanctum")
    )
    uses_php_fqcn_risk = bool((morph_relations or morph_columns or has_polymorphic_pkg) and not enforce_morph_map_files)

    # 2. Encrypted casts & Crypt payloads
    encrypted_fields: list[dict[str, str]] = []
    for rel, meta in sorted(model_details.items()):
        for field, cast_val in sorted((meta.get("casts") or {}).items()):
            if "encrypted" in cast_val.lower():
                encrypted_fields.append({"model": rel, "field": field, "cast": cast_val})

    crypt_call_files = sorted(
        rel for rel, text in php_trees if re.search(r"\bCrypt::(?:encrypt|decrypt)", text)
    )

    # 3. Password hashes (comment-stripped!), Sanctum/Passport & Signed URLs
    hash_hints: set[str] = set()
    signed_url_files: list[str] = []
    for rel, text in php_trees:
        clean_t = _strip_php_comments(text)
        if "bcrypt" in clean_t.lower() or "Hash::make" in clean_t or "Hash::check" in clean_t:
            hash_hints.add("bcrypt ($2y$)")
        if "argon2id" in clean_t.lower():
            hash_hints.add("argon2id")
        if re.search(r"\bargon2?i?\b", clean_t, re.IGNORECASE) and "argon2id" not in clean_t.lower():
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
        tbl for tbl, tmeta in effective_schema.items() if "deleted_at" in (tmeta.get("columns") or {})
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
    """Audit config/*.php, bootstrap/app.php, RateLimiters, frontend stack, seeders, lang/, and raw SQL/DB objects."""
    composer_req = (packages.get("composer") or {}).get("require") or {}
    npm_deps = (packages.get("npm") or {}).get("dependencies") or {}
    env_vals = env_meta or {}

    app_cfg_text = _read_text(source_dir / "config" / "app.php") if (source_dir / "config" / "app.php").is_file() else ""
    auth_text = _read_text(source_dir / "config" / "auth.php") if (source_dir / "config" / "auth.php").is_file() else ""
    queue_text = _read_text(source_dir / "config" / "queue.php") if (source_dir / "config" / "queue.php").is_file() else ""
    cors_text = _read_text(source_dir / "config" / "cors.php") if (source_dir / "config" / "cors.php").is_file() else ""
    sanctum_text = _read_text(source_dir / "config" / "sanctum.php") if (source_dir / "config" / "sanctum.php").is_file() else ""
    session_text = _read_text(source_dir / "config" / "session.php") if (source_dir / "config" / "session.php").is_file() else ""
    services_text = _read_text(source_dir / "config" / "services.php") if (source_dir / "config" / "services.php").is_file() else ""

    services_configured = _extract_top_level_return_keys(services_text) if services_text else []

    kernel_file = source_dir / "app" / "Http" / "Kernel.php"
    kernel_text = _read_text(kernel_file) if kernel_file.is_file() else ""
    kernel_aliases: dict[str, str] = {}
    for alias_prop in ("routeMiddleware", "middlewareAliases"):
        am = re.search(rf"\${alias_prop}\s*=\s*\[", kernel_text)
        if am:
            a_end = _find_matching_bracket(kernel_text, am.end() - 1, "[", "]")
            for k, v in re.findall(r"['\"]([^'\"]+)['\"]\s*=>\s*([^,\n\]]+)", kernel_text[am.end() : a_end - 1]):
                kernel_aliases[k] = v.strip()

    bootstrap_app = source_dir / "bootstrap" / "app.php"
    bootstrap_text = _read_text(bootstrap_app) if bootstrap_app.is_file() else ""
    for b_am in re.finditer(r"\$middleware->alias\s*\(\s*\[", bootstrap_text):
        ba_end = _find_matching_bracket(bootstrap_text, b_am.end() - 1, "[", "]")
        for k, v in re.findall(r"['\"]([^'\"]+)['\"]\s*=>\s*([^,\n\]]+)", bootstrap_text[b_am.end() : ba_end - 1]):
            kernel_aliases[k] = v.strip()

    clean_cors = _strip_php_comments(cors_text)
    def _extract_cors_list(key_name: str) -> list[str]:
        cm = re.search(rf"['\"]{re.escape(key_name)}['\"]\s*=>\s*\[", clean_cors)
        if cm:
            c_end = _find_matching_bracket(clean_cors, cm.end() - 1, "[", "]")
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

    json_without_wrapping = False
    policy_mappings: dict[str, str] = {}
    default_string_len: int | None = None
    for p_rel in _list_php_files(source_dir, "app/Providers"):
        p_txt = _strip_php_comments(_read_text(source_dir / p_rel))
        if "withoutWrapping" in p_txt:
            json_without_wrapping = True
        for gp_m in re.finditer(r"Gate::policy\s*\(\s*([A-Za-z0-9_\\]+)::class\s*,\s*([A-Za-z0-9_\\]+)::class\s*\)", p_txt):
            policy_mappings[gp_m.group(1).split("\\")[-1]] = gp_m.group(2).split("\\")[-1]
        pol_m = re.search(r"\$policies\s*=\s*\[", p_txt)
        if pol_m:
            pe = _find_matching_bracket(p_txt, pol_m.end() - 1, "[", "]")
            for mp, pp in re.findall(r"([A-Za-z0-9_\\]+)::class\s*=>\s*([A-Za-z0-9_\\]+)::class", p_txt[pol_m.end() : pe - 1]):
                policy_mappings[mp.split("\\")[-1]] = pp.split("\\")[-1]
        sl_m = re.search(r"Schema::defaultStringLength\s*\(\s*(\d+)\s*\)", p_txt)
        if sl_m:
            default_string_len = int(sl_m.group(1))
    for m_rel in _list_php_files(source_dir, "app/Models"):
        m_txt = _read_text(source_dir / m_rel)
        up_m = re.search(r"#\[UsePolicy\s*\(\s*([A-Za-z0-9_\\]+)::class\s*\)\]", m_txt)
        if up_m:
            policy_mappings[Path(m_rel).stem] = up_m.group(1).split("\\")[-1]

    sanctum_clean = _strip_php_comments(sanctum_text) if sanctum_text else ""
    config_policies = {
        "auth_guards": _extract_array_keys(auth_text, "guards"),
        "queue_connections": _extract_array_keys(queue_text, "connections"),
        "cors_configured": bool(cors_policy["configured"]),
        "cors_supports_credentials": cors_supports_creds,
        "cors_policy": cors_policy,
        "sanctum_stateful_configured": bool(re.search(r"['\"]stateful['\"]\s*=>", sanctum_clean)),
        "session_configured": bool(session_text),
        "external_services": services_configured,
        "http_kernel_present": bool(kernel_text),
        "middleware_aliases": kernel_aliases,
        "app_timezone": app_tz or env_vals.get("APP_TIMEZONE") or "UTC",
        "app_locale": app_loc or env_vals.get("APP_LOCALE") or "en",
        "app_fallback_locale": app_fb_loc or env_vals.get("APP_FALLBACK_LOCALE") or "en",
        "json_without_wrapping": json_without_wrapping,
        "policy_mappings": policy_mappings,
        "default_string_length": default_string_len,
    }

    # 2. Bootstrap & Rate Limiters & Exceptions
    handler_file = source_dir / "app" / "Exceptions" / "Handler.php"
    handler_text = _strip_php_comments(_read_text(handler_file)) if handler_file.is_file() else ""
    custom_exc_files = [r for r in _list_php_files(source_dir, "app/Exceptions") if not r.endswith("/Handler.php")]
    has_custom_exception_handler = bool(
        "withExceptions(" in _strip_php_comments(bootstrap_text)
        or (source_dir / "app" / "Exceptions" / "Handler.php").is_file()
        or custom_exc_files
    )
    php_trees = _scan_php_trees(source_dir, ("app", "routes", "bootstrap"))
    rate_limiters: list[dict[str, str]] = []
    for rel, text in php_trees:
        for rl_name in re.findall(r"RateLimiter::for\s*\(\s*['\"]([^'\"]+)['\"]", text):
            rate_limiters.append({"name": rl_name, "file": rel})

    # 3. Frontend stack (Inertia + SSR, Livewire/Volt, Vite, Mix, Blade)
    inertia_files = sorted(
        rel for rel, text in php_trees if "Inertia::render" in text or "inertia(" in text or "HandleInertiaRequests" in text
    )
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
    uses_livewire = "livewire/livewire" in composer_req or bool(livewire_php) or bool(livewire_blade)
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

    frontend_stack = {
        "primary_stack": primary_stack,
        "uses_inertia": uses_inertia,
        "inertia_files": inertia_files,
        "inertia_ssr": inertia_ssr,
        "uses_livewire": uses_livewire,
        "livewire_components": sorted(set(livewire_php)),
        "livewire_blade_refs": sorted(set(livewire_blade)),
        "uses_vite": vite_config or vite_manifest,
        "has_vite_manifest": vite_manifest,
        "uses_mix": mix_configured,
        "blade_view_count": len(blade_views),
        "blade_features": blade_features,
    }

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
    if lang_dir.is_dir():
        for entry in sorted(lang_dir.iterdir()):
            if entry.is_dir() and entry.name != "vendor":
                locales.append(entry.name)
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
        "has_custom_exception_handler": has_custom_exception_handler,
        "rate_limiters": rate_limiters,
        "frontend_stack": frontend_stack,
        "seeder_details": seeder_details,
        "localization": {"locales": sorted(set(locales))},
        "raw_sql_and_db_objects": raw_sql_findings,
    }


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
        if any(col in (tmeta.get("columns") or {}) for col in ("tenant_id", "organization_id", "workspace_id"))
    )
    tenancy_detected = bool(tenancy_packages or tenancy_files or tenant_scoped_tables)

    return {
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
    """Split PHP block statements by ';' outside single/double quotes and comments."""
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
            if block.startswith("//", i) or ch == "#":
                nl = block.find("\n", i)
                i = n if nl == -1 else nl + 1
                continue
            if block.startswith("/*", i):
                end = block.find("*/", i + 2)
                i = n if end == -1 else end + 2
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
    if snake.endswith("y") and len(snake) > 1 and snake[-2] not in "aeiou":
        return snake[:-1] + "ies"
    if snake.endswith(("s", "x", "z", "ch", "sh")):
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


def _parse_blueprint_operations(
    block: str,
    *,
    default_str_len: int | None = None,
    allow_unsigned: bool = True,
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

        if m := re.search(r"\$table->id\s*\(\s*(?:['\"]([^'\"]+)['\"])?\s*\)", stmt):
            ops.append({"op": "add_column", "name": m.group(1) or "id", "type": "BIGINT", "pk": True, "notnull": True})
            continue
        if m := re.search(r"\$table->(bigIncrements|increments|mediumIncrements|smallIncrements|tinyIncrements)\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", stmt):
            inc_kind, inc_col = m.groups()
            inc_type = (
                f"BIGINT{u_sfx}"
                if inc_kind == "bigIncrements"
                else (f"SMALLINT{u_sfx}" if inc_kind in ("smallIncrements", "tinyIncrements") else f"INTEGER{u_sfx}")
            )
            ops.append({"op": "add_column", "name": inc_col, "type": inc_type, "pk": True, "notnull": True})
            continue
        if re.search(r"\$table->(?:timestamps(?:Tz)?|nullableTimestamps|datetimes)\s*\(", stmt):
            ops.append({"op": "add_column", "name": "created_at", "type": "TIMESTAMP", "notnull": False})
            ops.append({"op": "add_column", "name": "updated_at", "type": "TIMESTAMP", "notnull": False})
            continue
        if re.search(r"\$table->dropTimestamps(?:Tz)?\s*\(", stmt):
            ops.append({"op": "drop_column", "name": "created_at"})
            ops.append({"op": "drop_column", "name": "updated_at"})
            continue
        if m := re.search(r"\$table->softDeletes(?:Tz)?\s*\(\s*(?:['\"]([^'\"]+)['\"])?\s*\)", stmt):
            ops.append({"op": "add_column", "name": m.group(1) or "deleted_at", "type": "TIMESTAMP", "notnull": False})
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
            id_type = "UUID" if id_kind == "Uuid" else ("CHAR(26)" if id_kind == "Ulid" else "BIGINT")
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
                ref_m = re.search(r"->constrained\s*\(\s*(?:['\"]([^'\"]+)['\"])?\s*\)", stmt)
                inferred_tbl = (ref_m.group(1) if ref_m and ref_m.group(1) else None) or _pluralize_table(
                    col_n[:-3] if col_n.endswith("_id") else snake
                )
                on_del, on_upd = _parse_fk_actions(stmt)
                ops.append({"op": "add_fk", "from": col_n, "to": "id", "table": inferred_tbl, "on_delete": on_del, "on_update": on_upd})
            continue
        if m := re.search(r"\$table->dropConstrainedForeignId(?:For)?\s*\(\s*(?:['\"]([^'\"]+)['\"]|([A-Za-z0-9_\\]+)::class)\s*\)", stmt):
            col_n = m.group(1) or (re.sub(r"(?<!^)(?=[A-Z])", "_", m.group(2).split("\\")[-1]).lower() + "_id")
            ops.append({"op": "drop_fk", "targets": [col_n]})
            ops.append({"op": "drop_column", "name": col_n})
            continue
        if m := re.search(r"\$table->dropColumn\s*\(", stmt):
            d_end = _find_matching_bracket(stmt, m.end() - 1, "(", ")")
            cols = re.findall(r"['\"]([^'\"]+)['\"]", stmt[m.end() : d_end - 1])
            for col in cols:
                ops.append({"op": "drop_column", "name": col})
            continue
        if m := re.search(r"\$table->renameColumn\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", stmt):
            ops.append({"op": "rename_column", "from": m.group(1), "to": m.group(2)})
            continue
        if m := re.search(r"\$table->dropForeign\s*\(\s*(\[[^\]]+\]|['\"][^'\"]+['\"])\s*\)", stmt):
            cols_or_name = re.findall(r"['\"]([^'\"]+)['\"]", m.group(1))
            ops.append({"op": "drop_fk", "targets": cols_or_name})
            continue
        if m := re.search(r"\$table->(dropIndex|dropUnique|dropPrimary|dropFullText|dropSpatialIndex)\s*\(\s*(\[[^\]]+\]|['\"][^'\"]+['\"])\s*\)", stmt):
            cols_or_name = re.findall(r"['\"]([^'\"]+)['\"]", m.group(2))
            ops.append({"op": "drop_index", "kind": m.group(1), "targets": cols_or_name})
            continue
        if m := re.search(r"\$table->renameIndex\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", stmt):
            ops.append({"op": "rename_index", "from": m.group(1), "to": m.group(2)})
            continue
        if m := re.search(
            r"\$table->(index|unique|primary|fullText|spatialIndex)\s*\(\s*(\[[^\]]+\]|['\"][^'\"]+['\"])(?:\s*,\s*['\"]([^'\"]+)['\"])?",
            stmt,
        ):
            cols = re.findall(r"['\"]([^'\"]+)['\"]", m.group(2))
            idx_op: dict[str, Any] = {"op": "add_index", "kind": m.group(1).lower(), "columns": cols}
            if m.group(3):
                idx_op["name"] = m.group(3)
            ops.append(idx_op)
            continue
        if m := re.search(
            r"\$table->foreign\s*\(\s*(\[[^\]]+\]|['\"][^'\"]+['\"])(?:\s*,\s*['\"]([^'\"]+)['\"])?\s*\)->references\s*\(\s*(\[[^\]]+\]|['\"][^'\"]+['\"])\s*\)->on\s*\(\s*['\"]([^'\"]+)['\"]\s*\)",
            stmt,
        ):
            from_cols = re.findall(r"['\"]([^'\"]+)['\"]", m.group(1))
            fk_name = m.group(2)
            to_cols = re.findall(r"['\"]([^'\"]+)['\"]", m.group(3))
            on_del, on_upd = _parse_fk_actions(stmt)
            fk_rec: dict[str, Any] = {
                "op": "add_fk",
                "columns": from_cols,
                "references": to_cols,
                "from": from_cols[0] if len(from_cols) == 1 else "",
                "to": to_cols[0] if len(to_cols) == 1 else "",
                "table": m.group(4),
                "on_delete": on_del,
                "on_update": on_upd,
                "deferrable": "->deferrable(" in stmt,
            }
            if fk_name:
                fk_rec["name"] = fk_name
            ops.append(fk_rec)
            continue

        col_head_m = re.search(
            r"\$table->(foreignId|foreignUuid|foreignUlid|uuid|ulid|string|char|text|tinyText|mediumText|longText|integer|bigInteger|mediumInteger|unsignedBigInteger|unsignedInteger|unsignedMediumInteger|unsignedSmallInteger|unsignedTinyInteger|smallInteger|tinyInteger|decimal|unsignedDecimal|float|double|boolean|json|jsonb|dateTimeTz|dateTime|date|timestampTz|timestamp|time|year|ipAddress|macAddress|binary|enum|set|geometry|point|geography|vector)\s*\(",
            stmt,
        )
        if col_head_m:
            lar_type = col_head_m.group(1)
            p_open = col_head_m.end() - 1
            p_end = _find_matching_bracket(stmt, p_open, "(", ")")
            call_args = stmt[p_open + 1 : p_end - 1].strip()
            arg_m = re.match(r"['\"]([^'\"]+)['\"](?:\s*,\s*(.+))?$", call_args, re.DOTALL)
            if not arg_m:
                continue
            col_name = arg_m.group(1)
            extra = arg_m.group(2).strip() if arg_m.group(2) else None
            null_m = re.search(r"->nullable\s*\(\s*(true|false)?\s*\)", stmt, re.IGNORECASE)
            notnull = not (null_m and (null_m.group(1) is None or null_m.group(1).lower() == "true"))
            is_unsigned = allow_unsigned and (lar_type.startswith("unsigned") or "->unsigned()" in stmt)
            enum_vals = re.findall(r"['\"]([^'\"]+)['\"]", extra) if (lar_type in ("enum", "set") and extra) else []
            enum_sql = ("SET(" if lar_type == "set" else "ENUM(") + ",".join(f"'{v}'" for v in enum_vals) + ")" if enum_vals else f"VARCHAR({str_len_default})"

            # Support PHP 8 named args like `length: 32` or `total: 10, places: 2`
            len_arg = None
            if extra:
                nm_len = re.search(r"(?:length\s*:\s*)?(\d+)", extra)
                if nm_len:
                    len_arg = nm_len.group(1)
            dec_spec = "8,2"
            if lar_type in ("decimal", "unsignedDecimal") and extra:
                nums = re.findall(r"(?:total\s*:\s*|places\s*:\s*)?(\d+)", extra)
                if len(nums) >= 2:
                    dec_spec = f"{nums[0]},{nums[1]}"
                elif len(nums) == 1:
                    dec_spec = f"{nums[0]},2"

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
                "dateTime": "TIMESTAMP",
                "dateTimeTz": "TIMESTAMP",
                "timestamp": "TIMESTAMP",
                "timestampTz": "TIMESTAMP",
                "time": "TIME",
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
                ref_m = re.search(r"->constrained\s*\(\s*(?:['\"]([^'\"]+)['\"])?\s*\)", stmt)
                inferred_tbl = (ref_m.group(1) if ref_m and ref_m.group(1) else None) or _pluralize_table(
                    col_name[:-3] if col_name.endswith("_id") else col_name
                )
                on_del, on_upd = _parse_fk_actions(stmt)
                ops.append({"op": "add_fk", "from": col_name, "to": "id", "table": inferred_tbl, "on_delete": on_del, "on_update": on_upd})
    return ops


def parse_migration_timeline(
    source_dir: Path,
    migrations: list[str],
    initial_schema: dict[str, Any] | None = None,
    *,
    default_str_len: int | None = None,
    allow_unsigned: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse PHP migrations chronologically (optionally seeded from schema/*.sql dumps) into history and effective schema."""
    timeline: list[dict[str, Any]] = []
    effective_schema: dict[str, Any] = {
        tbl: {
            "columns": dict(meta.get("columns") or {}),
            "primary_key": list(meta.get("primary_key") or []),
            "foreign_keys": list(meta.get("foreign_keys") or []),
            "indexes": list(meta.get("indexes") or []),
            "checks": list(meta.get("checks") or []),
        }
        for tbl, meta in (initial_schema or {}).items()
        if isinstance(meta, dict)
    }

    schema_stmt_re = re.compile(
        r"(?:Schema|\$schema)::(?:connection\s*\(\s*['\"][^'\"]+['\"]\s*\)\s*->\s*)?(create|table|dropIfExists|drop|rename)\s*\(\s*['\"]([^'\"]+)['\"](?:\s*,\s*(?:['\"]([^'\"]+)['\"]|function\s*\([^)]*\)[^{]*\{))?",
        re.IGNORECASE,
    )
    alter_check_re = re.compile(
        r'ALTER\s+TABLE\s+[`"]?([A-Za-z0-9_]+)[`"]?\s+ADD\s+CONSTRAINT\s+[`"]?([A-Za-z0-9_]+)[`"]?\s+CHECK\s*\(',
        re.IGNORECASE,
    )

    ordered_migs = sorted(migrations, key=lambda r: (Path(r).stem, r))
    for rel in ordered_migs:
        text = _read_text(source_dir / rel)
        up_body = _extract_up_body(text)
        mig_id = Path(rel).stem
        ts_m = re.match(r"^(\d{4}_\d{2}_\d{2}_\d+)_(.+)$", mig_id)
        mig_ops: list[dict[str, Any]] = []

        pos = 0
        while True:
            m = schema_stmt_re.search(up_body, pos)
            if not m:
                break
            action, tbl, rename_to = m.group(1).lower(), m.group(2), m.group(3)
            pos = m.end()

            if action in ("dropifexists", "drop"):
                effective_schema.pop(tbl, None)
                mig_ops.append({"action": "drop_table", "table": tbl})
                continue
            if action == "rename" and rename_to:
                if tbl in effective_schema:
                    effective_schema[rename_to] = effective_schema.pop(tbl)
                mig_ops.append({"action": "rename_table", "from": tbl, "to": rename_to})
                continue

            i = _find_matching_bracket(up_body, m.end() - 1, "{", "}")
            closure_body = up_body[m.end() : i - 1]
            pos = i
            bp_ops = _parse_blueprint_operations(
                closure_body, default_str_len=default_str_len, allow_unsigned=allow_unsigned
            )
            mig_ops.append({"action": action, "table": tbl, "operations": bp_ops})

            tbl_state = effective_schema.setdefault(
                tbl, {"columns": {}, "primary_key": [], "foreign_keys": [], "indexes": [], "checks": []}
            )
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
                    if op["from"] in tbl_state["columns"]:
                        tbl_state["columns"][op["to"]] = tbl_state["columns"].pop(op["from"])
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
                        fk["references"] = list(op.get("references") or [])
                    if op.get("from"):
                        fk["from"] = op["from"]
                    if op.get("to"):
                        fk["to"] = op["to"]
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
                            "columns": op["columns"],
                            "name": op.get("name") or f"{tbl}_{idx_cols}_{op['kind']}",
                        }
                        if idx_entry not in tbl_state["indexes"]:
                            tbl_state["indexes"].append(idx_entry)

        for cm in alter_check_re.finditer(up_body):
            c_tbl, c_name = cm.groups()
            c_end = _find_matching_bracket(up_body, cm.end() - 1, "(", ")")
            c_cond = up_body[cm.end() : c_end - 1]
            tbl_state = effective_schema.setdefault(
                c_tbl, {"columns": {}, "primary_key": [], "foreign_keys": [], "indexes": [], "checks": []}
            )
            chk_rec = {"name": c_name.strip(), "condition": re.sub(r"\s+", " ", c_cond.strip())}
            if chk_rec not in tbl_state["checks"]:
                tbl_state["checks"].append(chk_rec)

        timeline.append(
            {
                "file": rel,
                "migration_id": mig_id,
                "timestamp_prefix": ts_m.group(1) if ts_m else None,
                "actions": mig_ops,
            }
        )

    return timeline, effective_schema


def inspect_database(source_dir: Path) -> dict[str, Any]:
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
    created_tables: list[str] = []
    altered_tables: list[str] = []
    for mig in migrations:
        up_txt = _extract_up_body(_read_text(source_dir / mig))
        created_tables.extend(SCHEMA_CREATE_RE.findall(up_txt))
        altered_tables.extend(SCHEMA_TABLE_RE.findall(up_txt))

    default_str_len = None
    for p_rel in _list_php_files(source_dir, "app/Providers"):
        sl_m = re.search(r"Schema::defaultStringLength\s*\(\s*(\d+)\s*\)", _read_text(source_dir / p_rel))
        if sl_m:
            default_str_len = int(sl_m.group(1))

    schema_dir = source_dir / "database" / "schema"
    schema_dumps = (
        sorted(p.relative_to(source_dir).as_posix() for p in schema_dir.glob("*.sql") if p.is_file())
        if schema_dir.is_dir()
        else []
    )
    dump_seed_schema: dict[str, Any] = {}
    if schema_dumps and parse_sql_ddl_schema is not None:
        conn_hint = str(db_meta.get("DB_CONNECTION") or "").lower()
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
                    if tbl_k.startswith("__"):
                        continue
                    dump_seed_schema[tbl_k] = tbl_v
                created_tables.extend(k for k in parsed_dump.keys() if not k.startswith("__"))

    db_conn = str(db_meta.get("DB_CONNECTION") or "").strip().lower()
    migration_history, effective_schema = parse_migration_timeline(
        source_dir,
        migrations,
        initial_schema=dump_seed_schema,
        default_str_len=default_str_len,
        allow_unsigned=db_conn not in ("pgsql", "postgres", "postgresql"),
    )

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
        "migration_count": len(migrations),
        "migrations": migrations,
        "migration_history": migration_history,
        "schema_dumps": schema_dumps,
        "schema_dump_tables": sorted(dump_seed_schema.keys()),
        "effective_schema": effective_schema,
        "created_tables": sorted(set(created_tables)),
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
        if txt.startswith("//", i) or ch == "#":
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
    controller_info = inspect_controller_actions(src)
    static_routes = inspect_routes_static(src, controller_actions=controller_info.get("controllers") or {})
    runtime_info = inspect_runtime_artisan(src, run_artisan=run_artisan)
    if run_artisan and isinstance(runtime_info.get("routes"), list):
        routes, route_source = inspect_routes(
            src, run_artisan=True, controller_actions=controller_info.get("controllers") or {}
        )
    else:
        routes, route_source = static_routes, "static"
    database = inspect_database(src)
    request_rules, policy_abilities, model_details, request_metadata = inspect_requests_and_policies(src)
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

    feature_tests = _list_php_files(src, "tests/Feature")
    unit_tests = _list_php_files(src, "tests/Unit")
    tests_info: dict[str, Any] = {
        "feature": feature_tests,
        "unit": unit_tests,
        "cases": test_cases,
    }

    inventory: dict[str, Any] = {
        "source_path": str(src),
        "app_name": src.name,
        "route_discovery_mode": route_source,
        "routes": routes,
        "controllers": _list_php_files(src, "app/Http/Controllers"),
        "controller_actions": controller_info.get("controllers") or {},
        "requests": _list_php_files(src, "app/Http/Requests"),
        "request_rules": request_rules,
        "request_metadata": request_metadata,
        "resources": [r["file"] for r in resource_details],
        "resource_details": resource_details,
        "middleware": _list_php_files(src, "app/Http/Middleware"),
        "models": sorted(model_details.keys()),
        "model_details": model_details,
        "policies": _list_php_files(src, "app/Policies"),
        "policy_abilities": policy_abilities,
        "roles_permissions": roles_permissions,
        "webhooks": webhooks,
        "services": _list_php_files(src, "app/Services"),
        "actions": _list_php_files(src, "app/Actions"),
        "jobs": _list_php_files(src, "app/Jobs"),
        "job_details": async_and_infra["job_details"],
        "events": _list_php_files(src, "app/Events"),
        "listeners": _list_php_files(src, "app/Listeners"),
        "observers": async_and_infra["observers"],
        "event_listener_bindings": async_and_infra["event_listener_bindings"],
        "mail": _list_php_files(src, "app/Mail"),
        "mail_details": mail_details,
        "notifications": _list_php_files(src, "app/Notifications"),
        "notification_details": notification_details,
        "blade_views": blade_views,
        "commands": _list_php_files(src, "app/Console/Commands"),
        "command_details": command_details,
        "schedules": schedules,
        "broadcast_channels": async_and_infra["broadcast_channels"],
        "storage_disks": async_and_infra["storage_disks"],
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
