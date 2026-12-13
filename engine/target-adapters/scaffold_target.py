#!/usr/bin/env python3
"""M38 Native Laravel Go / Laravel Rust Code & Migration Generator driven by Audit Artifacts."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


FRAMEWORK_MANAGED_TABLES = {
    "users",
    "password_reset_tokens",
    "sessions",
    "cache",
    "cache_locks",
    "jobs",
    "job_batches",
    "failed_jobs",
    "migrations",
}

FRAMEWORK_DEFAULT_COLUMNS: dict[str, set[str]] = {
    "users": {"id", "name", "email", "email_verified_at", "password", "remember_token", "created_at", "updated_at"},
    "password_reset_tokens": {"email", "token", "created_at"},
    "sessions": {"id", "user_id", "ip_address", "user_agent", "payload", "last_activity"},
    "cache": {"key", "value", "expiration"},
    "cache_locks": {"key", "owner", "expiration"},
    "jobs": {"id", "queue", "payload", "attempts", "reserved_at", "available_at", "created_at"},
    "job_batches": {"id", "name", "total_jobs", "pending_jobs", "failed_jobs", "failed_job_ids", "options", "cancelled_at", "created_at", "finished_at"},
    "failed_jobs": {"id", "uuid", "connection", "queue", "payload", "exception", "failed_at"},
    "migrations": {"id", "migration", "batch"},
}


_GO_INITIALISMS = {"id": "ID", "uuid": "UUID", "ulid": "ULID", "url": "URL", "ip": "IP"}


def _pascal_case(name: str) -> str:
    parts = [p for p in re.split(r"[^a-zA-Z0-9]+", name) if p]
    return "".join(_GO_INITIALISMS.get(p.lower(), p[:1].upper() + p[1:]) for p in parts) or "Item"


def _singular(tbl: str) -> str:
    low = tbl.lower()
    if low.endswith("ies") and len(low) > 3:
        return low[:-3] + "y"
    if low.endswith("ses") and len(low) > 3:
        return low[:-2]
    if low.endswith("s") and not low.endswith("ss") and len(low) > 1:
        return low[:-1]
    return low


def _read_go_module_name(target_dir: Path) -> str:
    gomod = target_dir / "go.mod"
    if gomod.is_file():
        for line in gomod.read_text(encoding="utf-8", errors="replace").splitlines():
            line_s = line.strip()
            if line_s.startswith("module "):
                return line_s.split(None, 1)[1].strip()
    return "app"


def _parse_decimal_params(col_type: str) -> tuple[int, int]:
    m = re.search(r"\((\d+)\s*,\s*(\d+)\)", col_type)
    if m:
        return int(m.group(1)), int(m.group(2))
    return 10, 2


def _parse_varchar_length(col_type: str) -> int | None:
    m = re.search(r"\b(?:VARCHAR|CHAR)\s*\(\s*(\d+)\s*\)", col_type.upper())
    if m:
        n = int(m.group(1))
        if n != 255:
            return n
    return None


def _extract_indexes(meta: dict[str, Any]) -> list[dict[str, Any]]:
    """M53/M55: Normalize all single-column, composite, unique, partial, and expression indexes."""
    out: list[dict[str, Any]] = []
    for raw in meta.get("indexes") or []:
        if not isinstance(raw, dict):
            continue
        cols = [str(c) for c in (raw.get("columns") or []) if c]
        exprs = [str(e) for e in (raw.get("expressions") or ([raw["expression"]] if raw.get("expression") else [])) if e]
        kind = str(raw.get("kind") or ("unique" if raw.get("unique") else "index")).lower()
        is_unique = bool(raw.get("unique") or kind == "unique")
        if is_unique and kind not in ("primary", "unique"):
            kind = "unique"
        if not cols and not exprs:
            continue
        out.append(
            {
                "name": str(raw.get("name") or "").strip(),
                "columns": cols,
                "expressions": exprs,
                "unique": is_unique,
                "kind": kind,
                "where": str(raw.get("where") or raw.get("predicate") or "").strip(),
                "include": [str(c) for c in (raw.get("include") or []) if c],
                "orders": [str(o).upper() for o in (raw.get("orders") or []) if o],
                "algorithm": str(raw.get("algorithm") or raw.get("method") or "").strip(),
                "deferrable": bool(raw.get("deferrable", False)),
            }
        )
    return out


def _extract_unique_cols(meta: dict[str, Any]) -> set[str]:
    """Single-column unconstrained unique columns eligible for column-level .Unique()."""
    cols: set[str] = set()
    for idx_m in _extract_indexes(meta):
        if (
            idx_m["unique"]
            and len(idx_m["columns"]) == 1
            and not idx_m["where"]
            and not idx_m["expressions"]
            and not idx_m["include"]
            and not idx_m["deferrable"]
        ):
            cols.add(idx_m["columns"][0])
    return cols


def _normalize_foreign_keys(meta: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for fk in meta.get("foreign_keys") or []:
        if not isinstance(fk, dict):
            continue
        cols = [str(c) for c in (fk.get("columns") or ([fk["from"]] if fk.get("from") else [])) if c]
        ref_cols = [str(c) for c in (fk.get("references") or fk.get("to_columns") or ([fk["to"]] if fk.get("to") else [])) if c]
        ref_tbl = str(fk.get("table") or "").strip()
        if not cols or not ref_tbl:
            continue
        # M64: Never guess ["id"] when referenced columns are missing or mismatched in arity.
        incomplete = (not ref_cols) or (len(ref_cols) != len(cols))
        out.append(
            {
                "name": str(fk.get("name") or "").strip(),
                "columns": cols,
                "table": ref_tbl,
                "references": ref_cols,
                "on_delete": str(fk.get("on_delete") or "").strip().lower(),
                "on_update": str(fk.get("on_update") or "").strip().lower(),
                "deferrable": bool(fk.get("deferrable", False)),
                "validated": bool(fk.get("validated", True)) and not incomplete,
                "incomplete": incomplete,
                "status": "unsupported" if incomplete else "verified",
            }
        )
    return out


def _topological_table_order(tables: dict[str, dict[str, Any]]) -> list[str]:
    """Sort tables so referenced parent tables precede child tables where acyclic."""
    names = list(tables.keys())
    deps: dict[str, set[str]] = {t: set() for t in names}
    for t, meta in tables.items():
        for fk in _normalize_foreign_keys(meta):
            if fk.get("incomplete"):
                continue
            ref = fk["table"]
            if ref in tables and ref != t:
                deps[t].add(ref)
    ordered: list[str] = []
    remaining = set(names)
    while remaining:
        ready = [n for n in names if n in remaining and not (deps[n] & remaining)]
        if not ready:
            # Break cycle deterministically using remaining order; cyclic FKs move to deferred Alter migration
            nxt = next(n for n in names if n in remaining)
            ordered.append(nxt)
            remaining.remove(nxt)
        else:
            for n in ready:
                ordered.append(n)
                remaining.remove(n)
    return ordered


def _parse_enum_values(col_type: str) -> list[str]:
    m = re.match(r"^\s*ENUM\s*\((.*)\)\s*$", col_type, flags=re.IGNORECASE)
    if not m:
        return []
    return [v.strip().strip("'\"") for v in m.group(1).split(",") if v.strip()]


def _classify_default(dflt: Any, col_type: str) -> tuple[str, str]:
    """M53/M55: Classify default as ('none'|'raw_sql'|'use_current'|'int'|'float'|'bool'|'string', value)."""
    if dflt is None:
        return "none", ""
    raw = str(dflt).strip()
    if raw == "" or raw.upper() == "NULL":
        return "none", ""
    low = raw.lower()
    t_up = col_type.upper()
    if low in ("current_timestamp", "current_timestamp()", "now()", "current_date", "current_time"):
        if "TIMESTAMP" in t_up or "DATETIME" in t_up or "DATE" in t_up or "TIME" in t_up:
            return ("use_current", raw) if low in ("current_timestamp", "current_timestamp()") else ("raw_sql", raw)
        return "raw_sql", raw
    # Function calls or parenthesized SQL expressions (e.g. gen_random_uuid(), nextval('seq'), (uuid_generate_v4()))
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*\(.*\)$", raw) or (raw.startswith("(") and raw.endswith(")")):
        return "raw_sql", raw
    if "BOOL" in t_up or t_up.startswith("TINYINT(1)"):
        stripped = raw.strip("'\"").lower()
        if stripped in ("true", "1"):
            return "bool", "true"
        if stripped in ("false", "0"):
            return "bool", "false"
    stripped = raw.strip("'\"")
    if ("INT" in t_up or "SERIAL" in t_up) and re.fullmatch(r"-?\d+", stripped):
        return "int", stripped
    if ("FLOAT" in t_up or "DOUBLE" in t_up or "DECIMAL" in t_up or "NUMERIC" in t_up) and re.fullmatch(r"-?\d+(?:\.\d+)?", stripped):
        return "float", stripped
    if raw.startswith("'") and raw.endswith("'") and len(raw) >= 2:
        unescaped = raw[1:-1].replace("''", "'")
        return "string", unescaped
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        return "string", raw[1:-1]
    return "string", raw


def _go_escape(text: str) -> str:
    return json.dumps(text)


def _col_kind_flags(col_name: str, col_meta: dict[str, Any]) -> str:
    t = str(col_meta.get("type") or "VARCHAR").upper().strip()
    if t.endswith("[]") or "ARRAY" in t:
        if "INT" in t:
            return "array_int"
        return "array_str"
    if "UUID" in t:
        return "uuid"
    if "ULID" in t:
        return "ulid"
    if "JSONB" in t:
        return "jsonb"
    if "JSON" in t:
        return "json"
    if "DECIMAL" in t or "NUMERIC" in t:
        return "decimal"
    if "DOUBLE" in t or "FLOAT8" in t or "REAL" in t or "FLOAT" in t:
        return "float"
    if t.startswith("TINYINT(1)") or "BOOL" in t:
        return "bool"
    if "UNSIGNED" in t and ("BIGINT" in t or "INT8" in t or "INT" in t):
        return "uint"
    if t.split("(")[0].strip() in ("BIGSERIAL", "BIGINT", "INT8", "SERIAL", "INTEGER", "INT", "INT4", "SMALLINT", "MEDIUMINT", "TINYINT"):
        return "int"
    if "BYTEA" in t or "BLOB" in t or "BINARY" in t or "VARBINARY" in t:
        return "binary"
    if "GEOMETRY" in t or "GEOGRAPHY" in t:
        return "spatial"
    if t.startswith("ENUM"):
        return "enum"
    if "TIMESTAMPTZ" in t or "TIMESTAMP" in t or "DATETIME" in t or t.split("(")[0].strip() in ("DATE", "TIME", "TIMETZ") or col_name in ("created_at", "updated_at", "deleted_at"):
        return "time"
    return "string"


def _col_go_type(col_name: str, col_meta: dict[str, Any], is_pk: bool, *, force_nullable: bool = False) -> tuple[str, set[str]]:
    """M53/M55: Return (go_type, required_imports) respecting true PK type and nullable flags."""
    nullable = (not bool(col_meta.get("notnull", True)) and not is_pk) or force_nullable
    kind = _col_kind_flags(col_name, col_meta)
    imps: set[str] = set()
    base = "string"
    if kind == "int":
        base = "int64"
    elif kind == "uint":
        base = "uint64"
    elif kind == "float":
        base = "float64"
    elif kind == "decimal":
        base = "numeric.Decimal"
        imps.add("go.laravel.com/numeric")
    elif kind == "bool":
        base = "bool"
    elif kind in ("json", "jsonb"):
        base = "json.RawMessage"
        imps.add("encoding/json")
        # Slice alias already has nil state
        return base, imps
    elif kind == "binary":
        return "[]byte", imps
    elif kind == "array_int":
        return "[]int64", imps
    elif kind == "array_str":
        return "[]string", imps
    elif kind == "time":
        base = "time.Time"
        imps.add("time")
    return (f"*{base}" if nullable else base), imps


def _col_rust_type(col_name: str, col_meta: dict[str, Any], is_pk: bool, *, force_nullable: bool = False) -> tuple[str, set[str]]:
    """M53/M55: Return (rust_type, required_crates_imports)."""
    nullable = (not bool(col_meta.get("notnull", True)) and not is_pk) or force_nullable
    kind = _col_kind_flags(col_name, col_meta)
    imps: set[str] = set()
    base = "String"
    if kind == "int":
        base = "i64"
    elif kind == "uint":
        base = "u64"
    elif kind == "float":
        base = "f64"
    elif kind == "decimal":
        base = "Decimal"
        imps.add("decimal")
    elif kind == "bool":
        base = "bool"
    elif kind in ("json", "jsonb"):
        base = "serde_json::Value"
    elif kind == "binary":
        base = "Vec<u8>"
    elif kind == "array_int":
        base = "Vec<i64>"
    elif kind == "array_str":
        base = "Vec<String>"
    elif kind == "time":
        base = "Timestamp"
        imps.add("timestamp")
    return (f"Option<{base}>" if nullable else base), imps


def _render_go_schema_column(
    col_name: str,
    col_meta: dict[str, Any],
    pk_cols: list[str],
    inline_fk_map: dict[str, dict[str, Any]],
    unique_cols: set[str],
) -> tuple[str, bool]:
    """Return (blueprint_call_line, uses_db_raw)."""
    raw_t = str(col_meta.get("type") or "VARCHAR").strip()
    t = raw_t.upper()
    is_single_pk = len(pk_cols) == 1 and pk_cols[0] == col_name
    nullable = not bool(col_meta.get("notnull", True)) and (col_name not in pk_cols)
    kind = _col_kind_flags(col_name, col_meta)
    uses_db = False

    if col_name == "id" and is_single_pk and kind in ("int", "uint"):
        return "\t\ttable.ID()", False

    if col_name in inline_fk_map:
        fk = inline_fk_map[col_name]
        ref_tbl = fk["table"]
        if kind == "uuid":
            line = f'\t\ttable.ForeignUUID("{col_name}").References("{ref_tbl}", "{fk["references"][0]}")'
        elif kind == "ulid":
            line = f'\t\ttable.ForeignULID("{col_name}").References("{ref_tbl}", "{fk["references"][0]}")'
        else:
            ref_suffix = f', "{fk["references"][0]}"' if fk["references"][0] != "id" else ""
            line = f'\t\ttable.ForeignID("{col_name}").References("{ref_tbl}"{ref_suffix})'
        if nullable:
            line += ".Nullable()"
        on_del = fk.get("on_delete", "")
        if on_del == "cascade":
            line += ".CascadeOnDelete()"
        elif on_del == "set null":
            line += ".NullOnDelete()"
        elif on_del == "restrict":
            line += ".RestrictOnDelete()"
        on_upd = fk.get("on_update", "")
        if on_upd == "cascade":
            line += ".CascadeOnUpdate()"
        elif on_upd == "set null":
            line += ".NullOnUpdate()"
        elif on_upd == "restrict":
            line += ".RestrictOnUpdate()"
        return line, False

    if kind == "uuid":
        line = f'\t\ttable.UUID("{col_name}")'
    elif kind == "ulid":
        line = f'\t\ttable.ULID("{col_name}")'
    elif kind == "jsonb":
        line = f'\t\ttable.JSONB("{col_name}")'
    elif kind == "json":
        line = f'\t\ttable.JSON("{col_name}")'
    elif kind == "binary":
        line = f'\t\ttable.Binary("{col_name}")'
    elif kind == "spatial":
        line = f'\t\ttable.Geography("{col_name}")' if "GEOGRAPHY" in t else f'\t\ttable.Geometry("{col_name}")'
    elif kind == "enum":
        vals = _parse_enum_values(raw_t)
        vals_go = ", ".join(_go_escape(v) for v in (vals or ["default"]))
        line = f'\t\ttable.Enum("{col_name}", {vals_go})'
    elif kind == "decimal":
        p, s = _parse_decimal_params(t)
        line = f'\t\ttable.Decimal("{col_name}", {p}, {s})'
    elif kind == "float":
        line = f'\t\ttable.Double("{col_name}")' if ("DOUBLE" in t or "FLOAT8" in t) else f'\t\ttable.Float("{col_name}")'
    elif kind == "bool":
        line = f'\t\ttable.Boolean("{col_name}")'
    elif kind == "uint":
        line = f'\t\ttable.BigInteger("{col_name}").Unsigned()' if ("BIGINT" in t or "INT8" in t) else f'\t\ttable.Integer("{col_name}").Unsigned()'
    elif kind == "int":
        base_tok = t.split("(")[0].strip()
        line = f'\t\ttable.BigInteger("{col_name}")' if base_tok in ("BIGSERIAL", "BIGINT", "INT8") else f'\t\ttable.Integer("{col_name}")'
    elif kind == "time":
        base_tok = t.split("(")[0].strip()
        if base_tok == "DATE":
            line = f'\t\ttable.Date("{col_name}")'
        elif base_tok == "TIMETZ":
            line = f'\t\ttable.TimeTZ("{col_name}")'
        elif base_tok == "TIME":
            line = f'\t\ttable.Time("{col_name}")'
        elif base_tok == "DATETIME":
            line = f'\t\ttable.DateTime("{col_name}")'
        else:
            line = f'\t\ttable.Timestamp("{col_name}")'
    elif "TEXT" in t:
        line = f'\t\ttable.Text("{col_name}")'
    else:
        line = f'\t\ttable.String("{col_name}")'
        str_len = _parse_varchar_length(t)
        if str_len is not None:
            line += f".Length({str_len})"

    if nullable:
        line += ".Nullable()"
    if is_single_pk:
        line += ".Primary()"
    elif col_name in unique_cols:
        line += ".Unique()"

    stored_as = str(col_meta.get("stored_as") or col_meta.get("generated_as") or "").strip()
    virtual_as = str(col_meta.get("virtual_as") or "").strip()
    if stored_as:
        line += f".StoredAs({_go_escape(stored_as)})"
    elif virtual_as:
        line += f".VirtualAs({_go_escape(virtual_as)})"

    d_kind, d_val = _classify_default(col_meta.get("default"), t)
    if d_kind == "use_current":
        line += ".UseCurrent()"
    elif d_kind == "raw_sql":
        uses_db = True
        line += f".Default(db.Raw({_go_escape(d_val)}))"
    elif d_kind in ("int", "float", "bool"):
        line += f".Default({d_val})"
    elif d_kind == "string":
        line += f".Default({_go_escape(d_val)})"

    return line, uses_db


def _render_rust_schema_column(
    col_name: str,
    col_meta: dict[str, Any],
    pk_cols: list[str],
    inline_fk_map: dict[str, dict[str, Any]],
    unique_cols: set[str],
) -> str:
    t = str(col_meta.get("type") or "VARCHAR").upper().strip()
    is_single_pk = len(pk_cols) == 1 and pk_cols[0] == col_name
    nullable = not bool(col_meta.get("notnull", True)) and (col_name not in pk_cols)
    kind = _col_kind_flags(col_name, col_meta)

    if col_name == "id" and is_single_pk and kind in ("int", "uint"):
        return "            table.id();"
    if col_name in inline_fk_map:
        fk = inline_fk_map[col_name]
        ref_tbl = fk["table"]
        if kind == "uuid":
            line = f'            table.foreign_uuid("{col_name}")'
        elif kind == "ulid":
            line = f'            table.foreign_ulid("{col_name}")'
        else:
            line = f'            table.foreign_id("{col_name}")'
        if nullable:
            line += ".nullable()"
        line += f'.references("{ref_tbl}")'
        line += _rust_fk_actions(fk)
        return line + ";"

    if kind == "uuid":
        line = f'            table.uuid("{col_name}")'
    elif kind == "ulid":
        line = f'            table.ulid("{col_name}")'
    elif kind == "enum":
        enum_vals = _parse_enum_values(str(col_meta.get("type") or ""))
        if enum_vals:
            vals_s = ", ".join(_go_escape(v) for v in enum_vals)
            line = f'            table.enumeration("{col_name}", &[{vals_s}])'
        else:
            line = f'            table.string("{col_name}")'
    elif kind in ("json", "jsonb"):
        line = f'            table.json("{col_name}")'
    elif kind == "decimal":
        p, s = _parse_decimal_params(t)
        line = f'            table.decimal("{col_name}", {p}, {s})'
    elif kind == "float":
        line = f'            table.double("{col_name}")' if ("DOUBLE" in t or "FLOAT8" in t) else f'            table.float("{col_name}")'
    elif kind == "bool":
        line = f'            table.boolean("{col_name}")'
    elif kind in ("int", "uint"):
        base_tok = t.split("(")[0].strip()
        line = f'            table.big_integer("{col_name}")' if base_tok in ("BIGSERIAL", "BIGINT", "INT8") else f'            table.integer("{col_name}")'
        if kind == "uint":
            line += ".unsigned()"
    elif "BYTEA" in t or "BLOB" in t or "BINARY" in t:
        line = f'            table.binary("{col_name}")'
    elif "GEOGRAPHY" in t:
        line = f'            table.geography("{col_name}")'
    elif "GEOMETRY" in t:
        line = f'            table.geometry("{col_name}")'
    elif kind == "time":
        base_t = t.split("(")[0].strip()
        if base_t == "DATE":
            line = f'            table.date("{col_name}")'
        elif base_t in ("TIME", "TIMETZ"):
            line = f'            table.time("{col_name}")'
        else:
            line = f'            table.timestamp("{col_name}")'
    elif "TEXT" in t:
        line = f'            table.text("{col_name}")'
    else:
        line = f'            table.string("{col_name}")'
        str_len = _parse_varchar_length(t)
        if str_len is not None:
            line += f".length({str_len})"

    if nullable:
        line += ".nullable()"
    if is_single_pk:
        line += ".primary()"
    elif col_name in unique_cols:
        line += ".unique()"

    stored_as = str(col_meta.get("stored_as") or col_meta.get("generated_as") or "").strip()
    virtual_as = str(col_meta.get("virtual_as") or "").strip()
    if stored_as:
        line += f".stored_as(laravel::db::raw!({_go_escape(stored_as)}))"
    elif virtual_as:
        line += f".virtual_as(laravel::db::raw!({_go_escape(virtual_as)}))"

    d_kind, d_val = _classify_default(col_meta.get("default"), t)
    if d_kind == "use_current":
        line += ".use_current()"
    elif d_kind == "raw_sql":
        line += f".default(laravel::db::raw!({_go_escape(d_val)}))"
    elif d_kind in ("int", "float", "bool"):
        line += f".default({d_val})"
    elif d_kind == "string":
        line += f".default({_go_escape(d_val)})"
    return line + ";"


def _rust_fk_actions(fk: dict[str, Any]) -> str:
    """Render ON DELETE and ON UPDATE modifier chains for laravel-rust foreign keys."""
    out = ""
    on_del = str(fk.get("on_delete") or "").lower().strip()
    if on_del == "cascade":
        out += ".cascade_on_delete()"
    elif on_del == "set null":
        out += ".null_on_delete()"
    elif on_del == "restrict":
        out += ".restrict_on_delete()"
    elif on_del == "no action":
        out += ".no_action_on_delete()"
    on_upd = str(fk.get("on_update") or "").lower().strip()
    if on_upd == "cascade":
        out += ".cascade_on_update()"
    elif on_upd == "set null":
        out += ".null_on_update()"
    elif on_upd == "restrict":
        out += ".restrict_on_update()"
    elif on_upd == "no action":
        out += ".no_action_on_update()"
    return out


def _sql_literal(v: str) -> str:
    return v.replace('"', '\\"')


def _build_index_raw_sql(tbl: str, idx_m: dict[str, Any], *, driver: str = "postgresql") -> str:
    """Build explicit SQL DDL for partial/expression/include/sort-order/deferrable indexes."""
    idx_name = idx_m["name"] or f"idx_{tbl}_{'_'.join(idx_m['columns'] or ['expr'])}"
    drv = (driver or "postgresql").lower()
    is_mysql = "mysql" in drv or "mariadb" in drv
    q = "`" if is_mysql else '"'
    if idx_m["deferrable"] and not is_mysql:
        cols_s = ", ".join(f"{q}{c}{q}" for c in idx_m["columns"])
        return f'ALTER TABLE {q}{tbl}{q} ADD CONSTRAINT {q}{idx_name}{q} UNIQUE ({cols_s}) DEFERRABLE INITIALLY DEFERRED'
    uniq_kw = "UNIQUE " if idx_m["unique"] else ""
    using_kw = f"USING {idx_m['algorithm']} " if idx_m["algorithm"] else ""
    targets: list[str] = []
    if idx_m["expressions"]:
        targets.extend(idx_m["expressions"])
    else:
        orders = idx_m.get("orders") or []
        for i, c in enumerate(idx_m["columns"]):
            ord_s = f" {orders[i]}" if i < len(orders) and orders[i] in ("ASC", "DESC") else ""
            targets.append(f"{q}{c}{q}{ord_s}")
    if is_mysql:
        return f"CREATE {uniq_kw}INDEX {q}{idx_name}{q} ON {q}{tbl}{q} ({', '.join(targets)}) {using_kw.strip()}".strip()
    inc_s = f' INCLUDE ({", ".join(f"{c}" for c in idx_m["include"])})' if idx_m["include"] else ""
    where_s = f" WHERE {idx_m['where']}" if idx_m["where"] else ""
    return f'CREATE {uniq_kw}INDEX IF NOT EXISTS "{idx_name}" ON "{tbl}" {using_kw}({", ".join(targets)}){inc_s}{where_s}'


def _collect_split_rules_for_table(inventory: dict[str, Any], singular_name: str, tbl: str) -> dict[str, dict[str, list[str]]]:
    """Collect validation rules keyed separately by store vs update FormRequest/controller action."""
    store_rules: dict[str, list[str]] = {}
    update_rules: dict[str, list[str]] = {}
    shared_rules: dict[str, list[str]] = {}
    rr_raw = inventory.get("request_rules") or {}
    if isinstance(rr_raw, dict):
        items = [{"file": k, "rules": v} for k, v in rr_raw.items() if isinstance(v, dict)]
    else:
        items = [r for r in rr_raw if isinstance(r, dict)]
    sing_norm = re.sub(r"[^a-z0-9]+", "", singular_name.lower())
    tbl_norm = re.sub(r"[^a-z0-9]+", "", tbl.lower())
    for rr in items:
        f_low = str(rr.get("file") or "").lower()
        f_norm = re.sub(r"[^a-z0-9]+", "", f_low)
        if singular_name in f_low or tbl.lower() in f_low or (sing_norm and sing_norm in f_norm) or (tbl_norm and tbl_norm in f_norm):
            target_bucket = shared_rules
            if "update" in f_low or "patch" in f_low:
                target_bucket = update_rules
            elif "store" in f_low or "create" in f_low:
                target_bucket = store_rules
            for field, r_str in (rr.get("rules") or {}).items():
                parts: list[str] = []
                for p in str(r_str).split("|"):
                    cleaned = p.strip().strip("'\"").strip()
                    if cleaned:
                        parts.append(cleaned)
                target_bucket[str(field)] = parts
    merged_store = {**shared_rules, **store_rules}
    merged_update = {**shared_rules, **update_rules}
    if not merged_store and merged_update:
        merged_store = dict(merged_update)
    if not merged_update and merged_store:
        merged_update = {
            k: [r for r in v if r != "required"]
            for k, v in merged_store.items()
        }
    return {"store": merged_store, "update": merged_update}


def _collect_rules_for_table(inventory: dict[str, Any], singular_name: str, tbl: str) -> dict[str, list[str]]:
    split = _collect_split_rules_for_table(inventory, singular_name, tbl)
    return dict(split["store"])


def _compute_baseline_prefix(mig_files: list[str]) -> str:
    """Return a YYYY_MM_DD prefix strictly earlier than all incremental PHP migrations for squashed schema dumps."""
    earliest_year = 2020
    for mf in mig_files:
        m = re.match(r"^(\d{4})_\d{2}_\d{2}_\d+_", Path(mf).stem)
        if m:
            earliest_year = min(earliest_year, int(m.group(1)))
    return f"{max(1970, earliest_year - 1):04d}_01_01"


def _migration_stem_for_table(
    tbl: str,
    idx: int,
    mig_files: list[str],
    used_stems: set[str],
    schema_dump_tables: set[str],
    baseline_prefix: str,
) -> str:
    """Select exact PHP migration stem if present, or emit squashed schema-dump tables strictly before incremental migrations."""
    for mf in mig_files:
        stem = Path(mf).stem
        if stem not in used_stems and (
            f"create_{tbl}_table" in stem or stem.endswith(f"_{tbl}") or f"_{tbl}_" in stem
        ):
            used_stems.add(stem)
            return stem
    prefix = baseline_prefix if tbl in schema_dump_tables else "2026_12_05"
    stem = f"{prefix}_{idx:06d}_create_{tbl}_table"
    used_stems.add(stem)
    return stem


def _resolve_user_morph_type(inventory: dict[str, Any]) -> str:
    """Return configured morph alias for User model if morphMap exists, else App\\Models\\User."""
    dc = inventory.get("data_compatibility") or {}
    mm = (
        dc.get("morph_map")
        or (dc.get("polymorphic") or {}).get("morph_map_aliases")
        or (inventory.get("model_details") or {}).get("morph_map")
        or {}
    )
    if isinstance(mm, dict):
        for alias, target in mm.items():
            t_str = str(target).strip()
            if t_str.endswith("::class"):
                t_str = t_str[:-7].strip()
            t_str = t_str.lstrip("\\")
            if t_str == "App\\Models\\User" or t_str.endswith("\\User") or t_str == "User":
                return str(alias).strip() or "App\\\\Models\\\\User"
    return "App\\\\Models\\\\User"


def _extract_csrf_except(inventory: dict[str, Any]) -> list[str]:
    """Return sanitized non-wildcard CSRF exception URIs from audited middleware config and web webhooks."""
    raw = [
        *((inventory.get("roles_permissions") or {}).get("csrf_except") or []),
        *((inventory.get("config_policies") or {}).get("csrf_except") or []),
    ]
    out: list[str] = []
    for item in raw:
        val = str(item).strip().lstrip("/")
        if val and val != "*" and val not in out:
            out.append(val)
    for w in ((inventory.get("webhooks") or {}).get("inbound_routes") or []):
        if isinstance(w, dict) and w.get("uri"):
            wu = str(w["uri"]).strip().lstrip("/")
            if wu and not wu.startswith("api/") and wu not in out:
                out.append(wu)
    return out


def _detect_tenant_membership(eff_tables: dict[str, Any], tenant_col: str | None) -> dict[str, Any]:
    """Inspect users table and membership pivots to verify authenticated tenant membership."""
    if not tenant_col:
        return {"user_has_col": False, "pivot_table": None, "pivot_user_col": "user_id", "pivot_tenant_col": tenant_col}
    u_cols = (eff_tables.get("users") or {}).get("columns") or {}
    user_has_col = tenant_col in u_cols
    pivot_table = None
    pivot_user_col = "user_id"
    pivot_tenant_col = tenant_col
    for cand in ("tenant_user", "user_tenants", "organization_user", "workspace_user", "team_user", "memberships"):
        if cand not in eff_tables:
            continue
        p_cols = (eff_tables.get(cand) or {}).get("columns") or {}
        if "user_id" in p_cols and (tenant_col in p_cols or "tenant_id" in p_cols):
            pivot_table = cand
            pivot_tenant_col = tenant_col if tenant_col in p_cols else "tenant_id"
            break
    return {
        "user_has_col": user_has_col,
        "pivot_table": pivot_table,
        "pivot_user_col": pivot_user_col,
        "pivot_tenant_col": pivot_tenant_col,
    }


def _users_pk_col(eff_tables: dict[str, Any]) -> str:
    """Return primary key column name for users table (defaults to id)."""
    u_meta = eff_tables.get("users") or {}
    pks = [str(c) for c in (u_meta.get("primary_key") or []) if str(c).strip()]
    return pks[0] if pks else "id"


def _users_pk_spec(eff_tables: dict[str, Any], auth_table: str = "users") -> tuple[bool, str, str]:
    """Return (is_string_pk, go_type, rust_type) for auth table PK / tokenable_id (supports int & UUID/ULID PKs)."""
    u_cols = ((eff_tables.get(auth_table) or eff_tables.get("users") or {}).get("columns") or {})
    u_meta = eff_tables.get(auth_table) or eff_tables.get("users") or {}
    pks = [str(c) for c in (u_meta.get("primary_key") or []) if str(c).strip()]
    u_pk_col = pks[0] if pks else "id"
    u_pk = u_cols.get(u_pk_col) or u_cols.get("id") or {}
    u_type = str(u_pk.get("type") or "").upper()
    is_str = any(tok in u_type for tok in ("UUID", "ULID", "CHAR", "VARCHAR", "TEXT"))
    return (is_str, "string" if is_str else "int64", "String" if is_str else "i64")


def _auth_provider_spec(inventory: dict[str, Any], eff_tables: dict[str, Any]) -> dict[str, Any]:
    """Resolve auth table, PK, login column, email_verified_at flag, and morph type from audited auth config."""
    cfg_p = inventory.get("config_policies") or {}
    auth_cfg = cfg_p.get("auth_config") or {}
    default_guard = str(auth_cfg.get("default_guard") or "web").strip()
    guards = auth_cfg.get("guards") or {}
    providers = auth_cfg.get("providers") or {}
    route_guards: list[str] = []
    for rt in inventory.get("routes") or []:
        if not isinstance(rt, dict):
            continue
        for mw in rt.get("middleware") or []:
            mw_s = str(mw).strip().lower()
            if mw_s.startswith("auth:"):
                for g_name in mw_s.split(":", 1)[1].split(","):
                    g_clean = g_name.strip()
                    if g_clean and g_clean not in ("sanctum", "api", "web") and g_clean not in route_guards:
                        route_guards.append(g_clean)
    target_guard = default_guard
    if (default_guard in ("web", "api", "") or not isinstance(guards.get(default_guard), dict)) and route_guards:
        for rg in route_guards:
            if isinstance(guards.get(rg), dict):
                target_guard = rg
                break
    guard_meta = guards.get(target_guard) if isinstance(guards, dict) else None
    prov_name = str(guard_meta.get("provider") or "users") if isinstance(guard_meta, dict) else "users"
    prov_meta = providers.get(prov_name) if isinstance(providers, dict) else None
    resolved_table = "users"
    model_cls = "User"
    if isinstance(prov_meta, dict):
        if prov_meta.get("table") and str(prov_meta["table"]) in eff_tables:
            resolved_table = str(prov_meta["table"])
        elif prov_meta.get("model"):
            m_short = str(prov_meta["model"]).strip().split("\\")[-1]
            model_cls = m_short or "User"
            for cand_tbl in (_singular(m_short.lower()) + "s", m_short.lower() + "s", m_short.lower()):
                if cand_tbl in eff_tables:
                    resolved_table = cand_tbl
                    break
            for m_info in (inventory.get("model_details") or {}).values():
                if isinstance(m_info, dict) and str(m_info.get("class") or "") == m_short and m_info.get("table") in eff_tables:
                    resolved_table = str(m_info["table"])
                    break
    if resolved_table not in eff_tables and "users" in eff_tables:
        resolved_table = "users"
    u_meta = eff_tables.get(resolved_table) or {}
    u_cols = u_meta.get("columns") or {}
    pks = [str(c) for c in (u_meta.get("primary_key") or []) if str(c).strip()]
    pk_col = pks[0] if pks else "id"
    is_str_pk, go_uid_t, rs_uid_t = _users_pk_spec(eff_tables, auth_table=resolved_table)
    login_col = "email" if ("email" in u_cols or not u_cols) else next(
        (c for c in ("username", "login", "phone", "email") if c in u_cols),
        "email",
    )
    has_verified_col = "email_verified_at" in u_cols
    has_name = "name" in u_cols or not u_cols
    has_deleted = "deleted_at" in u_cols
    user_morph = _resolve_user_morph_type(inventory) if resolved_table == "users" else f"App\\\\Models\\\\{model_cls}"
    return {
        "auth_table": resolved_table,
        "pk_col": pk_col,
        "is_str_pk": is_str_pk,
        "go_uid_t": go_uid_t,
        "rs_uid_t": rs_uid_t,
        "login_col": login_col,
        "has_verified_col": has_verified_col,
        "has_name": has_name,
        "has_deleted": has_deleted,
        "user_morph": user_morph,
    }


def _filter_writable_columns(
    cols: dict[str, Any],
    pk_set: set[str],
    traits: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    """Enforce Laravel $fillable / $guarded mass-assignment rules on generated Store/Update inputs (CWE-915)."""
    fillable = {str(c) for c in (traits.get("fillable") or []) if str(c).strip()}
    guarded = {str(c) for c in (traits.get("guarded") or []) if str(c).strip()}
    out: list[tuple[str, dict[str, Any]]] = []
    for cn, cm in cols.items():
        if cn in pk_set or cn in ("created_at", "updated_at", "deleted_at"):
            continue
        if cm.get("stored_as") or cm.get("generated_as") or cm.get("virtual_as"):
            continue
        if fillable and cn not in fillable:
            continue
        if not fillable and guarded and "*" not in guarded and cn in guarded:
            continue
        out.append((cn, cm))
    return out


def _dedup_route_lines(lines: list[str], seen_routes: set[tuple[str, str]], is_rust: bool = False) -> list[str]:
    """Deduplicate (METHOD, normalized_path) route registrations to prevent Go 1.22+ ServeMux panics."""
    pat = (
        re.compile(r'route\.(get|post|put|patch|delete|options|any)\(\s*"([^"]+)"')
        if is_rust
        else re.compile(r'\.(Get|Post|Put|Patch|Delete|Options|Any)\(\s*"([^"]+)"')
    )
    out: list[str] = []
    for ln in lines:
        m = pat.search(ln)
        if m:
            norm_path = re.sub(r"\{[^}]+\}", "{_}", m.group(2).strip())
            key = (m.group(1).upper(), norm_path)
            if key in seen_routes:
                continue
            seen_routes.add(key)
        out.append(ln)
    return out


def _apply_model_casts_to_columns(
    cols: dict[str, Any],
    model_casts: dict[str, str],
) -> dict[str, dict[str, Any]]:
    """Apply Laravel Eloquent $casts hints (boolean/json/array/decimal/datetime/encrypted) over raw SQL types without mutating source."""
    if not model_casts:
        return cols
    adjusted: dict[str, dict[str, Any]] = {}
    for cn, cm in cols.items():
        rec = dict(cm)
        cast_v = str(model_casts.get(cn) or "").lower().strip()
        if cast_v in ("bool", "boolean"):
            rec["type"] = "BOOLEAN"
        elif cast_v in ("array", "json", "object", "collection", "ascollection", "asarrayobject", "encrypted:array", "encrypted:collection", "encrypted:object"):
            if not cast_v.startswith("encrypted:"):
                rec["type"] = "JSON"
            else:
                rec["encrypted_cast"] = True
        elif cast_v == "encrypted":
            rec["encrypted_cast"] = True
        elif cast_v == "hashed":
            rec["hashed_cast"] = True
        elif cast_v.startswith(("date", "datetime", "immutable_date", "immutable_datetime", "timestamp")):
            rec["type"] = "TIMESTAMP" if ("datetime" in cast_v or "timestamp" in cast_v) else "DATE"
        elif cast_v.startswith("decimal:"):
            scale = cast_v.split(":", 1)[1].strip()
            if scale.isdigit():
                rec["type"] = f"NUMERIC(12,{scale})"
        adjusted[cn] = rec
    return adjusted


def _detect_api_resources(inventory: dict[str, Any], app_tables: dict[str, Any]) -> list[str]:
    """Identify resource table names exposed over API routes cleanly."""
    matched: list[str] = []
    routes = inventory.get("routes") or []
    route_uris = [str(r.get("uri") or "").strip("/") for r in routes]
    for tbl in app_tables:
        if any(
            tbl == u.split("/")[-1]
            or f"/{tbl}" in f"/{u}"
            or re.search(rf"(?:^|/){re.escape(tbl)}(?:/\{{|$)", u)
            for u in route_uris
        ):
            matched.append(tbl)
    return matched


def _select_migration_tables(eff_tables: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """M55: Return (app_tables, extended_framework_tables) preserving custom extensions on framework tables."""
    app_tables: dict[str, dict[str, Any]] = {}
    ext_framework: dict[str, dict[str, Any]] = {}
    for tbl, meta in eff_tables.items():
        if not isinstance(meta, dict) or str(tbl).startswith("__") or not isinstance(meta.get("columns"), dict):
            continue
        if tbl not in FRAMEWORK_MANAGED_TABLES:
            app_tables[tbl] = meta
            continue
        cols = meta.get("columns") or {}
        base_cols = FRAMEWORK_DEFAULT_COLUMNS.get(tbl, set())
        custom_cols = {cn: cm for cn, cm in cols.items() if cn not in base_cols}
        custom_indexes = [
            ix
            for ix in _extract_indexes(meta)
            if any(c not in base_cols for c in ix["columns"])
        ]
        custom_fks = [
            fk for fk in _normalize_foreign_keys(meta) if any(c not in base_cols for c in fk["columns"])
        ]
        if custom_cols or custom_indexes or custom_fks:
            ext_framework[tbl] = {
                "full_meta": meta,
                "columns": custom_cols,
                "indexes": custom_indexes,
                "foreign_keys": custom_fks,
                "checks": list(meta.get("checks") or []),
            }
    return app_tables, ext_framework


def _match_resource_crud_table(uri: str, res_set: set[str], method: str = "GET") -> tuple[str | None, bool]:
    """Match pure CRUD resource URIs (`.../tbl` or `.../tbl/{id}`) and optional `POST .../tbl/{id}/restore`, excluding custom sub-actions."""
    for t in res_set:
        if t == uri.split("/")[-1] or re.search(rf"(?:^|/){re.escape(t)}(?:/\{{[^/]+\}})?$", uri):
            return t, False
        if method == "POST" and re.search(rf"(?:^|/){re.escape(t)}/\{{[^/]+\}}/restore$", uri):
            return t, True
    return None, False


def _build_route_mappings(
    inventory: dict[str, Any],
    res_tables: list[str],
    approved_removals: set[str] | None = None,
) -> list[dict[str, Any]]:
    """M54/M69/M76: Produce explicit status mapping for every source route including full CRUD lifecycle and webhooks."""
    removals = approved_removals or set()
    mappings: list[dict[str, Any]] = []
    res_set = set(res_tables)
    sanctum_detected = bool(((inventory.get("data_compatibility") or {}).get("auth_tokens") or {}).get("sanctum_detected"))
    webhook_uris = {
        str(w.get("uri") or "").strip("/")
        for w in ((inventory.get("webhooks") or {}).get("inbound_routes") or [])
        if isinstance(w, dict) and w.get("uri")
    }
    method_action_map = {"GET": "Index", "POST": "Store", "PUT": "Update", "PATCH": "Update", "DELETE": "Destroy"}
    for rt in inventory.get("routes") or []:
        if not isinstance(rt, dict):
            continue
        method = str(rt.get("method") or "GET").upper()
        uri = str(rt.get("uri") or "").strip("/")
        key = f"{method} /{uri}"
        ctrl = str(rt.get("controller") or rt.get("action") or "")
        route_kind = str(rt.get("route_kind") or "")
        matched_tbl, is_restore_route = _match_resource_crud_table(uri, res_set, method)
        has_param = "{" in uri
        if key in removals or f"/{uri}" in removals:
            status = "intentionally_removed_with_approval"
            handler = None
            reason = "Developer-approved removal"
        elif route_kind == "redirect" and rt.get("redirect_to") is not None:
            status = "implemented"
            handler = f"redirect:{rt['redirect_to']}"
            reason = f"Generated HTTP {int(rt.get('status_code') or 302)} redirect route"
        elif route_kind == "fallback":
            status = "implemented"
            handler = "fallback"
            reason = "Generated fallback route handler"
        elif method == "GET" and uri in ("up", "health", "api/health"):
            status = "implemented"
            handler = "health"
            reason = "Built-in Laravel Go/Rust health endpoint (/up & /api/health)"
        elif sanctum_detected and (method, uri) in (("POST", "api/login"), ("POST", "api/logout"), ("GET", "api/user")):
            status = "implemented"
            handler = f"auth.{uri.split('/')[-1].title()}"
            reason = "Generated Sanctum auth endpoint issuing/revoking {id}|{plainText} tokens"
        elif uri in webhook_uris and method == "POST":
            status = "implemented"
            handler = "webhooks.Handle"
            reason = "Generated constant-time HMAC inbound webhook handler stub"
        elif matched_tbl and is_restore_route:
            status = "implemented"
            handler = f"{matched_tbl}.Restore"
            reason = "Generated resource SoftDeletes Restore handler"
        elif matched_tbl and method == "GET" and has_param:
            status = "implemented"
            handler = f"{matched_tbl}.Show"
            reason = "Generated resource Show handler with SoftDeletes/tenant filtering"
        elif matched_tbl and method in method_action_map:
            act = method_action_map[method]
            status = "implemented"
            handler = f"{matched_tbl}.{act}"
            reason = f"Generated resource {act} handler from FormRequest & schema"
        else:
            status = "unsupported" if ("@" in ctrl or "::" in ctrl) else "unverified"
            handler = None
            reason = f"Custom source route {method} /{uri} ({ctrl or 'closure'}) requires domain logic implementation"
        mappings.append(
            {
                "route": key,
                "method": method,
                "uri": f"/{uri}",
                "source_controller": ctrl,
                "target_handler": handler,
                "status": status,
                "reason": reason,
            }
        )
    return mappings


def _compute_filter_sort_cols(
    cols: dict[str, Any],
    hidden_cols: set[str],
    traits: dict[str, Any],
    pk_cols: list[str],
) -> tuple[list[str], list[str]]:
    """Return safe whitelisted (filter_cols, sort_cols) derived from audited controller hints and column types."""
    scalar_kinds = {"string", "int", "uint", "bool", "time"}
    c_filters = {str(x) for x in (traits.get("controller_filters") or [])}
    c_sorts = {str(x) for x in (traits.get("controller_sorts") or [])}
    filter_cols: list[str] = []
    sort_cols: list[str] = list(pk_cols)
    for cn, cm in cols.items():
        if cn in hidden_cols:
            continue
        ck = _col_kind_flags(cn, cm)
        if ck in scalar_kinds:
            if cn not in sort_cols and (not c_sorts or cn in c_sorts or cn in ("created_at", "updated_at")):
                sort_cols.append(cn)
            if cn not in pk_cols and cn not in ("created_at", "updated_at", "deleted_at"):
                if cn in c_filters or (not c_filters and (cn.endswith("_id") or cn in ("status", "type", "code", "email", "slug", "is_active"))):
                    filter_cols.append(cn)
    for extra_f in sorted(c_filters):
        if extra_f in cols and extra_f not in hidden_cols and extra_f not in filter_cols:
            filter_cols.append(extra_f)
    for extra_s in sorted(c_sorts):
        if extra_s in cols and extra_s not in hidden_cols and extra_s not in sort_cols:
            sort_cols.append(extra_s)
    return filter_cols, sort_cols


def _extract_cors_settings(inventory: dict[str, Any]) -> tuple[bool, list[str]]:
    """Return (supports_credentials, allowed_origins) from audited config/cors.php policies."""
    cp = (inventory.get("config_policies") or {}).get("cors_policy") or {}
    supports_creds = bool(cp.get("supports_credentials") or (inventory.get("config_policies") or {}).get("cors_supports_credentials"))
    origins = [str(o).strip() for o in (cp.get("allowed_origins") or []) if str(o).strip()]
    return supports_creds, origins


def _collect_custom_and_redirect_routes(
    inventory: dict[str, Any],
    res_tables: list[str],
    *,
    sanctum_detected: bool,
) -> dict[str, list[dict[str, Any]]]:
    """Classify non-CRUD API, Web, Redirect, and Fallback routes cleanly so neither target omits source routes."""
    res_set = set(res_tables)
    webhook_uris = {
        str(w.get("uri") or "").strip("/")
        for w in ((inventory.get("webhooks") or {}).get("inbound_routes") or [])
        if isinstance(w, dict) and w.get("uri")
    }
    api_custom: list[dict[str, Any]] = []
    web_custom: list[dict[str, Any]] = []
    redirects: list[dict[str, Any]] = []
    fallbacks: list[dict[str, Any]] = []
    seen_custom: set[tuple[str, str]] = set()
    for rt in inventory.get("routes") or []:
        if not isinstance(rt, dict):
            continue
        method = str(rt.get("method") or "GET").upper()
        uri = str(rt.get("uri") or "").strip("/")
        rk = str(rt.get("route_kind") or "")
        if rk == "redirect" and rt.get("redirect_to") is not None:
            redirects.append({"from": f"/{uri}" if uri else "/", "to": str(rt["redirect_to"]), "status": int(rt.get("status_code") or 302)})
            continue
        if rk == "fallback":
            fallbacks.append({"uri": f"/{uri}" if uri else "/{fallback}", "file": str(rt.get("file") or "")})
            continue
        if uri in ("up", "health", "api/health", "api/version", ""):
            continue
        if uri in webhook_uris and method == "POST":
            continue
        if sanctum_detected and (method, uri) in (("POST", "api/login"), ("POST", "api/logout"), ("GET", "api/user")):
            continue
        matched_tbl, _ = _match_resource_crud_table(uri, res_set, method)
        if matched_tbl and method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            continue
        if (method, uri) in seen_custom:
            continue
        seen_custom.add((method, uri))
        raw_mws = [str(m).strip() for m in (rt.get("middleware") or [])]
        mws = [m.lower() for m in raw_mws]
        is_auth = any("sanctum" in m or m == "auth" or m.startswith("auth:") or m == "verified" or m.startswith("verified:") for m in mws)
        is_verified = any(m == "verified" or m.startswith("verified:") for m in mws)
        rbac_rules = [rmw for rmw, rlow in zip(raw_mws, mws) if rlow.startswith(("can:", "role:", "permission:", "role_or_permission:", "ability:", "abilities:"))]
        if rbac_rules:
            is_auth = True
        raw_methods = rt.get("methods") if isinstance(rt.get("methods"), list) else []
        methods_list = [str(x).upper() for x in raw_methods if str(x).strip()] or ([m.strip() for m in method.split("|") if m.strip()] if "|" in method else [method])
        item = {
            "method": method,
            "methods": methods_list,
            "uri": uri,
            "clean_api_uri": uri[4:] if uri.startswith("api/") else uri,
            "controller": str(rt.get("controller") or rt.get("action") or "closure"),
            "view": rt.get("view"),
            "inertia": rt.get("inertia_component"),
            "auth": is_auth,
            "verified": is_verified,
            "rbac_rules": rbac_rules,
        }
        if uri.startswith("api/") or "api" in str(rt.get("file") or ""):
            api_custom.append(item)
        else:
            web_custom.append(item)
    return {
        "api_custom": api_custom,
        "web_custom": web_custom,
        "redirects": redirects,
        "fallbacks": fallbacks,
    }


def _collect_model_traits(
    inventory: dict[str, Any],
    tbl: str,
    meta: dict[str, Any],
) -> dict[str, Any]:
    """Extract $hidden/$visible/$casts/$fillable/$guarded/$appends, SoftDeletes, route key, prefix, pagination, Sanctum, and tenant scope."""
    sing = _singular(tbl)
    cols = meta.get("columns") or {}
    hidden_cols: set[str] = {"password", "remember_token"} if tbl == "users" else set()
    visible_cols: set[str] = set()
    casts: dict[str, str] = {}
    fillable: list[str] = []
    guarded: list[str] = []
    guarded_explicitly_open = False
    with_relations: list[str] = []
    appends: list[str] = []
    key_strategy = "auto_increment_int"
    soft_deletes = "deleted_at" in cols
    route_key: str | None = None
    per_page = 15

    observed_by_cls: list[str] = []
    for m_rel, m_meta in (inventory.get("model_details") or {}).items():
        if not isinstance(m_meta, dict):
            continue
        stem = Path(str(m_rel)).stem.lower()
        if m_meta.get("table") == tbl or stem in (sing, tbl.lower()):
            for ob in m_meta.get("observed_by") or []:
                ob_s = _pascal_case(str(ob).strip().split("\\")[-1])
                if ob_s and ob_s not in observed_by_cls:
                    observed_by_cls.append(ob_s)
            hidden_cols.update(str(c) for c in (m_meta.get("hidden") or []))
            visible_cols.update(str(c) for c in (m_meta.get("visible") or []))
            for ck, cv in (m_meta.get("casts") or {}).items():
                casts[str(ck)] = str(cv)
            for fc in m_meta.get("fillable") or []:
                if str(fc) not in fillable:
                    fillable.append(str(fc))
            for gc in m_meta.get("guarded") or []:
                if str(gc) not in guarded:
                    guarded.append(str(gc))
            if m_meta.get("guarded_explicitly_open"):
                guarded_explicitly_open = True
            for wr in m_meta.get("with") or []:
                if str(wr) not in with_relations:
                    with_relations.append(str(wr))
            for ap in m_meta.get("appends") or []:
                if str(ap) not in appends:
                    appends.append(str(ap))
            if m_meta.get("key_strategy"):
                key_strategy = str(m_meta["key_strategy"])
            if m_meta.get("soft_deletes"):
                soft_deletes = True
            if m_meta.get("route_key_name"):
                route_key = str(m_meta["route_key_name"])
            if isinstance(m_meta.get("per_page"), int) and m_meta["per_page"] > 0:
                per_page = int(m_meta["per_page"])

    if visible_cols:
        hidden_cols.update(cn for cn in cols if cn not in visible_cols)

    pagination_mode: str | None = None
    uses_api_resource = False
    ctrl_api_resources: list[str] = []
    controller_filters: list[str] = []
    controller_sorts: list[str] = []
    response_wrapper: str | None = None
    has_restore_action = False
    sing_norm = sing.replace("_", "")
    tbl_norm = tbl.lower().replace("_", "")
    for c_name, c_meta in (inventory.get("controller_actions") or {}).items():
        if not isinstance(c_meta, dict):
            continue
        c_low = str(c_name).lower()
        c_norm = c_low.replace("_", "")
        if sing in c_low or tbl.lower() in c_low or (sing_norm and sing_norm in c_norm) or (tbl_norm and tbl_norm in c_norm):
            modes = c_meta.get("pagination_modes") or []
            if modes and pagination_mode is None:
                pagination_mode = str(modes[0])
            c_res = [str(x) for x in (c_meta.get("api_resources") or []) if str(x).strip()]
            if c_res:
                uses_api_resource = True
                ctrl_api_resources.extend(c_res)
            controller_filters.extend(str(x) for x in (c_meta.get("query_filters") or []))
            controller_sorts.extend(str(x) for x in (c_meta.get("allowed_sorts") or []))
            method_meta = c_meta.get("methods") or {}
            if isinstance(method_meta, dict):
                for method_name in ("index", "list"):
                    method_entry = method_meta.get(method_name) or {}
                    if isinstance(method_entry, dict) and method_entry.get("response_wrapper"):
                        response_wrapper = str(method_entry["response_wrapper"])
                        break
            if c_meta.get("has_restore_action") or c_meta.get("uses_soft_deletes_queries"):
                has_restore_action = True

    resource_wire_keys: list[str] = []
    ctrl_res_lowers = {x.lower() for x in ctrl_api_resources}
    res_candidates = {f"{sing}resource", f"{tbl.lower()}resource", f"{sing}collection", f"{tbl.lower()}collection"}
    for res_entry in (inventory.get("resource_details") or []):
        if not isinstance(res_entry, dict):
            continue
        r_stem = Path(str(res_entry.get("file") or "")).stem.lower()
        if r_stem in res_candidates or r_stem in ctrl_res_lowers:
            for wk in (res_entry.get("wire_keys") or []):
                wks = str(wk).strip()
                if wks and wks not in resource_wire_keys:
                    resource_wire_keys.append(wks)
    if resource_wire_keys:
        uses_api_resource = True
    json_without_wrapping = bool((inventory.get("config_policies") or {}).get("json_without_wrapping"))
    if not response_wrapper and uses_api_resource and not json_without_wrapping:
        response_wrapper = "data"

    inbound_wh_uris = {
        str(w.get("uri") or "").strip("/")
        for w in ((inventory.get("webhooks") or {}).get("inbound_routes") or [])
        if isinstance(w, dict) and w.get("uri")
    }
    requires_sanctum = False
    requires_verified = False
    route_authz_rules: list[str] = []
    route_mount_path = tbl
    saw_exact_tbl = False
    nested_parent: dict[str, str] | None = None
    for rt in inventory.get("routes") or []:
        if not isinstance(rt, dict):
            continue
        u = str(rt.get("uri") or "").strip("/")
        clean_u = u[4:] if u.startswith("api/") else u
        is_webhook_route = (
            u in inbound_wh_uris
            or clean_u in inbound_wh_uris
            or "webhook" in str(rt.get("controller") or "").lower()
            or "/webhooks/" in f"/{clean_u}/"
        )
        if is_webhook_route:
            continue
        if u == tbl or re.search(rf"(?:^|/){re.escape(tbl)}(?:/\{{|$)", u):
            raw_mws = [str(m).strip() for m in (rt.get("middleware") or [])]
            mws = [m.lower() for m in raw_mws]
            if any("sanctum" in m or m == "auth" or m.startswith("auth:") for m in mws):
                requires_sanctum = True
            if any(m == "verified" or m.startswith("verified:") for m in mws):
                requires_sanctum = True
                requires_verified = True
            for rmw, rmw_low in zip(raw_mws, mws):
                if rmw_low.startswith(("can:", "role:", "permission:", "role_or_permission:")):
                    requires_sanctum = True
                    if rmw not in route_authz_rules:
                        route_authz_rules.append(rmw)
            nest_m = re.match(
                rf"^(?:(?P<prefix>[a-z0-9_/-]+)/)?(?P<ptbl>[a-z0-9_]+)/\{{(?P<pparam>[a-z0-9_]+)\}}/{re.escape(tbl)}(?:/\{{|$)",
                clean_u,
            )
            if nest_m and not saw_exact_tbl:
                p_tbl = nest_m.group("ptbl")
                p_param = nest_m.group("pparam")
                p_fk = f"{_singular(p_tbl)}_id"
                if p_fk in cols:
                    prefix_part = (nest_m.group("prefix") or "").strip("/")
                    base_mount = f"{p_tbl}/{{{p_param}}}/{tbl}"
                    if prefix_part:
                        base_mount = f"{prefix_part}/{base_mount}"
                    nested_parent = {
                        "parent_table": p_tbl,
                        "parent_param": p_param,
                        "parent_fk": p_fk,
                        "mount_path": base_mount,
                    }
                    route_mount_path = base_mount
            # Preserve API sub-prefixes (e.g. api/v1/orders -> v1/orders) without letting sub-paths clobber exact matches
            base_u = re.sub(r"/\{[^}]+\}.*$", "", clean_u).strip("/")
            if base_u == tbl:
                route_mount_path = tbl
                saw_exact_tbl = True
                nested_parent = None
            elif not saw_exact_tbl and base_u and base_u.endswith(f"/{tbl}") and not nested_parent:
                route_mount_path = base_u
            rk_map = rt.get("route_key_bindings") or {}
            if isinstance(rk_map, dict) and rk_map and not route_key:
                route_key = str(next(iter(rk_map.values())))

    sing_pascal = _pascal_case(sing)
    for obs_entry in inventory.get("observers") or []:
        obs_raw = str(obs_entry.get("file") or obs_entry if isinstance(obs_entry, dict) else obs_entry)
        obs_p = _pascal_case(Path(obs_raw).stem)
        if obs_p and obs_p.lower().startswith(sing_pascal.lower()) and obs_p not in observed_by_cls:
            observed_by_cls.append(obs_p)
    events_by_phase: dict[str, list[str]] = {"created": [], "updated": [], "deleted": []}
    for ev_entry in (inventory.get("event_details") or inventory.get("events") or []):
        ev_raw = str(ev_entry.get("file") or ev_entry if isinstance(ev_entry, dict) else ev_entry)
        ev_p = _pascal_case(Path(ev_raw).stem)
        if not ev_p or not ev_p.lower().startswith(sing_pascal.lower()):
            continue
        ev_low = ev_p.lower()
        if "creat" in ev_low or "stor" in ev_low:
            if ev_p not in events_by_phase["created"]:
                events_by_phase["created"].append(ev_p)
        elif "updat" in ev_low:
            if ev_p not in events_by_phase["updated"]:
                events_by_phase["updated"].append(ev_p)
        elif "delet" in ev_low or "destroy" in ev_low:
            if ev_p not in events_by_phase["deleted"]:
                events_by_phase["deleted"].append(ev_p)

    tenant_col = next((tc for tc in ("tenant_id", "organization_id", "workspace_id") if tc in cols), None)
    has_tenant_id = tenant_col is not None
    policy_match: dict[str, Any] | None = None
    policies_map = inventory.get("policy_abilities") or {}
    owner_col = next((oc for oc in ("user_id", "owner_id", "created_by", "author_id") if oc in cols), None)
    if isinstance(policies_map, dict) and policies_map and owner_col:
        target_policy_stem = f"{_singular(tbl)}policy".replace("_", "")
        for pf_path, pm_list in sorted(policies_map.items()):
            stem_norm = Path(str(pf_path)).stem.lower().replace("_", "")
            if stem_norm == target_policy_stem:
                policy_match = {
                    "class": _pascal_case(Path(str(pf_path)).stem),
                    "owner_col": owner_col,
                    "abilities": {str(a).strip().lower() for a in (pm_list or []) if str(a).strip()},
                }
                break
    return {
        "hidden_cols": hidden_cols,
        "visible_cols": visible_cols,
        "casts": casts,
        "fillable": fillable,
        "guarded": guarded,
        "guarded_explicitly_open": guarded_explicitly_open,
        "with_relations": with_relations,
        "appends": appends,
        "key_strategy": key_strategy,
        "soft_deletes": soft_deletes,
        "pagination_mode": pagination_mode,
        "uses_api_resource": uses_api_resource,
        "response_wrapper": response_wrapper,
        "resource_wire_keys": resource_wire_keys,
        "json_without_wrapping": json_without_wrapping,
        "per_page": per_page,
        "requires_sanctum": requires_sanctum,
        "requires_verified": requires_verified,
        "policy_match": policy_match,
        "observers": observed_by_cls,
        "model_events": events_by_phase,
        "route_authz_rules": route_authz_rules,
        "has_tenant_id": has_tenant_id,
        "tenant_col": tenant_col,
        "nested_parent": nested_parent,
        "route_key": route_key,
        "route_mount_path": route_mount_path,
        "controller_filters": sorted(set(controller_filters)),
        "controller_sorts": sorted(set(controller_sorts)),
        "has_restore_action": bool(has_restore_action and soft_deletes),
    }


def _merge_extended_go_model(
    existing_text: str,
    m_name: str,
    ext_cols: dict[str, Any],
    pk_set: set[str],
    hidden_cols: set[str] | None = None,
) -> str | None:
    """Safely splice custom extension columns into an existing framework Go model (e.g. models/user.go)."""
    hidden = hidden_cols or set()
    struct_re = re.compile(rf"(type\s+{re.escape(m_name)}\s+struct\s*\{{)(.*?)(\n\}})", re.DOTALL)
    m = struct_re.search(existing_text)
    if not m:
        return None
    body = m.group(2)
    extra_lines: list[str] = []
    extra_imps: set[str] = set()
    for cn, cm in ext_cols.items():
        if f'`json:"{cn}"' in body or f'`json:"-"' in body or re.search(rf"\b{re.escape(_pascal_case(cn))}\b", body):
            continue
        go_t, f_imps = _col_go_type(cn, cm, cn in pk_set)
        extra_imps.update(f_imps)
        f_pascal = _pascal_case(cn)
        dflt_tag = ' db:",default"' if cm.get("default") is not None else ""
        j_name = "-" if cn in hidden else cn
        extra_lines.append(f'\t{f_pascal} {go_t} `json:"{j_name}"{dflt_tag}`')
    if not extra_lines:
        return existing_text
    updated = existing_text[: m.end(2)] + "\n" + "\n".join(extra_lines) + existing_text[m.end(2) :]
    for imp in sorted(extra_imps):
        if f'"{imp}"' not in updated:
            imp_blk = re.search(r"(import\s*\()", updated)
            if imp_blk:
                updated = updated[: imp_blk.end(1)] + f'\n\t"{imp}"' + updated[imp_blk.end(1) :]
            else:
                single_imp = re.search(r'(^import\s+"[^"]+"\s*$)', updated, re.MULTILINE)
                if single_imp:
                    old_imp = single_imp.group(1)
                    imp_inner = re.search(r'"([^"]+)"', old_imp)
                    existing_p = imp_inner.group(1) if imp_inner else ""
                    new_blk = f'import (\n\t"{existing_p}"\n\t"{imp}"\n)'
                    updated = updated[: single_imp.start()] + new_blk + updated[single_imp.end() :]
                else:
                    pkg_line = re.search(r"(^package\s+\S+\s*$)", updated, re.MULTILINE)
                    if pkg_line:
                        updated = updated[: pkg_line.end()] + f'\n\nimport (\n\t"{imp}"\n)' + updated[pkg_line.end() :]
    return updated


def _safe_write_generated_file(
    t_root: Path,
    rel: str,
    content: str,
    *,
    stage_dir: Path,
    backup_dir: Path,
    prior_manifest: dict[str, str],
    new_manifest: dict[str, str],
    allow_overwrite: bool,
    conflicts: list[dict[str, Any]],
    diffs: dict[str, str],
    generated_files: list[str],
    skipped_files: list[str],
) -> bool:
    """M54: Stage into toolkit-owned directory, diff against existing files, and never overwrite unapproved edits."""
    staged = stage_dir / rel
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(content, encoding="utf-8")
    desired_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()

    dest = t_root / rel
    if dest.is_file():
        existing_bytes = dest.read_bytes()
        existing_sha = hashlib.sha256(existing_bytes).hexdigest()
        existing_text = existing_bytes.decode("utf-8", errors="replace")
        is_toolkit_owned_unmodified = prior_manifest.get(rel) == existing_sha
        if existing_sha == desired_sha:
            new_manifest[rel] = existing_sha
            generated_files.append(rel)
            return True
        if not is_toolkit_owned_unmodified and not allow_overwrite:
            diff_txt = "".join(
                difflib.unified_diff(
                    existing_text.splitlines(keepends=True),
                    content.splitlines(keepends=True),
                    fromfile=f"a/{rel} (existing)",
                    tofile=f"b/{rel} (generated)",
                )
            )
            diffs[rel] = diff_txt
            conflicts.append(
                {
                    "path": rel,
                    "reason": "existing_or_developer_modified",
                    "staged_path": staged.relative_to(t_root).as_posix() if staged.is_relative_to(t_root) else str(staged),
                    "existing_sha256": existing_sha,
                    "desired_sha256": desired_sha,
                }
            )
            skipped_files.append(rel)
            return False
        if not is_toolkit_owned_unmodified and allow_overwrite:
            bk = backup_dir / rel
            bk.parent.mkdir(parents=True, exist_ok=True)
            bk.write_bytes(existing_bytes)

    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8")
    new_manifest[rel] = desired_sha
    generated_files.append(rel)
    return True


def _go_typed_literal(raw_val: str, go_base: str) -> tuple[str, bool]:
    """M64: Convert a Laravel rule parameter into a typed Go literal matching go_base."""
    v = raw_val.strip()
    if go_base in ("int64", "uint64"):
        if re.fullmatch(r"-?\d+", v):
            if go_base == "uint64" and v.startswith("-"):
                return "", False
            return f"{go_base}({v})", True
        return "", False
    if go_base == "float64":
        if re.fullmatch(r"-?\d+(?:\.\d+)?", v):
            return f"float64({v})", True
        return "", False
    if go_base == "bool":
        low = v.lower()
        if low in ("true", "1"):
            return "true", True
        if low in ("false", "0"):
            return "false", True
        return "", False
    if go_base == "numeric.Decimal":
        return _go_escape(v), True
    return _go_escape(v), True


def _go_field_presence_expr(
    other_col: str,
    field_meta: dict[str, tuple[str, bool]],
    *,
    negate: bool = False,
) -> str:
    """M64: Type-safe Go expression checking whether another field is non-empty/present or empty/absent."""
    other_p = _pascal_case(other_col)
    base_t, is_ptr = field_meta.get(other_col, ("string", False))
    if is_ptr:
        return f"f.{other_p} == nil" if negate else f"f.{other_p} != nil"
    if base_t in ("int64", "uint64", "float64"):
        return f"f.{other_p} == 0" if negate else f"f.{other_p} != 0"
    if base_t == "bool":
        return f"!f.{other_p}" if negate else f"f.{other_p}"
    if base_t in ("numeric.Decimal", "time.Time"):
        return f"f.{other_p}.IsZero()" if negate else f"!f.{other_p}.IsZero()"
    if base_t in ("[]byte", "json.RawMessage", "[]int64", "[]string"):
        return f"len(f.{other_p}) == 0" if negate else f"len(f.{other_p}) > 0"
    return f'f.{other_p} == ""' if negate else f'f.{other_p} != ""'


def _go_field_eq_expr(
    other_col: str,
    raw_vals: list[str],
    field_meta: dict[str, tuple[str, bool]],
    *,
    negate: bool = False,
) -> str:
    """M64: Type-safe Go comparison expression for required_if / required_unless / exclude_if / prohibited_if."""
    other_p = _pascal_case(other_col)
    base_t, is_ptr = field_meta.get(other_col, ("string", False))
    lhs = f"(*f.{other_p})" if is_ptr else f"f.{other_p}"
    comps: list[str] = []
    for rv in raw_vals:
        lit, ok = _go_typed_literal(rv, base_t)
        if not ok:
            continue
        if base_t == "numeric.Decimal":
            comps.append(f"{lhs}.String() == {lit}")
        else:
            comps.append(f"{lhs} == {lit}")
    if not comps:
        return "false" if not negate else "true"
    joined = " || ".join(comps) if len(comps) > 1 else comps[0]
    if is_ptr:
        match_expr = f"(f.{other_p} != nil && ({joined}))" if len(comps) > 1 else f"(f.{other_p} != nil && {joined})"
    else:
        match_expr = f"({joined})" if len(comps) > 1 else joined
    return f"!({match_expr})" if negate else match_expr


def _go_unique_rule_expr(
    col_name: str,
    table_name: str,
    model_name: str,
    unique_rule_str: str | None,
    field_meta: dict[str, tuple[str, bool]],
) -> str:
    """M64: Render rule.Unique(...) supporting tenant Where scopes, ignored IDs, and custom ID columns."""
    if not unique_rule_str or ":" not in unique_rule_str:
        return f"model.Unique[models.{model_name}]()"
    args = [p.strip() for p in unique_rule_str.split(":", 1)[1].split(",")]
    u_tbl = args[0] or table_name
    u_col = args[1] if len(args) > 1 and args[1] else col_name
    ignore_val = args[2] if len(args) > 2 else ""
    id_col = args[3] if len(args) > 3 else ""
    extra_wheres = args[4:] if len(args) > 4 else []
    if ignore_val == "route_id" or any(ch in ignore_val for ch in ("$", "->", "(", ")")):
        ignore_val = ""
    has_ignore = bool(ignore_val) and ignore_val.upper() != "NULL"
    has_extra = len(extra_wheres) >= 2
    if u_tbl == table_name and u_col == col_name and not has_ignore and not has_extra and not id_col:
        return f"model.Unique[models.{model_name}]()"
    expr = f"rule.Unique({_go_escape(u_tbl)}, {_go_escape(u_col)})"
    for i in range(0, len(extra_wheres) - 1, 2):
        w_col, w_val = extra_wheres[i], extra_wheres[i + 1]
        if w_col in field_meta:
            w_p = _pascal_case(w_col)
            expr += f".Where({_go_escape(w_col)}, f.{w_p})"
        else:
            expr += f".Where({_go_escape(w_col)}, {_go_escape(w_val)})"
    if has_ignore:
        ign_lit = ignore_val if re.fullmatch(r"-?\d+", ignore_val) else _go_escape(ignore_val)
        if id_col and id_col != "id":
            expr += f'.WhereGroup(func(q *db.Query) *db.Query {{ return q.Where({_go_escape(id_col)}, "<>", {ign_lit}) }})'
        else:
            expr += f".Ignore({ign_lit})"
    return expr


def _strip_php_regex_delims(raw: str) -> str:
    """Convert PHP preg delimiters (e.g. /^[a-z]+$/i) to raw regex body."""
    s = raw.strip()
    if len(s) >= 2 and s[0] in ("/", "#", "~"):
        end = s.rfind(s[0])
        if end > 0:
            return s[1:end]
    return s


def _resolve_go_handler_field_spec(
    cn: str,
    cm: dict[str, Any],
    raw_rs: list[str],
    unique_cols: set[str],
    model_name: str,
    field_meta: dict[str, tuple[str, bool]],
    *,
    table_name: str = "",
    extra_rules: list[str] | None = None,
) -> tuple[str, list[str], str, bool]:
    """M53/M64: Distinguish DB nullability vs Laravel validation and emit type-safe conditional rules."""
    has_nullable = "nullable" in raw_rs
    has_sometimes = "sometimes" in raw_rs
    is_db_nullable = not bool(cm.get("notnull", True))
    is_opt = has_nullable or has_sometimes or is_db_nullable
    go_t, imps = _col_go_type(cn, cm, False, force_nullable=is_opt)
    is_num = "go.laravel.com/numeric" in imps

    f_rules: list[str] = []
    if "required" in raw_rs:
        f_rules.append("rule.Required")
    if "filled" in raw_rs:
        f_rules.append("rule.Filled")
    if "present" in raw_rs:
        f_rules.append("rule.Present")
    if "prohibited" in raw_rs:
        f_rules.append("rule.Prohibited")
    if "missing" in raw_rs:
        f_rules.append("rule.Missing")

    unique_rule_str: str | None = None
    for r in raw_rs:
        if r.startswith("required_if:"):
            parts = [p.strip() for p in r.split(":", 1)[1].split(",") if p.strip()]
            if len(parts) >= 2:
                cond = _go_field_eq_expr(parts[0], parts[1:], field_meta)
                f_rules.append(f"rule.When({cond}, rule.Required)")
        elif r.startswith("required_unless:"):
            parts = [p.strip() for p in r.split(":", 1)[1].split(",") if p.strip()]
            if len(parts) >= 2:
                cond = _go_field_eq_expr(parts[0], parts[1:], field_meta, negate=True)
                f_rules.append(f"rule.When({cond}, rule.Required)")
        elif r.startswith("required_with:"):
            others = [p.strip() for p in r.split(":", 1)[1].split(",") if p.strip()]
            if others:
                cond = " || ".join(_go_field_presence_expr(o, field_meta) for o in others)
                f_rules.append(f"rule.When({cond}, rule.Required)")
        elif r.startswith("required_without:"):
            others = [p.strip() for p in r.split(":", 1)[1].split(",") if p.strip()]
            if others:
                cond = " || ".join(_go_field_presence_expr(o, field_meta, negate=True) for o in others)
                f_rules.append(f"rule.When({cond}, rule.Required)")
        elif r.startswith("required_without_all:"):
            others = [p.strip() for p in r.split(":", 1)[1].split(",") if p.strip()]
            if others:
                cond = " && ".join(_go_field_presence_expr(o, field_meta, negate=True) for o in others)
                f_rules.append(f"rule.When({cond}, rule.Required)")
        elif r.startswith(("exclude_if:", "prohibited_if:")):
            parts = [p.strip() for p in r.split(":", 1)[1].split(",") if p.strip()]
            if len(parts) >= 2:
                cond = _go_field_eq_expr(parts[0], parts[1:], field_meta)
                f_rules.append(f"rule.When({cond}, rule.Prohibited)")
        elif r.startswith("exclude_unless:"):
            parts = [p.strip() for p in r.split(":", 1)[1].split(",") if p.strip()]
            if len(parts) >= 2:
                cond = _go_field_eq_expr(parts[0], parts[1:], field_meta, negate=True)
                f_rules.append(f"rule.When({cond}, rule.Prohibited)")
        elif r.startswith("min:"):
            min_raw = r.split(":", 1)[1]
            min_m = re.match(r"-?\d+(?:\.\d+)?", min_raw)
            if min_m:
                f_rules.append(f"rule.Min({min_m.group(0)})")
        elif r.startswith("max:"):
            max_raw = r.split(":", 1)[1]
            max_m = re.match(r"-?\d+(?:\.\d+)?", max_raw)
            if max_m:
                f_rules.append(f"rule.Max({max_m.group(0)})")
        elif r == "email":
            f_rules.append("rule.Email")
        elif r == "uuid":
            f_rules.append("rule.UUID")
        elif r == "integer":
            f_rules.append("rule.Integer")
        elif r == "numeric":
            f_rules.append("rule.Numeric")
        elif r == "boolean":
            f_rules.append("rule.Boolean")
        elif r == "json":
            f_rules.append("rule.JSON")
        elif r == "confirmed":
            f_rules.append("rule.Confirmed")
        elif r in ("date", "datetime"):
            f_rules.append("rule.Date")
        elif r == "array":
            f_rules.append("rule.List")
        elif r == "file":
            f_rules.append("rule.File")
        elif r == "image":
            f_rules.append("rule.Image")
        elif r.startswith("in:"):
            choices = [c.strip() for c in r.split(":", 1)[1].split(",") if c.strip()]
            if choices:
                args = ", ".join(_go_escape(c) for c in choices)
                f_rules.append(f"rule.In({args})")
        elif r.startswith("not_in:"):
            choices = [c.strip() for c in r.split(":", 1)[1].split(",") if c.strip()]
            if choices:
                args = ", ".join(_go_escape(c) for c in choices)
                f_rules.append(f"rule.NotIn({args})")
        elif r.startswith("regex:"):
            pat = _strip_php_regex_delims(r.split(":", 1)[1])
            if pat:
                f_rules.append(f"rule.Regex({_go_escape(pat)})")
        elif r.startswith("not_regex:"):
            pat = _strip_php_regex_delims(r.split(":", 1)[1])
            if pat:
                f_rules.append(f"rule.NotRegex({_go_escape(pat)})")
        elif r.startswith("exists:"):
            eparts = [p.strip() for p in r.split(":", 1)[1].split(",") if p.strip()]
            if eparts:
                etbl = eparts[0]
                ecol = eparts[1] if len(eparts) > 1 else cn
                f_rules.append(f"rule.Exists({_go_escape(etbl)}, {_go_escape(ecol)})")
        elif r.startswith("unique:"):
            unique_rule_str = r

    if extra_rules:
        f_rules.extend(extra_rules)

    if cn in unique_cols or unique_rule_str is not None:
        f_rules.append(_go_unique_rule_expr(cn, table_name or f"{model_name.lower()}s", model_name, unique_rule_str, field_meta))

    # M53: NEVER force rule.Min(1) on integer columns and NEVER force rule.Required when omitted!
    return go_t, f_rules, ("is_required" if "required" in raw_rs else "optional"), is_num


def _resolve_with_relations(
    with_relations: list[str],
    tbl: str,
    cols: dict[str, Any],
    meta: dict[str, Any],
    eff_tables: dict[str, Any],
    valid_model_tables: set[str],
) -> list[dict[str, str]]:
    """Resolve model $with relation names to concrete belongs_to or has_many query specs."""
    sing = _singular(tbl)
    pk_cols = [str(c) for c in (meta.get("primary_key") or [])]
    pk_col = pk_cols[0] if pk_cols else ("id" if "id" in cols else "")
    fk_by_col: dict[str, dict[str, Any]] = {}
    for fk in _normalize_foreign_keys(meta):
        if len(fk.get("columns") or []) == 1 and not fk.get("incomplete"):
            fk_by_col[str(fk["columns"][0])] = fk
    resolved: list[dict[str, str]] = []
    seen_rel: set[str] = set()
    for raw_rel in with_relations:
        rel = str(raw_rel).strip().split(".")[0]
        if not rel or rel in seen_rel:
            continue
        seen_rel.add(rel)
        fk_col = f"{rel}_id"
        if fk_col in cols:
            fk_info = fk_by_col.get(fk_col)
            target_tbl = str((fk_info or {}).get("table") or "")
            if target_tbl not in valid_model_tables:
                for cand in (f"{rel}s", rel, f"{rel}es"):
                    if cand in valid_model_tables:
                        target_tbl = cand
                        break
            if target_tbl in valid_model_tables:
                t_meta = eff_tables.get(target_tbl) or {}
                t_pks = [str(c) for c in (t_meta.get("primary_key") or [])]
                t_pk = str(((fk_info or {}).get("references") or [None])[0] or (t_pks[0] if t_pks else "id"))
                fk_kind = _col_kind_flags(fk_col, cols.get(fk_col, {}))
                fk_opt = not bool((cols.get(fk_col) or {}).get("notnull", True))
                resolved.append({
                    "name": rel,
                    "kind": "belongs_to",
                    "target_table": target_tbl,
                    "target_model": _pascal_case(_singular(target_tbl)),
                    "target_pk": t_pk,
                    "local_col": fk_col,
                    "col_kind": fk_kind,
                    "nullable": "1" if fk_opt else "0",
                })
                continue
        child_tbl = rel if rel in valid_model_tables else (f"{rel}s" if f"{rel}s" in valid_model_tables else "")
        if child_tbl and pk_col:
            c_cols = (eff_tables.get(child_tbl) or {}).get("columns") or {}
            child_fk = f"{sing}_id"
            if child_fk in c_cols:
                resolved.append({
                    "name": rel,
                    "kind": "has_many",
                    "target_table": child_tbl,
                    "target_model": _pascal_case(_singular(child_tbl)),
                    "target_pk": child_fk,
                    "local_col": pk_col,
                    "col_kind": _col_kind_flags(pk_col, cols.get(pk_col, {})),
                    "nullable": "0",
                })
    return resolved


def _rust_migration_tx_type(target_root: Path) -> str:
    """Detect whether target laravel-rust expects `Transaction` (>=0.3) or `AnyTransaction` (<=0.2)."""
    mig_dir = target_root / "database" / "migrations"
    if mig_dir.is_dir():
        for p in sorted(mig_dir.glob("*.rs"))[:8]:
            try:
                txt = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "AnyTransaction<" in txt:
                return "AnyTransaction"
            if "Transaction<" in txt:
                return "Transaction"
    lock_path = target_root / "Cargo.lock"
    if lock_path.is_file():
        ltxt = lock_path.read_text(encoding="utf-8", errors="replace")
        if re.search(r'name\s*=\s*"laravel-rust(?:-database)?"\s*\nversion\s*=\s*"0\.[12]\.', ltxt):
            return "AnyTransaction"
        if re.search(r'name\s*=\s*"laravel-rust(?:-database)?"\s*\nversion\s*=\s*"0\.[3-9]', ltxt):
            return "Transaction"
    cargo_path = target_root / "Cargo.toml"
    if cargo_path.is_file():
        ctxt = cargo_path.read_text(encoding="utf-8", errors="replace")
        if re.search(r'laravel-rust[^\n]*["\']\s*[=~^]?\s*0\.[12](?:\.\d+)?["\']', ctxt):
            return "AnyTransaction"
    return "Transaction"


def generate_from_audit(
    audit_dir: Path | str,
    target_dir: Path | str,
    kind: str,
    *,
    allow_overwrite: bool = False,
    approved_route_removals: list[str] | None = None,
) -> dict[str, Any]:
    """Generate native Go (`go.laravel.com`) or Rust (`laravel-rust`) migrations, models, handlers, routes, and tests safely."""
    if kind not in ("go", "rust"):
        raise ValueError(f"Unsupported target kind: {kind}")

    a_root = Path(audit_dir).resolve()
    t_root = Path(target_dir).resolve()
    inventory = json.loads((a_root / "inventory.json").read_text(encoding="utf-8"))
    database = json.loads((a_root / "database.json").read_text(encoding="utf-8"))

    eff_raw: dict[str, Any] = database.get("effective_schema") or {}
    eff_tables: dict[str, Any] = eff_raw.get("tables") if isinstance(eff_raw.get("tables"), dict) else eff_raw
    app_tables, ext_framework_tables = _select_migration_tables(eff_tables)
    ordered_tables = _topological_table_order(app_tables)
    ordered_app_tables = {t: app_tables[t] for t in ordered_tables}
    mig_files = list(database.get("migrations") or [])
    schema_dump_tables = {str(t) for t in (database.get("schema_dump_tables") or [])}
    baseline_prefix = _compute_baseline_prefix(mig_files)
    db_conn_cfg = (
        (inventory.get("config_policies") or {}).get("database")
        or inventory.get("database")
        or database
        or {}
    )
    default_db_drv = str(
        db_conn_cfg.get("default_driver")
        or db_conn_cfg.get("default_connection")
        or db_conn_cfg.get("driver")
        or ""
    ).strip().lower()
    is_mysql_default = default_db_drv in ("mysql", "mariadb")

    stage_dir = (a_root.parent / "generated" / kind) if a_root.parent.name == ".laravel-migrate" else (t_root.parent / ".laravel-migrate-generated" / kind)
    manifest_path = stage_dir / "manifest.json"
    prior_manifest: dict[str, str] = {}
    if manifest_path.is_file():
        try:
            loaded_m = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded_m, dict) and isinstance(loaded_m.get("files"), dict):
                prior_manifest = {str(k): str(v) for k, v in loaded_m["files"].items()}
        except (OSError, json.JSONDecodeError):
            prior_manifest = {}
    new_manifest: dict[str, str] = dict(prior_manifest)
    backup_dir = stage_dir / "backups" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    generated_files: list[str] = []
    skipped_files: list[str] = []
    conflicts: list[dict[str, Any]] = []
    diffs: dict[str, str] = {}

    def _write(rel: str, content: str) -> bool:
        return _safe_write_generated_file(
            t_root,
            rel,
            content,
            stage_dir=stage_dir,
            backup_dir=backup_dir,
            prior_manifest=prior_manifest,
            new_manifest=new_manifest,
            allow_overwrite=allow_overwrite,
            conflicts=conflicts,
            diffs=diffs,
            generated_files=generated_files,
            skipped_files=skipped_files,
        )

    res_tables = _detect_api_resources(inventory, ordered_app_tables)
    route_mappings = _build_route_mappings(
        inventory,
        res_tables,
        set(approved_route_removals or []),
    )

    incomplete_fks: list[dict[str, Any]] = []

    if kind == "go":
        mod_name = _read_go_module_name(t_root)
        mig_dir = t_root / "database" / "migrations"
        mig_dir.mkdir(parents=True, exist_ok=True)
        reg_entries: list[tuple[str, str]] = []
        existing_migs = mig_dir / "migrations.go"
        if existing_migs.is_file():
            for m in re.finditer(r'\{\s*Name:\s*"([^"]+)",\s*Run:\s*([A-Za-z0-9_]+)\s*\}', existing_migs.read_text(encoding="utf-8")):
                reg_entries.append((m.group(1), m.group(2)))

        created_so_far: set[str] = {t for t in FRAMEWORK_MANAGED_TABLES if t in eff_tables}
        deferred_fks: list[tuple[str, dict[str, Any]]] = []
        gen_mig_entries: list[tuple[str, str]] = []
        used_mig_stems: set[str] = set()

        # Emit topological create-table migrations; defer cyclic, composite, or forward FKs to post-create Alter
        for idx, tbl in enumerate(ordered_tables, start=1):
            ts_stem = _migration_stem_for_table(
                tbl, idx, mig_files, used_mig_stems, schema_dump_tables, baseline_prefix
            )
            meta = ordered_app_tables[tbl]
            fn_name = f"create{_pascal_case(tbl)}Table"
            pk_cols = [str(c) for c in (meta.get("primary_key") or [])]
            cols = meta.get("columns") or {}
            if not pk_cols and "id" in cols:
                pk_cols = ["id"]

            inline_fk_map: dict[str, dict[str, Any]] = {}
            incomplete_fk_comments: list[str] = []
            for fk in _normalize_foreign_keys(meta):
                if fk.get("incomplete"):
                    incomplete_fks.append(
                        {
                            "table": tbl,
                            "columns": fk["columns"],
                            "references_table": fk["table"],
                            "references_columns": fk["references"],
                            "status": "unsupported",
                            "reason": "incomplete_foreign_key_metadata",
                        }
                    )
                    incomplete_fk_comments.append(
                        f"\t\t// UNSUPPORTED_INCOMPLETE_FK: columns={fk['columns']} references={fk['table']}({fk['references']})"
                    )
                    continue
                can_inline = (
                    len(fk["columns"]) == 1
                    and len(fk["references"]) == 1
                    and fk["table"] in created_so_far
                    and fk["table"] != tbl
                    and not fk["deferrable"]
                    and fk["validated"]
                )
                if can_inline and fk["columns"][0] not in inline_fk_map:
                    inline_fk_map[fk["columns"][0]] = fk
                else:
                    deferred_fks.append((tbl, fk))

            unique_cols = _extract_unique_cols(meta)
            has_timestamps = "created_at" in cols and "updated_at" in cols
            col_lines: list[str] = []
            uses_db = False
            for col_name, col_meta in cols.items():
                if has_timestamps and col_name in ("created_at", "updated_at"):
                    continue
                c_line, c_db = _render_go_schema_column(col_name, col_meta, pk_cols, inline_fk_map, unique_cols)
                uses_db = uses_db or c_db
                col_lines.append(c_line)
            if has_timestamps:
                col_lines.append("\t\ttable.Timestamps()")

            if len(pk_cols) > 1:
                pk_args = ", ".join(_go_escape(c) for c in pk_cols)
                col_lines.append(f"\t\ttable.Primary({pk_args})")

            raw_index_sqls: list[str] = []
            for ix in _extract_indexes(meta):
                if ix["unique"] and len(ix["columns"]) == 1 and ix["columns"][0] in unique_cols:
                    continue
                if ix["where"] or ix["expressions"] or ix["include"] or ix["orders"] or ix["deferrable"]:
                    raw_index_sqls.append(_build_index_raw_sql(tbl, ix))
                    uses_db = True
                elif ix["unique"]:
                    ix_args = ", ".join(_go_escape(c) for c in ix["columns"])
                    line = f"\t\ttable.Unique({ix_args})"
                    if ix["name"]:
                        line += f".Name({_go_escape(ix['name'])})"
                    col_lines.append(line)
                elif ix["kind"] == "fulltext":
                    ix_args = ", ".join(_go_escape(c) for c in ix["columns"])
                    col_lines.append(f"\t\ttable.FullText({ix_args})")
                elif ix["kind"] == "spatial":
                    ix_args = ", ".join(_go_escape(c) for c in ix["columns"])
                    col_lines.append(f"\t\ttable.SpatialIndex({ix_args})")
                else:
                    ix_args = ", ".join(_go_escape(c) for c in ix["columns"])
                    line = f"\t\ttable.Index({ix_args})"
                    if ix["algorithm"]:
                        line += f".Algorithm({_go_escape(ix['algorithm'])})"
                    if ix["name"]:
                        line += f".Name({_go_escape(ix['name'])})"
                    col_lines.append(line)

            for chk in meta.get("checks") or []:
                if isinstance(chk, dict) and chk.get("name") and chk.get("condition"):
                    col_lines.append(f"\t\ttable.Check({_go_escape(str(chk['name']))}, {_go_escape(str(chk['condition']))})")
            col_lines.extend(incomplete_fk_comments)

            imp_lines = ['\t"context"', ""]
            if uses_db:
                imp_lines.append('\t"go.laravel.com/db"')
            imp_lines.append('\t"go.laravel.com/schema"')
            lines: list[str] = [
                "package migrations",
                "",
                "import (",
                *imp_lines,
                ")",
                "",
                f"func {fn_name}(ctx context.Context) error {{",
                f'\tif err := schema.Create(ctx, "{tbl}", func(table *schema.Blueprint) {{',
                *col_lines,
                "\t}); err != nil {",
                "\t\treturn err",
                "\t}",
            ]
            for sql_stmt in raw_index_sqls:
                lines.extend([f"\tif _, err := db.Exec(ctx, {_go_escape(sql_stmt)}); err != nil {{", "\t\treturn err", "\t}"])
            lines.extend(["\treturn nil", "}"])

            _write(f"database/migrations/{ts_stem}.go", "\n".join(lines) + "\n")
            created_so_far.add(tbl)
            gen_mig_entries.append((ts_stem, fn_name))
            if all(existing_name != ts_stem for existing_name, _ in reg_entries):
                reg_entries.append((ts_stem, fn_name))

        # M55: Emit framework table extensions (custom columns/indexes/FKs on users, etc.)
        for fw_idx, (tbl, ext) in enumerate(ext_framework_tables.items(), start=1):
            ts_stem = f"2026_12_05_90{fw_idx:04d}_extend_{tbl}_table"
            fn_name = f"extend{_pascal_case(tbl)}Table"
            uses_db = False
            col_lines = []
            ext_raw_sqls: list[str] = []
            for cn, cm in ext["columns"].items():
                c_line, c_db = _render_go_schema_column(cn, cm, [], {}, set())
                uses_db = uses_db or c_db
                col_lines.append(c_line)
            for ix in ext["indexes"]:
                if ix["where"] or ix["expressions"] or ix["include"] or ix["orders"] or ix["deferrable"]:
                    uses_db = True
                    ext_raw_sqls.append(_build_index_raw_sql(tbl, ix))
                elif ix["unique"]:
                    col_lines.append(f"\t\ttable.Unique({', '.join(_go_escape(c) for c in ix['columns'])})")
                else:
                    col_lines.append(f"\t\ttable.Index({', '.join(_go_escape(c) for c in ix['columns'])})")
            for fk in ext["foreign_keys"]:
                if fk.get("incomplete"):
                    incomplete_fks.append(
                        {
                            "table": tbl,
                            "columns": fk["columns"],
                            "references_table": fk["table"],
                            "references_columns": fk["references"],
                            "status": "unsupported",
                            "reason": "incomplete_foreign_key_metadata",
                        }
                    )
                    col_lines.append(
                        f"\t\t// UNSUPPORTED_INCOMPLETE_FK: columns={fk['columns']} references={fk['table']}({fk['references']})"
                    )
                    continue
                deferred_fks.append((tbl, fk))
            if ext_raw_sqls:
                uses_db = True
            imp_lines = ['\t"context"', ""]
            if uses_db:
                imp_lines.append('\t"go.laravel.com/db"')
            imp_lines.append('\t"go.laravel.com/schema"')
            lines = [
                "package migrations",
                "",
                "import (",
                *imp_lines,
                ")",
                "",
                f"func {fn_name}(ctx context.Context) error {{",
                f'\tif err := schema.Alter(ctx, "{tbl}", func(table *schema.Blueprint) {{',
                *col_lines,
                "\t}); err != nil {",
                "\t\treturn err",
                "\t}",
                *[f'\tif _, err := db.Exec(ctx, {_go_escape(stmt)}); err != nil {{ return err }}' for stmt in ext_raw_sqls],
                "\treturn nil",
                "}",
            ]
            _write(f"database/migrations/{ts_stem}.go", "\n".join(lines) + "\n")
            gen_mig_entries.append((ts_stem, fn_name))
            if all(existing_name != ts_stem for existing_name, _ in reg_entries):
                reg_entries.append((ts_stem, fn_name))

        # M55: Deferred foreign keys migration (composite, cyclic, forward, or deferrable FKs)
        if deferred_fks:
            ts_stem = "9999_12_31_000001_add_deferred_foreign_keys"
            fn_name = "addDeferredForeignKeys"
            by_tbl: dict[str, list[dict[str, Any]]] = {}
            for tbl, fk in deferred_fks:
                by_tbl.setdefault(tbl, []).append(fk)
            fk_blocks: list[str] = []
            for tbl, fks in by_tbl.items():
                fk_blocks.append(f'\tif err := schema.Alter(ctx, "{tbl}", func(table *schema.Blueprint) {{')
                for fk in fks:
                    cols_s = ", ".join(_go_escape(c) for c in fk["columns"])
                    refs_s = ", ".join(_go_escape(c) for c in fk["references"])
                    chain = f'\t\ttable.Foreign({cols_s}).References({_go_escape(fk["table"])}, {refs_s})'
                    if fk.get("name"):
                        chain += f".Name({_go_escape(fk['name'])})"
                    if fk.get("on_delete") == "cascade":
                        chain += ".CascadeOnDelete()"
                    elif fk.get("on_delete") == "set null":
                        chain += ".NullOnDelete()"
                    elif fk.get("on_delete") == "restrict":
                        chain += ".RestrictOnDelete()"
                    if fk.get("on_update") == "cascade":
                        chain += ".CascadeOnUpdate()"
                    elif fk.get("on_update") == "set null":
                        chain += ".NullOnUpdate()"
                    elif fk.get("on_update") == "restrict":
                        chain += ".RestrictOnUpdate()"
                    if fk.get("deferrable"):
                        chain += ".Deferrable()"
                    fk_blocks.append(chain)
                fk_blocks.extend(["\t}); err != nil {", "\t\treturn err", "\t}"])
            lines = [
                "package migrations",
                "",
                "import (",
                '\t"context"',
                "",
                '\t"go.laravel.com/schema"',
                ")",
                "",
                f"func {fn_name}(ctx context.Context) error {{",
                *fk_blocks,
                "\treturn nil",
                "}",
            ]
            _write(f"database/migrations/{ts_stem}.go", "\n".join(lines) + "\n")
            gen_mig_entries.append((ts_stem, fn_name))
            if all(existing_name != ts_stem for existing_name, _ in reg_entries):
                reg_entries.append((ts_stem, fn_name))

        # Non-destructive registration via init() so existing migrations.go is never blindly overwritten
        gen_mig_reg_lines = [
            "package migrations",
            "",
            'import "go.laravel.com/db"',
            "",
            "func init() {",
            "\texisting := make(map[string]bool, len(All))",
            "\tfor _, m := range All {",
            "\t\texisting[m.Name] = true",
            "\t}",
            "\tfor _, gm := range []db.Migration{",
            *[f'\t\t{{Name: "{n}", Run: {f}}},' for n, f in gen_mig_entries],
            "\t} {",
            "\t\tif !existing[gm.Name] {",
            "\t\t\tAll = append(All, gm)",
            "\t\t}",
            "\t}",
            "}",
        ]
        _write("database/migrations/laravel_migrate_generated.go", "\n".join(gen_mig_reg_lines) + "\n")
        if not existing_migs.is_file():
            reg_lines = [
                "package migrations",
                "",
                'import "go.laravel.com/db"',
                "",
                "var All = []db.Migration{}",
            ]
            _write("database/migrations/migrations.go", "\n".join(reg_lines) + "\n")

        # Emit Go models for app tables + extended framework tables
        model_sources: dict[str, dict[str, Any]] = dict(ordered_app_tables)
        for tbl, ext in ext_framework_tables.items():
            model_sources[tbl] = ext["full_meta"]
        models_dir = t_root / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        for tbl, meta in model_sources.items():
            sing = _singular(tbl)
            m_name = _pascal_case(sing)
            traits = _collect_model_traits(inventory, tbl, meta)
            hidden_cols: set[str] = traits["hidden_cols"]
            pk_set = set(meta.get("primary_key") or [])
            rel_m = f"models/{sing}.go"
            existing_m_file = t_root / rel_m
            if tbl in ext_framework_tables and existing_m_file.is_file():
                merged = _merge_extended_go_model(
                    existing_m_file.read_text(encoding="utf-8"),
                    m_name,
                    ext_framework_tables[tbl]["columns"],
                    pk_set,
                    hidden_cols=hidden_cols,
                )
                if merged is not None:
                    _write(rel_m, merged)
                    continue
            cols = _apply_model_casts_to_columns(meta.get("columns") or {}, traits["casts"])
            imp_set: set[str] = set()
            field_lines: list[str] = []
            slice_init_lines: list[str] = []
            pk_list_go = [str(c) for c in (meta.get("primary_key") or []) if str(c).strip()]
            single_non_id_pk = len(pk_list_go) == 1 and pk_list_go[0] != "id"
            route_key_go = traits.get("route_key") or (pk_list_go[0] if pk_list_go else "id")
            for cn, cm in cols.items():
                go_t, f_imps = _col_go_type(cn, cm, cn in pk_set)
                imp_set.update(f_imps)
                f_pascal = "ID" if (single_non_id_pk and cn == pk_list_go[0]) else _pascal_case(cn)
                db_tag = f' db:"{cn}"' if (single_non_id_pk and cn == pk_list_go[0]) else ""
                dflt_tag = ' db:",default"' if cm.get("default") is not None else ""
                if cm.get("default") is not None and db_tag:
                    db_tag = ""
                    dflt_tag = f' db:"{cn},default"'
                j_name = "-" if (cn in hidden_cols or cm.get("hashed_cast")) else cn
                field_lines.append(f'\t{f_pascal} {go_t} `json:"{j_name}"{db_tag}{dflt_tag}`')
                if go_t.startswith("[]"):
                    slice_init_lines.append(f"\tif m.{f_pascal} == nil {{ m.{f_pascal} = make({go_t}, 0) }}")
            m_lines = ["package models", ""]
            stdlib_imps = sorted(i for i in imp_set if "." not in i)
            pkg_imps = sorted(i for i in imp_set if "." in i)
            if stdlib_imps or pkg_imps:
                m_lines.append("import (")
                for si in stdlib_imps:
                    m_lines.append(f'\t"{si}"')
                if stdlib_imps and pkg_imps:
                    m_lines.append("")
                for pi in pkg_imps:
                    m_lines.append(f'\t"{pi}"')
                m_lines.extend([")", ""])
            m_lines.append(f"type {m_name} struct {{")
            m_lines.extend(field_lines)
            m_lines.append("}")
            m_lines.extend([
                "",
                f"func ({m_name}) TableName() string {{ return {_go_escape(tbl)} }}",
                f"func ({m_name}) RouteKeyName() string {{ return {_go_escape(str(route_key_go))} }}",
            ])
            if traits.get("with_relations"):
                with_lits = ", ".join(_go_escape(str(w)) for w in traits["with_relations"])
                m_lines.append(f"func ({m_name}) DefaultWith() []string {{ return []string{{{with_lits}}} }}")
            if traits.get("appends"):
                app_lits = ", ".join(_go_escape(str(a)) for a in traits["appends"])
                m_lines.append(f"func ({m_name}) AppendsFields() []string {{ return []string{{{app_lits}}} }}")
            if slice_init_lines:
                m_lines.extend([
                    "",
                    f"func (m *{m_name}) EnsureNonNilSlices() {{",
                    *slice_init_lines,
                    "}",
                ])
            _write(f"models/{sing}.go", "\n".join(m_lines) + "\n")

        # Emit native Go API handlers, validation structs, transaction writes, routes & tests
        route_imports: list[str] = []
        route_regs: list[str] = []
        sanctum_route_regs: list[str] = []
        go_rbac_route_groups: dict[tuple[bool, tuple[str, ...]], list[str]] = {}
        for tbl in res_tables:
            meta = ordered_app_tables[tbl]
            sing = _singular(tbl)
            m_name = _pascal_case(sing)
            pkg = re.sub(r"[^a-z0-9]+", "", tbl.lower()) or "items"
            cols = meta.get("columns") or {}
            pk_cols = [str(c) for c in (meta.get("primary_key") or [])]
            pk_set = set(pk_cols)
            order_col = pk_cols[0] if pk_cols else (next(iter(cols)) if cols else "id")
            unique_cols = _extract_unique_cols(meta)
            split_rules = _collect_split_rules_for_table(inventory, sing, tbl)
            col_rules = split_rules["store"]
            upd_col_rules_map = split_rules["update"]

            traits = _collect_model_traits(inventory, tbl, meta)
            cols = _apply_model_casts_to_columns(meta.get("columns") or {}, traits["casts"])
            hidden_cols: set[str] = traits["hidden_cols"]
            soft_deletes: bool = traits["soft_deletes"]
            pagination_mode: str | None = traits["pagination_mode"]
            uses_api_resource: bool = traits["uses_api_resource"]
            response_wrapper: str | None = traits.get("response_wrapper")
            resource_wire_keys: list[str] = list(traits.get("resource_wire_keys") or [])
            json_without_wrapping: bool = bool(traits.get("json_without_wrapping"))
            valid_model_tables_go = set(ordered_app_tables.keys()) | set(ext_framework_tables.keys())
            with_rel_specs_go = _resolve_with_relations(
                list(traits.get("with_relations") or []),
                tbl,
                cols,
                meta,
                eff_tables,
                valid_model_tables_go,
            )
            appends_go = [str(a).strip() for a in (traits.get("appends") or []) if str(a).strip()]
            has_wire_proj: bool = bool(resource_wire_keys or with_rel_specs_go or appends_go)
            default_per_page: int = int(traits.get("per_page") or 15)
            requires_sanctum: bool = traits["requires_sanctum"]
            requires_verified: bool = bool(traits.get("requires_verified"))
            route_authz_rules: list[str] = list(traits.get("route_authz_rules") or [])
            policy_match_go = traits.get("policy_match") if requires_sanctum else None
            pol_abilities_go = (policy_match_go or {}).get("abilities") or set()
            has_pol_view_go = bool(policy_match_go and "view" in pol_abilities_go)
            has_pol_upd_go = bool(policy_match_go and "update" in pol_abilities_go)
            has_pol_del_go = bool(policy_match_go and "delete" in pol_abilities_go)
            has_any_pol_go = has_pol_view_go or has_pol_upd_go or has_pol_del_go
            has_async_ev_mod_go = bool(
                (inventory.get("event_details") or inventory.get("events") or inventory.get("observers"))
                or any(
                    isinstance(m_d, dict) and m_d.get("observed_by")
                    for m_d in (inventory.get("model_details") or {}).values()
                )
            )
            obs_go: list[str] = list(traits.get("observers") or []) if has_async_ev_mod_go else []
            ev_map_go: dict[str, list[str]] = dict(traits.get("model_events") or {}) if has_async_ev_mod_go else {}
            ev_created_go = list(ev_map_go.get("created") or [])
            ev_updated_go = list(ev_map_go.get("updated") or [])
            ev_deleted_go = list(ev_map_go.get("deleted") or [])
            has_lifecycle_go = bool(
                obs_go or ev_created_go or (len(pk_cols) <= 1 and (ev_updated_go or ev_deleted_go))
            )
            has_tenant_id: bool = traits["has_tenant_id"]
            tenant_col: str | None = traits.get("tenant_col")
            route_key: str | None = traits.get("route_key")
            route_mount_path: str = str(traits.get("route_mount_path") or tbl)
            has_single_pk = len(pk_cols) <= 1
            single_pk_col_go = pk_cols[0] if pk_cols else "id"
            go_pk_field_name = "ID" if (len(pk_cols) == 1 and single_pk_col_go != "id") else _pascal_case(single_pk_col_go)
            nested_p = traits.get("nested_parent")
            if not (nested_p and nested_p.get("parent_table") in eff_tables):
                nested_p = None
            has_slice_fields_go = any(_col_go_type(c_n, c_m, False)[0].startswith("[]") for c_n, c_m in cols.items())

            writable_cols = _filter_writable_columns(cols, pk_set, traits)
            has_hashed_cols_go = any(bool(cm.get("hashed_cast")) for _, cm in writable_cols)
            has_encrypted_cols_go = any(bool(cm.get("encrypted_cast")) for _, cm in writable_cols)
            field_is_ptr: dict[str, bool] = {}
            field_meta: dict[str, tuple[str, bool]] = {}
            update_field_meta: dict[str, tuple[str, bool]] = {}
            for cn, cm in writable_cols:
                raw_rs = col_rules.get(cn, [])
                is_ptr = ("nullable" in raw_rs) or ("sometimes" in raw_rs) or (not bool(cm.get("notnull", True)))
                field_is_ptr[cn] = is_ptr
                raw_go_t, _ = _col_go_type(cn, cm, False, force_nullable=False)
                field_meta[cn] = (raw_go_t.lstrip("*"), is_ptr)
                update_field_meta[cn] = (raw_go_t.lstrip("*"), True)

            prohibits_map: dict[str, list[str]] = {}
            update_prohibits_map: dict[str, list[str]] = {}
            for cn, _ in writable_cols:
                for r in col_rules.get(cn, []):
                    if r.startswith("prohibits:"):
                        targets = [p.strip() for p in r.split(":", 1)[1].split(",") if p.strip()]
                        cond = _go_field_presence_expr(cn, field_meta)
                        for tgt in targets:
                            prohibits_map.setdefault(tgt, []).append(f"rule.When({cond}, rule.Prohibited)")
                for r in upd_col_rules_map.get(cn, []):
                    if r.startswith("prohibits:"):
                        targets = [p.strip() for p in r.split(":", 1)[1].split(",") if p.strip()]
                        upd_cond = _go_field_presence_expr(cn, update_field_meta).replace("f.", "form.")
                        for tgt in targets:
                            update_prohibits_map.setdefault(tgt, []).append(f"rule.When({upd_cond}, rule.Prohibited)")

            form_fields: list[str] = []
            update_form_fields: list[str] = []
            rule_lines: list[str] = []
            update_rule_lines: list[str] = []
            assign_lines: list[str] = []
            ptr_unwrap_lines: list[str] = []
            update_val_lines: list[str] = []
            hashed_store_lines: list[str] = []
            encrypted_store_lines: list[str] = []
            sample_valid_map: list[str] = []
            req_fields: list[str] = []
            handler_type_imps: set[str] = set()
            filter_cols, sort_cols = _compute_filter_sort_cols(cols, hidden_cols, traits, pk_cols)
            has_restore = bool(traits.get("has_restore_action") and soft_deletes and has_single_pk)
            writable_names_go = {wcn for wcn, _ in writable_cols}

            for cn, cm in writable_cols:
                raw_rs = col_rules.get(cn, [])
                raw_upd_rs = upd_col_rules_map.get(cn, [r for r in raw_rs if r != "required"])
                go_t, f_rules, req_kind, _ = _resolve_go_handler_field_spec(
                    cn,
                    cm,
                    raw_rs,
                    unique_cols,
                    m_name,
                    field_meta,
                    table_name=tbl,
                    extra_rules=prohibits_map.get(cn),
                )
                upd_go_t = go_t if go_t.startswith("*") else f"*{go_t}"
                _, f_upd_raw_rules, _, _ = _resolve_go_handler_field_spec(
                    cn,
                    cm,
                    raw_upd_rs,
                    unique_cols,
                    m_name,
                    update_field_meta,
                    table_name=tbl,
                    extra_rules=update_prohibits_map.get(cn),
                )
                _, f_imps = _col_go_type(cn, cm, False, force_nullable=field_is_ptr[cn])
                handler_type_imps.update(f_imps)
                fp = _pascal_case(cn)
                form_fields.append(f'\t{fp} {go_t} `json:"{cn}"`')
                if "confirmed" in raw_rs and f"{cn}_confirmation" not in writable_names_go:
                    form_fields.append(f'\t{fp}Confirmation string `json:"{cn}_confirmation"`')
                update_form_fields.append(f'\t{fp} {upd_go_t} `json:"{cn}"`')
                if f_rules:
                    rule_lines.append(f"\t\trule.Field(&f.{fp}, {', '.join(f_rules)}),")
                else:
                    rule_lines.append(f"\t\trule.Field(&f.{fp}),")

                upd_rules: list[str] = []
                for ur in f_upd_raw_rules:
                    ur_norm = re.sub(r"\bf\.([A-Z][A-Za-z0-9_]*)", r"form.\1", ur)
                    if ur_norm.startswith("model.Unique["):
                        if single_pk_col_go != "id":
                            upd_rules.append(
                                f'rule.Unique({_go_escape(tbl)}, {_go_escape(cn)}).WhereGroup(func(q *db.Query) *db.Query {{ return q.Where({_go_escape(single_pk_col_go)}, "<>", item.{go_pk_field_name}) }})'
                            )
                        else:
                            upd_rules.append(f"model.Unique[models.{m_name}]().Ignore(&item)")
                    elif ur_norm.startswith("rule.Unique(") and ".Ignore(" not in ur_norm and ".WhereGroup(" not in ur_norm:
                        if single_pk_col_go != "id":
                            upd_rules.append(
                                f'{ur_norm}.WhereGroup(func(q *db.Query) *db.Query {{ return q.Where({_go_escape(single_pk_col_go)}, "<>", item.{go_pk_field_name}) }})'
                            )
                        else:
                            upd_rules.append(f"{ur_norm}.Ignore(&item)")
                    else:
                        upd_rules.append(ur_norm)
                if upd_rules:
                    update_rule_lines.append(f"\t\trule.Field(&form.{fp}, {', '.join(upd_rules)}),")

                # Handle FormRequest nullable/sometimes pointer -> non-pointer model column safely,
                # and ALWAYS keep UpdateForm fields pointer-typed so partial PATCH never zero-clobbers omitted columns.
                model_go_t, _ = _col_go_type(cn, cm, False, force_nullable=False)
                is_hashed_col = bool(cm.get("hashed_cast"))
                is_enc_col = bool(cm.get("encrypted_cast"))
                if is_hashed_col:
                    if not model_go_t.startswith("*"):
                        ptr_expr = f"*form.{fp}" if go_t.startswith("*") else f"form.{fp}"
                        hashed_store_lines.extend([
                            f'\tif hashedVal, herr := hash.Make(ctx, {ptr_expr}); herr == nil {{ item.{fp} = hashedVal }} else {{ return models.{m_name}{{}}, herr }}',
                        ])
                        update_val_lines.extend([
                            f"\tif form.{fp} != nil {{",
                            f'\t\thashedVal, herr := hash.Make(r, *form.{fp})',
                            f"\t\tif herr != nil {{ return web.Fail(herr) }}",
                            f'\t\tvals["{cn}"] = hashedVal',
                            "\t}",
                        ])
                    else:
                        ptr_expr = f"*form.{fp}" if go_t.startswith("*") else f"form.{fp}"
                        if go_t.startswith("*"):
                            hashed_store_lines.extend([
                                f"\tif form.{fp} != nil {{",
                                f"\t\tif hashedVal, herr := hash.Make(ctx, {ptr_expr}); herr == nil {{ item.{fp} = &hashedVal }} else {{ return models.{m_name}{{}}, herr }}",
                                "\t}",
                            ])
                        else:
                            hashed_store_lines.append(
                                f"\tif hashedVal, herr := hash.Make(ctx, {ptr_expr}); herr == nil {{ item.{fp} = &hashedVal }} else {{ return models.{m_name}{{}}, herr }}"
                            )
                        update_val_lines.extend([
                            f"\tif form.{fp} != nil {{",
                            f"\t\thashedVal, herr := hash.Make(r, *form.{fp})",
                            f"\t\tif herr != nil {{ return web.Fail(herr) }}",
                            f'\t\tvals["{cn}"] = hashedVal',
                            "\t}",
                        ])
                elif is_enc_col:
                    plain_expr = f"string(*form.{fp})" if (go_t == "*json.RawMessage") else (f"string(form.{fp})" if go_t == "json.RawMessage" else (f"*form.{fp}" if go_t.startswith("*") else f"form.{fp}"))
                    upd_plain_expr = f"string(*form.{fp})" if ("json.RawMessage" in go_t) else f"*form.{fp}"
                    if not model_go_t.startswith("*"):
                        assign_enc = f"item.{fp} = json.RawMessage(encVal)" if model_go_t == "json.RawMessage" else f"item.{fp} = encVal"
                        if go_t.startswith("*"):
                            encrypted_store_lines.extend([
                                f"\tif form.{fp} != nil {{",
                                f"\t\tif encVal, eerr := helpers.EncryptLaravelString(ctx, {plain_expr}); eerr == nil {{ {assign_enc} }} else {{ return models.{m_name}{{}}, eerr }}",
                                "\t}",
                            ])
                        else:
                            encrypted_store_lines.append(
                                f"\tif encVal, eerr := helpers.EncryptLaravelString(ctx, {plain_expr}); eerr == nil {{ {assign_enc} }} else {{ return models.{m_name}{{}}, eerr }}"
                            )
                        update_val_lines.extend([
                            f"\tif form.{fp} != nil {{",
                            f"\t\tencVal, eerr := helpers.EncryptLaravelString(r, {upd_plain_expr})",
                            f"\t\tif eerr != nil {{ return web.Fail(eerr) }}",
                            f'\t\tvals["{cn}"] = encVal',
                            "\t}",
                        ])
                    else:
                        if go_t.startswith("*"):
                            encrypted_store_lines.extend([
                                f"\tif form.{fp} != nil {{",
                                f"\t\tif encVal, eerr := helpers.EncryptLaravelString(ctx, {plain_expr}); eerr == nil {{ item.{fp} = &encVal }} else {{ return models.{m_name}{{}}, eerr }}",
                                "\t}",
                            ])
                        else:
                            encrypted_store_lines.append(
                                f"\tif encVal, eerr := helpers.EncryptLaravelString(ctx, {plain_expr}); eerr == nil {{ item.{fp} = &encVal }} else {{ return models.{m_name}{{}}, eerr }}"
                            )
                        update_val_lines.extend([
                            f"\tif form.{fp} != nil {{",
                            f"\t\tencVal, eerr := helpers.EncryptLaravelString(r, {upd_plain_expr})",
                            f"\t\tif eerr != nil {{ return web.Fail(eerr) }}",
                            f'\t\tvals["{cn}"] = encVal',
                            "\t}",
                        ])
                else:
                    if not model_go_t.startswith("*"):
                        update_val_lines.append(f'\tif form.{fp} != nil {{ vals["{cn}"] = *form.{fp} }}')
                    else:
                        update_val_lines.append(f'\tif form.{fp} != nil {{ vals["{cn}"] = form.{fp} }}')
                    if go_t.startswith("*") and not model_go_t.startswith("*"):
                        ptr_unwrap_lines.append(f"\t\tif form.{fp} != nil {{ item.{fp} = *form.{fp} }}")
                    elif not go_t.startswith("*"):
                        assign_lines.append(f"{fp}: form.{fp}")

                if req_kind == "is_required":
                    req_fields.append(cn)
                base_go_t = go_t.lstrip("*")
                if req_kind == "is_required" or not go_t.startswith("*"):
                    if base_go_t == "numeric.Decimal":
                        sample_valid_map.append(f'"{cn}": "19.90"')
                    elif base_go_t == "json.RawMessage":
                        sample_valid_map.append(f'"{cn}": map[string]any{{}}')
                    elif base_go_t in ("int64", "uint64", "float64"):
                        sample_valid_map.append(f'"{cn}": 2')
                    elif base_go_t == "bool":
                        sample_valid_map.append(f'"{cn}": true')
                    else:
                        sample_valid_map.append(f'"{cn}": "GEN-101"')

            stdlib_set: set[str] = {"context", "strconv", "strings"}
            if soft_deletes:
                stdlib_set.add("time")
            if has_wire_proj:
                stdlib_set.add("encoding/json")
            if appends_go:
                stdlib_set.add("fmt")
            has_pats_go = "personal_access_tokens" in eff_tables
            tenant_mem_go = _detect_tenant_membership(eff_tables, tenant_col)
            if has_tenant_id and (tenant_mem_go["pivot_table"] or tenant_mem_go["user_has_col"]) and (requires_sanctum or has_pats_go):
                stdlib_set.update({"fmt", "os"})
            if has_tenant_id and has_pats_go and not requires_sanctum:
                stdlib_set.update({"crypto/sha256", "crypto/subtle", "encoding/hex"})
            for ti in handler_type_imps:
                if "." not in ti:
                    stdlib_set.add(ti)
            h_imps = [f'\t"{i}"' for i in sorted(stdlib_set)] + ["", '\t"go.laravel.com/db"', '\t"go.laravel.com/model"']
            if has_hashed_cols_go:
                h_imps.append('\t"go.laravel.com/hash"')
            if has_encrypted_cols_go:
                h_imps.append(f'\t"{mod_name}/helpers"')
            if (has_tenant_id and requires_sanctum) or has_any_pol_go:
                h_imps.append(f'\t"{mod_name}/middleware"')
            if has_any_pol_go:
                h_imps.append(f'\t"{mod_name}/policies"')
            if has_lifecycle_go:
                h_imps.append(f'\t"{mod_name}/events"')
            for pi in sorted(i for i in handler_type_imps if "." in i):
                h_imps.append(f'\t"{pi}"')
            if writable_cols:
                h_imps.extend(['\t"go.laravel.com/validation"', '\t"go.laravel.com/validation/rule"'])
            h_imps.extend([
                '\t"go.laravel.com/web"',
                "",
                f'\t"{mod_name}/models"',
            ])

            h_lines = [
                f"package {pkg}",
                "",
                "import (",
                *h_imps,
                ")",
                "",
            ]
            if writable_cols:
                h_lines.extend(
                    [
                        f"type Store{m_name} struct {{",
                        *form_fields,
                        "}",
                        "",
                        f"type Update{m_name} struct {{",
                        *update_form_fields,
                        "}",
                        "",
                        f"func (f *Store{m_name}) Rules() validation.Rules {{",
                        "\treturn validation.For(f,",
                        *rule_lines,
                        "\t)",
                        "}",
                        "",
                    ]
                )
            if has_wire_proj:
                with_hydrate_go: list[str] = []
                for wr in with_rel_specs_go:
                    w_name = wr["name"]
                    w_mod = wr["target_model"]
                    w_tbl = wr["target_table"]
                    w_pk = wr["target_pk"]
                    l_col = wr["local_col"]
                    if wr["kind"] == "belongs_to":
                        with_hydrate_go.extend([
                            f'\tif fkVal, exists := src[{_go_escape(l_col)}]; exists && fkVal != nil {{',
                            f'\t\tif relItem, rerr := db.SelectOne[models.{w_mod}](ctx, "SELECT * FROM {w_tbl} WHERE {w_pk} = ? LIMIT 1", fkVal); rerr == nil {{',
                            f'\t\t\tout[{_go_escape(w_name)}] = relItem',
                            "\t\t} else {",
                            f'\t\t\tout[{_go_escape(w_name)}] = nil',
                            "\t\t}",
                            "\t} else {",
                            f'\t\tout[{_go_escape(w_name)}] = nil',
                            "\t}",
                        ])
                    else:
                        with_hydrate_go.extend([
                            f'\tif pkVal, exists := src[{_go_escape(l_col)}]; exists && pkVal != nil {{',
                            f'\t\trelRows, rerr := db.Select[models.{w_mod}](ctx, "SELECT * FROM {w_tbl} WHERE {w_pk} = ?", pkVal)',
                            "\t\tif rerr != nil || relRows == nil {",
                            f"\t\t\trelRows = make([]models.{w_mod}, 0)",
                            "\t\t}",
                            f'\t\tout[{_go_escape(w_name)}] = relRows',
                            "\t} else {",
                            f'\t\tout[{_go_escape(w_name)}] = make([]models.{w_mod}, 0)',
                            "\t}",
                        ])
                appends_hydrate_go: list[str] = []
                for ap in appends_go:
                    if ap == "full_name" and "first_name" in cols and "last_name" in cols:
                        appends_hydrate_go.extend([
                            f'\tif _, exists := out[{_go_escape(ap)}]; !exists {{',
                            '\t\tfn := strings.TrimSpace(fmt.Sprintf("%v", src["first_name"]))',
                            '\t\tln := strings.TrimSpace(fmt.Sprintf("%v", src["last_name"]))',
                            '\t\tif fn == "<nil>" { fn = "" }',
                            '\t\tif ln == "<nil>" { ln = "" }',
                            f'\t\tout[{_go_escape(ap)}] = strings.TrimSpace(fn + " " + ln)',
                            "\t}",
                        ])
                    else:
                        base_guess = re.sub(r"_(label|text|formatted|name)$", "", ap)
                        if base_guess in cols and base_guess != ap:
                            appends_hydrate_go.extend([
                                f'\tif _, exists := out[{_go_escape(ap)}]; !exists {{',
                                f'\t\tif bv, ok := src[{_go_escape(base_guess)}]; ok && bv != nil {{',
                                f'\t\t\tout[{_go_escape(ap)}] = fmt.Sprintf("%v", bv)',
                                "\t\t} else {",
                                f'\t\t\tout[{_go_escape(ap)}] = ""',
                                "\t\t}",
                                "\t}",
                            ])
                        else:
                            appends_hydrate_go.extend([
                                f'\tif _, exists := out[{_go_escape(ap)}]; !exists {{',
                                f'\t\t_ = fmt.Sprint("")',
                                f'\t\tout[{_go_escape(ap)}] = ""',
                                "\t}",
                            ])
                if resource_wire_keys:
                    wk_lit = ", ".join(_go_escape(wk) for wk in resource_wire_keys)
                    proj_init_lines = [
                        f"var resourceWireKeys = []string{{{wk_lit}}}",
                        "",
                        "func toResourceMap(ctx context.Context, v any) map[string]any {",
                        "\t_ = ctx",
                        "\traw, err := json.Marshal(v)",
                        "\tif err != nil {",
                        "\t\treturn map[string]any{}",
                        "\t}",
                        "\tvar src map[string]any",
                        "\tif err := json.Unmarshal(raw, &src); err != nil || src == nil {",
                        "\t\treturn map[string]any{}",
                        "\t}",
                        "\tout := make(map[string]any, len(resourceWireKeys))",
                        "\tfor _, k := range resourceWireKeys {",
                        "\t\tif val, ok := src[k]; ok {",
                        "\t\t\tout[k] = val",
                        "\t\t} else {",
                        "\t\t\tout[k] = nil",
                        "\t\t}",
                        "\t}",
                    ]
                else:
                    proj_init_lines = [
                        "func toResourceMap(ctx context.Context, v any) map[string]any {",
                        "\t_ = ctx",
                        "\traw, err := json.Marshal(v)",
                        "\tif err != nil {",
                        "\t\treturn map[string]any{}",
                        "\t}",
                        "\tvar src map[string]any",
                        "\tif err := json.Unmarshal(raw, &src); err != nil || src == nil {",
                        "\t\treturn map[string]any{}",
                        "\t}",
                        "\tout := make(map[string]any, len(src))",
                        "\tfor k, val := range src {",
                        "\t\tout[k] = val",
                        "\t}",
                    ]
                h_lines.extend([
                    *proj_init_lines,
                    *with_hydrate_go,
                    *appends_hydrate_go,
                    "\treturn out",
                    "}",
                    "",
                    f"func toResourceList(ctx context.Context, items []models.{m_name}) []map[string]any {{",
                    "\tout := make([]map[string]any, 0, len(items))",
                    "\tfor _, it := range items {",
                    "\t\tout = append(out, toResourceMap(ctx, it))",
                    "\t}",
                    "\treturn out",
                    "}",
                    "",
                ])

            def _go_single_res(var_expr: str) -> str:
                if not has_wire_proj:
                    return var_expr
                mapped = f"toResourceMap(r, {var_expr})"
                if uses_api_resource and not json_without_wrapping:
                    return f'map[string]any{{"data": {mapped}}}'
                return mapped

            tenant_go_lines: list[str] = []
            if has_tenant_id and tenant_col:
                t_raw_go, _ = _col_go_type(tenant_col, cols.get(tenant_col, {}), False, force_nullable=False)
                t_val_go = t_raw_go.lstrip("*")
                t_model_go, _ = _col_go_type(tenant_col, cols.get(tenant_col, {}), False)
                t_model_is_ptr = t_model_go.startswith("*")
                t_pascal = _pascal_case(tenant_col)
                if t_val_go == "int64":
                    parse_t_lines = [
                        "\ttidVal, perr := strconv.ParseInt(tidRaw, 10, 64)",
                        "\tif perr != nil || tidVal <= 0 {",
                        '\t\treturn 0, web.JSON(map[string]string{"message": "Invalid tenant scope."}).WithStatus(403)',
                        "\t}",
                        "\treturn tidVal, nil",
                    ]
                    zero_t = "0"
                elif t_val_go == "uint64":
                    parse_t_lines = [
                        "\ttidVal, perr := strconv.ParseUint(tidRaw, 10, 64)",
                        "\tif perr != nil || tidVal == 0 {",
                        '\t\treturn 0, web.JSON(map[string]string{"message": "Invalid tenant scope."}).WithStatus(403)',
                        "\t}",
                        "\treturn tidVal, nil",
                    ]
                    zero_t = "0"
                else:
                    parse_t_lines = ["\treturn tidRaw, nil"]
                    zero_t = '""'

                u_pk_col_t = _users_pk_col(eff_tables)
                _, u_go_uid_t, _ = _users_pk_spec(eff_tables)
                if requires_sanctum:
                    auth_uid_block = [
                        "\tuid, ok := middleware.SanctumUserID(r)",
                        "\tif !ok {",
                        f'\t\treturn {zero_t}, web.JSON(map[string]string{{"message": "Unauthenticated."}}).WithStatus(401)',
                        "\t}",
                    ]
                elif has_pats_go:
                    uid_zero_go = '""' if u_go_uid_t == "string" else "0"
                    auth_uid_block = [
                        '\tauthHdr := r.Header.Get("Authorization")',
                        '\tif !strings.HasPrefix(authHdr, "Bearer ") {',
                        f'\t\treturn {zero_t}, web.JSON(map[string]string{{"message": "This action is unauthorized."}}).WithStatus(403)',
                        "\t}",
                        '\tidPart, secret, tokOK := strings.Cut(strings.TrimSpace(strings.TrimPrefix(authHdr, "Bearer ")), "|")',
                        "\ttokID, tokErr := strconv.ParseInt(idPart, 10, 64)",
                        f'\tif !tokOK || secret == "" || tokErr != nil || tokID <= 0 {{ return {zero_t}, web.JSON(map[string]string{{"message": "This action is unauthorized."}}).WithStatus(403) }}',
                        f"\ttype tPatRow struct {{ TokenableID {u_go_uid_t} `db:\"tokenable_id\"`; Token string `db:\"token\"` }}",
                        '\tpat, perr := db.SelectOne[tPatRow](r, "SELECT tokenable_id, token FROM personal_access_tokens WHERE id = ? AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP) LIMIT 1", tokID)',
                        '\tif perr != nil {',
                        f'\t\treturn {zero_t}, web.JSON(map[string]string{{"message": "This action is unauthorized."}}).WithStatus(403)',
                        "\t}",
                        "\tsum := sha256.Sum256([]byte(secret))",
                        '\tif subtle.ConstantTimeCompare([]byte(hex.EncodeToString(sum[:])), []byte(strings.ToLower(pat.Token))) != 1 {',
                        f'\t\treturn {zero_t}, web.JSON(map[string]string{{"message": "This action is unauthorized."}}).WithStatus(403)',
                        "\t}",
                        "\tuid := pat.TokenableID",
                        f"\t_ = uid == {uid_zero_go}",
                    ]
                else:
                    auth_uid_block = []

                if tenant_mem_go["pivot_table"] and (requires_sanctum or has_pats_go):
                    piv_t = tenant_mem_go["pivot_table"]
                    piv_u = tenant_mem_go["pivot_user_col"]
                    piv_c = tenant_mem_go["pivot_tenant_col"]
                    lookup_block = [
                        "\ttype tScopeRow struct { TID string `db:\"tid\"` }",
                        '\tcastType := "TEXT"',
                        f'\tif drv := strings.ToLower(strings.TrimSpace(os.Getenv("DB_CONNECTION"))); drv == "mysql" || drv == "mariadb" || (drv == "" && {"true" if is_mysql_default else "false"}) {{',
                        '\t\tcastType = "CHAR"',
                        "\t}",
                        '\trequested := strings.TrimSpace(r.Header.Get("X-Tenant-ID"))',
                        '\tvar tidRaw string',
                        '\tif requested != "" {',
                        f'\t\tmemRow, merr := db.SelectOne[tScopeRow](r, fmt.Sprintf("SELECT CAST({piv_c} AS %s) AS tid FROM {piv_t} WHERE {piv_u} = ? AND {piv_c} = ? LIMIT 1", castType), uid, requested)',
                        f'\t\tif merr != nil || strings.TrimSpace(memRow.TID) == "" {{ return {zero_t}, web.JSON(map[string]string{{"message": "This action is unauthorized."}}).WithStatus(403) }}',
                        "\t\ttidRaw = strings.TrimSpace(memRow.TID)",
                        "\t} else {",
                        f'\t\tmemRow, merr := db.SelectOne[tScopeRow](r, fmt.Sprintf("SELECT CAST({piv_c} AS %s) AS tid FROM {piv_t} WHERE {piv_u} = ? LIMIT 1", castType), uid)',
                        f'\t\tif merr != nil || strings.TrimSpace(memRow.TID) == "" {{ return {zero_t}, web.JSON(map[string]string{{"message": "This action is unauthorized."}}).WithStatus(403) }}',
                        "\t\ttidRaw = strings.TrimSpace(memRow.TID)",
                        "\t}",
                    ]
                elif tenant_mem_go["user_has_col"] and (requires_sanctum or has_pats_go):
                    lookup_block = [
                        "\ttype tScopeRow struct { TID string `db:\"tid\"` }",
                        '\tcastType := "TEXT"',
                        f'\tif drv := strings.ToLower(strings.TrimSpace(os.Getenv("DB_CONNECTION"))); drv == "mysql" || drv == "mariadb" || (drv == "" && {"true" if is_mysql_default else "false"}) {{',
                        '\t\tcastType = "CHAR"',
                        "\t}",
                        '\trequested := strings.TrimSpace(r.Header.Get("X-Tenant-ID"))',
                        f'\tuserRow, uerr := db.SelectOne[tScopeRow](r, fmt.Sprintf("SELECT CAST({tenant_col} AS %s) AS tid FROM users WHERE {u_pk_col_t} = ? LIMIT 1", castType), uid)',
                        "\ttidRaw := strings.TrimSpace(userRow.TID)",
                        f'\tif uerr != nil || tidRaw == "" || (requested != "" && requested != tidRaw) {{',
                        f'\t\treturn {zero_t}, web.JSON(map[string]string{{"message": "This action is unauthorized."}}).WithStatus(403)',
                        "\t}",
                    ]
                else:
                    lookup_block = [
                        *(['\t_ = uid'] if (requires_sanctum or has_pats_go) else []),
                        '\ttidRaw := ""',
                        "\tif r.HasSession() {",
                        '\t\tif sv, ok := r.Session().Get("tenant_id").(string); ok {',
                        "\t\t\ttidRaw = strings.TrimSpace(sv)",
                        "\t\t}",
                        "\t}",
                        '\tif requested := strings.TrimSpace(r.Header.Get("X-Tenant-ID")); requested != "" {',
                        '\t\tif tidRaw != "" && tidRaw != requested {',
                        f'\t\t\treturn {zero_t}, web.JSON(map[string]string{{"message": "This action is unauthorized."}}).WithStatus(403)',
                        "\t\t}",
                        '\t\tif r.HasSession() || len(requested) > 0 {',
                        "\t\t\ttidRaw = requested",
                        "\t\t}",
                        "\t}",
                        '\tif tidRaw == "" {',
                        f'\t\treturn {zero_t}, web.JSON(map[string]string{{"message": "Tenant membership verification failed."}}).WithStatus(403)',
                        "\t}",
                    ]

                tenant_go_lines = [
                    f"func verifyTenantMembership(r *web.Request) ({t_val_go}, *web.Response) {{",
                    *auth_uid_block,
                    *lookup_block,
                    *parse_t_lines,
                    "}",
                    "",
                ]
                h_lines.extend(tenant_go_lines)

            nested_helper_lines: list[str] = []
            if nested_p:
                np_tbl = nested_p["parent_table"]
                np_param = nested_p["parent_param"]
                np_fk = nested_p["parent_fk"]
                np_meta = eff_tables.get(np_tbl) or {}
                np_pk = ([str(c) for c in (np_meta.get("primary_key") or [])] or ["id"])[0]
                np_fk_col_meta = cols.get(np_fk, {})
                np_go_raw, _ = _col_go_type(np_fk, np_fk_col_meta, False, force_nullable=False)
                np_go_t = np_go_raw.lstrip("*")
                np_model_ptr = _col_go_type(np_fk, np_fk_col_meta, False)[0].startswith("*")
                if np_go_t == "int64":
                    np_parse = [
                        "\tpVal, perr := strconv.ParseInt(rawParent, 10, 64)",
                        "\tif perr != nil || pVal <= 0 {",
                        '\t\treturn 0, web.JSON(map[string]string{"message": "Not Found."}).WithStatus(404)',
                        "\t}",
                    ]
                    np_zero = "0"
                elif np_go_t == "uint64":
                    np_parse = [
                        "\tpVal, perr := strconv.ParseUint(rawParent, 10, 64)",
                        "\tif perr != nil || pVal == 0 {",
                        '\t\treturn 0, web.JSON(map[string]string{"message": "Not Found."}).WithStatus(404)',
                        "\t}",
                    ]
                    np_zero = "0"
                else:
                    np_parse = ["\tpVal := rawParent"]
                    np_zero = '""'
                nested_helper_lines = [
                    f"func verifyNestedParent(r *web.Request) ({np_go_t}, *web.Response) {{",
                    f'\trawParent := strings.TrimSpace(r.PathValue({_go_escape(np_param)}))',
                    f'\tif rawParent == "" {{ return {np_zero}, web.JSON(map[string]string{{"message": "Not Found."}}).WithStatus(404) }}',
                    *np_parse,
                    "\ttype pExistsRow struct { Cnt int64 `db:\"cnt\"` }",
                    f'\tcntRow, err := db.SelectOne[pExistsRow](r, "SELECT COUNT(*) AS cnt FROM {np_tbl} WHERE {np_pk} = ?", pVal)',
                    "\tif err != nil || cntRow.Cnt == 0 {",
                    f'\t\treturn {np_zero}, web.JSON(map[string]string{{"message": "Not Found."}}).WithStatus(404)',
                    "\t}",
                    "\treturn pVal, nil",
                    "}",
                    "",
                ]
                h_lines.extend(nested_helper_lines)

            def _go_base_query_lines(var_name: str = "q", *, skip_soft_delete: bool = False, include_tenant_check: bool = True) -> list[str]:
                ql: list[str] = []
                if has_tenant_id and tenant_col and include_tenant_check:
                    ql.extend([
                        "\ttenantID, tErr := verifyTenantMembership(r)",
                        "\tif tErr != nil {",
                        "\t\treturn tErr",
                        "\t}",
                    ])
                if nested_p and include_tenant_check:
                    ql.extend([
                        "\tparentID, pErr := verifyNestedParent(r)",
                        "\tif pErr != nil {",
                        "\t\treturn pErr",
                        "\t}",
                    ])
                ql.append(f"\t{var_name} := model.Query[models.{m_name}]()")
                if soft_deletes and not skip_soft_delete:
                    ql.append(f'\t{var_name} = {var_name}.WhereNull("deleted_at")')
                if has_tenant_id and tenant_col:
                    ql.append(f'\t{var_name} = {var_name}.Where("{tenant_col}", "=", tenantID)')
                if nested_p:
                    ql.append(f'\t{var_name} = {var_name}.Where("{nested_p["parent_fk"]}", "=", parentID)')
                return ql

            def _go_slice_fix_lines(var_name: str, is_slice: bool = False) -> list[str]:
                if not has_slice_fields_go:
                    return []
                if is_slice:
                    return [f"\tfor i := range {var_name} {{ {var_name}[i].EnsureNonNilSlices() }}"]
                return [f"\t{var_name}.EnsureNonNilSlices()"]

            paginate_default = "true" if pagination_mode in ("length_aware", "simple", "cursor") else "false"
            go_pag_call = (
                "q.SimplePaginate(r, r.Page(perPage))"
                if pagination_mode == "simple"
                else (
                    "q.CursorPaginate(r, r.Page(perPage))"
                    if pagination_mode == "cursor"
                    else "q.Paginate(r, r.Page(perPage))"
                )
            )
            index_wrapper = response_wrapper
            go_from_route = (
                f'q.FromRouteBy(r, "id", {_go_escape(route_key)})'
                if route_key
                else 'q.FromRoute(r, "id")'
            )
            go_filter_lines: list[str] = []
            if filter_cols:
                lit_f = ", ".join(_go_escape(fc) for fc in filter_cols)
                go_filter_lines.extend([
                    f"\tfor _, fc := range []string{{{lit_f}}} {{",
                    '\t\tfv := strings.TrimSpace(r.URL.Query().Get(fc))',
                    '\t\tif fv == "" {',
                    '\t\t\tfv = strings.TrimSpace(r.URL.Query().Get("filter[" + fc + "]"))',
                    "\t\t}",
                    '\t\tif fv != "" {',
                    '\t\t\tif strings.Contains(fv, ",") {',
                    '\t\t\t\tparts := strings.Split(fv, ",")',
                    '\t\t\t\tvals := make([]any, 0, len(parts))',
                    '\t\t\t\tfor _, p := range parts {',
                    '\t\t\t\t\tif tp := strings.TrimSpace(p); tp != "" {',
                    '\t\t\t\t\t\tvals = append(vals, tp)',
                    '\t\t\t\t\t}',
                    '\t\t\t\t}',
                    '\t\t\t\tif len(vals) > 0 { q = q.WhereIn(fc, vals) }',
                    '\t\t\t} else {',
                    '\t\t\t\tq = q.Where(fc, "=", fv)',
                    '\t\t\t}',
                    "\t\t}",
                    "\t}",
                ])
            go_trashed_lines: list[str] = []
            if soft_deletes:
                go_trashed_lines = [
                    *_go_base_query_lines("q", skip_soft_delete=True),
                    '\ttrashedMode := strings.TrimSpace(r.URL.Query().Get("trashed"))',
                    '\tif trashedMode == "only" {',
                    '\t\tq = q.WhereNotNull("deleted_at")',
                    '\t} else if trashedMode != "with" {',
                    '\t\tq = q.WhereNull("deleted_at")',
                    "\t}",
                ]
            else:
                go_trashed_lines = _go_base_query_lines("q")
            lit_sorts = ", ".join(f'{_go_escape(sc)}: true' for sc in sort_cols) or f'{_go_escape(order_col)}: true'
            h_lines.extend(
                [
                    "func Index(r *web.Request) *web.Response {",
                    *go_trashed_lines,
                    *go_filter_lines,
                    f"\tsortCol := {_go_escape(order_col)}",
                    "\tsortDesc := false",
                    '\tif rawSort := strings.TrimSpace(r.URL.Query().Get("sort")); rawSort != "" {',
                    f"\t\tallowedSorts := map[string]bool{{{lit_sorts}}}",
                    '\t\tcand := strings.TrimPrefix(rawSort, "-")',
                    "\t\tif allowedSorts[cand] {",
                    "\t\t\tsortCol = cand",
                    '\t\t\tsortDesc = strings.HasPrefix(rawSort, "-")',
                    "\t\t}",
                    "\t}",
                    "\tif sortDesc {",
                    "\t\tq = q.OrderByDesc(sortCol)",
                    "\t} else {",
                    "\t\tq = q.OrderBy(sortCol)",
                    "\t}",
                    f'\tusePaginate := {paginate_default} || strings.TrimSpace(r.URL.Query().Get("page")) != "" || strings.TrimSpace(r.URL.Query().Get("per_page")) != ""',
                    "\tif usePaginate {",
                    f"\t\tperPage := {default_per_page}",
                    '\t\tif pp, err := strconv.Atoi(strings.TrimSpace(r.URL.Query().Get("per_page"))); err == nil && pp > 0 && pp <= 100 {',
                    "\t\t\tperPage = pp",
                    "\t\t}",
                    f"\t\tpage, err := {go_pag_call}",
                    "\t\tif err != nil {",
                    "\t\t\treturn web.Fail(err)",
                    "\t\t}",
                    (
                        f'\t\treturn web.JSON(map[string]any{{{_go_escape(index_wrapper)}: page.Map(func(it models.{m_name}) map[string]any {{ return toResourceMap(r, it) }}).WithQueryString()}})'
                        if index_wrapper and has_wire_proj
                        else (
                            f'\t\treturn web.JSON(map[string]any{{{_go_escape(index_wrapper)}: page.WithQueryString()}})'
                            if index_wrapper
                            else (
                                f"\t\treturn web.JSON(page.Map(func(it models.{m_name}) map[string]any {{ return toResourceMap(r, it) }}).WithQueryString())"
                                if has_wire_proj
                                else "\t\treturn web.JSON(page.WithQueryString())"
                            )
                        )
                    ),
                    "\t}",
                    "\titems, err := q.Get(r)",
                    "\tif err != nil {",
                    "\t\treturn web.Fail(err)",
                    "\t}",
                    "\tif items == nil {",
                    f"\t\titems = make([]models.{m_name}, 0)",
                    "\t}",
                    *_go_slice_fix_lines("items", is_slice=True),
                    (
                        f'\treturn web.JSON(map[string]any{{{_go_escape(index_wrapper)}: {"toResourceList(r, items)" if has_wire_proj else "items"}}})'
                        if index_wrapper
                        else f'\treturn web.JSON({"toResourceList(r, items)" if has_wire_proj else "items"})'
                    ),
                    "}",
                    "",
                ]
            )
            if has_single_pk:
                pol_view_go_lines = (
                    [
                        f'\tif uid, uok := middleware.SanctumUserID(r); !uok || !(&policies.{policy_match_go["class"]}{{}}).View(r.Context(), uid, item) {{',
                        '\t\treturn web.JSON(map[string]string{"message": "This action is unauthorized."}).WithStatus(403)',
                        "\t}",
                    ]
                    if has_pol_view_go and policy_match_go
                    else []
                )
                h_lines.extend(
                    [
                        "func Show(r *web.Request) *web.Response {",
                        *_go_base_query_lines("q"),
                        f"\titem, err := {go_from_route}",
                        "\tif err != nil {",
                        "\t\treturn web.Fail(err)",
                        "\t}",
                        *pol_view_go_lines,
                        *_go_slice_fix_lines("item"),
                        f"\treturn web.JSON({_go_single_res('item')})",
                        "}",
                        "",
                    ]
                )
            elif len(pk_cols) > 1:
                pol_view_go_lines_comp = (
                    [
                        f'\tif uid, uok := middleware.SanctumUserID(r); !uok || !(&policies.{policy_match_go["class"]}{{}}).View(r.Context(), uid, item) {{',
                        '\t\treturn web.JSON(map[string]string{"message": "This action is unauthorized."}).WithStatus(403)',
                        "\t}",
                    ]
                    if has_pol_view_go and policy_match_go
                    else []
                )
                comp_where = [
                    f'\tq = q.Where({_go_escape(c)}, "=", strings.TrimSpace(r.PathValue({_go_escape(c)})))'
                    for c in pk_cols
                ]
                h_lines.extend(
                    [
                        "func Show(r *web.Request) *web.Response {",
                        *_go_base_query_lines("q"),
                        *comp_where,
                        "\titem, err := q.First(r)",
                        "\tif err != nil {",
                        "\t\treturn web.Fail(err)",
                        "\t}",
                        *pol_view_go_lines_comp,
                        *_go_slice_fix_lines("item"),
                        f"\treturn web.JSON({_go_single_res('item')})",
                        "}",
                        "",
                    ]
                )
            h_lines.append("func Store(r *web.Request) *web.Response {")
            if has_tenant_id and tenant_col:
                h_lines.extend([
                    "\ttenantID, tErr := verifyTenantMembership(r)",
                    "\tif tErr != nil {",
                    "\t\treturn tErr",
                    "\t}",
                ])
            if nested_p:
                h_lines.extend([
                    "\tparentID, pErr := verifyNestedParent(r)",
                    "\tif pErr != nil {",
                    "\t\treturn pErr",
                    "\t}",
                ])
            if writable_cols:
                h_lines.extend(
                    [
                        f"\tform, err := r.Validate[Store{m_name}]()",
                        "\tif err != nil {",
                        "\t\treturn web.Fail(err)",
                        "\t}",
                        "",
                    ]
                )
            store_tenant_assign = (
                [f"\t\titem.{_pascal_case(tenant_col)} = &tenantID" if _col_go_type(tenant_col, cols.get(tenant_col, {}), False)[0].startswith("*") else f"\t\titem.{_pascal_case(tenant_col)} = tenantID"]
                if (has_tenant_id and tenant_col)
                else []
            )
            store_parent_assign = (
                [f"\t\titem.{_pascal_case(nested_p['parent_fk'])} = &parentID" if _col_go_type(nested_p['parent_fk'], cols.get(nested_p['parent_fk'], {}), False)[0].startswith("*") else f"\t\titem.{_pascal_case(nested_p['parent_fk'])} = parentID"]
                if nested_p
                else []
            )
            lifecycle_store_go = (
                [f'\t_ = (&events.{obs_c}{{}}).Created(r, created.{go_pk_field_name})' for obs_c in obs_go]
                + [f'\t_ = events.Handle{ev_c}(r, events.{ev_c}Event{{Payload: map[string]any{{"id": created.{go_pk_field_name}}}}})' for ev_c in ev_created_go]
                if has_single_pk
                else [f'\t_ = (&events.{obs_c}{{}}).Created(r, nil)' for obs_c in obs_go]
                + [f'\t_ = events.Handle{ev_c}(r, events.{ev_c}Event{{Payload: map[string]any{{}}}})' for ev_c in ev_created_go]
            )
            lifecycle_upd_go = (
                [f'\t\t_ = (&events.{obs_c}{{}}).Updated(r, item.{go_pk_field_name})' for obs_c in obs_go]
                + [f'\t\t_ = events.Handle{ev_c}(r, events.{ev_c}Event{{Payload: map[string]any{{"id": item.{go_pk_field_name}}}}})' for ev_c in ev_updated_go]
                if has_single_pk
                else []
            )
            lifecycle_del_go = (
                [f'\t_ = (&events.{obs_c}{{}}).Deleted(r, item.{go_pk_field_name})' for obs_c in obs_go]
                + [f'\t_ = events.Handle{ev_c}(r, events.{ev_c}Event{{Payload: map[string]any{{"id": item.{go_pk_field_name}}}}})' for ev_c in ev_deleted_go]
                if has_single_pk
                else []
            )
            h_lines.extend(
                [
                    f"\tcreated, err := db.TransactionValue(r, func(ctx context.Context) (models.{m_name}, error) {{",
                    f"\t\titem := models.{m_name}{{{', '.join(assign_lines)}}}",
                    *ptr_unwrap_lines,
                    *hashed_store_lines,
                    *encrypted_store_lines,
                    *store_tenant_assign,
                    *store_parent_assign,
                    "\t\tif err := model.Create(ctx, &item); err != nil {",
                    f"\t\t\treturn models.{m_name}{{}}, err",
                    "\t\t}",
                    "\t\treturn item, nil",
                    "\t})",
                    "\tif err != nil {",
                    "\t\treturn web.Fail(err)",
                    "\t}",
                    *lifecycle_store_go,
                    *_go_slice_fix_lines("created"),
                    (
                        f"\treturn web.JSON({_go_single_res('created')}).WithStatus(201)"
                        if has_wire_proj
                        else "\treturn web.Created(created)"
                    ),
                    "}",
                ]
            )
            if has_single_pk:
                pol_upd_go_lines = (
                    [
                        f'\tif uid, uok := middleware.SanctumUserID(r); !uok || !(&policies.{policy_match_go["class"]}{{}}).Update(r.Context(), uid, item) {{',
                        '\t\treturn web.JSON(map[string]string{"message": "This action is unauthorized."}).WithStatus(403)',
                        "\t}",
                    ]
                    if has_pol_upd_go and policy_match_go
                    else []
                )
                pol_del_go_lines = (
                    [
                        f'\tif uid, uok := middleware.SanctumUserID(r); !uok || !(&policies.{policy_match_go["class"]}{{}}).Delete(r.Context(), uid, item) {{',
                        '\t\treturn web.JSON(map[string]string{"message": "This action is unauthorized."}).WithStatus(403)',
                        "\t}",
                    ]
                    if has_pol_del_go and policy_match_go
                    else []
                )
                h_lines.extend(["", "func Update(r *web.Request) *web.Response {", *_go_base_query_lines("q"), f"\titem, err := {go_from_route}", "\tif err != nil {", "\t\treturn web.Fail(err)", "\t}", *pol_upd_go_lines])
                if writable_cols:
                    h_lines.append(f"\tvar form Update{m_name}")
                    if update_rule_lines:
                        h_lines.extend(["\tif err := r.ValidateInto(&form,", *update_rule_lines, "\t); err != nil {"])
                    else:
                        h_lines.append("\tif err := r.BindInto(&form); err != nil {")
                    h_lines.extend(["\t\treturn web.Fail(err)", "\t}", "\tvals := db.Values{}", *update_val_lines])
                else:
                    h_lines.append("\tvals := db.Values{}")
                if has_tenant_id and tenant_col:
                    h_lines.append(f'\tvals["{tenant_col}"] = tenantID')
                if nested_p:
                    h_lines.append(f'\tvals["{nested_p["parent_fk"]}"] = parentID')
                h_lines.extend(
                    [
                        "\tif len(vals) > 0 {",
                        "\t\terr = db.Transaction(r, func(ctx context.Context) error {",
                        "\t\t\treturn model.Update(ctx, &item, vals)",
                        "\t\t})",
                        "\t\tif err != nil {",
                        "\t\t\treturn web.Fail(err)",
                        "\t\t}",
                        *_go_base_query_lines("qRef", include_tenant_check=False),
                        f'\t\tqRef = qRef.Where({_go_escape(single_pk_col_go)}, "=", item.{go_pk_field_name})',
                        "\t\tif refreshed, rerr := qRef.First(r); rerr == nil { item = refreshed }",
                        *lifecycle_upd_go,
                        "\t}",
                        *_go_slice_fix_lines("item"),
                        f"\treturn web.JSON({_go_single_res('item')})",
                        "}",
                        "",
                        "func Destroy(r *web.Request) *web.Response {",
                        *_go_base_query_lines("q"),
                        f"\titem, err := {go_from_route}",
                        "\tif err != nil {",
                        "\t\treturn web.Fail(err)",
                        "\t}",
                        *pol_del_go_lines,
                        "\terr = db.Transaction(r, func(ctx context.Context) error {",
                        *(
                            ['\t\treturn model.Update(ctx, &item, db.Values{"deleted_at": time.Now().UTC()})']
                            if soft_deletes
                            else ["\t\treturn model.Delete(ctx, &item)"]
                        ),
                        "\t})",
                        "\tif err != nil {",
                        "\t\treturn web.Fail(err)",
                        "\t}",
                        *lifecycle_del_go,
                        '\treturn web.JSON(map[string]any{"deleted": true})',
                        "}",
                    ]
                )
                if has_restore:
                    restore_lookup = (
                        f'q.FromRouteBy(r, "id", {_go_escape(route_key)})'
                        if route_key
                        else 'q.FromRoute(r, "id")'
                    )
                    h_lines.extend(
                        [
                            "",
                            "func Restore(r *web.Request) *web.Response {",
                            *_go_base_query_lines("q", skip_soft_delete=True),
                            f"\titem, err := {restore_lookup}",
                            "\tif err != nil {",
                            "\t\treturn web.Fail(err)",
                            "\t}",
                            "\terr = db.Transaction(r, func(ctx context.Context) error {",
                            '\t\treturn model.Update(ctx, &item, db.Values{"deleted_at": nil})',
                            "\t})",
                            "\tif err != nil {",
                            "\t\treturn web.Fail(err)",
                            "\t}",
                            *_go_base_query_lines("qRef", skip_soft_delete=True, include_tenant_check=False),
                            f'\tqRef = qRef.Where({_go_escape(single_pk_col_go)}, "=", item.{go_pk_field_name})',
                            "\tif refreshed, rerr := qRef.First(r); rerr == nil { item = refreshed }",
                            *_go_slice_fix_lines("item"),
                            f"\treturn web.JSON({_go_single_res('item')})",
                            "}",
                        ]
                    )
            elif len(pk_cols) > 1:
                pol_upd_go_comp = (
                    [
                        f'\tif uid, uok := middleware.SanctumUserID(r); !uok || !(&policies.{policy_match_go["class"]}{{}}).Update(r.Context(), uid, item) {{',
                        '\t\treturn web.JSON(map[string]string{"message": "This action is unauthorized."}).WithStatus(403)',
                        "\t}",
                    ]
                    if has_pol_upd_go and policy_match_go
                    else []
                )
                pol_del_go_comp = (
                    [
                        f'\tif uid, uok := middleware.SanctumUserID(r); !uok || !(&policies.{policy_match_go["class"]}{{}}).Delete(r.Context(), uid, item) {{',
                        '\t\treturn web.JSON(map[string]string{"message": "This action is unauthorized."}).WithStatus(403)',
                        "\t}",
                    ]
                    if has_pol_del_go and policy_match_go
                    else []
                )
                comp_where = [
                    f'\tq = q.Where({_go_escape(c)}, "=", strings.TrimSpace(r.PathValue({_go_escape(c)})))'
                    for c in pk_cols
                ]
                comp_where_ref = [
                    f'\tqRef = qRef.Where({_go_escape(c)}, "=", strings.TrimSpace(r.PathValue({_go_escape(c)})))'
                    for c in pk_cols
                ]
                h_lines.extend(["", "func Update(r *web.Request) *web.Response {", *_go_base_query_lines("q"), *comp_where, "\titem, err := q.First(r)", "\tif err != nil {", "\t\treturn web.Fail(err)", "\t}", *pol_upd_go_comp])
                if writable_cols:
                    h_lines.append(f"\tvar form Update{m_name}")
                    if update_rule_lines:
                        h_lines.extend(["\tif err := r.ValidateInto(&form,", *update_rule_lines, "\t); err != nil {"])
                    else:
                        h_lines.append("\tif err := r.BindInto(&form); err != nil {")
                    h_lines.extend(["\t\treturn web.Fail(err)", "\t}", "\tvals := db.Values{}", *update_val_lines])
                else:
                    h_lines.append("\tvals := db.Values{}")
                if has_tenant_id and tenant_col:
                    h_lines.append(f'\tvals["{tenant_col}"] = tenantID')
                if nested_p:
                    h_lines.append(f'\tvals["{nested_p["parent_fk"]}"] = parentID')
                h_lines.extend(
                    [
                        "\tif len(vals) > 0 {",
                        "\t\terr = db.Transaction(r, func(ctx context.Context) error {",
                        "\t\t\treturn model.Update(ctx, &item, vals)",
                        "\t\t})",
                        "\t\tif err != nil {",
                        "\t\t\treturn web.Fail(err)",
                        "\t\t}",
                        *_go_base_query_lines("qRef", include_tenant_check=False),
                        *comp_where_ref,
                        "\t\tif refreshed, rerr := qRef.First(r); rerr == nil { item = refreshed }",
                        "\t}",
                        *_go_slice_fix_lines("item"),
                        f"\treturn web.JSON({_go_single_res('item')})",
                        "}",
                        "",
                        "func Destroy(r *web.Request) *web.Response {",
                        *_go_base_query_lines("q"),
                        *comp_where,
                        "\titem, err := q.First(r)",
                        "\tif err != nil {",
                        "\t\treturn web.Fail(err)",
                        "\t}",
                        *pol_del_go_comp,
                        "\terr = db.Transaction(r, func(ctx context.Context) error {",
                        *(
                            ['\t\treturn model.Update(ctx, &item, db.Values{"deleted_at": time.Now().UTC()})']
                            if soft_deletes
                            else ["\t\treturn model.Delete(ctx, &item)"]
                        ),
                        "\t})",
                        "\tif err != nil {",
                        "\t\treturn web.Fail(err)",
                        "\t}",
                        '\treturn web.JSON(map[string]any{"deleted": true})',
                        "}",
                    ]
                )
            _write(f"handlers/{pkg}/{pkg}.go", "\n".join(h_lines) + "\n")
            route_imports.append(f'\t"{mod_name}/handlers/{pkg}"')
            target_reg_list = (
                go_rbac_route_groups.setdefault((requires_verified, tuple(route_authz_rules)), [])
                if (requires_verified or route_authz_rules)
                else (sanctum_route_regs if requires_sanctum else route_regs)
            )
            target_reg_list.append(f'\t__GRP__.Get("/{route_mount_path}", {pkg}.Index)')
            target_reg_list.append(f'\t__GRP__.Post("/{route_mount_path}", {pkg}.Store)')
            if has_single_pk:
                target_reg_list.append(f'\t__GRP__.Get("/{route_mount_path}/{{id}}", {pkg}.Show)')
                target_reg_list.append(f'\t__GRP__.Put("/{route_mount_path}/{{id}}", {pkg}.Update)')
                target_reg_list.append(f'\t__GRP__.Patch("/{route_mount_path}/{{id}}", {pkg}.Update)')
                target_reg_list.append(f'\t__GRP__.Delete("/{route_mount_path}/{{id}}", {pkg}.Destroy)')
                if has_restore:
                    target_reg_list.append(f'\t__GRP__.Post("/{route_mount_path}/{{id}}/restore", {pkg}.Restore)')
            elif len(pk_cols) > 1:
                comp_path = "/".join(f"{{{c}}}" for c in pk_cols)
                target_reg_list.append(f'\t__GRP__.Get("/{route_mount_path}/{comp_path}", {pkg}.Show)')
                target_reg_list.append(f'\t__GRP__.Put("/{route_mount_path}/{comp_path}", {pkg}.Update)')
                target_reg_list.append(f'\t__GRP__.Patch("/{route_mount_path}/{comp_path}", {pkg}.Update)')
                target_reg_list.append(f'\t__GRP__.Delete("/{route_mount_path}/{comp_path}", {pkg}.Destroy)')

            t_lines = [
                "package feature_test",
                "",
                "import (",
                '\t"testing"',
                "",
                f'\t"{mod_name}/tests"',
                ")",
                "",
                f"func Test{m_name}WorkflowParity(t *testing.T) {{",
                "\tclient := tests.New(t)",
                "",
            ]
            if requires_sanctum:
                t_lines.append(f'\tclient.GetJSON("/api/{route_mount_path}").AssertStatus(401)')
            else:
                t_lines.extend([
                    f'\tclient.GetJSON("/api/{route_mount_path}").AssertOK()',
                    f'\tclient.PostJSON("/api/{route_mount_path}", map[string]any{{{", ".join(sample_valid_map)}}}).AssertCreated()',
                ])
                if req_fields:
                    t_lines.append(f'\tclient.PostJSON("/api/{route_mount_path}", map[string]any{{"{req_fields[0]}": ""}}).AssertStatus(422)')
            t_lines.append("}")
            _write(f"tests/feature/{pkg}_test.go", "\n".join(t_lines) + "\n")

        runtime_caps = _extract_runtime_capabilities(inventory)
        sanctum_detected_flag = bool(((inventory.get("data_compatibility") or {}).get("auth_tokens") or {}).get("sanctum_detected"))
        sanctum_effective = bool(sanctum_detected_flag or sanctum_route_regs or go_rbac_route_groups or runtime_caps["has_rbac"] or inventory.get("broadcast_channels"))
        user_morph_go = _resolve_user_morph_type(inventory)
        auth_spec_go = _auth_provider_spec(inventory, eff_tables)
        session_cfg_go = (inventory.get("config_policies") or {}).get("session_config") or {}
        csrf_except_go = _extract_csrf_except(inventory)
        has_policies_go = bool(inventory.get("policy_abilities"))
        has_channels_go = bool(inventory.get("broadcast_channels"))
        has_gate_before_go = any(
            isinstance(ph, dict) and ph.get("has_before")
            for ph in (((inventory.get("roles_permissions") or {}).get("policy_hooks") or {}).values())
        )
        route_groups_meta = _collect_custom_and_redirect_routes(inventory, res_tables, sanctum_detected=sanctum_effective)
        if any(cr.get("auth") or cr.get("verified") or cr.get("rbac_rules") for cr in (*route_groups_meta["api_custom"], *route_groups_meta["web_custom"])):
            sanctum_effective = True
        cors_creds, cors_origins = _extract_cors_settings(inventory)
        has_api_custom = bool(route_groups_meta["api_custom"])
        has_web_routes = bool(
            route_groups_meta["web_custom"]
            or route_groups_meta["redirects"]
            or route_groups_meta["fallbacks"]
            or runtime_caps["has_csrf_cookie"]
            or runtime_caps["has_storage_compat"]
            or has_channels_go
        )

        _emit_go_compat_artifacts(
            inventory,
            _write,
            existing_root=t_root,
            route_imports=route_imports,
            route_regs=route_regs,
            sanctum_route_regs=sanctum_route_regs,
            mod_name=mod_name,
            eff_tables=eff_tables,
        )

        if sanctum_effective:
            _emit_sanctum_go(_write, eff_tables=eff_tables, user_morph=user_morph_go, auth_spec=auth_spec_go)
            _emit_go_auth_handler(eff_tables, _write, user_morph=user_morph_go, auth_spec=auth_spec_go)
            auth_imp = f'\t"{mod_name}/handlers/auth"'
            if auth_imp not in route_imports:
                route_imports.append(auth_imp)
            if not any('"/login"' in r for r in route_regs):
                route_regs.append('\t__GRP__.Post("/login", auth.Login)')
            if not any('"/logout"' in r for r in sanctum_route_regs):
                sanctum_route_regs.append('\t__GRP__.Post("/logout", auth.Logout)')
            if not any('"/user"' in r for r in sanctum_route_regs):
                sanctum_route_regs.append('\t__GRP__.Get("/user", auth.User)')
        if has_channels_go:
            ch_imp = f'\t"{mod_name}/channels"'
            if ch_imp not in route_imports:
                route_imports.append(ch_imp)
            if not any('"/broadcasting/auth"' in r for r in sanctum_route_regs):
                sanctum_route_regs.append(
                    '\t__GRP__.Post("/broadcasting/auth", func(r *web.Request) *web.Response { uid, _ := middleware.SanctumUserID(r); return channels.AuthorizeHTTP(r, uid) })'
                )

        if runtime_caps["has_rbac"]:
            _write(
                "middleware/rbac.go",
                _rbac_go_source(
                    eff_tables,
                    user_morph=user_morph_go,
                    mod_name=mod_name,
                    has_policies=has_policies_go,
                    has_gate_before=has_gate_before_go,
                    auth_spec=auth_spec_go,
                ),
            )
        if runtime_caps["has_throttle"]:
            _write(
                "middleware/throttle.go",
                _throttle_go_source(
                    runtime_caps["default_limit"],
                    runtime_caps["default_window_secs"],
                    has_sanctum=sanctum_effective,
                    named_limiters=inventory.get("rate_limiters") or [],
                ),
            )
        if runtime_caps["has_storage_compat"]:
            _emit_go_storage_handler(_write)

        if has_api_custom or any(not (wc.get("view") or wc.get("inertia")) for wc in route_groups_meta["web_custom"]):
            _emit_go_custom_handlers(route_groups_meta, _write)

        if route_regs or sanctum_route_regs or go_rbac_route_groups or has_api_custom:
            if has_api_custom:
                all_existing_go = (
                    *route_regs,
                    *sanctum_route_regs,
                    *(ln for grp in go_rbac_route_groups.values() for ln in grp),
                )
                added_custom_go = False
                for cr in route_groups_meta["api_custom"]:
                    c_uri = cr["clean_api_uri"].strip("/")
                    fn_c = "Custom" + _pascal_case(f"{cr['method']}_{re.sub(r'[^a-zA-Z0-9]+', '_', c_uri)}")
                    c_methods = [m.upper() for m in (cr.get("methods") or [cr["method"]]) if str(m).strip()]
                    if cr["method"] == "ANY" or "ANY" in c_methods:
                        m_go = "Any"
                        call_expr = f'.Any("/{c_uri}", custom.{fn_c})'
                    elif len(c_methods) > 1:
                        m_lits = ", ".join(_go_escape(m) for m in c_methods)
                        m_go = "Match"
                        call_expr = f'.Match([]string{{{m_lits}}}, "/{c_uri}", custom.{fn_c})'
                    else:
                        m_go = {"GET": "Get", "POST": "Post", "PUT": "Put", "PATCH": "Patch", "DELETE": "Delete"}.get(cr["method"], "Get")
                        call_expr = f'.{m_go}("/{c_uri}", custom.{fn_c})'
                    marker = f'("/{c_uri}",'
                    if any(f".{m_go}{marker}" in ex or f'.Any("/{c_uri}",' in ex for ex in all_existing_go):
                        continue
                    c_rbac = tuple(cr.get("rbac_rules") or ())
                    c_ver = bool(cr.get("verified"))
                    if c_ver or c_rbac:
                        tgt_list = go_rbac_route_groups.setdefault((c_ver, c_rbac), [])
                    else:
                        tgt_list = sanctum_route_regs if cr["auth"] else route_regs
                    line = f"\t__GRP__{call_expr}"
                    tgt_list.append(line)
                    all_existing_go = (*all_existing_go, line)
                    added_custom_go = True
                cust_imp = f'\t"{mod_name}/handlers/custom"'
                if added_custom_go and cust_imp not in route_imports:
                    route_imports.append(cust_imp)

            seen_go_routes: set[tuple[str, str]] = {("GET", "/health")}
            pub_regs = _dedup_route_lines([r.replace("__GRP__", "api") for r in route_regs], seen_go_routes, is_rust=False)
            prot_regs = _dedup_route_lines([r.replace("__GRP__", "authAPI") for r in sanctum_route_regs], seen_go_routes, is_rust=False)
            if not any("channels.AuthorizeHTTP" in r for r in prot_regs):
                ch_imp_chk = f'\t"{mod_name}/channels"'
                if ch_imp_chk in route_imports:
                    route_imports.remove(ch_imp_chk)
            rbac_blocks: list[str] = []
            for r_idx, ((is_ver, rules_t), grp_lines) in enumerate(sorted(go_rbac_route_groups.items())):
                mw_calls: list[str] = []
                if is_ver:
                    mw_calls.append("middleware.RequireVerifiedEmail()")
                if rules_t:
                    args_lit = ", ".join(_go_escape(rule) for rule in rules_t)
                    mw_calls.append(f"middleware.RequireRoleOrPermission({args_lit})")
                grp_var = f"rbacAPI{r_idx}"
                dedup_grp = _dedup_route_lines([ln.replace("__GRP__", grp_var) for ln in grp_lines], seen_go_routes, is_rust=False)
                if dedup_grp:
                    rbac_blocks.append(f"\t{grp_var} := authAPI.Middleware({', '.join(mw_calls)})")
                    rbac_blocks.extend(dedup_grp)
            need_mw_pkg = bool(prot_regs or rbac_blocks or runtime_caps["has_throttle"])
            imp_extra = [f'\t"{mod_name}/middleware"'] if need_mw_pkg else []
            need_cors_helpers = cors_creds or (bool(cors_origins) and cors_origins != ["*"])
            std_route_imps: list[str] = ['\t"net/http"', '\t"os"', '\t"strings"', ""] if need_cors_helpers else []
            if need_cors_helpers:
                explicit_origins = [o for o in cors_origins if o != "*"]
                origins_lit = ", ".join(_go_escape(o) for o in explicit_origins)
                cors_mw_block = [
                    "func resolveCorsOrigin(r *web.Request) string {",
                    '\torigin := strings.TrimSpace(r.Header.Get("Origin"))',
                    '\tif origin == "" {',
                    '\t\treturn ""',
                    "\t}",
                    '\tif envOrigins := strings.TrimSpace(os.Getenv("CORS_ALLOWED_ORIGINS")); envOrigins != "" {',
                    '\t\tfor _, cand := range strings.Split(envOrigins, ",") {',
                    '\t\t\tif strings.TrimSpace(cand) == origin {',
                    "\t\t\t\treturn origin",
                    "\t\t\t}",
                    "\t\t}",
                    '\t\treturn ""',
                    "\t}",
                    *(
                        [
                            f"\tfor _, cand := range []string{{{origins_lit}}} {{",
                            "\t\tif cand == origin {",
                            "\t\t\treturn origin",
                            "\t\t}",
                            "\t}",
                            '\treturn ""',
                        ]
                        if explicit_origins
                        else [
                            '\treturn ""',
                        ]
                    ),
                    "}",
                    "",
                    "func applyCorsHeaders(res *web.Response, origin string) *web.Response {",
                    '\tres = res.WithHeader("Vary", "Origin").WithHeader("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS").WithHeader("Access-Control-Allow-Headers", "Authorization, Content-Type, Accept, X-Requested-With, X-XSRF-TOKEN, X-Tenant-ID")',
                    '\tif origin != "" {',
                    '\t\tres = res.WithHeader("Access-Control-Allow-Origin", origin)',
                    *(['\t\tres = res.WithHeader("Access-Control-Allow-Credentials", "true")'] if cors_creds else []),
                    "\t}",
                    "\treturn res",
                    "}",
                    "",
                    "func APICorsMiddleware() web.Middleware {",
                    "\treturn web.MiddlewareFunc(func(r *web.Request, next web.Next) *web.Response {",
                    "\t\torigin := resolveCorsOrigin(r)",
                    "\t\tif r.Method == http.MethodOptions {",
                    "\t\t\treturn applyCorsHeaders(web.NoContent(), origin)",
                    "\t\t}",
                    '\t\treturn applyCorsHeaders(next(r).WithHeader("Cache-Control", "no-cache, private"), origin)',
                    "\t})",
                    "}",
                    "",
                ]
                cors_mw_fn = ["\tapi := route.Middleware(APICorsMiddleware())"]
            else:
                cors_mw_block = [
                    "func APICorsMiddleware() web.Middleware {",
                    "\treturn web.MiddlewareFunc(func(r *web.Request, next web.Next) *web.Response {",
                    '\t\tif r.Method == "OPTIONS" {',
                    '\t\t\treturn web.NoContent().WithHeader("Access-Control-Allow-Origin", "*").WithHeader("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS").WithHeader("Access-Control-Allow-Headers", "Authorization, Content-Type, Accept, X-Requested-With, X-Tenant-ID")',
                    "\t\t}",
                    '\t\treturn next(r).WithHeader("Cache-Control", "no-cache, private").WithHeader("Access-Control-Allow-Origin", "*")',
                    "\t})",
                    "}",
                    "",
                ]
                cors_mw_fn = ["\tapi := route.Middleware(APICorsMiddleware())"]

            gen_api_lines = [
                "package routes",
                "",
                "import (",
                *std_route_imps,
                '\t"go.laravel.com/routing"',
                '\t"go.laravel.com/web"',
                "",
                *imp_extra,
                *route_imports,
                ")",
                "",
                *cors_mw_block,
                "// RegisterGeneratedAPI mounts toolkit-generated API routes without overwriting routes/api.go.",
                "func RegisterGeneratedAPI(route *routing.Router) {",
                *cors_mw_fn,
                '\tapi.Get("/health", func(*web.Request) *web.Response { return web.JSON(map[string]any{"status": "ok"}) })',
                *(
                    [f'\tapi = api.Middleware(middleware.Throttle({runtime_caps["default_limit"]}, {runtime_caps["default_window_secs"]}))']
                    if runtime_caps["has_throttle"]
                    else []
                ),
                *pub_regs,
                *(
                    ["\tauthAPI := api.Middleware(middleware.RequireSanctumBearer())", *prot_regs, *rbac_blocks]
                    if (prot_regs or rbac_blocks)
                    else []
                ),
                "}",
            ]
            _write("routes/laravel_migrate_generated.go", "\n".join(gen_api_lines) + "\n")

            api_lines = [
                "package routes",
                "",
                "import (",
                '\tlaravel "go.laravel.com"',
                '\t"go.laravel.com/config"',
                '\t"go.laravel.com/routing"',
                '\t"go.laravel.com/web"',
                ")",
                "",
                "func API(route *routing.Router, cfg *config.Config) {",
                '\troute.Middleware(APICorsMiddleware()).Get("/version", version)',
                "\tRegisterGeneratedAPI(route)",
                "}",
                "",
                "func version(*web.Request) *web.Response {",
                '\treturn web.JSON(map[string]string{"laravel": laravel.Version})',
                "}",
            ]
            _write("routes/api.go", "\n".join(api_lines) + "\n")

        if has_web_routes:
            _emit_go_web_routes(
                route_groups_meta,
                mod_name,
                _write,
                has_csrf_cookie=runtime_caps["has_csrf_cookie"],
                has_storage_compat=runtime_caps["has_storage_compat"],
                csrf_except=csrf_except_go,
                existing_root=t_root,
                session_config=session_cfg_go,
                sanctum_effective=sanctum_effective,
                has_rbac=runtime_caps["has_rbac"],
                has_channels=has_channels_go,
                auth_spec=auth_spec_go,
                eff_tables=eff_tables,
            )

        _emit_go_async_artifacts(inventory, _write, existing_root=t_root)

        gofmt = shutil.which("gofmt")
        if gofmt and generated_files:
            go_paths = [str(t_root / rel) for rel in generated_files if rel.endswith(".go") and (t_root / rel).is_file()]
            if go_paths:
                subprocess.run([gofmt, "-w", *go_paths], check=False, capture_output=True, text=True)
                for rel in generated_files:
                    if rel.endswith(".go") and (t_root / rel).is_file():
                        new_manifest[rel] = hashlib.sha256((t_root / rel).read_bytes()).hexdigest()

    else:
        # Rust native generator (`laravel-rust`)
        rs_mig_tx = _rust_migration_tx_type(t_root)
        created_so_far_rs: set[str] = {t for t in FRAMEWORK_MANAGED_TABLES if t in eff_tables}
        deferred_fks_rs: list[tuple[str, dict[str, Any]]] = []
        used_mig_stems_rs: set[str] = set()
        for idx, tbl in enumerate(ordered_tables, start=1):
            meta = ordered_app_tables[tbl]
            ts_stem = _migration_stem_for_table(
                tbl, idx, mig_files, used_mig_stems_rs, schema_dump_tables, baseline_prefix
            )
            pk_cols = [str(c) for c in (meta.get("primary_key") or [])]
            cols = meta.get("columns") or {}
            if not pk_cols and "id" in cols:
                pk_cols = ["id"]

            inline_fk_map_rs: dict[str, dict[str, Any]] = {}
            incomplete_fk_comments_rs: list[str] = []
            for fk in _normalize_foreign_keys(meta):
                if fk.get("incomplete"):
                    incomplete_fks.append(
                        {
                            "table": tbl,
                            "columns": fk["columns"],
                            "references_table": fk["table"],
                            "references_columns": fk["references"],
                            "status": "unsupported",
                            "reason": "incomplete_foreign_key_metadata",
                        }
                    )
                    incomplete_fk_comments_rs.append(
                        f"            // UNSUPPORTED_INCOMPLETE_FK: columns={fk['columns']} references={fk['table']}({fk['references']})"
                    )
                    continue
                if (
                    len(fk["columns"]) == 1
                    and len(fk["references"]) == 1
                    and fk["references"][0] == "id"
                    and fk["table"] in created_so_far_rs
                    and fk["table"] != tbl
                    and not fk["deferrable"]
                ):
                    inline_fk_map_rs.setdefault(fk["columns"][0], fk)
                else:
                    deferred_fks_rs.append((tbl, fk))

            unique_cols = _extract_unique_cols(meta)
            has_timestamps = "created_at" in cols and "updated_at" in cols
            r_lines = [
                f"use laravel::db::{rs_mig_tx};",
                "",
                f"pub async fn migrate(tx: &mut {rs_mig_tx}<'_>) -> laravel::Result<()> {{",
                "    tx.schema()",
                f'        .create("{tbl}", |table| {{',
            ]
            for col_name, col_meta in cols.items():
                if has_timestamps and col_name in ("created_at", "updated_at"):
                    continue
                r_lines.append(_render_rust_schema_column(col_name, col_meta, pk_cols, inline_fk_map_rs, unique_cols))
            if has_timestamps:
                r_lines.append("            table.timestamps();")
            if len(pk_cols) > 1:
                r_lines.append(f"            table.primary([{', '.join(_go_escape(c) for c in pk_cols)}]);")
            raw_index_sqls_rs: list[str] = []
            raw_driver_rs = str(
                ((inventory.get("tenancy_and_databases") or {}).get("default_driver"))
                or ((inventory.get("tenancy_and_databases") or {}).get("default_connection"))
                or ((inventory.get("database") or {}).get("driver"))
                or ((inventory.get("database") or {}).get("default_connection"))
                or (((inventory.get("database") or {}).get("env_metadata") or {}).get("DB_CONNECTION"))
                or "postgresql"
            ).strip().lower()
            db_driver_rs = {
                "pgsql": "postgresql",
                "postgres": "postgresql",
                "postgresql": "postgresql",
                "mysql": "mysql",
                "mariadb": "mysql",
                "sqlite": "sqlite",
            }.get(raw_driver_rs, "postgresql")
            for ix in _extract_indexes(meta):
                if ix["unique"] and len(ix["columns"]) == 1 and ix["columns"][0] in unique_cols:
                    continue
                if ix["where"] or ix["expressions"] or ix["include"] or ix["orders"] or ix["deferrable"]:
                    raw_index_sqls_rs.append(_build_index_raw_sql(tbl, ix, driver=db_driver_rs))
                elif ix["unique"]:
                    line = f"            table.unique([{', '.join(_go_escape(c) for c in ix['columns'])}])"
                    if ix["name"]:
                        line += f".name({_go_escape(ix['name'])})"
                    r_lines.append(line + ";")
                elif ix["kind"] == "fulltext":
                    line = f"            table.full_text([{', '.join(_go_escape(c) for c in ix['columns'])}])"
                    if ix["name"]:
                        line += f".name({_go_escape(ix['name'])})"
                    r_lines.append(line + ";")
                elif ix["kind"] == "spatial":
                    line = f"            table.spatial_index([{', '.join(_go_escape(c) for c in ix['columns'])}])"
                    if ix["name"]:
                        line += f".name({_go_escape(ix['name'])})"
                    r_lines.append(line + ";")
                else:
                    line = f"            table.index([{', '.join(_go_escape(c) for c in ix['columns'])}])"
                    if ix["algorithm"]:
                        line += f".algorithm({_go_escape(ix['algorithm'])})"
                    if ix["name"]:
                        line += f".name({_go_escape(ix['name'])})"
                    r_lines.append(line + ";")
            for chk in meta.get("checks") or []:
                if isinstance(chk, dict) and chk.get("name") and chk.get("condition"):
                    raw_index_sqls_rs.append(
                        f'ALTER TABLE "{tbl}" ADD CONSTRAINT "{chk["name"]}" CHECK ({chk["condition"]})'
                    )
            r_lines.extend(incomplete_fk_comments_rs)
            r_lines.extend(["        })", "        .await?;"])
            for sql_stmt in raw_index_sqls_rs:
                r_lines.append(f"    laravel::db::query!(&mut *tx, {_go_escape(sql_stmt)}).statement().await?;")
            r_lines.extend(["    Ok(())", "}"])
            _write(f"database/migrations/{ts_stem}.rs", "\n".join(r_lines) + "\n")
            created_so_far_rs.add(tbl)

        for fw_idx, (tbl, ext) in enumerate(ext_framework_tables.items(), start=1):
            ts_stem = f"2026_12_05_90{fw_idx:04d}_extend_{tbl}_table"
            ext_lines_rs = [
                f"use laravel::db::{rs_mig_tx};",
                "",
                f"pub async fn migrate(tx: &mut {rs_mig_tx}<'_>) -> laravel::Result<()> {{",
                "    tx.schema()",
                f'        .alter("{tbl}", |table| {{',
            ]
            ext_raw_sqls_rs: list[str] = []
            for cn, cm in ext["columns"].items():
                ext_lines_rs.append(_render_rust_schema_column(cn, cm, [], {}, set()))
            for ix in ext["indexes"]:
                if ix["where"] or ix["expressions"] or ix["include"] or ix["orders"] or ix["deferrable"]:
                    ext_raw_sqls_rs.append(_build_index_raw_sql(tbl, ix))
                elif ix["unique"]:
                    line = f"            table.unique([{', '.join(_go_escape(c) for c in ix['columns'])}])"
                    if ix["name"]:
                        line += f".name({_go_escape(ix['name'])})"
                    ext_lines_rs.append(line + ";")
                else:
                    line = f"            table.index([{', '.join(_go_escape(c) for c in ix['columns'])}])"
                    if ix["name"]:
                        line += f".name({_go_escape(ix['name'])})"
                    ext_lines_rs.append(line + ";")
            for fk in ext["foreign_keys"]:
                if fk.get("incomplete"):
                    incomplete_fks.append(
                        {
                            "table": tbl,
                            "columns": fk["columns"],
                            "references_table": fk["table"],
                            "references_columns": fk["references"],
                            "status": "unsupported",
                            "reason": "incomplete_foreign_key_metadata",
                        }
                    )
                    ext_lines_rs.append(
                        f"            // UNSUPPORTED_INCOMPLETE_FK: columns={fk['columns']} references={fk['table']}({fk['references']})"
                    )
                    continue
                deferred_fks_rs.append((tbl, fk))
            ext_lines_rs.extend(["        })", "        .await?;"])
            for sql_stmt in ext_raw_sqls_rs:
                ext_lines_rs.append(f"    laravel::db::query!(&mut *tx, {_go_escape(sql_stmt)}).statement().await?;")
            ext_lines_rs.extend(["    Ok(())", "}"])
            _write(f"database/migrations/{ts_stem}.rs", "\n".join(ext_lines_rs) + "\n")

        if deferred_fks_rs:
            by_tbl_rs: dict[str, list[dict[str, Any]]] = {}
            for tbl, fk in deferred_fks_rs:
                by_tbl_rs.setdefault(tbl, []).append(fk)
            fk_blocks_rs: list[str] = []
            for tbl, fks in by_tbl_rs.items():
                fk_blocks_rs.append(f'    tx.schema().alter("{tbl}", |table| {{')
                for fk in fks:
                    cols_s = ", ".join(_go_escape(c) for c in fk["columns"])
                    refs_s = ", ".join(_go_escape(c) for c in fk["references"])
                    chain = f'        table.foreign(&[{cols_s}]).references({_go_escape(fk["table"])}, &[{refs_s}])'
                    chain += _rust_fk_actions(fk)
                    fk_blocks_rs.append(chain + ";")
                fk_blocks_rs.append("    }).await?;")
            df_rs = [
                f"use laravel::db::{rs_mig_tx};",
                "",
                f"pub async fn migrate(tx: &mut {rs_mig_tx}<'_>) -> laravel::Result<()> {{",
                *fk_blocks_rs,
                "    Ok(())",
                "}",
            ]
            _write("database/migrations/9999_12_31_000001_add_deferred_foreign_keys.rs", "\n".join(df_rs) + "\n")

        # Rust models
        model_sources_rs: dict[str, dict[str, Any]] = dict(ordered_app_tables)
        for tbl, ext in ext_framework_tables.items():
            model_sources_rs[tbl] = ext["full_meta"]
        mod_rs = t_root / "src" / "models" / "mod.rs"
        mod_exports = mod_rs.read_text(encoding="utf-8") if mod_rs.is_file() else ""
        for tbl, meta in model_sources_rs.items():
            sing = _singular(tbl)
            m_name = _pascal_case(sing)
            traits_rs = _collect_model_traits(inventory, tbl, meta)
            hidden_cols_rs: set[str] = traits_rs["hidden_cols"]
            existing_rs_model = t_root / "src" / "models" / f"{sing}.rs"
            if tbl in ext_framework_tables and existing_rs_model.is_file():
                existing_txt = existing_rs_model.read_text(encoding="utf-8")
                ext_cols = ext_framework_tables[tbl]["columns"]
                extra_fields: list[str] = []
                extra_imps: set[str] = set()
                for cn, cm in ext_cols.items():
                    if re.search(rf"\bpub\s+{re.escape(cn)}\s*:", existing_txt):
                        continue
                    rust_t, f_imps = _col_rust_type(cn, cm, False)
                    extra_imps.update(f_imps)
                    if cn in hidden_cols_rs:
                        extra_fields.append("    #[serde(skip_serializing)]")
                    if cm.get("default") is not None:
                        extra_fields.append("    #[default]")
                    extra_fields.append(f"    pub {cn}: {rust_t},")
                if extra_fields:
                    merged_txt = existing_txt
                    if "decimal" in extra_imps and "laravel::numeric::Decimal" not in merged_txt:
                        merged_txt = "use laravel::numeric::Decimal;\n" + merged_txt
                    if "timestamp" in extra_imps and "laravel::time::Timestamp" not in merged_txt:
                        merged_txt = "use laravel::time::Timestamp;\n" + merged_txt
                    merged_txt = re.sub(
                        rf"(pub\s+struct\s+{re.escape(m_name)}\s*\{{.*?)(^\}})",
                        lambda m: m.group(1).rstrip() + "\n" + "\n".join(extra_fields) + "\n" + m.group(2),
                        merged_txt,
                        count=1,
                        flags=re.DOTALL | re.MULTILINE,
                    )
                    _write(f"src/models/{sing}.rs", merged_txt)
            else:
                pk_cols_m = [str(c) for c in (meta.get("primary_key") or [])]
                pk_set = set(pk_cols_m)
                cols = _apply_model_casts_to_columns(meta.get("columns") or {}, traits_rs["casts"])
                key_col_rs = pk_cols_m[0] if ("id" not in cols and pk_cols_m) else None
                if "id" not in cols and not key_col_rs:
                    continue
                writable_names_rs = {cn for cn, _ in _filter_writable_columns(cols, pk_set, traits_rs)}
                dc_rs = inventory.get("data_compatibility") or {}
                morph_map = (
                    dc_rs.get("morph_map")
                    or (dc_rs.get("polymorphic") or {}).get("morph_map_aliases")
                    or (inventory.get("model_details") or {}).get("morph_map")
                    or {}
                )
                morph_alias_rs = None
                if isinstance(morph_map, dict):
                    for mk, mv in morph_map.items():
                        mv_s = str(mv).strip()
                        if mv_s.endswith("::class"):
                            mv_s = mv_s[:-7].strip()
                        mv_s = mv_s.lstrip("\\")
                        if mv_s.endswith(f"\\{m_name}") or mv_s == m_name:
                            morph_alias_rs = str(mk).strip()
                            break
                model_attrs = [f'table = "{tbl}"']
                rk_rs = traits_rs.get("route_key") or (pk_cols_m[0] if (len(pk_cols_m) == 1 and pk_cols_m[0] != "id") else None)
                if rk_rs and rk_rs in cols:
                    model_attrs.append(f'route_key = "{rk_rs}"')
                if morph_alias_rs:
                    model_attrs.append(f'morph = "{morph_alias_rs}"')
                imp_crates: set[str] = set()
                r_fields: list[str] = []
                for cn, cm in cols.items():
                    rust_t, f_imps = _col_rust_type(cn, cm, cn in pk_set)
                    imp_crates.update(f_imps)
                    if cn in hidden_cols_rs or cm.get("hashed_cast") or cm.get("encrypted_cast"):
                        r_fields.append("    #[serde(skip_serializing)]")
                    if cn == key_col_rs:
                        r_fields.append("    #[key]")
                    if cm.get("default") is not None or (cn not in pk_set and cn not in writable_names_rs and bool(cm.get("notnull", True)) and not rust_t.startswith("Option<")):
                        r_fields.append("    #[default]")
                    r_fields.append(f"    pub {cn}: {rust_t},")
                rm_lines = ["use laravel::model::model;"]
                if "decimal" in imp_crates:
                    rm_lines.append("use laravel::numeric::Decimal;")
                if "timestamp" in imp_crates:
                    rm_lines.append("use laravel::time::Timestamp;")
                rm_lines.extend(["", f"#[model({', '.join(model_attrs)})]", f"pub struct {m_name} {{", *r_fields, "}"])
                _write(f"src/models/{sing}.rs", "\n".join(rm_lines) + "\n")
            if not re.search(rf"\b(?:pub\s+)?mod\s+{re.escape(sing)}\s*;", mod_exports):
                mod_exports += f"\npub mod {sing};\npub use {sing}::{m_name};\n"
        _write("src/models/mod.rs", mod_exports.lstrip("\n"))

        # Rust handlers & routes
        h_mod_rs = t_root / "src" / "http" / "handlers" / "mod.rs"
        h_mod_txt = h_mod_rs.read_text(encoding="utf-8") if h_mod_rs.is_file() else ""
        r_route_imports: list[str] = []
        r_route_regs: list[str] = []
        r_sanctum_route_regs: list[str] = []
        r_rbac_route_groups: dict[tuple[bool, tuple[str, ...]], list[str]] = {}
        for tbl in res_tables:
            meta = ordered_app_tables[tbl]
            sing = _singular(tbl)
            m_name = _pascal_case(sing)
            mod_slug = re.sub(r"[^a-z0-9_]+", "_", tbl.lower()) or "items"
            cols = meta.get("columns") or {}
            pk_cols = [str(c) for c in (meta.get("primary_key") or [])]
            pk_set = set(pk_cols)
            order_col = pk_cols[0] if pk_cols else (next(iter(cols)) if cols else "id")
            pk_col = pk_cols[0] if pk_cols else "id"
            pk_rust_t = "i64"
            if pk_col in cols:
                pk_rust_t, _ = _col_rust_type(pk_col, cols[pk_col], True)
            traits_rs = _collect_model_traits(inventory, tbl, meta)
            cols = _apply_model_casts_to_columns(meta.get("columns") or {}, traits_rs["casts"])
            soft_deletes_rs: bool = traits_rs["soft_deletes"]
            pagination_mode_rs: str | None = traits_rs["pagination_mode"]
            uses_api_resource_rs: bool = traits_rs["uses_api_resource"]
            index_wrapper_rs: str | None = traits_rs.get("response_wrapper")
            resource_wire_keys_rs: list[str] = list(traits_rs.get("resource_wire_keys") or [])
            json_without_wrapping_rs: bool = bool(traits_rs.get("json_without_wrapping"))
            has_wire_proj_rs: bool = bool(resource_wire_keys_rs)
            valid_model_tables_rs = set(ordered_app_tables.keys()) | set(ext_framework_tables.keys())
            with_rel_specs_rs = _resolve_with_relations(
                list(traits_rs.get("with_relations") or []),
                tbl,
                cols,
                meta,
                eff_tables,
                valid_model_tables_rs,
            )
            appends_rs = [str(a).strip() for a in (traits_rs.get("appends") or []) if str(a).strip()]
            has_wire_proj_rs = bool(resource_wire_keys_rs or with_rel_specs_rs or appends_rs)
            default_per_page_rs: int = int(traits_rs.get("per_page") or 15)
            requires_sanctum_rs: bool = traits_rs["requires_sanctum"]
            requires_verified_rs: bool = bool(traits_rs.get("requires_verified"))
            route_authz_rules_rs: list[str] = list(traits_rs.get("route_authz_rules") or [])
            policy_match_rs = traits_rs.get("policy_match") if requires_sanctum_rs else None
            pol_abilities_rs = (policy_match_rs or {}).get("abilities") or set()
            has_pol_view_rs = bool(policy_match_rs and "view" in pol_abilities_rs)
            has_pol_upd_rs = bool(policy_match_rs and "update" in pol_abilities_rs)
            has_pol_del_rs = bool(policy_match_rs and "delete" in pol_abilities_rs)
            has_any_pol_rs = has_pol_view_rs or has_pol_upd_rs or has_pol_del_rs
            owner_col_rs = (policy_match_rs or {}).get("owner_col") or ""
            owner_is_opt_rs = (
                bool(owner_col_rs)
                and owner_col_rs in cols
                and _col_rust_type(owner_col_rs, cols[owner_col_rs], False)[0].startswith("Option<")
            )
            has_async_ev_mod_rs = bool(
                (inventory.get("event_details") or inventory.get("events") or inventory.get("observers"))
                or any(
                    isinstance(m_d, dict) and m_d.get("observed_by")
                    for m_d in (inventory.get("model_details") or {}).values()
                )
            )
            obs_rs: list[str] = list(traits_rs.get("observers") or []) if has_async_ev_mod_rs else []
            ev_map_rs: dict[str, list[str]] = dict(traits_rs.get("model_events") or {}) if has_async_ev_mod_rs else {}
            ev_created_rs = list(ev_map_rs.get("created") or [])
            ev_updated_rs = list(ev_map_rs.get("updated") or [])
            ev_deleted_rs = list(ev_map_rs.get("deleted") or [])

            def _rs_lifecycle_lines(phase: str, id_var: str = "item") -> list[str]:
                out_lc: list[str] = []
                if not obs_rs and not ev_map_rs.get(phase):
                    return out_lc
                raw_id_expr = f"{id_var}.{pk_col}.to_string()" if has_single_pk_rs else "String::new()"
                for obs_c in obs_rs:
                    out_lc.append(f"    crate::events::generated::{obs_c}::{phase}(&{raw_id_expr});")
                for ev_c in ev_map_rs.get(phase) or []:
                    ev_fn = re.sub(r"[^a-z0-9_]+", "_", ev_c.lower()).strip("_")
                    out_lc.append(f"    crate::events::generated::handle_{ev_fn}(&crate::events::generated::{ev_c}Event {{ payload_id: Some({raw_id_expr}) }});")
                return out_lc
            has_tenant_rs: bool = traits_rs["has_tenant_id"]
            tenant_col_rs: str | None = traits_rs.get("tenant_col")
            route_key_rs: str | None = traits_rs.get("route_key")
            route_mount_path_rs: str = str(traits_rs.get("route_mount_path") or tbl)
            lookup_col_rs = route_key_rs or pk_col
            lookup_rust_t = "String" if (route_key_rs and route_key_rs != pk_col) else pk_rust_t
            nested_p_rs = traits_rs.get("nested_parent")
            if not (nested_p_rs and nested_p_rs.get("parent_table") in eff_tables):
                nested_p_rs = None
            has_single_pk_rs = len(pk_cols) <= 1
            sanctum_global_rs = bool(((inventory.get("data_compatibility") or {}).get("auth_tokens") or {}).get("sanctum_detected") or "personal_access_tokens" in eff_tables or (inventory.get("roles_permissions") or {}).get("gates"))
            has_pats_rs = "personal_access_tokens" in eff_tables
            tenant_mem_rs = _detect_tenant_membership(eff_tables, tenant_col_rs)

            unique_cols = _extract_unique_cols(meta)
            split_rules_rs = _collect_split_rules_for_table(inventory, sing, tbl)
            col_rules = split_rules_rs["store"]
            upd_col_rules_rs = split_rules_rs["update"]
            writable_cols = _filter_writable_columns(cols, pk_set, traits_rs)
            writable_names_rs = {wcn for wcn, _ in writable_cols}
            has_hashed_cols_rs = any(bool(cm.get("hashed_cast")) for _, cm in writable_cols)
            has_encrypted_cols_rs = any(bool(cm.get("encrypted_cast")) for _, cm in writable_cols)
            has_dec = any("DECIMAL" in str(cm.get("type") or "").upper() or "NUMERIC" in str(cm.get("type") or "").upper() for _, cm in writable_cols)
            input_fields: list[str] = []
            update_input_fields: list[str] = []
            sample_json_fields: list[str] = []
            req_rs_fields: list[str] = []
            filter_cols_rs, sort_cols_rs = _compute_filter_sort_cols(cols, traits_rs["hidden_cols"], traits_rs, pk_cols)
            has_restore_rs = bool(traits_rs.get("has_restore_action") and soft_deletes_rs and has_single_pk_rs)
            hashed_col_specs_rs: list[tuple[str, bool]] = []
            encrypted_col_specs_rs: list[tuple[str, bool, bool, bool]] = []
            for cn, cm in writable_cols:
                raw_rs = col_rules.get(cn, [])
                raw_upd = upd_col_rules_rs.get(cn, [r for r in raw_rs if r != "required"])
                opt = ("nullable" in raw_rs) or ("sometimes" in raw_rs) or (not bool(cm.get("notnull", True)))
                rt, col_imps_rs = _col_rust_type(cn, cm, False, force_nullable=opt)
                model_rt_enc, _ = _col_rust_type(cn, cm, False)
                if cm.get("hashed_cast"):
                    hashed_col_specs_rs.append((cn, rt.startswith("Option<")))
                elif cm.get("encrypted_cast"):
                    encrypted_col_specs_rs.append((cn, rt.startswith("Option<"), model_rt_enc.startswith("Option<"), "serde_json::Value" in rt))
                is_dec = "decimal" in col_imps_rs
                ckind = _col_kind_flags(cn, cm)

                def _build_rs_attrs(rules_seq: list[str], *, is_update: bool) -> list[str]:
                    attrs: list[str] = []
                    is_num_c = ckind in ("int", "uint", "float", "decimal") or "integer" in rules_seq or "numeric" in rules_seq
                    is_arr_c = "array" in rules_seq or rt.startswith("Vec<") or rt.startswith("Option<Vec<")
                    for r in rules_seq:
                        if r == "required" and not is_update:
                            attrs.append("required")
                        elif r == "filled":
                            attrs.append("filled")
                        elif r == "present":
                            attrs.append("present")
                        elif r == "prohibited":
                            attrs.append("prohibited")
                        elif r == "missing":
                            attrs.append("missing")
                        elif r == "email":
                            attrs.append("email")
                        elif r == "uuid":
                            attrs.append("uuid")
                        elif r == "json":
                            attrs.append("json")
                        elif r in ("date", "datetime"):
                            attrs.append("date")
                        elif r == "confirmed":
                            attrs.append("confirmed")
                        elif r == "array":
                            attrs.append("list")
                        elif r == "file":
                            attrs.append("file")
                        elif r == "image":
                            attrs.append("image")
                        elif r.startswith("min:"):
                            pat_num = r"-?\d+(?:\.\d+)?" if is_num_c else r"-?\d+"
                            mm = re.match(pat_num, r.split(":", 1)[1].strip())
                            if mm:
                                is_file_c = "file" in rules_seq or "image" in rules_seq or ckind == "file"
                                fn = "min_value" if is_num_c else ("min_kilobytes" if is_file_c else ("min_items" if is_arr_c else "min_length"))
                                attrs.append(f"{fn}({mm.group(0)})")
                        elif r.startswith("max:"):
                            pat_num = r"-?\d+(?:\.\d+)?" if is_num_c else r"-?\d+"
                            mm = re.match(pat_num, r.split(":", 1)[1].strip())
                            if mm:
                                is_file_c = "file" in rules_seq or "image" in rules_seq or ckind == "file"
                                fn = "max_value" if is_num_c else ("max_kilobytes" if is_file_c else ("max_items" if is_arr_c else "max_length"))
                                attrs.append(f"{fn}({mm.group(0)})")
                        elif r.startswith("in:"):
                            choices = [c.strip() for c in r.split(":", 1)[1].split(",") if c.strip()]
                            if choices:
                                attrs.append(f"one_of({', '.join(_go_escape(c) for c in choices)})")
                        elif r.startswith("not_in:"):
                            choices = [c.strip() for c in r.split(":", 1)[1].split(",") if c.strip()]
                            if choices:
                                attrs.append(f"not_one_of({', '.join(_go_escape(c) for c in choices)})")
                        elif r.startswith("regex:"):
                            pat = _strip_php_regex_delims(r.split(":", 1)[1])
                            if pat:
                                attrs.append(f'regex(r#"{pat}"#)')
                        elif r.startswith("not_regex:"):
                            pat = _strip_php_regex_delims(r.split(":", 1)[1])
                            if pat:
                                attrs.append(f'not_regex(r#"{pat}"#)')
                        elif r.startswith("exists:"):
                            ep = [p.strip() for p in r.split(":", 1)[1].split(",") if p.strip()]
                            if ep:
                                et = ep[0]
                                ec = ep[1] if len(ep) > 1 else cn
                                attrs.append(f"exists({_go_escape(et)}, {_go_escape(ec)})")
                        elif r.startswith(("required_if:", "prohibited_if:")):
                            fn_r, rest_r = r.split(":", 1)
                            parts_r = [p.strip() for p in rest_r.split(",") if p.strip()]
                            if len(parts_r) >= 2 and parts_r[0] in writable_names_rs:
                                for v_item in parts_r[1:]:
                                    attrs.append(f"{fn_r}({parts_r[0]}, {_go_escape(v_item)})")
                        elif r.startswith(("required_unless:", "prohibited_unless:")):
                            fn_r, rest_r = r.split(":", 1)
                            parts_r = [p.strip() for p in rest_r.split(",") if p.strip()]
                            if len(parts_r) >= 2 and parts_r[0] in writable_names_rs:
                                attrs.append(f"{fn_r}({parts_r[0]}, {_go_escape(parts_r[1])})")
                        elif r.startswith("exclude_if:"):
                            parts_r = [p.strip() for p in r.split(":", 1)[1].split(",") if p.strip()]
                            if len(parts_r) >= 2 and parts_r[0] in writable_names_rs:
                                for v_item in parts_r[1:]:
                                    attrs.append(f"prohibited_if({parts_r[0]}, {_go_escape(v_item)})")
                        elif r.startswith("exclude_unless:"):
                            parts_r = [p.strip() for p in r.split(":", 1)[1].split(",") if p.strip()]
                            if len(parts_r) >= 2 and parts_r[0] in writable_names_rs:
                                attrs.append(f"prohibited_unless({parts_r[0]}, {_go_escape(parts_r[1])})")
                        elif r.startswith(("required_with:", "required_without:", "required_without_all:", "prohibits:")):
                            fn_r, rest_r = r.split(":", 1)
                            others_r = [p.strip() for p in rest_r.split(",") if p.strip() and p.strip() in writable_names_rs]
                            if others_r:
                                attrs.append(f"{fn_r}({', '.join(others_r)})")
                    dedup_attrs: list[str] = []
                    for a in attrs:
                        if a not in dedup_attrs:
                            dedup_attrs.append(a)
                    return dedup_attrs

                v_attrs = _build_rs_attrs(raw_rs, is_update=False)
                if "required" in raw_rs:
                    req_rs_fields.append(cn)
                upd_attrs = _build_rs_attrs(raw_upd, is_update=True)
                upd_rt = rt if rt.startswith("Sometimes<") else f"Sometimes<{rt}>"
                uniq_raw_store = next((r for r in raw_rs if r.startswith("unique:")), None)
                uniq_raw_upd = next((r for r in raw_upd if r.startswith("unique:")), uniq_raw_store)
                if cn in unique_cols or uniq_raw_store is not None:
                    v_attrs.append(f"unique({m_name}::{cn})")
                if cn in unique_cols or uniq_raw_upd is not None:
                    filter_clause = ""
                    if uniq_raw_upd:
                        up_parts = [p.strip() for p in uniq_raw_upd.split(":", 1)[1].split(",") if p.strip()]
                        if len(up_parts) >= 6 and up_parts[4] in cols:
                            wcol, wval = up_parts[4], up_parts[5]
                            wck = _col_kind_flags(wcol, cols.get(wcol, {}))
                            if wck == "bool" and wval.lower() in ("0", "1", "true", "false"):
                                wlit = "true" if wval.lower() in ("1", "true") else "false"
                            elif wck in ("int", "uint") and re.fullmatch(r"-?\d+", wval):
                                wlit = wval
                            else:
                                wlit = _go_escape(wval)
                            filter_clause = f', filter = col("{wcol}").eq({wlit})'
                    upd_attrs.append(f'unique("{tbl}", "{cn}", ignore = route::<{m_name}>("{pk_col}"){filter_clause})')
                if v_attrs:
                    input_fields.append(f"    #[validate({', '.join(v_attrs)})]")
                input_fields.append(f"    pub {cn}: {rt},")
                if "confirmed" in raw_rs and f"{cn}_confirmation" not in writable_names_rs:
                    input_fields.append(f"    pub {cn}_confirmation: String,")
                if upd_attrs:
                    update_input_fields.append(f"    #[validate({', '.join(upd_attrs)})]")
                update_input_fields.append(f"    pub {cn}: {upd_rt},")
                if not opt or "required" in raw_rs:
                    base_rt = rt[7:-1] if rt.startswith("Option<") else rt
                    if is_dec:
                        sample_json_fields.append(f'"{cn}": "19.90"')
                    elif base_rt == "serde_json::Value":
                        sample_json_fields.append(f'"{cn}": {{}}')
                    elif base_rt in ("i64", "u64", "f64"):
                        sample_json_fields.append(f'"{cn}": 2')
                    elif base_rt == "bool":
                        sample_json_fields.append(f'"{cn}": true')
                    else:
                        sample_json_fields.append(f'"{cn}": "GEN-101"')

            need_hashmap_rs = bool(nested_p_rs or len(pk_cols) > 1)
            rh_lines = [
                "use laravel::db::{self, col};",
                *([] if (has_wire_proj_rs or has_tenant_rs or nested_p_rs) else ["use laravel::http::Created;"]),
                *(["use laravel::hash;"] if has_hashed_cols_rs else []),
                "use laravel::model::create;",
            ]
            if need_hashmap_rs:
                rh_lines.append("use std::collections::HashMap;")
            if has_dec:
                rh_lines.append("use laravel::numeric::Decimal;")
            if input_fields:
                if has_tenant_rs or nested_p_rs:
                    rh_lines.append("use laravel::validation::{Sometimes, ValidRequest};")
                else:
                    rh_lines.append("use laravel::validation::Sometimes;")
            rh_lines.extend([
                "use laravel::prelude::*;",
                "__SERDE_JSON_IMPORT_PLACEHOLDER__",
                "",
                f"use crate::models::{m_name};",
                "",
            ])
            if input_fields:
                rh_lines.extend([
                    f"#[laravel::input(fills = {m_name})]",
                    "#[validate(anyone)]",
                    f"pub struct Store{m_name} {{",
                    *input_fields,
                    "}",
                    "",
                    f"#[laravel::input(fills = {m_name})]",
                    "#[validate(anyone)]",
                    f"pub struct Update{m_name} {{",
                    *update_input_fields,
                    "}",
                    "",
                ])
            if has_wire_proj_rs:
                with_hydrate_rs: list[str] = []
                for wr in with_rel_specs_rs:
                    w_name = wr["name"]
                    w_mod = wr["target_model"]
                    w_pk = wr["target_pk"]
                    l_col = wr["local_col"]
                    ck_w = wr["col_kind"]
                    if ck_w == "int":
                        val_extract = f'src.get("{l_col}").and_then(|v| v.as_i64())'
                    elif ck_w == "uint":
                        val_extract = f'src.get("{l_col}").and_then(|v| v.as_u64())'
                    else:
                        val_extract = f'src.get("{l_col}").and_then(|v| v.as_str()).map(str::to_string)'
                    if wr["kind"] == "belongs_to":
                        with_hydrate_rs.extend([
                            f"    if let Some(fk_v) = {val_extract} {{",
                            f'        let rel_it: Option<crate::models::{w_mod}> = crate::models::{w_mod}::query().filter(col("{w_pk}").eq(fk_v)).first().await?;',
                            f'        out.insert("{w_name}".to_string(), serde_json::to_value(&rel_it).unwrap_or(serde_json::Value::Null));',
                            "    } else {",
                            f'        out.insert("{w_name}".to_string(), serde_json::Value::Null);',
                            "    }",
                        ])
                    else:
                        with_hydrate_rs.extend([
                            f"    if let Some(pk_v) = {val_extract} {{",
                            f'        let rel_rows: Vec<crate::models::{w_mod}> = crate::models::{w_mod}::query().filter(col("{w_pk}").eq(pk_v)).get().await?;',
                            f'        out.insert("{w_name}".to_string(), serde_json::to_value(&rel_rows).unwrap_or_else(|_| json!([])));',
                            "    } else {",
                            f'        out.insert("{w_name}".to_string(), json!([]));',
                            "    }",
                        ])
                appends_hydrate_rs: list[str] = []
                for ap in appends_rs:
                    if ap == "full_name" and "first_name" in cols and "last_name" in cols:
                        appends_hydrate_rs.extend([
                            f'    if !out.contains_key("{ap}") {{',
                            '        let fn_s = src.get("first_name").and_then(|v| v.as_str()).unwrap_or("").trim();',
                            '        let ln_s = src.get("last_name").and_then(|v| v.as_str()).unwrap_or("").trim();',
                            f'        out.insert("{ap}".to_string(), serde_json::Value::String(format!("{{fn_s}} {{ln_s}}").trim().to_string()));',
                            "    }",
                        ])
                    else:
                        base_guess_rs = re.sub(r"_(label|text|formatted|name)$", "", ap)
                        if base_guess_rs in cols and base_guess_rs != ap:
                            appends_hydrate_rs.extend([
                                f'    if !out.contains_key("{ap}") {{',
                                f'        let bv = src.get("{base_guess_rs}").and_then(|v| v.as_str()).unwrap_or("");',
                                f'        out.insert("{ap}".to_string(), serde_json::Value::String(bv.to_string()));',
                                "    }",
                            ])
                        else:
                            appends_hydrate_rs.extend([
                                f'    if !out.contains_key("{ap}") {{',
                                f'        out.insert("{ap}".to_string(), serde_json::Value::String(String::new()));',
                                "    }",
                            ])
                if resource_wire_keys_rs:
                    rs_wk_lit = ", ".join(_go_escape(wk) for wk in resource_wire_keys_rs)
                    init_obj_rs = [
                        f"const RESOURCE_WIRE_KEYS: &[&str] = &[{rs_wk_lit}];",
                        "",
                    ]
                    out_build_rs = [
                        "    let mut out = serde_json::Map::new();",
                        "    for k in RESOURCE_WIRE_KEYS {",
                        "        out.insert((*k).to_string(), src.get(*k).cloned().unwrap_or(serde_json::Value::Null));",
                        "    }",
                    ]
                else:
                    init_obj_rs = []
                    out_build_rs = ["    let mut out = src.clone();"]

                if with_rel_specs_rs:
                    rh_lines.extend([
                        *init_obj_rs,
                        "async fn enrich_resource_map(src: &serde_json::Map<String, serde_json::Value>) -> laravel::Result<serde_json::Value> {",
                        *out_build_rs,
                        *with_hydrate_rs,
                        *appends_hydrate_rs,
                        "    Ok(serde_json::Value::Object(out))",
                        "}",
                        "",
                        f"async fn to_resource_value(item: &{m_name}) -> laravel::Result<serde_json::Value> {{",
                        "    let src = serde_json::to_value(item).unwrap_or_else(|_| json!({}));",
                        "    let Some(obj) = src.as_object() else { return Ok(json!({})); };",
                        "    enrich_resource_map(obj).await",
                        "}",
                        "",
                    ])
                else:
                    rh_lines.extend([
                        *init_obj_rs,
                        "fn enrich_resource_map(src: &serde_json::Map<String, serde_json::Value>) -> serde_json::Value {",
                        *out_build_rs,
                        *appends_hydrate_rs,
                        "    serde_json::Value::Object(out)",
                        "}",
                        "",
                        f"fn to_resource_value(item: &{m_name}) -> serde_json::Value {{",
                        "    let src = serde_json::to_value(item).unwrap_or_else(|_| json!({}));",
                        "    let Some(obj) = src.as_object() else { return json!({}); };",
                        "    enrich_resource_map(obj)",
                        "}",
                        "",
                    ])

            def _rs_wrap_expr(val_expr: str) -> str:
                if not has_wire_proj_rs:
                    return val_expr
                proj = f"to_resource_value(&{val_expr}).await?" if with_rel_specs_rs else f"to_resource_value(&{val_expr})"
                if uses_api_resource_rs and not json_without_wrapping_rs:
                    return f'json!({{ "data": {proj} }})'
                return proj

            tenant_rs_type = "String"
            tenant_rs_col_opt = False
            if has_tenant_rs and tenant_col_rs:
                t_col_meta_rs = cols.get(tenant_col_rs, {})
                t_rs_full, _ = _col_rust_type(tenant_col_rs, t_col_meta_rs, False)
                tenant_rs_col_opt = t_rs_full.startswith("Option<")
                tenant_rs_base, _ = _col_rust_type(tenant_col_rs, t_col_meta_rs, False, force_nullable=False)
                tenant_rs_type = tenant_rs_base
                parse_rs_tid = (
                    f'    let Ok(parsed_tid) = tid_raw.parse::<{tenant_rs_base}>() else {{\n        return Ok(Err((StatusCode::FORBIDDEN, Json(json!({{ "message": "Invalid tenant scope." }}))).into_response()));\n    }};\n    Ok(Ok(parsed_tid))'
                    if tenant_rs_base in ("i64", "u64")
                    else "    Ok(Ok(tid_raw))"
                )
                u_pk_col_rs_t = _users_pk_col(eff_tables)
                rs_uid_type = _users_pk_spec(eff_tables)[2]
                if sanctum_global_rs or requires_sanctum_rs:
                    if has_pats_rs:
                        auth_step_rs = [
                            "    let uid_opt = crate::http::middleware::sanctum::verify_sanctum_user_id(request).await?;",
                            "    let Some(uid) = uid_opt else {",
                            '        return Ok(Err((StatusCode::UNAUTHORIZED, Json(json!({ "message": "Unauthenticated." }))).into_response()));',
                            "    };",
                        ]
                    else:
                        auth_step_rs = []
                else:
                    auth_step_rs = []

                if auth_step_rs and tenant_mem_rs["pivot_table"]:
                    piv_t = tenant_mem_rs["pivot_table"]
                    piv_u = tenant_mem_rs["pivot_user_col"]
                    piv_c = tenant_mem_rs["pivot_tenant_col"]
                    lookup_rs_lines = [
                        '    let requested = request.header("x-tenant-id").map(str::trim).unwrap_or("");',
                        f"    let _uid_type_check: &{rs_uid_type} = &uid;",
                        '    let row_tid: Option<String> = if !requested.is_empty() {',
                        f'        db::query!("SELECT CAST({piv_c} AS TEXT) FROM {piv_t} WHERE {piv_u} = {{uid}} AND {piv_c} = {{requested}} LIMIT 1").scalar().await?',
                        "    } else {",
                        f'        db::query!("SELECT CAST({piv_c} AS TEXT) FROM {piv_t} WHERE {piv_u} = {{uid}} LIMIT 1").scalar().await?',
                        "    };",
                        "    let tid_raw = row_tid.map(|s| s.trim().to_string()).filter(|s| !s.is_empty());",
                        "    let Some(tid_raw) = tid_raw else {",
                        '        return Ok(Err((StatusCode::FORBIDDEN, Json(json!({ "message": "This action is unauthorized." }))).into_response()));',
                        "    };",
                    ]
                elif auth_step_rs and tenant_mem_rs["user_has_col"]:
                    lookup_rs_lines = [
                        '    let requested = request.header("x-tenant-id").map(str::trim).unwrap_or("");',
                        f"    let _uid_type_check: &{rs_uid_type} = &uid;",
                        f'    let user_tid: Option<String> = db::query!("SELECT CAST({tenant_col_rs} AS TEXT) FROM users WHERE {u_pk_col_rs_t} = {{uid}} LIMIT 1").scalar().await?;',
                        "    let Some(tid_raw) = user_tid.map(|s| s.trim().to_string()).filter(|s| !s.is_empty()) else {",
                        '        return Ok(Err((StatusCode::FORBIDDEN, Json(json!({ "message": "This action is unauthorized." }))).into_response()));',
                        "    };",
                        "    if !requested.is_empty() && requested != tid_raw {",
                        '        return Ok(Err((StatusCode::FORBIDDEN, Json(json!({ "message": "This action is unauthorized." }))).into_response()));',
                        "    }",
                    ]
                else:
                    lookup_rs_lines = [
                        *(["    let _ = uid;"] if auth_step_rs else []),
                        '    let session_tid = request.session().ok().and_then(|s| s.get::<String>("tenant_id")).unwrap_or_default();',
                        '    let requested = request.header("x-tenant-id").map(str::trim).unwrap_or("");',
                        "    let tid_raw = if !session_tid.trim().is_empty() {",
                        "        if !requested.is_empty() && requested != session_tid.trim() {",
                        '            return Ok(Err((StatusCode::FORBIDDEN, Json(json!({ "message": "This action is unauthorized." }))).into_response()));',
                        "        }",
                        "        session_tid.trim().to_string()",
                        "    } else if !requested.is_empty() {",
                        "        requested.to_string()",
                        "    } else {",
                        '        return Ok(Err((StatusCode::FORBIDDEN, Json(json!({ "message": "Tenant membership verification failed." }))).into_response()));',
                        "    };",
                    ]

                rh_lines.extend([
                    f"async fn verify_tenant(request: &Request) -> laravel::Result<Result<{tenant_rs_type}, Response>> {{",
                    "    // belongs_to_tenant: resolve verified tenant context and fail closed if unverified",
                    *auth_step_rs,
                    *lookup_rs_lines,
                    parse_rs_tid,
                    "}",
                    "",
                ])

            nested_rs_helper: list[str] = []
            np_col_opt_rs = False
            if nested_p_rs:
                np_tbl_rs = nested_p_rs["parent_table"]
                np_param_rs = nested_p_rs["parent_param"]
                np_fk_rs = nested_p_rs["parent_fk"]
                np_meta_rs = eff_tables.get(np_tbl_rs) or {}
                np_pk_rs = ([str(c) for c in (np_meta_rs.get("primary_key") or [])] or ["id"])[0]
                np_fk_meta_rs = cols.get(np_fk_rs, {})
                np_fk_full_rs, _ = _col_rust_type(np_fk_rs, np_fk_meta_rs, False)
                np_col_opt_rs = np_fk_full_rs.startswith("Option<")
                np_fk_base_rs, _ = _col_rust_type(np_fk_rs, np_fk_meta_rs, False, force_nullable=False)
                if np_fk_base_rs in ("i64", "u64"):
                    np_parse_rs = [
                        f"    let Ok(parsed_p) = raw_parent.parse::<{np_fk_base_rs}>() else {{ return Ok(Err((StatusCode::NOT_FOUND, Json(json!({{ \"message\": \"Not Found.\" }}))).into_response())); }};",
                        f'    let cnt: Option<i64> = db::query!("SELECT COUNT(*) FROM {np_tbl_rs} WHERE {np_pk_rs} = {{parsed_p}}").scalar().await?;',
                        "    if cnt.unwrap_or(0) == 0 { return Ok(Err((StatusCode::NOT_FOUND, Json(json!({ \"message\": \"Not Found.\" }))).into_response())); }",
                        "    Ok(Ok(parsed_p))",
                    ]
                else:
                    np_parse_rs = [
                        f'    let cnt: Option<i64> = db::query!("SELECT COUNT(*) FROM {np_tbl_rs} WHERE {np_pk_rs} = {{raw_parent}}").scalar().await?;',
                        "    if cnt.unwrap_or(0) == 0 { return Ok(Err((StatusCode::NOT_FOUND, Json(json!({ \"message\": \"Not Found.\" }))).into_response())); }",
                        "    Ok(Ok(raw_parent.to_string()))",
                    ]
                nested_rs_helper = [
                    f"async fn verify_nested_parent(request: &Request) -> laravel::Result<Result<{np_fk_base_rs}, Response>> {{",
                    f'    let raw_parent = request.current_route().and_then(|rt| rt.param({_go_escape(np_param_rs)})).map(str::trim).unwrap_or("");',
                    '    if raw_parent.is_empty() { return Ok(Err((StatusCode::NOT_FOUND, Json(json!({ "message": "Not Found." }))).into_response())); }',
                    *np_parse_rs,
                    "}",
                    "",
                ]
                rh_lines.extend(nested_rs_helper)

            def _rs_base_query(var_name: str = "q", include_request_tenant: bool = True, *, skip_soft_delete: bool = False, force_mut: bool = False) -> list[str]:
                rl: list[str] = []
                if has_tenant_rs and tenant_col_rs and include_request_tenant:
                    rl.extend([
                        "    let tenant_val = match verify_tenant(&request).await? {",
                        "        Ok(v) => v,",
                        "        Err(resp) => return Ok(resp),",
                        "    };",
                    ])
                if nested_p_rs and include_request_tenant:
                    rl.extend([
                        "    let parent_val = match verify_nested_parent(&request).await? {",
                        "        Ok(v) => v,",
                        "        Err(resp) => return Ok(resp),",
                        "    };",
                    ])
                has_filters = bool(
                    force_mut
                    or (soft_deletes_rs and not skip_soft_delete)
                    or (has_tenant_rs and tenant_col_rs)
                    or nested_p_rs
                )
                kw = "mut " if has_filters else ""
                rl.append(f"    let {kw}{var_name} = {m_name}::query();")
                if soft_deletes_rs and not skip_soft_delete:
                    rl.append(f'    {var_name} = {var_name}.filter(col("deleted_at").is_null());')
                if has_tenant_rs and tenant_col_rs:
                    rl.append(f'    {var_name} = {var_name}.filter(col("{tenant_col_rs}").eq(tenant_val.clone()));')
                if nested_p_rs:
                    rl.append(f'    {var_name} = {var_name}.filter(col("{nested_p_rs["parent_fk"]}").eq(parent_val.clone()));')
                return rl

            rs_pag_default = "true" if pagination_mode_rs in ("length_aware", "simple", "cursor") else "false"
            rs_pag_call = (
                "q.simple_paginate(per_page).await?"
                if pagination_mode_rs == "simple"
                else (
                    "q.cursor_paginate(per_page).await?"
                    if pagination_mode_rs == "cursor"
                    else "q.paginate(per_page).await?"
                )
            )
            rs_filter_lines: list[str] = []
            for fc in filter_cols_rs:
                ck_f = _col_kind_flags(fc, cols.get(fc, {}))
                if ck_f in ("int", "uint"):
                    parse_t = "u64" if ck_f == "uint" else "i64"
                    rs_filter_lines.extend([
                        f'            if k == "{fc}" || k == "filter[{fc}]" {{',
                        f"                if let Ok(iv) = v.parse::<{parse_t}>() {{",
                        f'                    q = q.filter(col("{fc}").eq(iv));',
                        "                }",
                        "            }",
                    ])
                elif ck_f == "bool":
                    rs_filter_lines.extend([
                        f'            if k == "{fc}" || k == "filter[{fc}]" {{',
                        '                let bv = v == "true" || v == "1";',
                        f'                q = q.filter(col("{fc}").eq(bv));',
                        "            }",
                    ])
                else:
                    rs_filter_lines.extend([
                        f'            if k == "{fc}" || k == "filter[{fc}]" {{',
                        f'                q = q.filter(col("{fc}").eq(v.to_string()));',
                        "            }",
                    ])
            rs_sort_arms: list[str] = []
            for sc in sort_cols_rs:
                rs_sort_arms.append(f'        Some("-{sc}") => q = q.order_by(col("{sc}").desc()),')
                rs_sort_arms.append(f'        Some("{sc}") => q = q.order_by(col("{sc}")),')
            rs_sort_block = [
                '    match sort_param.as_deref() {',
                *rs_sort_arms,
                f'        _ => q = q.order_by("{order_col}"),',
                "    }",
            ]
            rs_index_query_init = _rs_base_query("q", include_request_tenant=True, skip_soft_delete=soft_deletes_rs, force_mut=True)
            rh_lines.extend([
                "#[allow(clippy::collapsible_if)]\nfn decode_query_component(raw: &str) -> String {",
                "    let replaced = raw.replace('+', \" \");",
                "    let bytes = replaced.as_bytes();",
                "    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());",
                "    let mut i = 0;",
                "    while i < bytes.len() {",
                "        if bytes[i] == b'%' && i + 2 < bytes.len() {",
                "            if let Ok(hx) = std::str::from_utf8(&bytes[i + 1..i + 3]) {",
                "                if let Ok(val) = u8::from_str_radix(hx, 16) {",
                "                    out.push(val);",
                "                    i += 3;",
                "                    continue;",
                "                }",
                "            }",
                "        }",
                "        out.push(bytes[i]);",
                "        i += 1;",
                "    }",
                "    String::from_utf8_lossy(&out).into_owned()",
                "}",
                "",
                "pub async fn index(request: Request) -> laravel::Result<Response> {",
                "    let mut sort_param: Option<String> = None;",
                *(["    let mut trashed_param: Option<String> = None;"] if soft_deletes_rs else []),
                *rs_index_query_init,
                "    if let Some(qs) = request.uri().query() {",
                "        for kv in qs.split('&') {",
                "            let Some((raw_k, raw_v)) = kv.split_once('=') else { continue; };",
                "            let k = decode_query_component(raw_k);",
                "            let v = decode_query_component(raw_v);",
                "            if v.is_empty() { continue; }",
                '            if k == "sort" { sort_param = Some(v); continue; }',
                *(["            if k == \"trashed\" { trashed_param = Some(v); continue; }"] if soft_deletes_rs else []),
                *rs_filter_lines,
                "        }",
                "    }",
                *(
                    [
                        '    match trashed_param.as_deref() {',
                        '        Some("only") => q = q.filter(col("deleted_at").is_not_null()),',
                        '        Some("with") => {},',
                        '        _ => q = q.filter(col("deleted_at").is_null()),',
                        "    }",
                    ]
                    if soft_deletes_rs
                    else []
                ),
                *rs_sort_block,
                f'    let use_paginate = {rs_pag_default} || request.uri().query().is_some_and(|qs| qs.split(\'&\').any(|kv| matches!(kv.split_once(\'=\').map(|(k, _)| k), Some("page" | "per_page"))));',
                "    if use_paginate {",
                "        let per_page: u64 = request",
                "            .uri()",
                "            .query()",
                "            .and_then(|qs| {",
                "                qs.split('&').find_map(|kv| {",
                "                    let (k, v) = kv.split_once('=')?;",
                '                    if k == "per_page" { v.parse::<u64>().ok() } else { None }',
                "                })",
                "            })",
                "            .filter(|&n| (1..=100).contains(&n))",
                f"            .unwrap_or({default_per_page_rs});",
                f"        let page = {rs_pag_call};",
                *(
                    [
                        "        let mut pv = serde_json::to_value(&page).unwrap_or_else(|_| json!({}));",
                        '        if let Some(arr) = pv.get_mut("data").and_then(|d| d.as_array_mut()) {',
                        "            for item_val in arr.iter_mut() {",
                        "                if let Some(obj) = item_val.as_object() {",
                        (
                            "                    *item_val = enrich_resource_map(obj).await?;"
                            if with_rel_specs_rs
                            else "                    *item_val = enrich_resource_map(obj);"
                        ),
                        "                }",
                        "            }",
                        "        }",
                        (
                            f'        return Ok(Json(json!({{ {_go_escape(index_wrapper_rs)}: pv }})).into_response());'
                            if index_wrapper_rs
                            else "        return Ok(Json(pv).into_response());"
                        ),
                    ]
                    if has_wire_proj_rs
                    else [
                        (
                            f'        return Ok(Json(json!({{ {_go_escape(index_wrapper_rs)}: page }})).into_response());'
                            if index_wrapper_rs
                            else "        return Ok(Json(page).into_response());"
                        )
                    ]
                ),
                "    }",
                f"    let items: Vec<{m_name}> = q.get().await?;",
                *(
                    [
                        *(
                            [
                                "    let mut projected: Vec<serde_json::Value> = Vec::with_capacity(items.len());",
                                "    for it in &items { projected.push(to_resource_value(it).await?); }",
                            ]
                            if with_rel_specs_rs
                            else ["    let projected: Vec<serde_json::Value> = items.iter().map(to_resource_value).collect();"]
                        ),
                        (
                            f'    Ok(Json(json!({{ {_go_escape(index_wrapper_rs)}: projected }})).into_response())'
                            if index_wrapper_rs
                            else "    Ok(Json(projected).into_response())"
                        ),
                    ]
                    if has_wire_proj_rs
                    else [
                        (
                            f'    Ok(Json(json!({{ {_go_escape(index_wrapper_rs)}: items }})).into_response())'
                            if index_wrapper_rs
                            else "    Ok(Json(items).into_response())"
                        )
                    ]
                ),
                "}",
                "",
            ])
            def _rs_policy_check(method_name: str, enabled: bool) -> list[str]:
                if not enabled or not policy_match_rs or not owner_col_rs:
                    return []
                pol_cls = policy_match_rs["class"]
                owner_bind = (
                    f"    let owner_pol_s = item.{owner_col_rs}.as_ref().map(|v| v.to_string());"
                    if owner_is_opt_rs
                    else f"    let owner_pol_s = Some(item.{owner_col_rs}.to_string());"
                )
                return [
                    "    let uid_pol = crate::http::middleware::sanctum::verify_sanctum_user_id(&request).await?.map(|u| u.to_string()).unwrap_or_default();",
                    owner_bind,
                    f"    if !crate::policies::generated::{pol_cls}::{method_name}(&uid_pol, owner_pol_s.as_deref()) {{",
                    '        return Ok((StatusCode::FORBIDDEN, Json(json!({ "message": "This action is unauthorized." }))).into_response());',
                    "    }",
                ]

            if has_single_pk_rs:
                show_sig_rs = (
                    "pub async fn show(Params(params): Params<HashMap<String, String>>, request: Request) -> laravel::Result<Response> {"
                    if nested_p_rs
                    else f"pub async fn show(Params(id): Params<{lookup_rust_t}>, {'request' if ((has_tenant_rs and tenant_col_rs) or has_pol_view_rs) else '_request'}: Request) -> laravel::Result<Response> {{"
                )
                show_id_bind = (
                    [f'    let id = params.get("id").cloned().unwrap_or_default();']
                    if nested_p_rs
                    else []
                )
                rh_lines.extend([
                    show_sig_rs,
                    *show_id_bind,
                    *_rs_base_query("q", include_request_tenant=True),
                    f'    let item: {m_name} = q.filter(col("{lookup_col_rs}").eq(id)).first().await?.or_abort(404)?;',
                    *_rs_policy_check("view", has_pol_view_rs),
                    f"    Ok(Json({_rs_wrap_expr('item')}).into_response())",
                    "}",
                    "",
                ])
            elif len(pk_cols) > 1:
                comp_filters_rs = [
                    f'    let k_{c} = params.get("{c}").cloned().unwrap_or_default();\n    q = q.filter(col("{c}").eq(k_{c}));'
                    for c in pk_cols
                ]
                rh_lines.extend([
                    "pub async fn show(Params(params): Params<HashMap<String, String>>, request: Request) -> laravel::Result<Response> {",
                    *_rs_base_query("q", include_request_tenant=True, force_mut=True),
                    *comp_filters_rs,
                    f"    let item: {m_name} = q.first().await?.or_abort(404)?;",
                    *_rs_policy_check("view", has_pol_view_rs),
                    f"    Ok(Json({_rs_wrap_expr('item')}).into_response())",
                    "}",
                    "",
                ])

            extra_create_fields_rs: list[str] = []
            extra_upd_chains_rs: list[str] = []
            hashed_prep_rs: list[str] = []
            hashed_upd_prep_rs: list[str] = []
            for h_cn, h_is_opt in hashed_col_specs_rs:
                if h_is_opt:
                    hashed_prep_rs.append(
                        f"    let hashed_{h_cn}: Option<String> = match &form.{h_cn} {{ Some(v) => Some(hash::make(v).await?.to_string()), None => None }};"
                    )
                    hashed_upd_prep_rs.append(
                        f"    let hashed_upd_{h_cn}: Option<String> = match form.{h_cn}.present() {{ Some(Some(v)) => Some(hash::make(v).await?.to_string()), _ => None }};"
                    )
                    extra_create_fields_rs.append(f"{h_cn}: hashed_{h_cn}")
                    extra_upd_chains_rs.append(f"if let Some(hv) = hashed_upd_{h_cn} {{ item.update().{h_cn}(Some(hv)).await?; }}")
                else:
                    hashed_prep_rs.append(f"    let hashed_{h_cn} = hash::make(&form.{h_cn}).await?.to_string();")
                    hashed_upd_prep_rs.append(
                        f"    let hashed_upd_{h_cn}: Option<String> = match form.{h_cn}.present() {{ Some(v) => Some(hash::make(v).await?.to_string()), None => None }};"
                    )
                    extra_create_fields_rs.append(f"{h_cn}: hashed_{h_cn}")
                    extra_upd_chains_rs.append(f"if let Some(hv) = hashed_upd_{h_cn} {{ item.update().{h_cn}(hv).await?; }}")
            for e_cn, e_form_opt, e_model_opt, e_is_json in encrypted_col_specs_rs:
                enc_arg = "&v.to_string()" if e_is_json else "v"
                enc_form_arg = "&form.{e_cn}.to_string()".format(e_cn=e_cn) if e_is_json else f"&form.{e_cn}"
                if e_form_opt:
                    hashed_prep_rs.append(
                        f"    let enc_{e_cn}_raw: Option<String> = match &form.{e_cn} {{ Some(v) => Some(crate::support::crypto_compat::encrypt_laravel_payload({enc_arg})?), None => None }};"
                    )
                    hashed_upd_prep_rs.append(
                        f"    let enc_upd_{e_cn}: Option<String> = match form.{e_cn}.present() {{ Some(Some(v)) => Some(crate::support::crypto_compat::encrypt_laravel_payload({enc_arg})?), _ => None }};"
                    )
                    extra_create_fields_rs.append(
                        f"{e_cn}: enc_{e_cn}_raw" if e_model_opt else f"{e_cn}: enc_{e_cn}_raw.unwrap_or_default()"
                    )
                else:
                    hashed_prep_rs.append(
                        f"    let enc_{e_cn}_raw = crate::support::crypto_compat::encrypt_laravel_payload({enc_form_arg})?;"
                    )
                    hashed_upd_prep_rs.append(
                        f"    let enc_upd_{e_cn}: Option<String> = match form.{e_cn}.present() {{ Some(v) => Some(crate::support::crypto_compat::encrypt_laravel_payload({enc_arg})?), None => None }};"
                    )
                    extra_create_fields_rs.append(
                        f"{e_cn}: Some(enc_{e_cn}_raw)" if e_model_opt else f"{e_cn}: enc_{e_cn}_raw"
                    )
                if e_model_opt:
                    extra_upd_chains_rs.append(f"if let Some(ev) = enc_upd_{e_cn} {{ item.update().{e_cn}(Some(ev)).await?; }}")
                else:
                    extra_upd_chains_rs.append(f"if let Some(ev) = enc_upd_{e_cn} {{ item.update().{e_cn}(ev).await?; }}")
            if has_tenant_rs and tenant_col_rs:
                tid_create_arg = "Some(tenant_val.clone())" if tenant_rs_col_opt else "tenant_val.clone()"
                extra_create_fields_rs.append(f"{tenant_col_rs}: {tid_create_arg}")
            if nested_p_rs:
                pid_create_arg = "Some(parent_val.clone())" if np_col_opt_rs else "parent_val.clone()"
                extra_create_fields_rs.append(f"{nested_p_rs['parent_fk']}: {pid_create_arg}")

            needs_req_store_rs = bool((has_tenant_rs and tenant_col_rs) or nested_p_rs)
            if needs_req_store_rs or has_hashed_cols_rs or has_encrypted_cols_rs:
                field_prefix = ", ".join(extra_create_fields_rs)
                if input_fields:
                    sig_rs = (
                        f"pub async fn store(form: ValidRequest<Store{m_name}>) -> laravel::Result<Response> {{"
                        if needs_req_store_rs
                        else f"pub async fn store(Valid(form): Valid<Store{m_name}>) -> laravel::Result<Response> {{"
                    )
                    req_extract_lines = (
                        ["    let request = form.request();"] if needs_req_store_rs else []
                    )
                    ten_lines_rs = (
                        [
                            "    let tenant_val = match verify_tenant(&request).await? {",
                            "        Ok(v) => v,",
                            "        Err(resp) => return Ok(resp),",
                            "    };",
                        ]
                        if (has_tenant_rs and tenant_col_rs)
                        else []
                    )
                    par_lines_rs = (
                        [
                            "    let parent_val = match verify_nested_parent(&request).await? {",
                            "        Ok(v) => v,",
                            "        Err(resp) => return Ok(resp),",
                            "    };",
                        ]
                        if nested_p_rs
                        else []
                    )
                    body_ref_rs = "let body = &*form;" if needs_req_store_rs else "let body = &form;"
                    create_inner = f"{m_name} {{ {field_prefix}, ..body }}" if field_prefix else f"{m_name} {{ ..body }}"
                    rh_lines.extend([
                        sig_rs,
                        *req_extract_lines,
                        *ten_lines_rs,
                        *par_lines_rs,
                        *hashed_prep_rs,
                        f"    {body_ref_rs}",
                        f"    let item = db::transaction(async |_| create!({create_inner}).await).await?;",
                        *_rs_lifecycle_lines("created"),
                        f"    Ok((StatusCode::CREATED, Json({_rs_wrap_expr('item')})).into_response())",
                        "}",
                    ])
                else:
                    ten_lines_rs = (
                        [
                            "    let tenant_val = match verify_tenant(&request).await? {",
                            "        Ok(v) => v,",
                            "        Err(resp) => return Ok(resp),",
                            "    };",
                        ]
                        if (has_tenant_rs and tenant_col_rs)
                        else []
                    )
                    par_lines_rs = (
                        [
                            "    let parent_val = match verify_nested_parent(&request).await? {",
                            "        Ok(v) => v,",
                            "        Err(resp) => return Ok(resp),",
                            "    };",
                        ]
                        if nested_p_rs
                        else []
                    )
                    rh_lines.extend([
                        "pub async fn store(request: Request) -> laravel::Result<Response> {",
                        *ten_lines_rs,
                        *par_lines_rs,
                        f"    let item = db::transaction(async |_| create!({m_name} {{ {field_prefix} }}).await).await?;",
                        *_rs_lifecycle_lines("created"),
                        f"    Ok((StatusCode::CREATED, Json({_rs_wrap_expr('item')})).into_response())",
                        "}",
                    ])
            elif has_wire_proj_rs:
                rh_lines.extend([
                    (
                        f"pub async fn store(Valid(form): Valid<Store{m_name}>) -> laravel::Result<Response> {{"
                        if input_fields
                        else f"pub async fn store() -> laravel::Result<Response> {{"
                    ),
                    (
                        f"    let item = db::transaction(async |_| create!({m_name} {{ ..form }}).await).await?;"
                        if input_fields
                        else f"    let item = db::transaction(async |_| create!({m_name} {{ .. }}).await).await?;"
                    ),
                    *_rs_lifecycle_lines("created"),
                    f"    Ok((StatusCode::CREATED, Json({_rs_wrap_expr('item')})).into_response())",
                    "}",
                ])
            else:
                rh_lines.extend([
                    (
                        f"pub async fn store(Valid(form): Valid<Store{m_name}>) -> laravel::Result<Created<{m_name}>> {{"
                        if input_fields
                        else f"pub async fn store() -> laravel::Result<Created<{m_name}>> {{"
                    ),
                    (
                        f"    let item = db::transaction(async |_| create!({m_name} {{ ..form }}).await).await?;"
                        if input_fields
                        else f"    let item = db::transaction(async |_| create!({m_name} {{ .. }}).await).await?;"
                    ),
                    *_rs_lifecycle_lines("created"),
                    "    Ok(Created(item))",
                    "}",
                ])
            if has_single_pk_rs:
                upd_extra_chain = ""
                if has_tenant_rs and tenant_col_rs:
                    upd_extra_chain += f".{tenant_col_rs}({'Some(tenant_val.clone())' if tenant_rs_col_opt else 'tenant_val.clone()'})"
                if nested_p_rs:
                    upd_extra_chain += f".{nested_p_rs['parent_fk']}({'Some(parent_val.clone())' if np_col_opt_rs else 'parent_val.clone()'})"
                upd_sig_rs = (
                    "pub async fn update(Params(params): Params<HashMap<String, String>>, request: Request) -> laravel::Result<Response> {"
                    if nested_p_rs
                    else f"pub async fn update(Params(id): Params<{lookup_rust_t}>, request: Request) -> laravel::Result<Response> {{"
                )
                upd_id_bind = ['    let id = params.get("id").cloned().unwrap_or_default();'] if nested_p_rs else []
                if input_fields:
                    rh_lines.extend([
                        "",
                        upd_sig_rs,
                        *upd_id_bind,
                        *_rs_base_query("q", include_request_tenant=True),
                        f'    let mut item: {m_name} = q.filter(col("{lookup_col_rs}").eq(id{".clone()" if (nested_p_rs or lookup_rust_t == "String") else ""})).first().await?.or_abort(404)?;',
                        *_rs_policy_check("update", has_pol_upd_rs),
                        f"    let form: Update{m_name} = request.validate::<Update{m_name}>().await?;",
                        *hashed_upd_prep_rs,
                        f"    item.update().fill(&form){upd_extra_chain}.await?;",
                        *[f"    {ln}" for ln in extra_upd_chains_rs],
                        *_rs_base_query("q_ref", include_request_tenant=False),
                        f'    let refreshed: {m_name} = q_ref.filter(col("{pk_col}").eq(item.{pk_col}{".clone()" if _col_rust_type(pk_col, cols.get(pk_col, {}), True, force_nullable=False)[0] == "String" else ""})).first().await?.or_abort(404)?;',
                        *_rs_lifecycle_lines("updated", "refreshed"),
                        f"    Ok(Json({_rs_wrap_expr('refreshed')}).into_response())",
                        "}",
                    ])
                else:
                    rh_lines.extend([
                        "",
                        upd_sig_rs.replace("mut request: Request", "request: Request"),
                        *upd_id_bind,
                        *_rs_base_query("q", include_request_tenant=True),
                        f'    let item: {m_name} = q.filter(col("{lookup_col_rs}").eq(id)).first().await?.or_abort(404)?;',
                        *_rs_policy_check("update", has_pol_upd_rs),
                        f"    Ok(Json({_rs_wrap_expr('item')}).into_response())",
                        "}",
                    ])
                del_sig_rs = (
                    "pub async fn destroy(Params(params): Params<HashMap<String, String>>, request: Request) -> laravel::Result<Response> {"
                    if nested_p_rs
                    else f"pub async fn destroy(Params(id): Params<{lookup_rust_t}>, {'request' if ((has_tenant_rs and tenant_col_rs) or has_pol_del_rs) else '_request'}: Request) -> laravel::Result<Response> {{"
                )
                rh_lines.extend([
                    "",
                    del_sig_rs,
                    *upd_id_bind,
                    *_rs_base_query("q", include_request_tenant=True),
                    f'    let item: {m_name} = q.filter(col("{lookup_col_rs}").eq(id)).first().await?.or_abort(404)?;',
                    *_rs_policy_check("delete", has_pol_del_rs),
                    *(
                        [
                            "    db::transaction(async |_| {",
                            f'        db::table("{tbl}").filter(col("{pk_col}").eq(item.{pk_col}{".clone()" if _col_rust_type(pk_col, cols.get(pk_col, {}), True, force_nullable=False)[0] == "String" else ""})).update(db::values! {{ deleted_at: laravel::now() }}).await',
                            "    }).await?;",
                        ]
                        if soft_deletes_rs
                        else [
                            "    db::transaction(async |_| item.delete().await).await?;",
                        ]
                    ),
                    *_rs_lifecycle_lines("deleted"),
                    '    Ok(Json(json!({ "deleted": true })).into_response())',
                    "}",
                ])
                if has_restore_rs:
                    rest_sig_rs = (
                        "pub async fn restore(Params(params): Params<HashMap<String, String>>, request: Request) -> laravel::Result<Response> {"
                        if nested_p_rs
                        else f"pub async fn restore(Params(id): Params<{lookup_rust_t}>, {'request' if (has_tenant_rs and tenant_col_rs) else '_request'}: Request) -> laravel::Result<Response> {{"
                    )
                    rh_lines.extend([
                        "",
                        rest_sig_rs,
                        *upd_id_bind,
                        *_rs_base_query("q", include_request_tenant=True, skip_soft_delete=True),
                        f'    let item: {m_name} = q.filter(col("{lookup_col_rs}").eq(id)).first().await?.or_abort(404)?;',
                        "    db::transaction(async |_| {",
                        f'        db::table("{tbl}").filter(col("{pk_col}").eq(item.{pk_col}{".clone()" if _col_rust_type(pk_col, cols.get(pk_col, {}), True, force_nullable=False)[0] == "String" else ""})).update(db::values! {{ deleted_at: Option::<laravel::time::Timestamp>::None }}).await',
                        "    }).await?;",
                        *_rs_base_query("q_after", include_request_tenant=False),
                        f'    let restored: {m_name} = q_after.filter(col("{pk_col}").eq(item.{pk_col})).first().await?.or_abort(404)?;',
                        f"    Ok(Json({_rs_wrap_expr('restored')}).into_response())",
                        "}",
                    ])
            elif len(pk_cols) > 1:
                comp_filters_rs = [
                    f'    let k_{c} = params.get("{c}").cloned().unwrap_or_default();\n    q = q.filter(col("{c}").eq(k_{c}.clone()));'
                    for c in pk_cols
                ]
                comp_filters_ref_rs = [
                    f'    q_ref = q_ref.filter(col("{c}").eq(item.{c}.clone()));'
                    for c in pk_cols
                ]
                if input_fields:
                    rh_lines.extend([
                        "",
                        "pub async fn update(Params(params): Params<HashMap<String, String>>, mut request: Request) -> laravel::Result<Response> {",
                        *_rs_base_query("q", include_request_tenant=True, force_mut=True),
                        *comp_filters_rs,
                        f"    let mut item: {m_name} = q.first().await?.or_abort(404)?;",
                        *_rs_policy_check("update", has_pol_upd_rs),
                        f"    let form: Update{m_name} = request.validate::<Update{m_name}>().await?;",
                        "    item.update().fill(&form).await?;",
                        *_rs_base_query("q_ref", include_request_tenant=False, force_mut=True),
                        *comp_filters_ref_rs,
                        f"    let refreshed: {m_name} = q_ref.first().await?.or_abort(404)?;",
                        *_rs_lifecycle_lines("updated", "refreshed"),
                        f"    Ok(Json({_rs_wrap_expr('refreshed')}).into_response())",
                        "}",
                    ])
                else:
                    rh_lines.extend([
                        "",
                        "pub async fn update(Params(params): Params<HashMap<String, String>>, request: Request) -> laravel::Result<Response> {",
                        *_rs_base_query("q", include_request_tenant=True, force_mut=True),
                        *comp_filters_rs,
                        f"    let item: {m_name} = q.first().await?.or_abort(404)?;",
                        *_rs_policy_check("update", has_pol_upd_rs),
                        f"    Ok(Json({_rs_wrap_expr('item')}).into_response())",
                        "}",
                    ])
                rh_lines.extend([
                    "",
                    "pub async fn destroy(Params(params): Params<HashMap<String, String>>, request: Request) -> laravel::Result<Response> {",
                    *_rs_base_query("q", include_request_tenant=True, force_mut=True),
                    *comp_filters_rs,
                    f"    let item: {m_name} = q.first().await?.or_abort(404)?;",
                    *_rs_policy_check("delete", has_pol_del_rs),
                    "    db::transaction(async |_| item.delete().await).await?;",
                    *_rs_lifecycle_lines("deleted"),
                    '    Ok(Json(json!({ "deleted": true })).into_response())',
                    "}",
                ])

            rs_body_joined = "\n".join(rh_lines) + "\n"
            uses_json_macro = "json!(" in rs_body_joined
            rs_body_final = rs_body_joined.replace(
                "__SERDE_JSON_IMPORT_PLACEHOLDER__\n",
                "use serde_json::json;\n" if uses_json_macro else "",
            )
            _write(f"src/http/handlers/{mod_slug}.rs", rs_body_final)
            if f"pub mod {mod_slug};" not in h_mod_txt:
                h_mod_txt += f"\npub mod {mod_slug};\n"

            r_route_imports.append(f"use crate::http::handlers::{mod_slug};")
            target_r_regs = (
                r_rbac_route_groups.setdefault((requires_verified_rs, tuple(route_authz_rules_rs)), [])
                if (requires_verified_rs or route_authz_rules_rs)
                else (r_sanctum_route_regs if requires_sanctum_rs else r_route_regs)
            )
            target_r_regs.append(f'        route.get("/{route_mount_path_rs}", {mod_slug}::index);')
            target_r_regs.append(f'        route.post("/{route_mount_path_rs}", {mod_slug}::store);')
            if has_single_pk_rs:
                target_r_regs.append(f'        route.get("/{route_mount_path_rs}/{{id}}", {mod_slug}::show);')
                target_r_regs.append(f'        route.put("/{route_mount_path_rs}/{{id}}", {mod_slug}::update);')
                target_r_regs.append(f'        route.patch("/{route_mount_path_rs}/{{id}}", {mod_slug}::update);')
                target_r_regs.append(f'        route.delete("/{route_mount_path_rs}/{{id}}", {mod_slug}::destroy);')
                if has_restore_rs:
                    target_r_regs.append(f'        route.post("/{route_mount_path_rs}/{{id}}/restore", {mod_slug}::restore);')
            elif len(pk_cols) > 1:
                comp_path_rs = "/".join(f"{{{c}}}" for c in pk_cols)
                target_r_regs.append(f'        route.get("/{route_mount_path_rs}/{comp_path_rs}", {mod_slug}::show);')
                target_r_regs.append(f'        route.put("/{route_mount_path_rs}/{comp_path_rs}", {mod_slug}::update);')
                target_r_regs.append(f'        route.patch("/{route_mount_path_rs}/{comp_path_rs}", {mod_slug}::update);')
                target_r_regs.append(f'        route.delete("/{route_mount_path_rs}/{comp_path_rs}", {mod_slug}::destroy);')

            rt_lines = [
                "use laravel::testing::prelude::*;",
                "",
                "#[laravel::test]",
                f"async fn {mod_slug}_workflow_parity(app: Application) {{",
            ]
            if requires_sanctum_rs:
                rt_lines.append(f'    app.get("/api/{route_mount_path_rs}").await.assert_unauthorized();')
            else:
                rt_lines.extend([
                    f'    app.get("/api/{route_mount_path_rs}").await.assert_ok();',
                    f'    app.post("/api/{route_mount_path_rs}").json(json!({{ {", ".join(sample_json_fields)} }})).await.assert_created();',
                ])
                if req_rs_fields:
                    rt_lines.append(f'    app.post("/api/{route_mount_path_rs}").json(json!({{ "{req_rs_fields[0]}": "" }})).await.assert_unprocessable();')
            rt_lines.append("}")
            _write(f"tests/{mod_slug}.rs", "\n".join(rt_lines) + "\n")

        runtime_caps_rs = _extract_runtime_capabilities(inventory)
        sanctum_detected_rs = bool(((inventory.get("data_compatibility") or {}).get("auth_tokens") or {}).get("sanctum_detected"))
        sanctum_effective_rs = bool(sanctum_detected_rs or r_sanctum_route_regs or r_rbac_route_groups or runtime_caps_rs["has_rbac"] or inventory.get("broadcast_channels"))
        route_groups_rs = _collect_custom_and_redirect_routes(inventory, res_tables, sanctum_detected=sanctum_effective_rs)
        if any(cr.get("auth") or cr.get("verified") or cr.get("rbac_rules") for cr in (*route_groups_rs["api_custom"], *route_groups_rs["web_custom"])):
            sanctum_effective_rs = True
        auth_spec_rs = _auth_provider_spec(inventory, eff_tables)
        session_cfg_rs = (inventory.get("config_policies") or {}).get("session_config") or {}
        cors_creds_rs, cors_origins_rs = _extract_cors_settings(inventory)
        has_api_custom_rs = bool(route_groups_rs["api_custom"])
        has_channels_rs = bool(inventory.get("broadcast_channels"))
        has_web_routes_rs = bool(
            route_groups_rs["web_custom"]
            or route_groups_rs["redirects"]
            or route_groups_rs["fallbacks"]
            or runtime_caps_rs["has_csrf_cookie"]
            or runtime_caps_rs["has_storage_compat"]
            or has_channels_rs
        )

        h_mod_txt = _emit_rust_compat_artifacts(
            inventory,
            _write,
            existing_root=t_root,
            h_mod_txt=h_mod_txt,
            r_route_imports=r_route_imports,
            r_route_regs=r_route_regs,
            eff_tables=eff_tables,
        )

        mw_mod_path_rs = t_root / "src" / "http" / "middleware" / "mod.rs"
        mw_mod_txt_rs = mw_mod_path_rs.read_text(encoding="utf-8") if mw_mod_path_rs.is_file() else ""
        mw_added_any = False

        user_morph_rs = _resolve_user_morph_type(inventory)
        csrf_except_rs = _extract_csrf_except(inventory)
        has_policies_rs = bool(inventory.get("policy_abilities"))
        has_gate_before_rs = any(
            isinstance(ph, dict) and ph.get("has_before")
            for ph in (((inventory.get("roles_permissions") or {}).get("policy_hooks") or {}).values())
        )
        if sanctum_effective_rs or "personal_access_tokens" in eff_tables:
            _emit_sanctum_rust(_write, existing_root=t_root, eff_tables=eff_tables, user_morph=user_morph_rs, auth_spec=auth_spec_rs)
            mw_mod_txt_rs = mw_mod_path_rs.read_text(encoding="utf-8") if mw_mod_path_rs.is_file() else mw_mod_txt_rs
            if not re.search(r"\b(?:pub\s+)?mod\s+sanctum\s*;", mw_mod_txt_rs):
                mw_mod_txt_rs += "\npub mod sanctum;\n"
            mw_added_any = True
            _emit_rust_auth_handler(eff_tables, _write, user_morph=user_morph_rs, auth_spec=auth_spec_rs)
            if "pub mod auth;" not in h_mod_txt:
                h_mod_txt += "\npub mod auth;\n"
            if "use crate::http::handlers::auth;" not in r_route_imports:
                r_route_imports.append("use crate::http::handlers::auth;")
            if not any('"/login"' in r for r in r_route_regs):
                r_route_regs.append('        route.post("/login", auth::login);')
            if not any('"/logout"' in r for r in r_sanctum_route_regs):
                r_sanctum_route_regs.append('        route.post("/logout", auth::logout);')
            if not any('"/user"' in r for r in r_sanctum_route_regs):
                r_sanctum_route_regs.append('        route.get("/user", auth::user);')
        if has_channels_rs:
            if not any('"/broadcasting/auth"' in r for r in r_sanctum_route_regs):
                r_sanctum_route_regs.append('        route.post("/broadcasting/auth", broadcasting_gen::authorize_http);')

        if runtime_caps_rs["has_rbac"]:
            _write(
                "src/http/middleware/rbac.rs",
                _rbac_rust_source(
                    eff_tables,
                    [rules_t for (_, rules_t) in r_rbac_route_groups.keys() if rules_t],
                    user_morph=user_morph_rs,
                    has_policies=has_policies_rs,
                    has_gate_before=has_gate_before_rs,
                    auth_spec=auth_spec_rs,
                ),
            )
            if not re.search(r"\b(?:pub\s+)?mod\s+rbac\s*;", mw_mod_txt_rs):
                mw_mod_txt_rs += "\npub mod rbac;\n"
            mw_added_any = True

        if runtime_caps_rs["has_throttle"]:
            _write(
                "src/http/middleware/throttle.rs",
                _throttle_rust_source(runtime_caps_rs["default_limit"], runtime_caps_rs["default_window_secs"]),
            )
            if not re.search(r"\b(?:pub\s+)?mod\s+throttle\s*;", mw_mod_txt_rs):
                mw_mod_txt_rs += "\npub mod throttle;\n"
            mw_added_any = True

        if mw_added_any:
            _write("src/http/middleware/mod.rs", mw_mod_txt_rs.lstrip("\n"))
            if (t_root / "src" / "http" / "mod.rs").is_file():
                _ensure_rust_pub_mod(_write, t_root, "src/http/mod.rs", "middleware")

        if runtime_caps_rs["has_storage_compat"]:
            _emit_rust_storage_handler(_write)
            if "pub mod storage_compat;" not in h_mod_txt:
                h_mod_txt += "\npub mod storage_compat;\n"

        if has_api_custom_rs or any(not (wc.get("view") or wc.get("inertia")) for wc in route_groups_rs["web_custom"]):
            _emit_rust_custom_handlers(route_groups_rs, _write)
            if "pub mod custom;" not in h_mod_txt:
                h_mod_txt += "\npub mod custom;\n"

        _write("src/http/handlers/mod.rs", h_mod_txt.lstrip("\n"))

        if r_route_regs or r_sanctum_route_regs or r_rbac_route_groups or has_api_custom_rs:
            if has_api_custom_rs:
                all_existing_rs = (
                    *r_route_regs,
                    *r_sanctum_route_regs,
                    *(ln for grp in r_rbac_route_groups.values() for ln in grp),
                )
                added_custom_rs = False
                for cr in route_groups_rs["api_custom"]:
                    c_uri = cr["clean_api_uri"].strip("/")
                    fn_c = re.sub(r"[^a-z0-9_]+", "_", f"custom_{cr['method'].lower()}_{c_uri}").strip("_")
                    c_methods = [m.upper() for m in (cr.get("methods") or [cr["method"]]) if str(m).strip()]
                    if cr["method"] == "ANY" or "ANY" in c_methods:
                        m_rs = "any"
                        call_rs = f'route.any("/{c_uri}", custom::{fn_c});'
                    elif len(c_methods) > 1:
                        m_rs = "on"
                        m_arr = ", ".join(f'Method::{m}' for m in c_methods if m in ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD")) or "Method::GET"
                        call_rs = f'route.on(&[{m_arr}], "/{c_uri}", custom::{fn_c});'
                    else:
                        m_rs = {"GET": "get", "POST": "post", "PUT": "put", "PATCH": "patch", "DELETE": "delete"}.get(cr["method"], "get")
                        call_rs = f'route.{m_rs}("/{c_uri}", custom::{fn_c});'
                    marker = f'route.{m_rs}("/{c_uri}",'
                    if any(marker in ex or f'route.any("/{c_uri}",' in ex for ex in all_existing_rs):
                        continue
                    c_rbac = tuple(cr.get("rbac_rules") or ())
                    c_ver = bool(cr.get("verified"))
                    if c_ver or c_rbac:
                        tgt_list = r_rbac_route_groups.setdefault((c_ver, c_rbac), [])
                    else:
                        tgt_list = r_sanctum_route_regs if cr["auth"] else r_route_regs
                    line = f"        {call_rs}"
                    tgt_list.append(line)
                    all_existing_rs = (*all_existing_rs, line)
                    added_custom_rs = True
                if added_custom_rs and "use crate::http::handlers::custom;" not in r_route_imports:
                    r_route_imports.append("use crate::http::handlers::custom;")

            seen_rs_routes: set[tuple[str, str]] = {("GET", "/version"), ("GET", "/health")}
            dedup_pub_rs = _dedup_route_lines(r_route_regs, seen_rs_routes, is_rust=True)
            dedup_sanctum_rs = _dedup_route_lines(r_sanctum_route_regs, seen_rs_routes, is_rust=True)
            if any("broadcasting_gen::authorize_http" in ln for ln in dedup_sanctum_rs):
                r_route_imports.append("use crate::broadcasting::generated as broadcasting_gen;")
            dedup_rbac_blocks: list[str] = []
            used_ver_rs = False
            rbac_fn_names_rs: list[str] = []
            for (is_ver_rs, rules_t), grp_lines in sorted(r_rbac_route_groups.items()):
                filtered_grp = _dedup_route_lines(["    " + ln for ln in grp_lines], seen_rs_routes, is_rust=True)
                if not filtered_grp:
                    continue
                if is_ver_rs and rules_t:
                    used_ver_rs = True
                    fn_rb = _rust_authz_fn_name(rules_t)
                    if fn_rb not in rbac_fn_names_rs:
                        rbac_fn_names_rs.append(fn_rb)
                    dedup_rbac_blocks.append("        route.middleware(require_verified_email).group(|route| {")
                    dedup_rbac_blocks.append(f"            route.middleware({fn_rb}).group(|route| {{")
                    dedup_rbac_blocks.extend("        " + ln.lstrip() if ln.startswith("    ") else "        " + ln for ln in filtered_grp)
                    dedup_rbac_blocks.append("            });")
                    dedup_rbac_blocks.append("        });")
                elif is_ver_rs:
                    used_ver_rs = True
                    dedup_rbac_blocks.append("        route.middleware(require_verified_email).group(|route| {")
                    dedup_rbac_blocks.extend(filtered_grp)
                    dedup_rbac_blocks.append("        });")
                elif rules_t:
                    fn_rb = _rust_authz_fn_name(rules_t)
                    if fn_rb not in rbac_fn_names_rs:
                        rbac_fn_names_rs.append(fn_rb)
                    dedup_rbac_blocks.append(f"        route.middleware({fn_rb}).group(|route| {{")
                    dedup_rbac_blocks.extend(filtered_grp)
                    dedup_rbac_blocks.append("        });")

            r_mw_import: list[str] = []
            if dedup_sanctum_rs or dedup_rbac_blocks:
                if used_ver_rs:
                    r_mw_import.append("use crate::http::middleware::sanctum::{require_sanctum_bearer, require_verified_email};")
                else:
                    r_mw_import.append("use crate::http::middleware::sanctum::require_sanctum_bearer;")
            if runtime_caps_rs["has_throttle"]:
                r_mw_import.append("use crate::http::middleware::throttle::throttle_api;")
            if rbac_fn_names_rs:
                r_mw_import.append(f"use crate::http::middleware::rbac::{{{', '.join(rbac_fn_names_rs)}}};")
            need_cors_rs = cors_creds_rs or (bool(cors_origins_rs) and cors_origins_rs != ["*"])
            if need_cors_rs:
                explicit_rs = [o for o in cors_origins_rs if o != "*"]
                origins_match_arms = ", ".join(_go_escape(o) for o in explicit_rs)
                cors_helper_rs = [
                    "fn resolve_cors_origin(request: &Request) -> Option<String> {",
                    '    let origin = request.header("origin")?.trim();',
                    "    if origin.is_empty() { return None; }",
                    '    if let Ok(env_o) = std::env::var("CORS_ALLOWED_ORIGINS") {',
                    '        if !env_o.trim().is_empty() {',
                    '            return env_o.split(\',\').any(|c| c.trim() == origin).then(|| origin.to_string());',
                    "        }",
                    "    }",
                    *(
                        [f"    [{origins_match_arms}].iter().any(|&c| c == origin).then(|| origin.to_string())"]
                        if explicit_rs
                        else ["    None"]
                    ),
                    "}",
                    "",
                    "fn apply_cors_headers(mut resp: Response, origin: Option<&str>) -> Response {",
                    '    resp = resp.with_header("vary", "Origin")',
                    '        .with_header("access-control-allow-methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")',
                    '        .with_header("access-control-allow-headers", "Authorization, Content-Type, Accept, X-Requested-With, X-XSRF-TOKEN, X-Tenant-ID");',
                    "    if let Some(org) = origin {",
                    '        resp = resp.with_header("access-control-allow-origin", org);',
                    *(['        resp = resp.with_header("access-control-allow-credentials", "true");'] if cors_creds_rs else []),
                    "    }",
                    "    resp",
                    "}",
                    "",
                    "#[middleware]",
                    "async fn laravel_api_headers(request: Request, next: Next) -> Response {",
                    "    let origin = resolve_cors_origin(&request);",
                    '    if request.method().as_str() == "OPTIONS" {',
                    "        return apply_cors_headers(StatusCode::NO_CONTENT.into_response(), origin.as_deref());",
                    "    }",
                    '    let resp = next.run(request).await.with_header("cache-control", "no-cache, private");',
                    "    apply_cors_headers(resp, origin.as_deref())",
                    "}",
                ]
            else:
                cors_helper_rs = [
                    "#[middleware]",
                    "async fn laravel_api_headers(request: Request, next: Next) -> Response {",
                    '    if request.method().as_str() == "OPTIONS" {',
                    "        return StatusCode::NO_CONTENT.into_response()",
                    '            .with_header("access-control-allow-origin", "*")',
                    '            .with_header("access-control-allow-methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")',
                    '            .with_header("access-control-allow-headers", "Authorization, Content-Type, Accept, X-Requested-With, X-Tenant-ID");',
                    "    }",
                    "    next.run(request)",
                    "        .await",
                    '        .with_header("cache-control", "no-cache, private")',
                    '        .with_header("access-control-allow-origin", "*")',
                    "}",
                ]

            inner_api_regs = [
                *dedup_pub_rs,
                *(
                    [
                        "        route.middleware(require_sanctum_bearer).group(|route| {",
                        *dedup_sanctum_rs,
                        *dedup_rbac_blocks,
                        "        });",
                    ]
                    if (dedup_sanctum_rs or dedup_rbac_blocks)
                    else []
                ),
            ]
            fallback_rs_line = (
                "    route.fallback(async |request: Request| {\n"
                "        let origin = resolve_cors_origin(&request);\n"
                '        apply_cors_headers((StatusCode::NOT_FOUND, Json(json!({ "message": "Not Found." }))).into_response(), origin.as_deref())\n'
                "    });"
                if need_cors_rs
                else '    route.fallback(async || (StatusCode::NOT_FOUND, Json(json!({ "message": "Not Found." }))).into_response().with_header("access-control-allow-origin", "*"));'
            )
            uses_method_rs = any("route.on(" in ln for ln in inner_api_regs)
            http_imps_rs = "Method, Next, Request, Response, middleware" if uses_method_rs else "Next, Request, Response, middleware"
            api_lines = [
                f"use laravel::http::{{{http_imps_rs}}};",
                "use laravel::prelude::*;",
                "use serde_json::json;",
                "",
                *r_mw_import,
                *r_route_imports,
                "",
                *cors_helper_rs,
                "",
                "pub fn routes(route: &mut Router) {",
                "    route.middleware(laravel_api_headers).group(|route| {",
                '        route.get("/version", async || Json(json!({ "laravel": laravel::VERSION })));',
                '        route.get("/health", async || Json(json!({ "status": "ok" })));',
                *(
                    [
                        "        route.middleware(throttle_api).group(|route| {",
                        *["    " + ln for ln in inner_api_regs],
                        "        });",
                    ]
                    if runtime_caps_rs["has_throttle"]
                    else inner_api_regs
                ),
                "    });",
                fallback_rs_line,
                "}",
            ]
            _write("src/routes/api.rs", "\n".join(api_lines) + "\n")

        if has_web_routes_rs:
            _emit_rust_web_routes(
                route_groups_rs,
                _write,
                has_csrf_cookie=runtime_caps_rs["has_csrf_cookie"],
                has_storage_compat=runtime_caps_rs["has_storage_compat"],
                csrf_except=csrf_except_rs,
                existing_root=t_root,
                session_config=session_cfg_rs,
                sanctum_effective=sanctum_effective_rs,
                has_rbac=runtime_caps_rs["has_rbac"],
                has_channels=has_channels_rs,
                auth_spec=auth_spec_rs,
                eff_tables=eff_tables,
            )

        _emit_rust_async_artifacts(inventory, _write, existing_root=t_root)

        cargo_bin = shutil.which("cargo")
        rustfmt = shutil.which("rustfmt")
        if generated_files:
            if cargo_bin and (t_root / "Cargo.toml").is_file():
                subprocess.run([cargo_bin, "fmt", "--quiet"], cwd=str(t_root), check=False, capture_output=True, text=True)
            elif rustfmt:
                rs_paths = [str(t_root / rel) for rel in generated_files if rel.endswith(".rs") and (t_root / rel).is_file()]
                if rs_paths:
                    subprocess.run([rustfmt, "--edition", "2021", *rs_paths], check=False, capture_output=True, text=True)
            for rel in generated_files:
                if rel.endswith(".rs") and (t_root / rel).is_file():
                    new_manifest[rel] = hashlib.sha256((t_root / rel).read_bytes()).hexdigest()

    stage_dir.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps({"schema_version": 1, "kind": kind, "files": new_manifest}, indent=2) + "\n", encoding="utf-8")
    (stage_dir / "route-mapping.json").write_text(json.dumps({"routes": route_mappings}, indent=2) + "\n", encoding="utf-8")

    return {
        "kind": kind,
        "target_dir": str(t_root),
        "staged_dir": str(stage_dir),
        "generated_files": sorted(generated_files),
        "skipped_files": sorted(skipped_files),
        "conflicts": conflicts,
        "diffs": diffs,
        "tables_migrated": sorted(list(ordered_app_tables.keys()) + list(ext_framework_tables.keys())),
        "extended_framework_tables": sorted(ext_framework_tables.keys()),
        "incomplete_foreign_keys": incomplete_fks,
        "route_mappings": route_mappings,
    }


def _sanctum_go_source(
    eff_tables: dict[str, Any] | None = None,
    user_morph: str = "App\\\\Models\\\\User",
    auth_spec: dict[str, Any] | None = None,
) -> str:
    spec = auth_spec or {
        "auth_table": "users",
        "pk_col": _users_pk_col(eff_tables or {}),
        "is_str_pk": _users_pk_spec(eff_tables or {})[0],
        "go_uid_t": _users_pk_spec(eff_tables or {})[1],
        "has_verified_col": "email_verified_at" in (((eff_tables or {}).get("users") or {}).get("columns") or {}),
        "user_morph": user_morph,
    }
    auth_table = str(spec.get("auth_table") or "users")
    is_str_pk = bool(spec.get("is_str_pk"))
    go_uid_t = str(spec.get("go_uid_t") or "int64")
    u_pk_col = str(spec.get("pk_col") or "id")
    has_verified_col = bool(spec.get("has_verified_col"))
    eff_morph = str(spec.get("user_morph") or user_morph)
    uid_zero_check = 'uid != ""' if is_str_pk else "id > 0"
    uid_param = "id" if not is_str_pk else "uid"
    uid_zero_val = '""' if is_str_pk else "0"
    uid_ret = (
        f"func SanctumUserID(r *web.Request) ({go_uid_t}, bool) {{\n\t{uid_param}, ok := r.Value(sanctumUserIDKey).({go_uid_t})\n\tif ok && {uid_zero_check} {{\n\t\treturn {uid_param}, true\n\t}}\n\treturn ResolveSessionUserID(r)\n}}"
    )
    sess_parse_block = (
        [
            '\t\tif sv, ok := raw.(string); ok && strings.TrimSpace(sv) != "" { return strings.TrimSpace(sv), true }',
        ]
        if is_str_pk
        else [
            "\t\tswitch v := raw.(type) {",
            "\t\tcase int64:",
            "\t\t\tif v > 0 { return v, true }",
            "\t\tcase float64:",
            "\t\t\tif v > 0 { return int64(v), true }",
            "\t\tcase string:",
            "\t\t\tif n, err := strconv.ParseInt(strings.TrimSpace(v), 10, 64); err == nil && n > 0 { return n, true }",
            "\t\t}",
        ]
    )
    return (
        "\n".join(
            [
                "package middleware",
                "",
                "import (",
                '\t"context"',
                '\t"crypto/sha256"',
                '\t"crypto/subtle"',
                '\t"encoding/hex"',
                '\t"encoding/json"',
                '\t"slices"',
                '\t"strconv"',
                '\t"strings"',
                "",
                '\t"go.laravel.com/db"',
                '\t"go.laravel.com/web"',
                ")",
                "",
                "type sanctumContextKey string",
                "",
                "const (",
                '\tsanctumUserIDKey    sanctumContextKey = "sanctum_user_id"',
                '\tsanctumAbilitiesKey sanctumContextKey = "sanctum_abilities"',
                ")",
                "",
                "// ResolveSessionUserID inspects StartSession attributes for web cookie-authenticated users.",
                f"func ResolveSessionUserID(r *web.Request) ({go_uid_t}, bool) {{",
                "\tif !r.HasSession() {",
                f"\t\treturn {uid_zero_val}, false",
                "\t}",
                '\tfor _, key := range []string{"_auth.web.id", "auth_id", "user_id"} {',
                "\t\traw := r.Session().Get(key)",
                "\t\tif raw == nil { continue }",
                *sess_parse_block,
                "\t}",
                f"\treturn {uid_zero_val}, false",
                "}",
                "",
                "// SanctumUserID returns the authenticated actor ID from Bearer context or active web session.",
                uid_ret,
                "",
                "type sanctumTokenRow struct {",
                '\tTokenableType string    `db:"tokenable_type"`',
                f'\tTokenableID   {go_uid_t} `db:"tokenable_id"`',
                '\tToken         string    `db:"token"`',
                '\tAbilities     *string   `db:"abilities"`',
                "}",
                "",
                "type sanctumUserCount struct {",
                '\tCnt int64 `db:"cnt"`',
                "}",
                "",
                "type verifiedEmailRow struct {",
                '\tEmailVerifiedAt *string `db:"email_verified_at"`',
                "}",
                "",
                "// ResolveAuthActor authenticates via Sanctum Bearer token first, falling back to StartSession cookies.",
                f"func ResolveAuthActor(r *web.Request) ({go_uid_t}, string, []string, bool) {{",
                '\tauthHdr := r.Header.Get("Authorization")',
                '\tif !strings.HasPrefix(authHdr, "Bearer ") {',
                "\t\tif suid, ok := ResolveSessionUserID(r); ok {",
                f'\t\t\tuserCnt, uerr := db.SelectOne[sanctumUserCount](r, "SELECT COUNT(*) AS cnt FROM {auth_table} WHERE {u_pk_col} = ?", suid)',
                "\t\t\tif uerr == nil && userCnt.Cnt > 0 {",
                f'\t\t\t\treturn suid, "{eff_morph}", []string{{"*"}}, true',
                "\t\t\t}",
                "\t\t}",
                f'\t\treturn {uid_zero_val}, "", nil, false',
                "\t}",
                '\trawToken := strings.TrimSpace(strings.TrimPrefix(authHdr, "Bearer "))',
                '\tidPart, secret, ok := strings.Cut(rawToken, "|")',
                "\ttokenID, err := strconv.ParseInt(idPart, 10, 64)",
                '\tif !ok || secret == "" || err != nil || tokenID <= 0 {',
                f'\t\treturn {uid_zero_val}, "", nil, false',
                "\t}",
                "\trow, err := db.SelectOne[sanctumTokenRow](",
                "\t\tr,",
                '\t\t"SELECT tokenable_type, tokenable_id, token, abilities FROM personal_access_tokens WHERE id = ? AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)",',
                "\t\ttokenID,",
                "\t)",
                "\tif err != nil {",
                f'\t\treturn {uid_zero_val}, "", nil, false',
                "\t}",
                "\tsum := sha256.Sum256([]byte(secret))",
                "\tdigest := hex.EncodeToString(sum[:])",
                "\tif subtle.ConstantTimeCompare([]byte(digest), []byte(strings.ToLower(row.Token))) != 1 {",
                f'\t\treturn {uid_zero_val}, "", nil, false',
                "\t}",
                f'\tif strings.HasSuffix(row.TokenableType, "\\\\User") || row.TokenableType == "{eff_morph}" {{',
                f'\t\tuserCnt, uerr := db.SelectOne[sanctumUserCount](r, "SELECT COUNT(*) AS cnt FROM {auth_table} WHERE {u_pk_col} = ?", row.TokenableID)',
                "\t\tif uerr == nil && userCnt.Cnt == 0 {",
                f'\t\t\treturn {uid_zero_val}, "", nil, false',
                "\t\t}",
                "\t}",
                "\tvar abilities []string",
                '\tif row.Abilities != nil && strings.TrimSpace(*row.Abilities) != "" {',
                "\t\t_ = json.Unmarshal([]byte(*row.Abilities), &abilities)",
                "\t}",
                '\t_, _ = db.Exec(r, "UPDATE personal_access_tokens SET last_used_at = CURRENT_TIMESTAMP WHERE id = ?", tokenID)',
                "\treturn row.TokenableID, row.TokenableType, abilities, true",
                "}",
                "",
                "// RequireSanctumBearer authenticates Laravel Sanctum `{id}|{plainText}` tokens or stateful web sessions and enforces optional abilities.",
                "func RequireSanctumBearer(requiredAbilities ...string) web.Middleware {",
                "\treturn web.MiddlewareFunc(func(r *web.Request, next web.Next) *web.Response {",
                "\t\tactorID, _, abilities, ok := ResolveAuthActor(r)",
                "\t\tif !ok {",
                '\t\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
                "\t\t}",
                "\t\tif len(requiredAbilities) > 0 {",
                '\t\t\tif !slices.Contains(abilities, "*") {',
                "\t\t\t\tfor _, reqAb := range requiredAbilities {",
                "\t\t\t\t\tif !slices.Contains(abilities, reqAb) {",
                '\t\t\t\t\t\treturn web.JSON(map[string]string{"message": "Invalid ability provided."}).WithStatus(403)',
                "\t\t\t\t\t}",
                "\t\t\t\t}",
                "\t\t\t}",
                "\t\t}",
                "\t\tctx := context.WithValue(r, sanctumUserIDKey, actorID)",
                "\t\tctx = context.WithValue(ctx, sanctumAbilitiesKey, abilities)",
                "\t\treturn next(r.WithContext(ctx))",
                "\t})",
                "}",
                "",
                "// RequireVerifiedEmail enforces Laravel `verified` middleware checking email_verified_at.",
                "func RequireVerifiedEmail() web.Middleware {",
                "\treturn web.MiddlewareFunc(func(r *web.Request, next web.Next) *web.Response {",
                "\t\tactorID, _, _, ok := ResolveAuthActor(r)",
                "\t\tif !ok {",
                '\t\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
                "\t\t}",
                *(
                    [
                        f'\t\trow, err := db.SelectOne[verifiedEmailRow](r, "SELECT CAST(email_verified_at AS TEXT) AS email_verified_at FROM {auth_table} WHERE {u_pk_col} = ? LIMIT 1", actorID)',
                        "\t\tif err != nil || row.EmailVerifiedAt == nil || strings.TrimSpace(*row.EmailVerifiedAt) == \"\" {",
                        '\t\t\treturn web.JSON(map[string]string{"message": "Your email address is not verified."}).WithStatus(403)',
                        "\t\t}",
                    ]
                    if has_verified_col
                    else ["\t\t_ = actorID"]
                ),
                "\t\treturn next(r)",
                "\t})",
                "}",
            ]
        )
        + "\n"
    )


def _sanctum_rust_source(
    eff_tables: dict[str, Any] | None = None,
    user_morph: str = "App\\\\Models\\\\User",
    auth_spec: dict[str, Any] | None = None,
) -> str:
    spec = auth_spec or {
        "auth_table": "users",
        "pk_col": _users_pk_col(eff_tables or {}),
        "is_str_pk": _users_pk_spec(eff_tables or {})[0],
        "rs_uid_t": _users_pk_spec(eff_tables or {})[2],
        "has_verified_col": "email_verified_at" in (((eff_tables or {}).get("users") or {}).get("columns") or {}),
        "user_morph": user_morph,
    }
    auth_table = str(spec.get("auth_table") or "users")
    is_str_pk = bool(spec.get("is_str_pk"))
    rs_uid_t = str(spec.get("rs_uid_t") or "i64")
    u_pk_col = str(spec.get("pk_col") or "id")
    has_verified_col = bool(spec.get("has_verified_col"))
    eff_morph = str(spec.get("user_morph") or user_morph)
    sess_uid_expr = (
        'sess.get::<String>("_auth.web.id").or_else(|| sess.get::<String>("auth_id")).or_else(|| sess.get::<String>("user_id")).filter(|s| !s.trim().is_empty())'
        if is_str_pk
        else 'sess.get::<i64>("_auth.web.id").or_else(|| sess.get::<i64>("auth_id")).or_else(|| sess.get::<i64>("user_id")).or_else(|| sess.get::<String>("_auth.web.id").or_else(|| sess.get::<String>("auth_id")).and_then(|s| s.trim().parse::<i64>().ok())).filter(|&n| n > 0)'
    )
    return (
        "\n".join(
            [
                "use laravel::db;",
                "use laravel::http::{Next, Request, Response, middleware};",
                "use laravel::prelude::*;",
                "",
                "#[derive(db::FromRow)]",
                "struct SanctumTokenRow {",
                "    tokenable_type: String,",
                f"    tokenable_id: {rs_uid_t},",
                "    token: String,",
                "    abilities: Option<String>,",
                "}",
                "",
                "fn sha256_hex(input: &[u8]) -> String {",
                "    const K: [u32; 64] = [",
                "        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,",
                "        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,",
                "        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,",
                "        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,",
                "        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,",
                "        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,",
                "        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,",
                "        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,",
                "    ];",
                "    let mut h: [u32; 8] = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];",
                "    let mut data = input.to_vec();",
                "    let bit_len = (data.len() as u64).wrapping_mul(8);",
                "    data.push(0x80);",
                "    while (data.len() % 64) != 56 { data.push(0); }",
                "    data.extend_from_slice(&bit_len.to_be_bytes());",
                "    #[allow(clippy::chunks_exact_to_as_chunks)] for chunk in data.chunks_exact(64) {",
                "        let mut w = [0u32; 64];",
                "        for i in 0..16 {",
                "            w[i] = u32::from_be_bytes([chunk[i*4], chunk[i*4+1], chunk[i*4+2], chunk[i*4+3]]);",
                "        }",
                "        for i in 16..64 {",
                "            let s0 = w[i-15].rotate_right(7) ^ w[i-15].rotate_right(18) ^ (w[i-15] >> 3);",
                "            let s1 = w[i-2].rotate_right(17) ^ w[i-2].rotate_right(19) ^ (w[i-2] >> 10);",
                "            w[i] = w[i-16].wrapping_add(s0).wrapping_add(w[i-7]).wrapping_add(s1);",
                "        }",
                "        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;",
                "        for i in 0..64 {",
                "            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);",
                "            let ch = (e & f) ^ ((!e) & g);",
                "            let t1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(K[i]).wrapping_add(w[i]);",
                "            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);",
                "            let maj = (a & b) ^ (a & c) ^ (b & c);",
                "            let t2 = s0.wrapping_add(maj);",
                "            hh = g; g = f; f = e; e = d.wrapping_add(t1);",
                "            d = c; c = b; b = a; a = t1.wrapping_add(t2);",
                "        }",
                "        for (acc, v) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) { *acc = acc.wrapping_add(v); }",
                "    }",
                '    h.iter().map(|v| format!("{v:08x}")).collect()',
                "}",
                "",
                "fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {",
                "    if a.len() != b.len() { return false; }",
                "    a.iter().zip(b.iter()).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0",
                "}",
                "",
                "pub fn unauth_response() -> Response {",
                '    (StatusCode::UNAUTHORIZED, Json(serde_json::json!({ "message": "Unauthenticated." }))).into_response()',
                "}",
                "",
                "fn forbidden_ability_response() -> Response {",
                '    (StatusCode::FORBIDDEN, Json(serde_json::json!({ "message": "Invalid ability provided." }))).into_response()',
                "}",
                "",
                "pub struct SanctumActor {",
                f"    pub tokenable_id: {rs_uid_t},",
                "    pub tokenable_type: String,",
                "    pub abilities: Vec<String>,",
                "}",
                "",
                f"pub fn session_user_id(request: &Request) -> Option<{rs_uid_t}> {{",
                "    let Ok(sess) = request.session() else { return None; };",
                f"    {sess_uid_expr}",
                "}",
                "",
                "pub async fn resolve_auth_actor(request: &Request) -> laravel::Result<Option<SanctumActor>> {",
                '    let raw = request.header("authorization").unwrap_or("").trim();',
                '    if let Some(token) = raw.strip_prefix("Bearer ").map(str::trim) {',
                "        let Some((id_str, secret)) = token.split_once('|') else { return Ok(None); };",
                "        let Ok(token_id) = id_str.parse::<i64>() else { return Ok(None); };",
                "        if token_id <= 0 || secret.is_empty() { return Ok(None); }",
                "        let row: Option<SanctumTokenRow> = db::query!(",
                '            "SELECT tokenable_type, tokenable_id, token, abilities FROM personal_access_tokens WHERE id = {token_id} AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)"',
                "        ).select_one_as().await?;",
                "        let Some(tok_row) = row else { return Ok(None); };",
                "        let expected_hex = sha256_hex(secret.as_bytes());",
                "        if !constant_time_eq(expected_hex.as_bytes(), tok_row.token.to_ascii_lowercase().as_bytes()) {",
                "            return Ok(None);",
                "        }",
                f'        if tok_row.tokenable_type.ends_with("\\\\User") || tok_row.tokenable_type == "{eff_morph}" {{',
                "            let uid = tok_row.tokenable_id;",
                f'            let cnt: Option<i64> = db::query!("SELECT COUNT(*) FROM {auth_table} WHERE {u_pk_col} = {{uid}}").scalar().await?;',
                "            if cnt == Some(0) {",
                "                return Ok(None);",
                "            }",
                "        }",
                '        let ab_list: Vec<String> = tok_row.abilities.as_deref().and_then(|s| serde_json::from_str(s).ok()).unwrap_or_default();',
                '        let _ = db::query!("UPDATE personal_access_tokens SET last_used_at = CURRENT_TIMESTAMP WHERE id = {token_id}").update().await;',
                "        return Ok(Some(SanctumActor { tokenable_id: tok_row.tokenable_id, tokenable_type: tok_row.tokenable_type, abilities: ab_list }));",
                "    }",
                "    if let Some(uid) = session_user_id(request) {",
                f'        let cnt: Option<i64> = db::query!("SELECT COUNT(*) FROM {auth_table} WHERE {u_pk_col} = {{uid}}").scalar().await?;',
                "        if cnt.unwrap_or(0) > 0 {",
                f'            return Ok(Some(SanctumActor {{ tokenable_id: uid, tokenable_type: "{eff_morph}".to_string(), abilities: vec!["*".to_string()] }}));',
                "        }",
                "    }",
                "    Ok(None)",
                "}",
                "",
                f"pub async fn verify_sanctum_user_id(request: &Request) -> laravel::Result<Option<{rs_uid_t}>> {{",
                "    Ok(resolve_auth_actor(request).await?.map(|a| a.tokenable_id))",
                "}",
                "",
                "pub async fn check_sanctum_token(request: &Request, required_abilities: &[&str]) -> laravel::Result<Option<Response>> {",
                "    let Some(actor) = resolve_auth_actor(request).await? else {",
                "        return Ok(Some(unauth_response()));",
                "    };",
                "    if !required_abilities.is_empty() && !actor.abilities.iter().any(|a| a == \"*\") {",
                "        for req_ab in required_abilities {",
                "            if !actor.abilities.iter().any(|a| a == req_ab) {",
                "                return Ok(Some(forbidden_ability_response()));",
                "            }",
                "        }",
                "    }",
                "    Ok(None)",
                "}",
                "",
                "#[middleware]",
                "pub async fn require_sanctum_bearer(request: Request, next: Next) -> laravel::Result<Response> {",
                "    if let Some(err_resp) = check_sanctum_token(&request, &[]).await? {",
                "        return Ok(err_resp);",
                "    }",
                "    Ok(next.run(request).await)",
                "}",
                "",
                "#[middleware]",
                "pub async fn require_verified_email(request: Request, next: Next) -> laravel::Result<Response> {",
                "    let Some(uid) = verify_sanctum_user_id(&request).await? else {",
                "        return Ok(unauth_response());",
                "    };",
                *(
                    [
                        f'    let ver_at: Option<Option<String>> = db::query!("SELECT CAST(email_verified_at AS TEXT) FROM {auth_table} WHERE {u_pk_col} = {{uid}} LIMIT 1").scalar().await?;',
                        "    if ver_at.flatten().is_none_or(|s| s.trim().is_empty()) {",
                        '        return Ok((StatusCode::FORBIDDEN, Json(serde_json::json!({ "message": "Your email address is not verified." }))).into_response());',
                        "    }",
                    ]
                    if has_verified_col
                    else ["    let _ = uid;"]
                ),
                "    Ok(next.run(request).await)",
                "}",
            ]
        )
        + "\n"
    )


def _emit_go_compat_artifacts(
    inventory: dict[str, Any],
    _write,
    *,
    existing_root: Path,
    route_imports: list[str],
    route_regs: list[str],
    sanctum_route_regs: list[str],
    mod_name: str,
    eff_tables: dict[str, Any] | None = None,
) -> None:
    """M76: Emit Go Crypt/Signed-URL helpers, Policy stubs, and constant-time HMAC inbound webhook handlers when audited."""
    dc = inventory.get("data_compatibility") or {}
    enc = dc.get("encryption") or {}
    auth_t = dc.get("auth_tokens") or {}
    has_encrypted_cast_models = any(
        isinstance(m_d, dict) and any(str(cv).lower().startswith("encrypted") for cv in (m_d.get("casts") or {}).values())
        for m_d in (inventory.get("model_details") or {}).values()
    )
    needs_crypto = bool(
        enc.get("encrypted_model_fields")
        or enc.get("crypt_call_files")
        or auth_t.get("signed_url_files")
        or has_encrypted_cast_models
    )
    if needs_crypto:
        c_lines = [
            "package helpers",
            "",
            "import (",
            '\t"context"',
            '\t"os"',
            '\t"strings"',
            "",
            '\t"go.laravel.com/crypt"',
            '\t"go.laravel.com/hash"',
            '\t"go.laravel.com/web"',
            ")",
            "",
            "// EncryptLaravelString encrypts plaintext with APP_KEY using Laravel AES-256-CBC compatible payloads.",
            "func EncryptLaravelString(ctx context.Context, plaintext string) (string, error) {",
            '\tif out, err := crypt.EncryptString(ctx, plaintext); err == nil {',
            "\t\treturn out, nil",
            "\t}",
            '\tappKey := strings.TrimSpace(os.Getenv("APP_KEY"))',
            '\tif appKey == "" {',
            '\t\tappKey = "base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="',
            "\t}",
            "\tenc, err := crypt.New(appKey, crypt.AES256CBC)",
            "\tif err != nil {",
            '\t\treturn "", err',
            "\t}",
            "\treturn enc.EncryptString(plaintext), nil",
            "}",
            "",
            "// DecryptLaravelPayload decrypts Laravel Crypt AES-256-CBC/GCM payloads using APP_KEY and APP_PREVIOUS_KEYS.",
            "func DecryptLaravelPayload(appKey string, payload string, previousKeys ...string) (string, error) {",
            "\tenc, err := crypt.New(appKey, crypt.AES256CBC, previousKeys...)",
            "\tif err != nil {",
            "\t\treturn \"\", err",
            "\t}",
            "\treturn enc.DecryptString(payload)",
            "}",
            "",
            "// VerifySignedURL checks Laravel HMAC-SHA256 temporary/signed route URLs.",
            "func VerifySignedURL(r *web.Request) bool {",
            "\treturn r.HasValidSignature()",
            "}",
            "",
            "// CheckBcryptPassword verifies PHP $2y$ / $2a$ / $2b$ password hashes natively.",
            "func CheckBcryptPassword(plain, hashed string) bool {",
            "\treturn hash.Check(plain, hashed)",
            "}",
        ]
        _write("helpers/crypto_compat.go", "\n".join(c_lines) + "\n")

    policies = inventory.get("policy_abilities") or {}
    if isinstance(policies, dict) and policies:
        p_lines = [
            "package policies",
            "",
            'import "context"',
            'import "fmt"',
            'import "reflect"',
            'import "strings"',
            "",
            "func normalizeActorKey(v any) string {",
            '\tif v == nil { return "" }',
            '\ts := strings.TrimSpace(fmt.Sprintf("%v", v))',
            '\tif s == "" || s == "0" || s == "<nil>" { return "" }',
            "\treturn s",
            "}",
            "",
            "func hasActorOwnership(actorID any, target any) bool {",
            "\tactorKey := normalizeActorKey(actorID)",
            '\tif actorKey == "" || target == nil { return false }',
            "\tif m, ok := target.(map[string]any); ok {",
            '\t\tfor _, k := range []string{"user_id", "owner_id", "created_by", "author_id"} {',
            "\t\t\tif raw, exists := m[k]; exists {",
            "\t\t\t\treturn normalizeActorKey(raw) == actorKey",
            "\t\t\t}",
            "\t\t}",
            "\t\treturn false",
            "\t}",
            "\trv := reflect.ValueOf(target)",
            "\tif rv.Kind() == reflect.Pointer { rv = rv.Elem() }",
            "\tif rv.Kind() == reflect.Struct {",
            '\t\tfor _, fn := range []string{"UserID", "OwnerID", "CreatedBy", "AuthorID"} {',
            "\t\t\tif f := rv.FieldByName(fn); f.IsValid() {",
            "\t\t\t\treturn normalizeActorKey(f.Interface()) == actorKey",
            "\t\t\t}",
            "\t\t}",
            "\t}",
            "\treturn false",
            "}",
            "",
            "// EvaluateGate evaluates policy abilities against target ownership fail-closed unless explicitly owned.",
            "func EvaluateGate(ctx context.Context, actorID any, ability string, target any) bool {",
            "\t_ = ctx",
            "\t_ = ability",
            "\treturn hasActorOwnership(actorID, target)",
            "}",
            "",
        ]
        for p_file, methods in sorted(policies.items()):
            cls_name = _pascal_case(Path(str(p_file)).stem)
            p_lines.append(f"type {cls_name} struct{{}}")
            p_lines.append("")
            for m_name in methods:
                m_pascal = _pascal_case(str(m_name))
                p_lines.append(
                    f"func (*{cls_name}) {m_pascal}(ctx context.Context, actorID any, target any) bool {{ _ = ctx; return hasActorOwnership(actorID, target) }}"
                )
            p_lines.append("")
        _write("policies/laravel_migrate_generated_policies.go", "\n".join(p_lines) + "\n")

    inbound_wh = [
        w
        for w in ((inventory.get("webhooks") or {}).get("inbound_routes") or [])
        if isinstance(w, dict) and w.get("uri")
    ]
    if inbound_wh:
        wh_tbl_cols = ((eff_tables or {}).get("webhook_events") or {}).get("columns") or {}
        has_wh_table = "webhook_events" in (eff_tables or {}) and ("event_id" in wh_tbl_cols or "delivery_id" in wh_tbl_cols or not wh_tbl_cols)
        wh_id_col = "delivery_id" if ("delivery_id" in wh_tbl_cols and "event_id" not in wh_tbl_cols) else "event_id"
        has_wh_provider_col = "provider" in wh_tbl_cols
        has_wh_payload_col = "payload" in wh_tbl_cols or not wh_tbl_cols
        has_wh_ts_cols = ("created_at" in wh_tbl_cols and "updated_at" in wh_tbl_cols) or not wh_tbl_cols
        has_events_pkg = bool(
            (inventory.get("event_details") or inventory.get("events") or inventory.get("observers"))
            or any(isinstance(m_d, dict) and m_d.get("observed_by") for m_d in (inventory.get("model_details") or {}).values())
        )
        db_vals_lines = [
            f'\t\t"{wh_id_col}": deliveryID,',
            *(['\t\t"provider": provider,'] if has_wh_provider_col else []),
            *(['\t\t"payload": string(raw),'] if has_wh_payload_col else []),
            *(['\t\t"created_at": now,', '\t\t"updated_at": now,'] if has_wh_ts_cols else []),
        ]
        idemp_check_go = (
            [
                "\t\tnow := time.Now().UTC()",
                '\t\taffected, insErr := db.Table("webhook_events").InsertOrIgnore(r, db.Values{',
                *db_vals_lines,
                "\t\t})",
                "\t\tif insErr == nil && affected == 0 {",
                '\t\t\treturn web.JSON(map[string]any{"accepted": true, "duplicate": true, "processed": false, "provider": provider, "delivery_id": deliveryID})',
                "\t\t}",
            ]
            if has_wh_table
            else [
                "\t\twebhookMu.Lock()",
                "\t\t_, seen := seenWebhookDeliveries[deliveryID]",
                "\t\tif !seen {",
                "\t\t\tseenWebhookDeliveries[deliveryID] = time.Now().UTC().Unix()",
                "\t\t}",
                "\t\twebhookMu.Unlock()",
                "\t\tif seen {",
                '\t\t\treturn web.JSON(map[string]any{"accepted": true, "duplicate": true, "processed": false, "provider": provider, "delivery_id": deliveryID})',
                "\t\t}",
            ]
        )
        wh_lines = [
            "package webhooks",
            "",
            "import (",
            '\t"crypto/hmac"',
            '\t"crypto/sha256"',
            '\t"crypto/subtle"',
            '\t"encoding/base64"',
            '\t"encoding/hex"',
            '\t"encoding/json"',
            '\t"io"',
            '\t"os"',
            '\t"strconv"',
            '\t"strings"',
            *([] if has_wh_table else ['\t"sync"']),
            '\t"time"',
            "",
            *([f'\t"{mod_name}/events"'] if has_events_pkg else []),
            *(['\t"go.laravel.com/db"'] if has_wh_table else []),
            '\t"go.laravel.com/web"',
            ")",
            "",
            *(
                []
                if has_wh_table
                else [
                    "var (",
                    "\twebhookMu             sync.Mutex",
                    "\tseenWebhookDeliveries = map[string]int64{}",
                    ")",
                    "",
                ]
            ),
            "func hmacSHA256Raw(secret []byte, payload []byte) []byte {",
            "\tmac := hmac.New(sha256.New, secret)",
            "\t_, _ = mac.Write(payload)",
            "\treturn mac.Sum(nil)",
            "}",
            "",
            "func absInt64(v int64) int64 {",
            "\tif v < 0 {",
            "\t\treturn -v",
            "\t}",
            "\treturn v",
            "}",
            "",
            "// VerifyHMACSignature performs constant-time HMAC-SHA256 verification against WEBHOOK_SECRET.",
            "func VerifyHMACSignature(payload []byte, headerSig string, secret string) bool {",
            '\tif secret == "" || headerSig == "" {',
            "\t\treturn false",
            "\t}",
            '\tprovided := strings.TrimSpace(strings.TrimPrefix(headerSig, "sha256="))',
            "\texpected := hex.EncodeToString(hmacSHA256Raw([]byte(secret), payload))",
            "\treturn subtle.ConstantTimeCompare([]byte(strings.ToLower(provided)), []byte(expected)) == 1",
            "}",
            "",
            "func VerifyStripeSignature(payload []byte, headerSig string, secret string, nowUnix int64) (string, bool) {",
            '\tif secret == "" || headerSig == "" {',
            '\t\treturn "", false',
            "\t}",
            '\tif !strings.Contains(headerSig, "t=") || !strings.Contains(headerSig, "v1=") {',
            '\t\treturn "", VerifyHMACSignature(payload, headerSig, secret)',
            "\t}",
            '\tvar tsStr string',
            "\tvar v1Sigs []string",
            '\tfor _, part := range strings.Split(headerSig, ",") {',
            "\t\tp := strings.TrimSpace(part)",
            '\t\tif k, v, ok := strings.Cut(p, "="); ok {',
            '\t\t\tswitch strings.TrimSpace(k) {',
            '\t\t\tcase "t":',
            "\t\t\t\ttsStr = strings.TrimSpace(v)",
            '\t\t\tcase "v1":',
            "\t\t\t\tv1Sigs = append(v1Sigs, strings.TrimSpace(v))",
            "\t\t\t}",
            "\t\t}",
            "\t}",
            "\ttsVal, err := strconv.ParseInt(tsStr, 10, 64)",
            "\tif err != nil || absInt64(nowUnix-tsVal) > 300 || len(v1Sigs) == 0 {",
            '\t\treturn "", false',
            "\t}",
            '\tsignedPayload := append([]byte(tsStr+"."), payload...)',
            "\texpected := hex.EncodeToString(hmacSHA256Raw([]byte(secret), signedPayload))",
            "\tfor _, candidate := range v1Sigs {",
            "\t\tif subtle.ConstantTimeCompare([]byte(strings.ToLower(candidate)), []byte(expected)) == 1 {",
            "\t\t\treturn tsStr, true",
            "\t\t}",
            "\t}",
            '\treturn "", false',
            "}",
            "",
            "func VerifySvixSignature(payload []byte, svixID, svixTs, svixSig, secret string, nowUnix int64) bool {",
            '\tif secret == "" || svixID == "" || svixTs == "" || svixSig == "" {',
            "\t\treturn false",
            "\t}",
            "\ttsVal, err := strconv.ParseInt(strings.TrimSpace(svixTs), 10, 64)",
            "\tif err != nil || absInt64(nowUnix-tsVal) > 300 {",
            "\t\treturn false",
            "\t}",
            "\tkeyBytes := []byte(secret)",
            '\tif rawKey, ok := strings.CutPrefix(secret, "whsec_"); ok {',
            "\t\tif dec, derr := base64.StdEncoding.DecodeString(rawKey); derr == nil {",
            "\t\t\tkeyBytes = dec",
            "\t\t}",
            "\t}",
            '\tsigned := []byte(strings.TrimSpace(svixID) + "." + strings.TrimSpace(svixTs) + "." + string(payload))',
            "\texpectedB64 := base64.StdEncoding.EncodeToString(hmacSHA256Raw(keyBytes, signed))",
            "\tfor _, token := range strings.Fields(svixSig) {",
            '\t\tif strings.HasPrefix(token, "v1,") {',
            '\t\t\tprovided := strings.TrimPrefix(token, "v1,")',
            "\t\t\tif subtle.ConstantTimeCompare([]byte(provided), []byte(expectedB64)) == 1 {",
            "\t\t\t\treturn true",
            "\t\t\t}",
            "\t\t}",
            "\t}",
            "\treturn false",
            "}",
            "",
            "func resolveWebhookDeliveryID(r *web.Request, raw []byte) string {",
            '\tfor _, hdr := range []string{"Svix-Id", "X-GitHub-Delivery", "X-Webhook-Id", "X-Delivery-Id"} {',
            "\t\tif v := strings.TrimSpace(r.Header.Get(hdr)); v != \"\" {",
            "\t\t\treturn v",
            "\t\t}",
            "\t}",
            "\tvar parsed map[string]any",
            "\tif json.Unmarshal(raw, &parsed) == nil {",
            '\t\tfor _, k := range []string{"id", "event_id", "delivery_id"} {',
            "\t\t\tif v, ok := parsed[k].(string); ok && strings.TrimSpace(v) != \"\" {",
            "\t\t\t\treturn strings.TrimSpace(v)",
            "\t\t\t}",
            "\t\t}",
            "\t}",
            "\tsum := sha256.Sum256(raw)",
            "\treturn hex.EncodeToString(sum[:])",
            "}",
            "",
            "func HandleInbound(r *web.Request) *web.Response {",
            "\traw, err := io.ReadAll(r.Body)",
            "\tif err != nil {",
            "\t\treturn web.Fail(err)",
            "\t}",
            '\tsecret := strings.TrimSpace(os.Getenv("WEBHOOK_SECRET"))',
            '\tpathLow := strings.ToLower(r.URL.Path)',
            '\tprovider := "generic"',
            '\tfor _, prov := range []struct{ key, env string }{',
            '\t\t{"stripe", "STRIPE_WEBHOOK_SECRET"},',
            '\t\t{"github", "GITHUB_WEBHOOK_SECRET"},',
            '\t\t{"shopify", "SHOPIFY_WEBHOOK_SECRET"},',
            '\t\t{"svix", "SVIX_WEBHOOK_SECRET"},',
            '\t\t{"slack", "SLACK_SIGNING_SECRET"},',
            '\t\t{"paddle", "PADDLE_WEBHOOK_SECRET"},',
            '\t\t{"lemon", "LEMON_SQUEEZY_WEBHOOK_SECRET"},',
            "\t} {",
            "\t\tif strings.Contains(pathLow, prov.key) {",
            "\t\t\tprovider = prov.key",
            "\t\t\tif ps := strings.TrimSpace(os.Getenv(prov.env)); ps != \"\" {",
            "\t\t\t\tsecret = ps",
            "\t\t\t}",
            "\t\t\tbreak",
            "\t\t}",
            "\t}",
            "\tnowUnix := time.Now().UTC().Unix()",
            "\tverified := false",
            '\tif svixSig := strings.TrimSpace(r.Header.Get("Svix-Signature")); svixSig != "" {',
            '\t\tprovider = "svix"',
            '\t\tverified = VerifySvixSignature(raw, r.Header.Get("Svix-Id"), r.Header.Get("Svix-Timestamp"), svixSig, secret, nowUnix)',
            '\t} else if shopifySig := strings.TrimSpace(r.Header.Get("X-Shopify-Hmac-Sha256")); shopifySig != "" {',
            '\t\tprovider = "shopify"',
            "\t\tif secret != \"\" {",
            "\t\t\texpected := base64.StdEncoding.EncodeToString(hmacSHA256Raw([]byte(secret), raw))",
            "\t\t\tverified = subtle.ConstantTimeCompare([]byte(shopifySig), []byte(expected)) == 1",
            "\t\t}",
            '\t} else if slackSig := strings.TrimSpace(r.Header.Get("X-Slack-Signature")); slackSig != "" {',
            '\t\tprovider = "slack"',
            '\t\tslackTs := strings.TrimSpace(r.Header.Get("X-Slack-Request-Timestamp"))',
            "\t\ttsVal, tsErr := strconv.ParseInt(slackTs, 10, 64)",
            '\t\tif secret != "" && tsErr == nil && absInt64(nowUnix-tsVal) <= 300 {',
            '\t\t\tsigned := []byte("v0:" + slackTs + ":" + string(raw))',
            '\t\t\texpected := "v0=" + hex.EncodeToString(hmacSHA256Raw([]byte(secret), signed))',
            "\t\t\tverified = subtle.ConstantTimeCompare([]byte(strings.ToLower(slackSig)), []byte(expected)) == 1",
            "\t\t}",
            '\t} else if stripeSig := strings.TrimSpace(r.Header.Get("Stripe-Signature")); stripeSig != "" {',
            '\t\tprovider = "stripe"',
            "\t\t_, verified = VerifyStripeSignature(raw, stripeSig, secret, nowUnix)",
            "\t} else {",
            '\t\tif tsHdr := strings.TrimSpace(r.Header.Get("X-Webhook-Timestamp")); tsHdr != "" {',
            "\t\t\ttsVal, tsErr := strconv.ParseInt(tsHdr, 10, 64)",
            "\t\t\tif tsErr != nil || absInt64(nowUnix-tsVal) > 300 {",
            '\t\t\t\treturn web.JSON(map[string]string{"message": "Webhook timestamp expired."}).WithStatus(401)',
            "\t\t\t}",
            "\t\t}",
            '\t\tsig := r.Header.Get("X-Webhook-Signature")',
            '\t\tif sig == "" { sig = r.Header.Get("X-Hub-Signature-256") }',
            '\t\tif sig == "" { sig = r.Header.Get("Paddle-Signature") }',
            "\t\tverified = VerifyHMACSignature(raw, sig, secret)",
            "\t}",
            "\tif !verified {",
            '\t\treturn web.JSON(map[string]string{"message": "Invalid webhook signature."}).WithStatus(401)',
            "\t}",
            "\tdeliveryID := resolveWebhookDeliveryID(r, raw)",
            *idemp_check_go,
            *(['\tevents.DispatchWebhook(r, r.URL.Path, deliveryID)'] if has_events_pkg else []),
            '\treturn web.JSON(map[string]any{"accepted": true, "processed": true, "duplicate": false, "provider": provider, "delivery_id": deliveryID, "event": r.URL.Path, "payload_bytes": len(raw)})',
            "}",
        ]
        _write("handlers/webhooks/webhooks.go", "\n".join(wh_lines) + "\n")
        wh_imp = f'\t"{mod_name}/handlers/webhooks"'
        if wh_imp not in route_imports:
            route_imports.append(wh_imp)
        for w in inbound_wh:
            raw_u = str(w["uri"]).strip("/")
            clean_u = raw_u[4:] if raw_u.startswith("api/") else raw_u
            if clean_u:
                reg_line = f'\t__GRP__.Post("/{clean_u}", webhooks.HandleInbound)'
                has_post = any(f'.Post("/{clean_u}",' in existing for existing in (*route_regs, *sanctum_route_regs))
                if not has_post and reg_line not in route_regs and reg_line not in sanctum_route_regs:
                    route_regs.append(reg_line)


def _emit_rust_compat_artifacts(
    inventory: dict[str, Any],
    _write,
    *,
    existing_root: Path,
    h_mod_txt: str,
    r_route_imports: list[str],
    r_route_regs: list[str],
    eff_tables: dict[str, Any] | None = None,
) -> str:
    """M76: Emit Rust Crypt/Signed-URL helpers, Policy stubs, and constant-time HMAC webhook handlers when audited."""
    dc = inventory.get("data_compatibility") or {}
    enc = dc.get("encryption") or {}
    auth_t = dc.get("auth_tokens") or {}
    has_encrypted_cast_models_rs = any(
        isinstance(m_d, dict) and any(str(cv).lower().startswith("encrypted") for cv in (m_d.get("casts") or {}).values())
        for m_d in (inventory.get("model_details") or {}).values()
    )
    if enc.get("encrypted_model_fields") or enc.get("crypt_call_files") or auth_t.get("signed_url_files") or has_encrypted_cast_models_rs:
        c_lines = [
            "use laravel::http::Request;",
            "",
            "pub fn encrypt_laravel_payload(plaintext: &str) -> laravel::Result<String> {",
            "    laravel::crypt::encrypt_string(plaintext)",
            "}",
            "",
            "pub fn decrypt_laravel_payload(payload: &str) -> laravel::Result<String> {",
            "    laravel::crypt::decrypt_string(payload)",
            "}",
            "",
            "pub fn verify_signed_url(request: &Request) -> bool {",
            "    request.has_valid_signature()",
            "}",
            "",
            "pub async fn check_bcrypt_password(plain: &str, hashed: &str) -> bool {",
            "    laravel::hash::check(plain, hashed).await",
            "}",
        ]
        _write("src/support/crypto_compat.rs", "\n".join(c_lines) + "\n")
        _ensure_rust_pub_mod(_write, existing_root, "src/support/mod.rs", "crypto_compat")
        if (existing_root / "src" / "lib.rs").is_file():
            _ensure_rust_pub_mod(_write, existing_root, "src/lib.rs", "support")

    policies = inventory.get("policy_abilities") or {}
    if isinstance(policies, dict) and policies:
        p_lines = [
            "pub fn evaluate_gate(actor_id: &str, _ability: &str, owner_id: Option<&str>) -> bool {",
            "    let actor = actor_id.trim();",
            "    if actor.is_empty() || actor == \"0\" { return false; }",
            "    owner_id.is_some_and(|oid| oid.trim() == actor)",
            "}",
            "",
        ]
        for p_file, methods in sorted(policies.items()):
            cls_name = _pascal_case(Path(str(p_file)).stem)
            p_lines.append(f"pub struct {cls_name};")
            p_lines.append("")
            p_lines.append(f"impl {cls_name} {{")
            for m_name in methods:
                fn_m = re.sub(r"[^a-z0-9_]+", "_", str(m_name).lower()).strip("_") or "allow"
                p_lines.append(f"    pub fn {fn_m}(actor_id: &str, owner_id: Option<&str>) -> bool {{ evaluate_gate(actor_id, { _go_escape(fn_m) }, owner_id) }}")
            p_lines.append("}")
            p_lines.append("")
        _write("src/policies/generated.rs", "\n".join(p_lines) + "\n")
        _ensure_rust_pub_mod(_write, existing_root, "src/policies/mod.rs", "generated")
        if (existing_root / "src" / "lib.rs").is_file():
            _ensure_rust_pub_mod(_write, existing_root, "src/lib.rs", "policies")

    inbound_wh = [
        w
        for w in ((inventory.get("webhooks") or {}).get("inbound_routes") or [])
        if isinstance(w, dict) and w.get("uri")
    ]
    if inbound_wh:
        wh_tbl_cols_rs = ((eff_tables or {}).get("webhook_events") or {}).get("columns") or {}
        has_wh_table_rs = "webhook_events" in (eff_tables or {}) and ("event_id" in wh_tbl_cols_rs or "delivery_id" in wh_tbl_cols_rs or not wh_tbl_cols_rs)
        wh_id_col_rs = "delivery_id" if ("delivery_id" in wh_tbl_cols_rs and "event_id" not in wh_tbl_cols_rs) else "event_id"
        has_wh_prov_rs = "provider" in wh_tbl_cols_rs
        has_wh_payload_rs = "payload" in wh_tbl_cols_rs or not wh_tbl_cols_rs
        has_wh_ts_rs = ("created_at" in wh_tbl_cols_rs and "updated_at" in wh_tbl_cols_rs) or not wh_tbl_cols_rs
        has_events_rs = bool(
            (inventory.get("event_details") or inventory.get("events") or inventory.get("observers"))
            or any(isinstance(m_d, dict) and m_d.get("observed_by") for m_d in (inventory.get("model_details") or {}).values())
        )
        idemp_rs_block = (
            [
                f'    let existing: Option<i64> = db::query!("SELECT id FROM webhook_events WHERE {wh_id_col_rs} = {{delivery_id}} LIMIT 1").scalar().await?;',
                "    if existing.is_some() {",
                '        return Ok(Json(json!({ "accepted": true, "duplicate": true, "processed": false, "provider": provider, "delivery_id": delivery_id })).into_response());',
                "    }",
                "    let raw_payload = String::from_utf8_lossy(raw_bytes).to_string();",
                '    let ins_res = db::table("webhook_events").insert(db::values! {',
                f"        {wh_id_col_rs}: delivery_id.clone(),",
                *(["        provider: provider.to_string(),"] if has_wh_prov_rs else []),
                *(["        payload: raw_payload,"] if has_wh_payload_rs else []),
                *(["        created_at: laravel::now(),", "        updated_at: laravel::now(),"] if has_wh_ts_rs else []),
                "    }).await;",
                "    if ins_res.is_err() {",
                '        return Ok(Json(json!({ "accepted": true, "duplicate": true, "processed": false, "provider": provider, "delivery_id": delivery_id })).into_response());',
                "    }",
            ]
            if has_wh_table_rs
            else [
                "    {",
                "        let cache = SEEN_WEBHOOK_DELIVERIES.get_or_init(|| Mutex::new(HashMap::new()));",
                "        let mut guard = cache.lock().unwrap_or_else(|e| e.into_inner());",
                "        if guard.contains_key(&delivery_id) {",
                '            return Ok(Json(json!({ "accepted": true, "duplicate": true, "processed": false, "provider": provider, "delivery_id": delivery_id })).into_response());',
                "        }",
                "        guard.insert(delivery_id.clone(), now_unix);",
                "    }",
            ]
        )
        wh_lines = [
            *([] if has_wh_table_rs else ["use std::collections::HashMap;", "use std::sync::{Mutex, OnceLock};"]),
            "use std::time::{SystemTime, UNIX_EPOCH};",
            "",
            *(["use laravel::db;"] if has_wh_table_rs else []),
            "use laravel::prelude::*;",
            "use serde_json::json;",
            "",
            *(
                []
                if has_wh_table_rs
                else ["static SEEN_WEBHOOK_DELIVERIES: OnceLock<Mutex<HashMap<String, i64>>> = OnceLock::new();", ""]
            ),
            "fn sha256_raw(input: &[u8]) -> [u8; 32] {",
            "    const K: [u32; 64] = [",
            "        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,",
            "        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,",
            "        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,",
            "        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,",
            "        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,",
            "        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,",
            "        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,",
            "        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,",
            "    ];",
            "    let mut h: [u32; 8] = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];",
            "    let mut data = input.to_vec();",
            "    let bit_len = (data.len() as u64).wrapping_mul(8);",
            "    data.push(0x80);",
            "    while (data.len() % 64) != 56 { data.push(0); }",
            "    data.extend_from_slice(&bit_len.to_be_bytes());",
            "    #[allow(clippy::chunks_exact_to_as_chunks)] for chunk in data.chunks_exact(64) {",
            "        let mut w = [0u32; 64];",
            "        for i in 0..16 { w[i] = u32::from_be_bytes([chunk[i*4], chunk[i*4+1], chunk[i*4+2], chunk[i*4+3]]); }",
            "        for i in 16..64 {",
            "            let s0 = w[i-15].rotate_right(7) ^ w[i-15].rotate_right(18) ^ (w[i-15] >> 3);",
            "            let s1 = w[i-2].rotate_right(17) ^ w[i-2].rotate_right(19) ^ (w[i-2] >> 10);",
            "            w[i] = w[i-16].wrapping_add(s0).wrapping_add(w[i-7]).wrapping_add(s1);",
            "        }",
            "        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;",
            "        for i in 0..64 {",
            "            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);",
            "            let ch = (e & f) ^ ((!e) & g);",
            "            let t1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(K[i]).wrapping_add(w[i]);",
            "            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);",
            "            let maj = (a & b) ^ (a & c) ^ (b & c);",
            "            let t2 = s0.wrapping_add(maj);",
            "            hh = g; g = f; f = e; e = d.wrapping_add(t1); d = c; c = b; b = a; a = t1.wrapping_add(t2);",
            "        }",
            "        for (acc, v) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) { *acc = acc.wrapping_add(v); }",
            "    }",
            "    let mut out = [0u8; 32];",
            "    for (i, word) in h.iter().enumerate() { out[i*4..i*4+4].copy_from_slice(&word.to_be_bytes()); }",
            "    out",
            "}",
            "",
            "fn hmac_sha256_bytes(secret: &[u8], payload: &[u8]) -> [u8; 32] {",
            "    let mut key_block = [0u8; 64];",
            "    if secret.len() > 64 { key_block[..32].copy_from_slice(&sha256_raw(secret)); } else { key_block[..secret.len()].copy_from_slice(secret); }",
            "    let mut ipad = Vec::with_capacity(64 + payload.len());",
            "    let mut opad = Vec::with_capacity(96);",
            "    for b in key_block { ipad.push(b ^ 0x36); opad.push(b ^ 0x5c); }",
            "    ipad.extend_from_slice(payload);",
            "    opad.extend_from_slice(&sha256_raw(&ipad));",
            "    sha256_raw(&opad)",
            "}",
            "",
            "fn hmac_sha256_hex(secret: &[u8], payload: &[u8]) -> String {",
            '    hmac_sha256_bytes(secret, payload).iter().map(|b| format!("{b:02x}")).collect()',
            "}",
            "",
            "fn b64_encode_std(input: &[u8]) -> String {",
            '    const TBL: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";',
            "    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);",
            "    for ch in input.chunks(3) {",
            "        let b0 = ch[0] as u32;",
            "        let b1 = ch.get(1).copied().unwrap_or(0) as u32;",
            "        let b2 = ch.get(2).copied().unwrap_or(0) as u32;",
            "        let n = (b0 << 16) | (b1 << 8) | b2;",
            "        out.push(TBL[((n >> 18) & 63) as usize] as char);",
            "        out.push(TBL[((n >> 12) & 63) as usize] as char);",
            "        out.push(if ch.len() > 1 { TBL[((n >> 6) & 63) as usize] as char } else { '=' });",
            "        out.push(if ch.len() > 2 { TBL[(n & 63) as usize] as char } else { '=' });",
            "    }",
            "    out",
            "}",
            "",
            "fn b64_decode_std(s: &str) -> Option<Vec<u8>> {",
            "    let mut buf: u32 = 0;",
            "    let mut bits: u8 = 0;",
            "    let mut out = Vec::new();",
            "    for b in s.trim().bytes() {",
            "        if b == b'=' { break; }",
            "        let v = match b {",
            "            b'A'..=b'Z' => b - b'A',",
            "            b'a'..=b'z' => b - b'a' + 26,",
            "            b'0'..=b'9' => b - b'0' + 52,",
            "            b'+' => 62, b'/' => 63, _ => return None,",
            "        };",
            "        buf = (buf << 6) | (v as u32);",
            "        bits += 6;",
            "        if bits >= 8 { bits -= 8; out.push(((buf >> bits) & 0xff) as u8); }",
            "    }",
            "    Some(out)",
            "}",
            "",
            "fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {",
            "    if a.len() != b.len() { return false; }",
            "    a.iter().zip(b.iter()).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0",
            "}",
            "",
            "fn verify_stripe_sig(raw_bytes: &[u8], sig_hdr: &str, secret: &str, now_unix: i64) -> bool {",
            "    if secret.is_empty() || sig_hdr.is_empty() { return false; }",
            '    if !sig_hdr.contains("t=") || !sig_hdr.contains("v1=") {',
            '        let prov = sig_hdr.trim().strip_prefix("sha256=").unwrap_or(sig_hdr.trim());',
            "        return constant_time_eq(prov.to_ascii_lowercase().as_bytes(), hmac_sha256_hex(secret.as_bytes(), raw_bytes).as_bytes());",
            "    }",
            '    let mut ts_str = "";',
            "    let mut v1_sigs = Vec::new();",
            "    for part in sig_hdr.split(',') {",
            "        if let Some((k, v)) = part.trim().split_once('=') {",
            '            match k.trim() { "t" => ts_str = v.trim(), "v1" => v1_sigs.push(v.trim()), _ => {} }',
            "        }",
            "    }",
            "    let Ok(ts_val) = ts_str.parse::<i64>() else { return false; };",
            "    if (now_unix - ts_val).abs() > 300 || v1_sigs.is_empty() { return false; }",
            "    let mut signed = Vec::with_capacity(ts_str.len() + 1 + raw_bytes.len());",
            "    signed.extend_from_slice(ts_str.as_bytes());",
            "    signed.push(b'.');",
            "    signed.extend_from_slice(raw_bytes);",
            "    let expected = hmac_sha256_hex(secret.as_bytes(), &signed);",
            "    v1_sigs.iter().any(|c| constant_time_eq(c.to_ascii_lowercase().as_bytes(), expected.as_bytes()))",
            "}",
            "",
            "fn resolve_delivery_id(request: &Request, raw_bytes: &[u8]) -> String {",
            '    for hdr in ["svix-id", "x-github-delivery", "x-webhook-id", "x-delivery-id"] {',
            "        if let Some(v) = request.header(hdr).map(str::trim).filter(|s| !s.is_empty()) {",
            "            return v.to_string();",
            "        }",
            "    }",
            "    if let Ok(serde_json::Value::Object(map)) = serde_json::from_slice::<serde_json::Value>(raw_bytes) {",
            '        for k in ["id", "event_id", "delivery_id"] {',
            "            if let Some(s) = map.get(k).and_then(|v| v.as_str()).map(str::trim).filter(|s| !s.is_empty()) {",
            "                return s.to_string();",
            "            }",
            "        }",
            "    }",
            '    sha256_raw(raw_bytes).iter().map(|b| format!("{b:02x}")).collect()',
            "}",
            "",
            "pub async fn handle_inbound(request: Request) -> laravel::Result<Response> {",
            "    let uri_low = request.uri().path().to_ascii_lowercase();",
            '    let mut secret = std::env::var("WEBHOOK_SECRET").unwrap_or_default().trim().to_string();',
            '    let mut provider = "generic";',
            '    for (prov, env_k) in [("stripe", "STRIPE_WEBHOOK_SECRET"), ("github", "GITHUB_WEBHOOK_SECRET"), ("shopify", "SHOPIFY_WEBHOOK_SECRET"), ("svix", "SVIX_WEBHOOK_SECRET"), ("slack", "SLACK_SIGNING_SECRET"), ("paddle", "PADDLE_WEBHOOK_SECRET"), ("lemon", "LEMON_SQUEEZY_WEBHOOK_SECRET")] {',
            "        if uri_low.contains(prov) {",
            "            provider = prov;",
            "            if let Some(pv) = std::env::var(env_k).ok().filter(|s| !s.trim().is_empty()) {",
            "                secret = pv.trim().to_string();",
            "            }",
            "            break;",
            "        }",
            "    }",
            "    let raw_bytes: &[u8] = request.content().map_or(&[][..], |b| b.as_ref());",
            "    let now_unix = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs() as i64;",
            "    let verified = if let Some(svix_sig) = request.header(\"svix-signature\").map(str::trim).filter(|s| !s.is_empty()) {",
            '        provider = "svix";',
            '        let sid = request.header("svix-id").map(str::trim).unwrap_or("");',
            '        let sts = request.header("svix-timestamp").map(str::trim).unwrap_or("");',
            "        let ts_ok = sts.parse::<i64>().is_ok_and(|t| (now_unix - t).abs() <= 300);",
            "        if secret.is_empty() || sid.is_empty() || !ts_ok {",
            "            false",
            "        } else {",
            '            let key_bytes = secret.strip_prefix("whsec_").and_then(b64_decode_std).unwrap_or_else(|| secret.as_bytes().to_vec());',
            "            let mut signed = Vec::with_capacity(sid.len() + sts.len() + 2 + raw_bytes.len());",
            "            signed.extend_from_slice(sid.as_bytes()); signed.push(b'.');",
            "            signed.extend_from_slice(sts.as_bytes()); signed.push(b'.');",
            "            signed.extend_from_slice(raw_bytes);",
            "            let expected = b64_encode_std(&hmac_sha256_bytes(&key_bytes, &signed));",
            '            svix_sig.split_whitespace().filter_map(|t| t.strip_prefix("v1,")).any(|p| constant_time_eq(p.as_bytes(), expected.as_bytes()))',
            "        }",
            '    } else if let Some(shop_sig) = request.header("x-shopify-hmac-sha256").map(str::trim).filter(|s| !s.is_empty()) {',
            '        provider = "shopify";',
            "        !secret.is_empty() && constant_time_eq(shop_sig.as_bytes(), b64_encode_std(&hmac_sha256_bytes(secret.as_bytes(), raw_bytes)).as_bytes())",
            '    } else if let Some(slack_sig) = request.header("x-slack-signature").map(str::trim).filter(|s| !s.is_empty()) {',
            '        provider = "slack";',
            '        let sts = request.header("x-slack-request-timestamp").map(str::trim).unwrap_or("");',
            "        if secret.is_empty() || !sts.parse::<i64>().is_ok_and(|t| (now_unix - t).abs() <= 300) {",
            "            false",
            "        } else {",
            '            let mut signed = format!("v0:{sts}:").into_bytes();',
            "            signed.extend_from_slice(raw_bytes);",
            '            let expected = format!("v0={}", hmac_sha256_hex(secret.as_bytes(), &signed));',
            "            constant_time_eq(slack_sig.to_ascii_lowercase().as_bytes(), expected.as_bytes())",
            "        }",
            '    } else if let Some(stripe_sig) = request.header("stripe-signature").map(str::trim).filter(|s| !s.is_empty()) {',
            '        provider = "stripe";',
            "        verify_stripe_sig(raw_bytes, stripe_sig, &secret, now_unix)",
            "    } else {",
            '        if request.header("x-webhook-timestamp").map(str::trim).filter(|s| !s.is_empty()).is_some_and(|ts_hdr| !ts_hdr.parse::<i64>().is_ok_and(|t| (now_unix - t).abs() <= 300)) {',
            '            return Ok((StatusCode::UNAUTHORIZED, Json(json!({ "message": "Webhook timestamp expired." }))).into_response());',
            "        }",
            '        let sig_raw = request.header("x-webhook-signature").or_else(|| request.header("x-hub-signature-256")).or_else(|| request.header("paddle-signature")).unwrap_or("");',
            '        let provided = sig_raw.trim().strip_prefix("sha256=").unwrap_or(sig_raw.trim());',
            "        !secret.is_empty() && !provided.is_empty() && constant_time_eq(provided.to_ascii_lowercase().as_bytes(), hmac_sha256_hex(secret.as_bytes(), raw_bytes).as_bytes())",
            "    };",
            "    if !verified {",
            '        return Ok((StatusCode::UNAUTHORIZED, Json(json!({ "message": "Invalid webhook signature." }))).into_response());',
            "    }",
            "    let delivery_id = resolve_delivery_id(&request, raw_bytes);",
            *idemp_rs_block,
            *(["    crate::events::generated::dispatch_webhook(&uri_low, &delivery_id);"] if has_events_rs else []),
            '    Ok(Json(json!({ "accepted": true, "processed": true, "duplicate": false, "provider": provider, "delivery_id": delivery_id, "event": uri_low, "payload_bytes": raw_bytes.len() })).into_response())',
            "}",
        ]
        _write("src/http/handlers/webhooks.rs", "\n".join(wh_lines) + "\n")
        if "pub mod webhooks;" not in h_mod_txt:
            h_mod_txt += "\npub mod webhooks;\n"
        if "use crate::http::handlers::webhooks;" not in r_route_imports:
            r_route_imports.append("use crate::http::handlers::webhooks;")
        for w in inbound_wh:
            raw_u = str(w["uri"]).strip("/")
            clean_u = raw_u[4:] if raw_u.startswith("api/") else raw_u
            if clean_u:
                r_line = f'        route.post("/{clean_u}", webhooks::handle_inbound);'
                has_post = any(f'route.post("/{clean_u}",' in existing for existing in r_route_regs)
                if not has_post and r_line not in r_route_regs:
                    r_route_regs.append(r_line)
    return h_mod_txt


def _emit_sanctum_go(
    _write,
    *,
    eff_tables: dict[str, Any] | None = None,
    user_morph: str = "App\\\\Models\\\\User",
    auth_spec: dict[str, Any] | None = None,
) -> None:
    _write("middleware/sanctum.go", _sanctum_go_source(eff_tables, user_morph=user_morph, auth_spec=auth_spec))


def _emit_go_auth_handler(
    eff_tables: dict[str, Any],
    _write,
    *,
    user_morph: str = "App\\\\Models\\\\User",
    auth_spec: dict[str, Any] | None = None,
) -> None:
    """Emit Go Sanctum login/logout/user endpoints verifying PHP $2y$ passwords, session cookies, and custom guards."""
    spec = auth_spec or {
        "auth_table": "users",
        "pk_col": _users_pk_col(eff_tables),
        "is_str_pk": _users_pk_spec(eff_tables)[0],
        "go_uid_t": _users_pk_spec(eff_tables)[1],
        "login_col": "email",
        "has_name": "name" in ((eff_tables.get("users") or {}).get("columns") or {}) or not ((eff_tables.get("users") or {}).get("columns") or {}),
        "has_deleted": "deleted_at" in ((eff_tables.get("users") or {}).get("columns") or {}),
        "user_morph": user_morph,
    }
    auth_table = str(spec.get("auth_table") or "users")
    u_cols = (eff_tables.get(auth_table) or {}).get("columns") or {}
    is_str_pk = bool(spec.get("is_str_pk"))
    go_uid_t = str(spec.get("go_uid_t") or "int64")
    u_pk_col = str(spec.get("pk_col") or "id")
    login_col = str(spec.get("login_col") or "email")
    eff_morph = str(spec.get("user_morph") or user_morph)
    uid_zero_expr = '""' if is_str_pk else "0"
    has_name = bool(spec.get("has_name"))
    has_email = ("email" in u_cols) or (login_col == "email") or (not u_cols)
    has_deleted = bool(spec.get("has_deleted"))
    sel_parts: list[str] = [u_pk_col]
    usr_sel_parts: list[str] = [u_pk_col]
    row_fields: list[str] = [f'\tID       {go_uid_t} `db:"{u_pk_col}" json:"{u_pk_col}"`']
    if has_name and "name" not in sel_parts:
        sel_parts.append("name")
        usr_sel_parts.append("name")
        row_fields.append('\tName     string `db:"name" json:"name"`')
    if login_col not in sel_parts:
        sel_parts.append(login_col)
        usr_sel_parts.append(login_col)
        row_fields.append(f'\t{_pascal_case(login_col)} string `db:"{login_col}" json:"{login_col}"`')
    if has_email and "email" not in sel_parts:
        sel_parts.append("email")
        usr_sel_parts.append("email")
        row_fields.append('\tEmail    string `db:"email" json:"email"`')
    sel_parts.append("password")
    row_fields.append('\tPassword string `db:"password" json:"-"`')
    select_cols = ", ".join(sel_parts)
    user_select_cols = ", ".join(usr_sel_parts)
    soft_clause = " AND deleted_at IS NULL" if has_deleted else ""

    if login_col == "email":
        login_struct = [
            "type LoginInput struct {",
            '\tEmail      string `json:"email"`',
            '\tPassword   string `json:"password"`',
            '\tDeviceName string `json:"device_name"`',
            "}",
            "",
            "func (f *LoginInput) Rules() validation.Rules {",
            "\treturn validation.For(f,",
            "\t\trule.Field(&f.Email, rule.Required, rule.Email),",
            "\t\trule.Field(&f.Password, rule.Required),",
            "\t)",
            "}",
        ]
        login_extract = ["\tloginVal := strings.ToLower(strings.TrimSpace(form.Email))"]
    else:
        lp = _pascal_case(login_col)
        login_struct = [
            "type LoginInput struct {",
            f'\t{lp} string `json:"{login_col}"`',
            '\tEmail      string `json:"email"`',
            '\tPassword   string `json:"password"`',
            '\tDeviceName string `json:"device_name"`',
            "}",
            "",
            "func (f *LoginInput) Rules() validation.Rules {",
            "\treturn validation.For(f,",
            f"\t\trule.Field(&f.{lp}),",
            "\t\trule.Field(&f.Email),",
            "\t\trule.Field(&f.Password, rule.Required),",
            "\t)",
            "}",
        ]
        login_extract = [
            f"\tloginVal := strings.ToLower(strings.TrimSpace(form.{lp}))",
            '\tif loginVal == "" {',
            "\t\tloginVal = strings.ToLower(strings.TrimSpace(form.Email))",
            "\t}",
            '\tif loginVal == "" {',
            "\t\treturn web.JSON(map[string]any{",
            '\t\t\t"message": "The provided credentials are incorrect.",',
            f'\t\t\t"errors":  map[string][]string{{"{login_col}": {{"The {login_col} field is required."}}}},',
            "\t\t}).WithStatus(422)",
            "\t}",
        ]

    sess_lookup_block = (
        [
            '\t\tif sv, ok := raw.(string); ok && strings.TrimSpace(sv) != "" {',
            "\t\t\treturn strings.TrimSpace(sv), true",
            "\t\t}",
        ]
        if is_str_pk
        else [
            "\t\tswitch v := raw.(type) {",
            "\t\tcase int64:",
            "\t\t\tif v > 0 { return v, true }",
            "\t\tcase float64:",
            "\t\t\tif v > 0 { return int64(v), true }",
            "\t\tcase string:",
            "\t\t\tif n, err := strconv.ParseInt(strings.TrimSpace(v), 10, 64); err == nil && n > 0 { return n, true }",
            "\t\t}",
        ]
    )

    lines = [
        "package auth",
        "",
        "import (",
        '\t"crypto/rand"',
        '\t"crypto/sha256"',
        '\t"crypto/subtle"',
        '\t"encoding/hex"',
        '\t"strconv"',
        '\t"strings"',
        '\t"time"',
        "",
        '\t"go.laravel.com/db"',
        '\t"go.laravel.com/hash"',
        '\t"go.laravel.com/validation"',
        '\t"go.laravel.com/validation/rule"',
        '\t"go.laravel.com/web"',
        ")",
        "",
        *login_struct,
        "",
        "type authUserRow struct {",
        *row_fields,
        "}",
        "",
        "type verifiedTokenOwner struct {",
        f'\tTokenableID {go_uid_t} `db:"tokenable_id"`',
        '\tToken       string    `db:"token"`',
        "}",
        "",
        f"func verifyBearerTokenOwner(r *web.Request) (int64, {go_uid_t}, bool) {{",
        '\tauthHdr := r.Header.Get("Authorization")',
        '\tif !strings.HasPrefix(authHdr, "Bearer ") {',
        f"\t\treturn 0, {uid_zero_expr}, false",
        "\t}",
        '\tidPart, secret, ok := strings.Cut(strings.TrimSpace(strings.TrimPrefix(authHdr, "Bearer ")), "|")',
        '\tif !ok || secret == "" {',
        f"\t\treturn 0, {uid_zero_expr}, false",
        "\t}",
        "\ttokID, err := strconv.ParseInt(idPart, 10, 64)",
        "\tif err != nil || tokID <= 0 {",
        f"\t\treturn 0, {uid_zero_expr}, false",
        "\t}",
        '\town, err := db.SelectOne[verifiedTokenOwner](r, "SELECT tokenable_id, token FROM personal_access_tokens WHERE id = ? AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP) LIMIT 1", tokID)',
        "\tif err != nil {",
        f"\t\treturn 0, {uid_zero_expr}, false",
        "\t}",
        "\tsum := sha256.Sum256([]byte(secret))",
        "\tif subtle.ConstantTimeCompare([]byte(hex.EncodeToString(sum[:])), []byte(strings.ToLower(own.Token))) != 1 {",
        f"\t\treturn 0, {uid_zero_expr}, false",
        "\t}",
        "\treturn tokID, own.TokenableID, true",
        "}",
        "",
        f"func resolveSessionActorID(r *web.Request) ({go_uid_t}, bool) {{",
        "\tif !r.HasSession() {",
        f"\t\treturn {uid_zero_expr}, false",
        "\t}",
        '\tfor _, key := range []string{"_auth.web.id", "auth_id", "user_id"} {',
        "\t\traw := r.Session().Get(key)",
        "\t\tif raw == nil { continue }",
        *sess_lookup_block,
        "\t}",
        f"\treturn {uid_zero_expr}, false",
        "}",
        "",
        "func Login(r *web.Request) *web.Response {",
        "\tform, err := r.Validate[LoginInput]()",
        "\tif err != nil {",
        "\t\treturn web.Fail(err)",
        "\t}",
        *login_extract,
        "\tu, err := db.SelectOne[authUserRow](",
        "\t\tr,",
        f'\t\t"SELECT {select_cols} FROM {auth_table} WHERE LOWER({login_col}) = ?{soft_clause} LIMIT 1",',
        "\t\tloginVal,",
        "\t)",
        "\tif err != nil || !hash.Check(form.Password, u.Password) {",
        "\t\treturn web.JSON(map[string]any{",
        '\t\t\t"message": "The provided credentials are incorrect.",',
        f'\t\t\t"errors":  map[string][]string{{"{login_col}": {{"The provided credentials are incorrect."}}}},',
        "\t\t}).WithStatus(422)",
        "\t}",
        "\tif r.HasSession() {",
        '\t\tr.Session().Put("_auth.web.id", u.ID)',
        "\t}",
        "\tvar rawBuf [20]byte",
        "\tif _, err := rand.Read(rawBuf[:]); err != nil {",
        "\t\treturn web.Fail(err)",
        "\t}",
        "\tplainSecret := hex.EncodeToString(rawBuf[:])",
        "\tsum := sha256.Sum256([]byte(plainSecret))",
        "\thashed := hex.EncodeToString(sum[:])",
        '\tdevName := strings.TrimSpace(form.DeviceName)',
        '\tif devName == "" {',
        '\t\tdevName = "api-token"',
        "\t}",
        "\tnow := time.Now().UTC()",
        '\ttokID, err := db.Table("personal_access_tokens").InsertGetID(r, db.Values{',
        f'\t\t"tokenable_type": "{eff_morph}",',
        '\t\t"tokenable_id":   u.ID,',
        '\t\t"name":           devName,',
        '\t\t"token":          hashed,',
        '\t\t"abilities":      `["*"]`,',
        '\t\t"created_at":     now,',
        '\t\t"updated_at":     now,',
        "\t})",
        "\tif err != nil {",
        "\t\treturn web.Fail(err)",
        "\t}",
        '\tfullToken := strconv.FormatInt(tokID, 10) + "|" + plainSecret',
        '\treturn web.JSON(map[string]any{"token": fullToken, "token_type": "Bearer", "user": u})',
        "}",
        "",
        "func Logout(r *web.Request) *web.Response {",
        "\tif tokID, uid, ok := verifyBearerTokenOwner(r); ok {",
        '\t\t_, _ = db.Exec(r, "DELETE FROM personal_access_tokens WHERE id = ? AND tokenable_id = ?", tokID, uid)',
        "\t}",
        "\tif r.HasSession() {",
        '\t\tr.Session().Forget("_auth.web.id", "auth_id", "user_id")',
        "\t}",
        '\treturn web.JSON(map[string]any{"logged_out": true})',
        "}",
        "",
        "func User(r *web.Request) *web.Response {",
        "\t_, uid, ok := verifyBearerTokenOwner(r)",
        "\tif !ok {",
        "\t\tuid, ok = resolveSessionActorID(r)",
        "\t}",
        "\tif !ok {",
        '\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
        "\t}",
        f'\tu, err := db.SelectOne[authUserRow](r, "SELECT {user_select_cols}, \'\' AS password FROM {auth_table} WHERE {u_pk_col} = ?{soft_clause} LIMIT 1", uid)',
        "\tif err != nil {",
        '\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
        "\t}",
        "\treturn web.JSON(u)",
        "}",
    ]
    _write("handlers/auth/auth.go", "\n".join(lines) + "\n")


def _emit_go_custom_handlers(route_groups_meta: dict[str, list[dict[str, Any]]], _write) -> None:
    """M83: Emit compilable Go stub handlers for custom non-CRUD API and web routes."""
    items = [
        *route_groups_meta.get("api_custom", []),
        *[wc for wc in route_groups_meta.get("web_custom", []) if not (wc.get("view") or wc.get("inertia"))],
    ]
    if not items:
        return
    lines = ["package custom", "", 'import "go.laravel.com/web"', ""]
    seen_fn: set[str] = set()
    for it in items:
        c_uri = it["uri"].strip("/")
        clean_api = it["clean_api_uri"].strip("/")
        key_s = clean_api if it in route_groups_meta.get("api_custom", []) else c_uri
        fn_c = "Custom" + _pascal_case(f"{it['method']}_{re.sub(r'[^a-zA-Z0-9]+', '_', key_s)}")
        if fn_c in seen_fn:
            continue
        seen_fn.add(fn_c)
        ctrl = _go_escape(str(it.get("controller") or "closure"))
        lines.extend([
            f"// {fn_c} migrates source {it['method']} /{c_uri} ({ctrl}).",
            f"func {fn_c}(r *web.Request) *web.Response {{",
            f'\treturn web.JSON(map[string]any{{"route": {_go_escape("/" + c_uri)}, "source_controller": {ctrl}}}).WithStatus(501)',
            "}",
            "",
        ])
    _write("handlers/custom/custom.go", "\n".join(lines) + "\n")


def _emit_go_web_routes(
    route_groups_meta: dict[str, list[dict[str, Any]]],
    mod_name: str,
    _write,
    *,
    has_csrf_cookie: bool = False,
    has_storage_compat: bool = False,
    csrf_except: list[str] | None = None,
    existing_root: Path | None = None,
    session_config: dict[str, Any] | None = None,
    sanctum_effective: bool = False,
    has_rbac: bool = False,
    has_channels: bool = False,
    auth_spec: dict[str, Any] | None = None,
    eff_tables: dict[str, Any] | None = None,
) -> None:
    """Emit Go web/redirect/fallback/csrf-cookie/storage routes with persistent session CSRF, Inertia auth.user, manifest versioning, and full verbs."""
    web_custom = route_groups_meta.get("web_custom", [])
    redirects = route_groups_meta.get("redirects", [])
    fallbacks = route_groups_meta.get("fallbacks", [])
    has_stub_refs = any(not (wc.get("view") or wc.get("inertia")) for wc in web_custom)
    need_broadcast_web = bool(has_channels and sanctum_effective)
    has_web_group_routes = bool(has_csrf_cookie or has_storage_compat or redirects or web_custom or need_broadcast_web)
    has_web_pkg = bool(
        redirects
        or fallbacks
        or has_csrf_cookie
        or need_broadcast_web
        or any(wc.get("view") or wc.get("inertia") for wc in web_custom)
    )
    has_inertia = any(wc.get("inertia") for wc in web_custom)
    has_inertia_auth = bool(has_inertia and sanctum_effective)
    need_mw_web = bool(
        sanctum_effective
        and (
            need_broadcast_web
            or has_inertia_auth
            or any(wc.get("auth") or wc.get("verified") or wc.get("rbac_rules") for wc in web_custom)
        )
    )
    sc = session_config or {}
    sc_path = str(sc.get("path") or "/")
    sc_domain = str(sc.get("domain") or "").strip()
    sc_domain_field = f'\t\t\tDomain:   {_go_escape(sc_domain)},' if sc_domain and sc_domain.lower() != "null" else ""
    sc_same_raw = str(sc.get("same_site") or "lax").strip().lower()
    sc_same_go = {"strict": "http.SameSiteStrictMode", "none": "http.SameSiteNoneMode"}.get(sc_same_raw, "http.SameSiteLaxMode")

    std_pkgs: set[str] = set()
    if has_csrf_cookie:
        std_pkgs.update(["crypto/rand", "encoding/hex", "net/http", "strings"])
    if has_inertia:
        std_pkgs.update(["crypto/sha256", "encoding/hex", "encoding/json", "os", "strings"])
    std_imps = [*[f'\t"{p}"' for p in sorted(std_pkgs)], ""] if std_pkgs else []

    inertia_struct_lines: list[str] = []
    inertia_auth_lookup_lines: list[str] = []
    if has_inertia_auth:
        et = eff_tables or {}
        spec = auth_spec or {
            "auth_table": "users",
            "pk_col": _users_pk_col(et),
            "go_uid_t": _users_pk_spec(et)[1],
            "login_col": "email",
            "has_name": "name" in ((et.get("users") or {}).get("columns") or {}) or not ((et.get("users") or {}).get("columns") or {}),
            "has_deleted": "deleted_at" in ((et.get("users") or {}).get("columns") or {}),
        }
        a_tbl = str(spec.get("auth_table") or "users")
        a_cols = (et.get(a_tbl) or {}).get("columns") or {}
        a_pk = str(spec.get("pk_col") or "id")
        a_go_t = str(spec.get("go_uid_t") or "int64")
        a_login = str(spec.get("login_col") or "email")
        a_has_name = bool(spec.get("has_name"))
        a_has_email = ("email" in a_cols) or (a_login == "email") or (not a_cols)
        a_soft = " AND deleted_at IS NULL" if spec.get("has_deleted") else ""
        ia_sel: list[str] = [a_pk]
        ia_fields: list[str] = [f'\tID {a_go_t} `db:"{a_pk}" json:"{a_pk}"`']
        if a_has_name and "name" not in ia_sel:
            ia_sel.append("name")
            ia_fields.append('\tName string `db:"name" json:"name"`')
        if a_login not in ia_sel:
            ia_sel.append(a_login)
            ia_fields.append(f'\t{_pascal_case(a_login)} string `db:"{a_login}" json:"{a_login}"`')
        if a_has_email and "email" not in ia_sel:
            ia_sel.append("email")
            ia_fields.append('\tEmail string `db:"email" json:"email"`')
        ia_sel_sql = ", ".join(ia_sel)
        inertia_struct_lines = ["type inertiaAuthUser struct {", *ia_fields, "}", ""]
        inertia_auth_lookup_lines = [
            "\tif actorID, _, _, ok := middleware.ResolveAuthActor(r); ok {",
            f'\t\tif uRow, uErr := db.SelectOne[inertiaAuthUser](r, "SELECT {ia_sel_sql} FROM {a_tbl} WHERE {a_pk} = ?{a_soft} LIMIT 1", actorID); uErr == nil {{',
            '\t\t\tsharedAuth["user"] = uRow',
            "\t\t}",
            "\t}",
        ]

    except_items = [str(e).strip().lstrip("/") for e in (csrf_except or []) if str(e).strip().lstrip("/") and str(e).strip() != "*"]
    except_lit = ", ".join(_go_escape(e) for e in except_items)
    csrf_expr = f"sdkmw.ValidateCSRFToken{{Except: []string{{{except_lit}}}}}" if except_items else "sdkmw.ValidateCSRFToken{}"
    route_var = "webGroup" if has_web_group_routes else "route"
    lines = [
        "package routes",
        "",
        "import (",
        *std_imps,
        *(['\t"go.laravel.com/db"'] if has_inertia_auth else []),
        *(['\tsdkmw "go.laravel.com/middleware"'] if has_web_group_routes else []),
        '\t"go.laravel.com/routing"',
        *(['\t"go.laravel.com/web"'] if has_web_pkg else []),
        *(
            [
                "",
                *([f'\t"{mod_name}/channels"'] if need_broadcast_web else []),
                *([f'\t"{mod_name}/handlers/custom"'] if has_stub_refs else []),
                *([f'\t"{mod_name}/handlers/storage_compat"'] if has_storage_compat else []),
                *([f'\t"{mod_name}/middleware"'] if need_mw_web else []),
            ]
            if (has_stub_refs or has_storage_compat or need_mw_web or need_broadcast_web)
            else []
        ),
        ")",
        "",
        *(
            [
                *inertia_struct_lines,
                "func resolveInertiaAssetVersion() string {",
                '\tif envVer := strings.TrimSpace(os.Getenv("INERTIA_ASSET_VERSION")); envVer != "" {',
                "\t\treturn envVer",
                "\t}",
                '\tif raw, err := os.ReadFile("public/build/manifest.json"); err == nil {',
                "\t\tsum := sha256.Sum256(raw)",
                "\t\treturn hex.EncodeToString(sum[:])",
                "\t}",
                '\treturn ""',
                "}",
                "",
                "func renderInertiaOrShell(r *web.Request, component string) *web.Response {",
                "\tassetVersion := resolveInertiaAssetVersion()",
                '\treqVer := strings.TrimSpace(r.Header.Get("X-Inertia-Version"))',
                '\tif r.Header.Get("X-Inertia") == "true" && assetVersion != "" && reqVer != "" && reqVer != assetVersion {',
                '\t\treturn web.NoContent().WithStatus(409).WithHeader("X-Inertia-Location", r.URL.RequestURI())',
                "\t}",
                '\tsharedAuth := map[string]any{"user": nil}',
                *inertia_auth_lookup_lines,
                '\tpage := map[string]any{',
                '\t\t"component": component,',
                '\t\t"props": map[string]any{"auth": sharedAuth, "flash": map[string]any{}},',
                '\t\t"url": r.URL.Path,',
                '\t\t"version": assetVersion,',
                "\t}",
                '\tif r.Header.Get("X-Inertia") == "true" {',
                '\t\treturn web.JSON(page).WithHeader("X-Inertia", "true").WithHeader("Vary", "X-Inertia")',
                "\t}",
                "\tencoded, _ := json.Marshal(page)",
                '\tsafePage := strings.ReplaceAll(string(encoded), "\'", "&#39;")',
                '\thtml := `<!doctype html><html><body><div id="app" data-page=\'` + safePage + `\'></div></body></html>`',
                "\treturn web.HTML(html)",
                "}",
                "",
            ]
            if has_inertia
            else []
        ),
        "func RegisterGeneratedWeb(route *routing.Router) {",
        *(
            [f"\twebGroup := route.Middleware(sdkmw.EncryptCookies{{}}, sdkmw.StartSession{{}}, {csrf_expr})"]
            if has_web_group_routes
            else []
        ),
    ]
    if has_csrf_cookie:
        lines.extend([
            f'\t{route_var}.Get("/sanctum/csrf-cookie", func(r *web.Request) *web.Response {{',
            '\t\ttok := ""',
            "\t\tif r.HasSession() {",
            "\t\t\tr.Session().RegenerateToken()",
            "\t\t\ttok = strings.TrimSpace(r.Session().Token())",
            "\t\t}",
            '\t\tif tok == "" {',
            "\t\t\tvar buf [20]byte",
            "\t\t\t_, _ = rand.Read(buf[:])",
            "\t\t\ttok = hex.EncodeToString(buf[:])",
            "\t\t}",
            '\t\tisHTTPS := r.TLS != nil || strings.EqualFold(r.Header.Get("X-Forwarded-Proto"), "https")',
            "\t\treturn web.NoContent().WithCookie(&http.Cookie{",
            '\t\t\tName:     "XSRF-TOKEN",',
            "\t\t\tValue:    tok,",
            f'\t\t\tPath:     {_go_escape(sc_path)},',
            *([sc_domain_field] if sc_domain_field else []),
            "\t\t\tHttpOnly: false,",
            "\t\t\tSecure:   isHTTPS,",
            f"\t\t\tSameSite: {sc_same_go},",
            "\t\t})",
            "\t})",
        ])
    uses_go_laravel_framework = bool(
        existing_root is not None
        and (existing_root / "go.mod").is_file()
        and "go.laravel.com" in (existing_root / "go.mod").read_text(encoding="utf-8", errors="ignore")
    )
    if has_storage_compat:
        if not uses_go_laravel_framework:
            lines.append(f'\t{route_var}.Get("/storage/{{path...}}", storage_compat.ServePublic)')
        lines.append(f'\t{route_var}.Get("/storage/download/{{path...}}", storage_compat.DownloadPublic)')
        lines.append(f'\t{route_var}.Get("/storage/presign/{{path...}}", storage_compat.PresignPublic)')
    if need_broadcast_web:
        lines.append(
            f'\t{route_var}.Middleware(middleware.RequireSanctumBearer()).Post("/broadcasting/auth", func(r *web.Request) *web.Response {{ uid, _ := middleware.SanctumUserID(r); return channels.AuthorizeHTTP(r, uid) }})'
        )
    for rd in redirects:
        lines.append(
            f'\t{route_var}.Get({_go_escape(rd["from"])}, func(*web.Request) *web.Response {{ return web.Redirect({_go_escape(rd["to"])}).WithStatus({int(rd["status"])}) }})'
        )
    def _go_reg_route(target_var: str, uri_lit: str, wc_meta: dict[str, Any], handler_expr: str) -> str:
        c_methods = [m.upper() for m in (wc_meta.get("methods") or [wc_meta.get("method") or "GET"]) if str(m).strip()]
        if wc_meta.get("method") == "ANY" or "ANY" in c_methods:
            return f"\t{target_var}.Any({uri_lit}, {handler_expr})"
        if len(c_methods) > 1:
            m_lit = ", ".join(_go_escape(m) for m in c_methods)
            return f"\t{target_var}.Match([]string{{{m_lit}}}, {uri_lit}, {handler_expr})"
        single_m = c_methods[0] if c_methods else str(wc_meta.get("method") or "GET").upper()
        m_go = {"GET": "Get", "POST": "Post", "PUT": "Put", "PATCH": "Patch", "DELETE": "Delete"}.get(single_m, "Get")
        return f"\t{target_var}.{m_go}({uri_lit}, {handler_expr})"

    for wc in web_custom:
        u = "/" + wc["uri"].strip("/")
        wc_var = route_var
        if need_mw_web and (wc.get("auth") or wc.get("verified") or wc.get("rbac_rules")):
            mw_parts = ["middleware.RequireSanctumBearer()"]
            if wc.get("verified"):
                mw_parts.append("middleware.RequireVerifiedEmail()")
            if has_rbac and wc.get("rbac_rules"):
                args_w = ", ".join(_go_escape(r_rule) for r_rule in wc["rbac_rules"])
                mw_parts.append(f"middleware.RequireRoleOrPermission({args_w})")
            wc_var = f"{route_var}.Middleware({', '.join(mw_parts)})"
        if wc.get("inertia"):
            comp = str(wc["inertia"])
            handler_go = f"func(r *web.Request) *web.Response {{ return renderInertiaOrShell(r, {_go_escape(comp)}) }}"
            lines.append(_go_reg_route(wc_var, _go_escape(u), wc, handler_go))
        elif wc.get("view"):
            comp = str(wc["view"]).replace('"', "&quot;").replace("'", "&#39;")
            handler_go = f'func(*web.Request) *web.Response {{ return web.HTML("<!doctype html><html><body data-view=\\"{comp}\\"></body></html>") }}'
            lines.append(_go_reg_route(wc_var, _go_escape(u), wc, handler_go))
        else:
            fn_c = "Custom" + _pascal_case(f"{wc['method']}_{re.sub(r'[^a-zA-Z0-9]+', '_', wc['uri'].strip('/'))}")
            lines.append(_go_reg_route(wc_var, _go_escape(u), wc, f"custom.{fn_c}"))
    if fallbacks:
        lines.append('\troute.Fallback(func(*web.Request) *web.Response { return web.JSON(map[string]string{"message": "Not Found."}).WithStatus(404) })')
    lines.append("}")
    _write("routes/laravel_migrate_web_generated.go", "\n".join(lines) + "\n")

    has_root_override = any(
        (wc.get("uri") or "").strip("/") == "" and wc.get("method", "GET") == "GET" for wc in web_custom
    ) or any((rd.get("from") or "").strip("/") == "" for rd in redirects)
    existing_web_path = existing_root / "routes" / "web.go" if existing_root is not None else None
    if existing_web_path is not None and existing_web_path.is_file() and not has_root_override:
        existing_web = existing_web_path.read_text(encoding="utf-8")
        if "RegisterGeneratedWeb(" not in existing_web and re.search(r"\bfunc\s+Web\s*\(", existing_web):
            patched_web = re.sub(
                r"(func\s+Web\s*\([^)]*\)\s*\{\s*\n?)",
                r"\1\tRegisterGeneratedWeb(route)\n",
                existing_web,
                count=1,
            )
            _write("routes/web.go", patched_web)
            return
        if "RegisterGeneratedWeb(" in existing_web:
            return

    web_file_lines = [
        "package routes",
        "",
        "import (",
        '\t"go.laravel.com/config"',
        '\t"go.laravel.com/routing"',
        ")",
        "",
        "func Web(route *routing.Router, cfg *config.Config) {",
        "\tRegisterGeneratedWeb(route)",
        "}",
    ]
    _write("routes/web.go", "\n".join(web_file_lines) + "\n")


def _emit_rust_auth_handler(
    eff_tables: dict[str, Any],
    _write,
    *,
    user_morph: str = "App\\\\Models\\\\User",
    auth_spec: dict[str, Any] | None = None,
) -> None:
    """Emit Rust Sanctum login/logout/user handlers verifying PHP $2y$ passwords, session cookies, and custom guards."""
    spec = auth_spec or {
        "auth_table": "users",
        "pk_col": _users_pk_col(eff_tables),
        "is_str_pk": _users_pk_spec(eff_tables)[0],
        "rs_uid_t": _users_pk_spec(eff_tables)[2],
        "login_col": "email",
        "has_name": "name" in ((eff_tables.get("users") or {}).get("columns") or {}) or not ((eff_tables.get("users") or {}).get("columns") or {}),
        "has_deleted": "deleted_at" in ((eff_tables.get("users") or {}).get("columns") or {}),
        "user_morph": user_morph,
    }
    auth_table = str(spec.get("auth_table") or "users")
    u_cols = (eff_tables.get(auth_table) or {}).get("columns") or {}
    is_str_pk = bool(spec.get("is_str_pk"))
    rs_uid_t = str(spec.get("rs_uid_t") or "i64")
    u_pk_col = str(spec.get("pk_col") or "id")
    login_col = str(spec.get("login_col") or "email")
    eff_morph = str(spec.get("user_morph") or user_morph)
    has_name = bool(spec.get("has_name"))
    has_email = ("email" in u_cols) or (login_col == "email") or (not u_cols)
    has_deleted = bool(spec.get("has_deleted"))
    sel_parts: list[str] = [u_pk_col]
    row_fields: list[str] = [f"    {u_pk_col}: {rs_uid_t},"]
    if has_name and "name" not in sel_parts:
        sel_parts.append("name")
        row_fields.append("    name: String,")
    if login_col not in sel_parts:
        sel_parts.append(login_col)
        row_fields.append(f"    {login_col}: String,")
    if has_email and "email" not in sel_parts:
        sel_parts.append("email")
        row_fields.append("    email: String,")
    sel_parts.append("password")
    row_fields.extend(["    #[serde(skip_serializing)]", "    password: String,"])
    select_cols = ", ".join(sel_parts)
    soft_clause = " AND deleted_at IS NULL" if has_deleted else ""

    if login_col == "email":
        login_struct = [
            "#[laravel::input]",
            "#[validate(anyone)]",
            "pub struct LoginInput {",
            "    #[validate(required, email)]",
            "    pub email: String,",
            "    #[validate(required)]",
            "    pub password: String,",
            "    pub device_name: Option<String>,",
            "}",
        ]
        login_extract = ["    let login_val = form.email.trim().to_ascii_lowercase();"]
    else:
        login_struct = [
            "#[laravel::input]",
            "#[validate(anyone)]",
            "pub struct LoginInput {",
            f"    pub {login_col}: Option<String>,",
            "    pub email: Option<String>,",
            "    #[validate(required)]",
            "    pub password: String,",
            "    pub device_name: Option<String>,",
            "}",
        ]
        login_extract = [
            f"    let login_val = form.{login_col}.as_deref().map(str::trim).filter(|s| !s.is_empty()).or_else(|| form.email.as_deref().map(str::trim).filter(|s| !s.is_empty())).unwrap_or(\"\").to_ascii_lowercase();",
            "    if login_val.is_empty() {",
            f'        return Ok((StatusCode::UNPROCESSABLE_ENTITY, Json(json!({{ "message": "The provided credentials are incorrect.", "errors": {{ "{login_col}": ["The {login_col} field is required."] }} }}))).into_response());',
            "    }",
        ]

    sess_lookup_rs = (
        '    sess.get::<String>("_auth.web.id").or_else(|| sess.get::<String>("auth_id")).or_else(|| sess.get::<String>("user_id")).filter(|s| !s.trim().is_empty())'
        if is_str_pk
        else '    sess.get::<i64>("_auth.web.id").or_else(|| sess.get::<i64>("auth_id")).or_else(|| sess.get::<i64>("user_id")).or_else(|| sess.get::<String>("_auth.web.id").or_else(|| sess.get::<String>("auth_id")).and_then(|s| s.trim().parse::<i64>().ok())).filter(|&n| n > 0)'
    )

    lines = [
        "use laravel::db;",
        "use laravel::hash;",
        "use laravel::prelude::*;",
        "use serde::Serialize;",
        "use serde_json::json;",
        "",
        *login_struct,
        "",
        "#[derive(db::FromRow, Serialize)]",
        "struct AuthUserRow {",
        *row_fields,
        "}",
        "",
        "#[derive(db::FromRow)]",
        "struct VerifiedAuthToken {",
        f"    tokenable_id: {rs_uid_t},",
        "    token: String,",
        "}",
        "",
        "fn sha256_hex_raw(input: &[u8]) -> String {",
        "    const K: [u32; 64] = [",
        "        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,",
        "        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,",
        "        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,",
        "        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,",
        "        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,",
        "        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,",
        "        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,",
        "        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,",
        "    ];",
        "    let mut h: [u32; 8] = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];",
        "    let mut data = input.to_vec();",
        "    let bit_len = (data.len() as u64).wrapping_mul(8);",
        "    data.push(0x80);",
        "    while (data.len() % 64) != 56 { data.push(0); }",
        "    data.extend_from_slice(&bit_len.to_be_bytes());",
        "    #[allow(clippy::chunks_exact_to_as_chunks)] for chunk in data.chunks_exact(64) {",
        "        let mut w = [0u32; 64];",
        "        for i in 0..16 { w[i] = u32::from_be_bytes([chunk[i*4], chunk[i*4+1], chunk[i*4+2], chunk[i*4+3]]); }",
        "        for i in 16..64 {",
        "            let s0 = w[i-15].rotate_right(7) ^ w[i-15].rotate_right(18) ^ (w[i-15] >> 3);",
        "            let s1 = w[i-2].rotate_right(17) ^ w[i-2].rotate_right(19) ^ (w[i-2] >> 10);",
        "            w[i] = w[i-16].wrapping_add(s0).wrapping_add(w[i-7]).wrapping_add(s1);",
        "        }",
        "        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;",
        "        for i in 0..64 {",
        "            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);",
        "            let ch = (e & f) ^ ((!e) & g);",
        "            let t1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(K[i]).wrapping_add(w[i]);",
        "            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);",
        "            let maj = (a & b) ^ (a & c) ^ (b & c);",
        "            let t2 = s0.wrapping_add(maj);",
        "            hh = g; g = f; f = e; e = d.wrapping_add(t1); d = c; c = b; b = a; a = t1.wrapping_add(t2);",
        "        }",
        "        for (acc, v) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) { *acc = acc.wrapping_add(v); }",
        "    }",
        '    h.iter().map(|v| format!("{v:08x}")).collect()',
        "}",
        "",
        "fn constant_time_eq_auth(a: &[u8], b: &[u8]) -> bool {",
        "    if a.len() != b.len() { return false; }",
        "    a.iter().zip(b.iter()).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0",
        "}",
        "",
        f"async fn verified_bearer_owner(request: &Request) -> laravel::Result<Option<(i64, {rs_uid_t})>> {{",
        '    let raw = request.header("authorization").unwrap_or("").trim();',
        '    let Some(tok) = raw.strip_prefix("Bearer ").map(str::trim) else { return Ok(None); };',
        "    let Some((id_str, secret)) = tok.split_once('|') else { return Ok(None); };",
        "    let Ok(tok_id) = id_str.parse::<i64>() else { return Ok(None); };",
        "    if tok_id <= 0 || secret.is_empty() { return Ok(None); }",
        "    let row: Option<VerifiedAuthToken> = db::query!(",
        '        "SELECT tokenable_id, token FROM personal_access_tokens WHERE id = {tok_id} AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP) LIMIT 1"',
        "    ).select_one_as().await?;",
        "    let Some(tok_row) = row else { return Ok(None); };",
        "    let expected_hex = sha256_hex_raw(secret.as_bytes());",
        "    if !constant_time_eq_auth(expected_hex.as_bytes(), tok_row.token.to_ascii_lowercase().as_bytes()) {",
        "        return Ok(None);",
        "    }",
        "    Ok(Some((tok_id, tok_row.tokenable_id)))",
        "}",
        "",
        f"fn auth_session_user_id(request: &Request) -> Option<{rs_uid_t}> {{",
        "    let Ok(sess) = request.session() else { return None; };",
        sess_lookup_rs,
        "}",
        "",
        "pub async fn login(request: Request) -> laravel::Result<Response> {",
        "    let form: LoginInput = request.validate::<LoginInput>().await?;",
        *login_extract,
        "    let row: Option<AuthUserRow> = db::query!(",
        f'        "SELECT {select_cols} FROM {auth_table} WHERE LOWER({login_col}) = {{login_val}}{soft_clause} LIMIT 1"',
        "    ).select_one_as().await?;",
        "    let Some(u) = row else {",
        f'        return Ok((StatusCode::UNPROCESSABLE_ENTITY, Json(json!({{ "message": "The provided credentials are incorrect.", "errors": {{ "{login_col}": ["The provided credentials are incorrect."] }} }}))).into_response());',
        "    };",
        "    if !hash::check(&form.password, &u.password).await {",
        f'        return Ok((StatusCode::UNPROCESSABLE_ENTITY, Json(json!({{ "message": "The provided credentials are incorrect.", "errors": {{ "{login_col}": ["The provided credentials are incorrect."] }} }}))).into_response());',
        "    }",
        "    if let Ok(sess) = request.session() {",
        f'        sess.put("_auth.web.id", u.{u_pk_col}{".as_str()" if rs_uid_t == "String" else ""});',
        "    }",
        "    let plain_secret = laravel::str::random(40);",
        "    let hashed = sha256_hex_raw(plain_secret.as_bytes());",
        '    let dev_name = form.device_name.clone().unwrap_or_else(|| "api-token".to_string());',
        '    let tok_id = db::table("personal_access_tokens")',
        "        .insert_get_id(",
        "            db::values! {",
        f'                tokenable_type: "{eff_morph}",',
        f"                tokenable_id: u.{u_pk_col}{'.clone()' if rs_uid_t == 'String' else ''},",
        "                name: dev_name,",
        "                token: hashed,",
        '                abilities: r#"["*"]"#,',
        "                created_at: laravel::now(),",
        "                updated_at: laravel::now(),",
        "            },",
        '            "id",',
        "        )",
        "        .await?;",
        '    let full_token = format!("{tok_id}|{plain_secret}");',
        '    Ok(Json(json!({ "token": full_token, "token_type": "Bearer", "user": u })).into_response())',
        "}",
        "",
        "pub async fn logout(request: Request) -> laravel::Result<Response> {",
        "    if let Some((tok_id, user_id)) = verified_bearer_owner(&request).await? {",
        '        let _ = db::query!("DELETE FROM personal_access_tokens WHERE id = {tok_id} AND tokenable_id = {user_id}").delete().await;',
        "    }",
        "    if let Ok(sess) = request.session() {",
        '        sess.forget("_auth.web.id");',
        '        sess.forget("auth_id");',
        '        sess.forget("user_id");',
        "    }",
        '    Ok(Json(json!({ "logged_out": true })).into_response())',
        "}",
        "",
        "pub async fn user(request: Request) -> laravel::Result<Response> {",
        "    let uid_opt = match verified_bearer_owner(&request).await? {",
        "        Some((_, uid)) => Some(uid),",
        "        None => auth_session_user_id(&request),",
        "    };",
        "    let Some(user_id) = uid_opt else {",
        '        return Ok((StatusCode::UNAUTHORIZED, Json(json!({ "message": "Unauthenticated." }))).into_response());',
        "    };",
        f'    let u: Option<AuthUserRow> = db::query!("SELECT {select_cols} FROM {auth_table} WHERE {u_pk_col} = {{user_id}}{soft_clause} LIMIT 1").select_one_as().await?;',
        "    let Some(found) = u else {",
        '        return Ok((StatusCode::UNAUTHORIZED, Json(json!({ "message": "Unauthenticated." }))).into_response());',
        "    };",
        "    Ok(Json(found).into_response())",
        "}",
    ]
    _write("src/http/handlers/auth.rs", "\n".join(lines) + "\n")


def _emit_rust_custom_handlers(route_groups_rs: dict[str, list[dict[str, Any]]], _write) -> None:
    """M83: Emit compilable Rust stub handlers for custom non-CRUD routes."""
    items = [
        *route_groups_rs.get("api_custom", []),
        *[wc for wc in route_groups_rs.get("web_custom", []) if not (wc.get("view") or wc.get("inertia"))],
    ]
    if not items:
        return
    lines = ["use laravel::prelude::*;", "use serde_json::json;", ""]
    seen_fn: set[str] = set()
    for it in items:
        c_uri = it["uri"].strip("/")
        key_s = it["clean_api_uri"].strip("/") if it in route_groups_rs.get("api_custom", []) else c_uri
        fn_c = re.sub(r"[^a-z0-9_]+", "_", f"custom_{it['method'].lower()}_{key_s}").strip("_")
        if fn_c in seen_fn:
            continue
        seen_fn.add(fn_c)
        ctrl = _go_escape(str(it.get("controller") or "closure"))
        lines.extend([
            f"pub async fn {fn_c}() -> laravel::Result<Response> {{",
            f'    Ok((StatusCode::NOT_IMPLEMENTED, Json(json!({{ "route": {_go_escape("/" + c_uri)}, "source_controller": {ctrl} }}))).into_response())',
            "}",
            "",
        ])
    _write("src/http/handlers/custom.rs", "\n".join(lines) + "\n")


def _emit_rust_web_routes(
    route_groups_rs: dict[str, list[dict[str, Any]]],
    _write,
    *,
    has_csrf_cookie: bool = False,
    has_storage_compat: bool = False,
    csrf_except: list[str] | None = None,
    existing_root: Path | None = None,
    session_config: dict[str, Any] | None = None,
    sanctum_effective: bool = False,
    has_rbac: bool = False,
    has_channels: bool = False,
    auth_spec: dict[str, Any] | None = None,
    eff_tables: dict[str, Any] | None = None,
) -> None:
    """Emit Rust web/redirect/fallback/csrf-cookie/storage routes with persistent session CSRF, Inertia auth.user, manifest versioning, and full verbs."""
    web_custom = route_groups_rs.get("web_custom", [])
    redirects = route_groups_rs.get("redirects", [])
    fallbacks = route_groups_rs.get("fallbacks", [])
    has_stub_refs = any(not (wc.get("view") or wc.get("inertia")) for wc in web_custom)
    has_inertia_rs = any(wc.get("inertia") for wc in web_custom)
    has_inertia_auth_rs = bool(has_inertia_rs and sanctum_effective)
    uses_method_rs = any(
        "ANY" not in c_ms and wc.get("method") != "ANY" and len(c_ms) > 1
        for wc in web_custom
        for c_ms in [[m.upper() for m in (wc.get("methods") or [wc.get("method") or "GET"]) if str(m).strip()]]
    )
    needs_req_rs = bool(has_csrf_cookie or has_inertia_rs)
    sc = session_config or {}
    sc_path = str(sc.get("path") or "/")
    sc_domain = str(sc.get("domain") or "").strip()
    sc_dom_attr = f"; Domain={sc_domain}" if sc_domain and sc_domain.lower() != "null" else ""
    sc_same_raw = str(sc.get("same_site") or "lax").strip().lower()
    sc_same_rs = {"strict": "Strict", "none": "None"}.get(sc_same_raw, "Lax")

    auth_web_imports: list[str] = []
    need_web_bearer = False
    need_web_ver = False
    web_rbac_fns: list[str] = []

    inertia_helpers_rs: list[str] = []
    if has_inertia_rs:
        et_rs = eff_tables or {}
        spec_rs = auth_spec or {
            "auth_table": "users",
            "pk_col": _users_pk_col(et_rs),
            "rs_uid_t": _users_pk_spec(et_rs)[2],
            "login_col": "email",
            "has_name": "name" in ((et_rs.get("users") or {}).get("columns") or {}) or not ((et_rs.get("users") or {}).get("columns") or {}),
            "has_deleted": "deleted_at" in ((et_rs.get("users") or {}).get("columns") or {}),
        }
        a_tbl_rs = str(spec_rs.get("auth_table") or "users")
        a_cols_rs = (et_rs.get(a_tbl_rs) or {}).get("columns") or {}
        a_pk_rs = str(spec_rs.get("pk_col") or "id")
        a_uid_t_rs = str(spec_rs.get("rs_uid_t") or "i64")
        a_login_rs = str(spec_rs.get("login_col") or "email")
        a_has_name_rs = bool(spec_rs.get("has_name"))
        a_has_email_rs = ("email" in a_cols_rs) or (a_login_rs == "email") or (not a_cols_rs)
        a_soft_rs = " AND deleted_at IS NULL" if spec_rs.get("has_deleted") else ""
        ia_sel_rs: list[str] = [a_pk_rs]
        ia_fields_rs: list[str] = [f"    {a_pk_rs}: {a_uid_t_rs},"]
        if a_has_name_rs and "name" not in ia_sel_rs:
            ia_sel_rs.append("name")
            ia_fields_rs.append("    name: String,")
        if a_login_rs not in ia_sel_rs:
            ia_sel_rs.append(a_login_rs)
            ia_fields_rs.append(f"    {a_login_rs}: String,")
        if a_has_email_rs and "email" not in ia_sel_rs:
            ia_sel_rs.append("email")
            ia_fields_rs.append("    email: String,")
        ia_sel_sql_rs = ", ".join(ia_sel_rs)

        auth_user_struct_rs = (
            [
                "#[derive(db::FromRow, Serialize)]",
                "struct InertiaAuthUser {",
                *ia_fields_rs,
                "}",
                "",
            ]
            if has_inertia_auth_rs
            else []
        )
        auth_user_lookup_rs = (
            [
                "    let mut auth_user = serde_json::Value::Null;",
                "    if let Some(uid) = crate::http::middleware::sanctum::verify_sanctum_user_id(&request).await? {",
                f'        let u: Option<InertiaAuthUser> = db::query!("SELECT {ia_sel_sql_rs} FROM {a_tbl_rs} WHERE {a_pk_rs} = {{uid}}{a_soft_rs} LIMIT 1").select_one_as().await?;',
                "        if let Some(found_u) = u {",
                "            auth_user = serde_json::to_value(found_u).unwrap_or(serde_json::Value::Null);",
                "        }",
                "    }",
            ]
            if has_inertia_auth_rs
            else ["    let auth_user = serde_json::Value::Null;"]
        )

        inertia_helpers_rs = [
            *auth_user_struct_rs,
            "fn inertia_sha256_hex(input: &[u8]) -> String {",
            "    const K: [u32; 64] = [",
            "        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,",
            "        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,",
            "        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,",
            "        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,",
            "        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,",
            "        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,",
            "        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,",
            "        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,",
            "    ];",
            "    let mut h: [u32; 8] = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];",
            "    let mut data = input.to_vec();",
            "    let bit_len = (data.len() as u64).wrapping_mul(8);",
            "    data.push(0x80);",
            "    while (data.len() % 64) != 56 { data.push(0); }",
            "    data.extend_from_slice(&bit_len.to_be_bytes());",
            "    #[allow(clippy::chunks_exact_to_as_chunks)] for chunk in data.chunks_exact(64) {",
            "        let mut w = [0u32; 64];",
            "        for i in 0..16 { w[i] = u32::from_be_bytes([chunk[i*4], chunk[i*4+1], chunk[i*4+2], chunk[i*4+3]]); }",
            "        for i in 16..64 {",
            "            let s0 = w[i-15].rotate_right(7) ^ w[i-15].rotate_right(18) ^ (w[i-15] >> 3);",
            "            let s1 = w[i-2].rotate_right(17) ^ w[i-2].rotate_right(19) ^ (w[i-2] >> 10);",
            "            w[i] = w[i-16].wrapping_add(s0).wrapping_add(w[i-7]).wrapping_add(s1);",
            "        }",
            "        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;",
            "        for i in 0..64 {",
            "            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);",
            "            let ch = (e & f) ^ ((!e) & g);",
            "            let t1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(K[i]).wrapping_add(w[i]);",
            "            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);",
            "            let maj = (a & b) ^ (a & c) ^ (b & c);",
            "            let t2 = s0.wrapping_add(maj);",
            "            hh = g; g = f; f = e; e = d.wrapping_add(t1); d = c; c = b; b = a; a = t1.wrapping_add(t2);",
            "        }",
            "        for (acc, v) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) { *acc = acc.wrapping_add(v); }",
            "    }",
            '    h.iter().map(|v| format!("{v:08x}")).collect()',
            "}",
            "",
            "fn resolve_inertia_asset_version() -> String {",
            '    if let Ok(v) = std::env::var("INERTIA_ASSET_VERSION") {',
            "        let trimmed = v.trim();",
            '        if !trimmed.is_empty() { return trimmed.to_string(); }',
            "    }",
            '    if let Ok(raw) = std::fs::read("public/build/manifest.json") {',
            "        return inertia_sha256_hex(&raw);",
            "    }",
            "    String::new()",
            "}",
            "",
            "async fn render_inertia_or_shell(request: Request, component: &str) -> laravel::Result<Response> {",
            "    let asset_ver = resolve_inertia_asset_version();",
            '    if request.header("x-inertia") == Some("true") && !asset_ver.is_empty() {',
            '        if let Some(rv) = request.header("x-inertia-version") {',
            "            if rv != asset_ver {",
            '                return Ok(StatusCode::CONFLICT.into_response().with_header("x-inertia-location", request.uri().to_string()));',
            "            }",
            "        }",
            "    }",
            *auth_user_lookup_rs,
            '    let page = json!({ "component": component, "props": { "auth": { "user": auth_user }, "flash": {} }, "url": request.uri().path(), "version": asset_ver });',
            '    if request.header("x-inertia") == Some("true") {',
            '        return Ok(Json(page).into_response().with_header("x-inertia", "true").with_header("vary", "X-Inertia"));',
            "    }",
            r'''    let escaped_page = serde_json::to_string(&page).unwrap_or_else(|_| "{}".to_string()).replace("'", "&#39;");''',
            '    let body = format!("<!doctype html><html><body><div id=\\"app\\" data-page=\'{escaped_page}\'></div></body></html>");',
            '    Ok(body.into_response().with_header("content-type", "text/html; charset=utf-8"))',
            "}",
            "",
        ]

    body_lines: list[str] = []
    if has_csrf_cookie:
        body_lines.extend([
            '    route.get("/sanctum/csrf-cookie", async |request: Request| {',
            "        let tok = if let Ok(sess) = request.session() {",
            "            let _ = sess.regenerate_token();",
            "            let st = sess.token();",
            '            if st.trim().is_empty() { laravel::str::random(40) } else { st }',
            "        } else {",
            "            laravel::str::random(40)",
            "        };",
            '        let is_https = request.header("x-forwarded-proto").is_some_and(|p| p.eq_ignore_ascii_case("https")) || std::env::var("APP_URL").unwrap_or_default().starts_with("https://");',
            '        let sec = if is_https { "; Secure" } else { "" };',
            f'        StatusCode::NO_CONTENT.into_response().with_header("set-cookie", format!("XSRF-TOKEN={{tok}}; Path={sc_path}{sc_dom_attr}; SameSite={sc_same_rs}{{sec}}"))',
            "    });",
        ])
    if has_storage_compat:
        body_lines.append('    route.get("/storage/{*path}", storage_compat::serve_public);')
        body_lines.append('    route.get("/storage/download/{*path}", storage_compat::download_public);')
        body_lines.append('    route.get("/storage/presign/{*path}", storage_compat::presign_public);')
    need_broadcast_rs_web = bool(has_channels and sanctum_effective)
    if need_broadcast_rs_web:
        need_web_bearer = True
        auth_web_imports.append("use crate::broadcasting::generated as broadcasting_gen;")
        body_lines.extend([
            "    route.middleware(require_sanctum_bearer).group(|route| {",
            '        route.post("/broadcasting/auth", broadcasting_gen::authorize_http);',
            "    });",
        ])
    for rd in redirects:
        if int(rd["status"]) == 301:
            body_lines.append(f'    route.permanent_redirect({_go_escape(rd["from"])}, {_go_escape(rd["to"])});')
        else:
            body_lines.append(f'    route.redirect({_go_escape(rd["from"])}, {_go_escape(rd["to"])});')

    def _rs_reg_route(uri_lit: str, wc_meta: dict[str, Any], handler_expr: str) -> str:
        c_methods = [m.upper() for m in (wc_meta.get("methods") or [wc_meta.get("method") or "GET"]) if str(m).strip()]
        if wc_meta.get("method") == "ANY" or "ANY" in c_methods:
            return f"    route.any({uri_lit}, {handler_expr});"
        if len(c_methods) > 1:
            m_arr = ", ".join(f"Method::{m}" for m in c_methods if m in ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD")) or "Method::GET"
            return f"    route.on(&[{m_arr}], {uri_lit}, {handler_expr});"
        single_m = c_methods[0] if c_methods else str(wc_meta.get("method") or "GET").upper()
        m_rs = {"GET": "get", "POST": "post", "PUT": "put", "PATCH": "patch", "DELETE": "delete"}.get(single_m, "get")
        return f"    route.{m_rs}({uri_lit}, {handler_expr});"

    for wc in web_custom:
        u = "/" + wc["uri"].strip("/")
        wc_lines: list[str] = []
        if wc.get("inertia"):
            comp = str(wc["inertia"])
            handler_rs = f"async |request: Request| render_inertia_or_shell(request, {_go_escape(comp)}).await"
            wc_lines.append(_rs_reg_route(_go_escape(u), wc, handler_rs))
        elif wc.get("view"):
            comp = str(wc["view"]).replace('"', "&quot;").replace("'", "&#39;")
            handler_rs = f'async || "<!doctype html><html><body data-view=\\"{comp}\\"></body></html>".into_response().with_header("content-type", "text/html; charset=utf-8")'
            wc_lines.append(_rs_reg_route(_go_escape(u), wc, handler_rs))
        else:
            fn_c = re.sub(r"[^a-z0-9_]+", "_", f"custom_{wc['method'].lower()}_{wc['uri'].strip('/')}").strip("_")
            wc_lines.append(_rs_reg_route(_go_escape(u), wc, f"custom::{fn_c}"))
        if sanctum_effective and (wc.get("auth") or wc.get("verified") or wc.get("rbac_rules")):
            need_web_bearer = True
            inner_block = ["    " + ln for ln in wc_lines]
            if has_rbac and wc.get("rbac_rules"):
                fn_w = _rust_authz_fn_name(tuple(wc["rbac_rules"]))
                if fn_w not in web_rbac_fns:
                    web_rbac_fns.append(fn_w)
                inner_block = [f"        route.middleware({fn_w}).group(|route| {{", *["    " + l for l in inner_block], "        });"]
            if wc.get("verified"):
                need_web_ver = True
                inner_block = ["        route.middleware(require_verified_email).group(|route| {", *["    " + l for l in inner_block], "        });"]
            body_lines.append("    route.middleware(require_sanctum_bearer).group(|route| {")
            body_lines.extend(inner_block)
            body_lines.append("    });")
        else:
            body_lines.extend(wc_lines)
    if fallbacks:
        body_lines.append("    route.fallback(async || laravel::abort(404));")

    if need_web_bearer and need_web_ver:
        auth_web_imports.append("use crate::http::middleware::sanctum::{require_sanctum_bearer, require_verified_email};")
    elif need_web_bearer:
        auth_web_imports.append("use crate::http::middleware::sanctum::require_sanctum_bearer;")
    if web_rbac_fns:
        auth_web_imports.append(f"use crate::http::middleware::rbac::{{{', '.join(web_rbac_fns)}}};")

    has_root_override = any(
        (wc.get("uri") or "").strip("/") == "" and wc.get("method", "GET") == "GET" for wc in web_custom
    ) or any((rd.get("from") or "").strip("/") == "" for rd in redirects)

    base_web_imports = [
        "use laravel::prelude::*;",
        *(["use laravel::db;"] if has_inertia_auth_rs else []),
        *(["use laravel::http::Method;"] if uses_method_rs else []),
        *(["use laravel::http::Request;"] if needs_req_rs else []),
        *(["use serde::Serialize;"] if has_inertia_auth_rs else []),
        *(["use serde_json::json;"] if has_inertia_rs else []),
        *(["use crate::http::handlers::custom;"] if has_stub_refs else []),
        *(["use crate::http::handlers::storage_compat;"] if has_storage_compat else []),
        *auth_web_imports,
    ]

    existing_web_path = existing_root / "src" / "routes" / "web.rs" if existing_root is not None else None
    if existing_web_path is not None and existing_web_path.is_file() and not has_root_override:
        existing_web = existing_web_path.read_text(encoding="utf-8")
        missing_lines = [ln for ln in body_lines if ln.strip() not in existing_web]
        if missing_lines and re.search(r"pub\s+fn\s+routes\s*\(", existing_web):
            patched_web = existing_web
            needed_imps_dyn = [
                *(["use laravel::db;"] if has_inertia_auth_rs and "laravel::db" not in existing_web else []),
                *(["use laravel::http::Method;"] if uses_method_rs and "http::Method" not in existing_web else []),
                *(["use laravel::http::Request;"] if needs_req_rs and "Request" not in existing_web else []),
                *(["use serde::Serialize;"] if has_inertia_auth_rs and "serde::Serialize" not in existing_web else []),
                *(["use serde_json::json;"] if has_inertia_rs and "serde_json::json" not in existing_web else []),
                *(["use crate::http::handlers::custom;"] if has_stub_refs and "handlers::custom" not in existing_web else []),
                *(["use crate::http::handlers::storage_compat;"] if has_storage_compat and "handlers::storage_compat" not in existing_web else []),
                *[ai for ai in auth_web_imports if ai not in existing_web],
            ]
            if "laravel::prelude::*" not in existing_web:
                needed_imps_dyn.insert(0, "use laravel::prelude::*;")
            if needed_imps_dyn:
                patched_web = "\n".join(needed_imps_dyn) + "\n" + patched_web
            helper_prefix = (
                "\n".join(inertia_helpers_rs) + "\n"
                if (has_inertia_rs and "fn render_inertia_or_shell" not in patched_web)
                else ""
            )
            patched_web = re.sub(
                r"(pub\s+fn\s+routes\s*\([^)]*\)\s*\{\s*\n?)",
                lambda m: helper_prefix + m.group(1) + "\n".join(missing_lines) + "\n",
                patched_web,
                count=1,
            )
            _write("src/routes/web.rs", patched_web)
        elif not re.search(r"pub\s+fn\s+routes\s*\(", existing_web):
            lines = [
                *base_web_imports,
                "",
                *inertia_helpers_rs,
                "pub fn routes(route: &mut Router) {",
                *body_lines,
                "}",
            ]
            _write("src/routes/web.rs", "\n".join(lines) + "\n")
    else:
        lines = [
            *base_web_imports,
            "",
            *inertia_helpers_rs,
            "pub fn routes(route: &mut Router) {",
            *body_lines,
            "}",
        ]
        _write("src/routes/web.rs", "\n".join(lines) + "\n")

    except_items = [str(e).strip().lstrip("/") for e in (csrf_except or []) if str(e).strip().lstrip("/") and str(e).strip() != "*"]
    app_rs_path = existing_root / "src" / "app.rs" if existing_root is not None else None
    if app_rs_path is not None and app_rs_path.is_file():
        app_txt = app_rs_path.read_text(encoding="utf-8")
        if "PreventRequestForgery" not in app_txt:
            lit_arr = ", ".join(_go_escape(e) for e in except_items)
            csrf_builder = (
                f"laravel::http::middleware::PreventRequestForgery::new().except([{lit_arr}])"
                if except_items
                else "laravel::http::middleware::PreventRequestForgery::new()"
            )
            if ".with_middleware(" in app_txt:
                patched_app = re.sub(
                    r"(\.with_middleware\s*\(\s*\|([^,]+),\s*[^|]+\|\s*\{\s*\n?)",
                    lambda m: (
                        m.group(1)
                        + f"        {m.group(2).strip()}.replace({csrf_builder});\n"
                    ),
                    app_txt,
                    count=1,
                )
            else:
                patched_app = re.sub(
                    r"((?:laravel::foundation::)?Application::configure\s*\(\s*\))",
                    lambda m: (
                        m.group(1)
                        + f"\n        .with_middleware(|middleware, _| {{\n            middleware.replace({csrf_builder});\n        }})"
                    ),
                    app_txt,
                    count=1,
                )
            if patched_app != app_txt:
                _write("src/app.rs", patched_app)


def _ensure_rust_pub_mod(_write, existing_root: Path, rel_mod_rs: str, child_mod: str) -> None:
    p = existing_root / rel_mod_rs
    cur = p.read_text(encoding="utf-8") if p.is_file() else ""
    if not re.search(rf"\b(?:pub\s+)?mod\s+{re.escape(child_mod)}\s*;", cur):
        updated = (cur.rstrip() + f"\npub mod {child_mod};\n").lstrip("\n")
        _write(rel_mod_rs, updated)


def _extract_runtime_capabilities(inventory: dict[str, Any]) -> dict[str, Any]:
    """Extract M88/M89 RBAC, throttle, Sanctum CSRF cookie, and public/download storage needs."""
    roles_perm = inventory.get("roles_permissions") or {}
    route_mws = [
        str(mw).strip()
        for rt in (inventory.get("routes") or [])
        if isinstance(rt, dict)
        for mw in (rt.get("middleware") or [])
    ]
    route_authz = [
        mw for mw in route_mws if mw.lower().startswith(("can:", "role:", "permission:", "role_or_permission:"))
    ]
    has_rbac = bool(
        route_authz
        or roles_perm.get("route_authorization_middleware")
        or roles_perm.get("gates")
        or roles_perm.get("role_permission_files")
    )
    throttles = [mw for mw in route_mws if mw.lower().startswith("throttle:")]
    default_limit = 60
    default_window_secs = 60
    for th in throttles:
        m = re.match(r"throttle:\s*(\d+)\s*(?:,\s*(\d+))?", th, re.IGNORECASE)
        if m:
            default_limit = max(1, int(m.group(1)))
            if m.group(2):
                default_window_secs = max(1, int(m.group(2)) * 60)
            break
    has_throttle = bool((inventory.get("rate_limiters") or []) or throttles)
    cfg_pol = inventory.get("config_policies") or {}
    has_csrf_cookie = bool(cfg_pol.get("sanctum_stateful_configured") or cfg_pol.get("cors_supports_credentials"))
    has_downloads = any(
        isinstance(c, dict) and c.get("has_downloads")
        for c in (inventory.get("controller_actions") or {}).values()
    )
    signed_urls = ((inventory.get("data_compatibility") or {}).get("auth_tokens") or {}).get("signed_url_files") or []
    storage_disks = [str(d) for d in (inventory.get("storage_disks") or [])]
    has_storage_compat = bool("public" in storage_disks or has_downloads or signed_urls)
    return {
        "has_rbac": has_rbac,
        "has_throttle": has_throttle,
        "default_limit": default_limit,
        "default_window_secs": default_window_secs,
        "has_csrf_cookie": has_csrf_cookie,
        "has_storage_compat": has_storage_compat,
    }


def _rbac_go_source(
    eff_tables: dict[str, Any],
    *,
    user_morph: str = "App\\\\Models\\\\User",
    mod_name: str = "",
    has_policies: bool = False,
    has_gate_before: bool = False,
    auth_spec: dict[str, Any] | None = None,
) -> str:
    """Generate Go RBAC middleware supporting Bearer tokens and StartSession cookies, Spatie roles/permissions, custom auth tables, and policy gates."""
    spec = auth_spec or {
        "auth_table": "users",
        "pk_col": _users_pk_col(eff_tables),
        "user_morph": user_morph,
    }
    auth_table = str(spec.get("auth_table") or "users")
    u_pk_col = str(spec.get("pk_col") or "id")
    eff_morph = str(spec.get("user_morph") or user_morph)
    has_spatie = "roles" in eff_tables and "model_has_roles" in eff_tables
    has_spatie_role_perms = has_spatie and "permissions" in eff_tables and "role_has_permissions" in eff_tables
    has_spatie_model_perms = "permissions" in eff_tables and "model_has_permissions" in eff_tables
    has_user_role = "role" in ((eff_tables.get(auth_table) or {}).get("columns") or {})
    has_rbac_db = has_spatie or has_user_role or has_spatie_role_perms or has_spatie_model_perms
    role_fetch_block: list[str] = []
    perm_fetch_block: list[str] = []
    if has_spatie:
        role_fetch_block = [
            "\t\t\troleRows, rerr := db.Select[rbacNameRow](",
            "\t\t\t\tr,",
            '\t\t\t\t"SELECT r.name FROM roles r INNER JOIN model_has_roles mhr ON mhr.role_id = r.id WHERE mhr.model_id = ? AND (mhr.model_type = ? OR mhr.model_type = ?)",',
            f'\t\t\t\tactorID, actorType, "{eff_morph}",',
            "\t\t\t)",
            "\t\t\tif rerr == nil {",
            "\t\t\t\tfor _, rr := range roleRows {",
            "\t\t\t\t\trolesGranted = append(rolesGranted, strings.TrimSpace(rr.Name))",
            "\t\t\t\t}",
            "\t\t\t}",
        ]
    elif has_user_role:
        role_fetch_block = [
            f'\t\t\tif ur, uerr := db.SelectOne[rbacNameRow](r, "SELECT role AS name FROM {auth_table} WHERE {u_pk_col} = ?", actorID); uerr == nil && strings.TrimSpace(ur.Name) != "" {{',
            "\t\t\t\trolesGranted = append(rolesGranted, strings.TrimSpace(ur.Name))",
            "\t\t\t}",
        ]

    if has_spatie_role_perms and has_spatie_model_perms:
        perm_fetch_block = [
            "\t\t\tpermRows, perr := db.Select[rbacNameRow](",
            "\t\t\t\tr,",
            '\t\t\t\t"SELECT p.name FROM permissions p INNER JOIN role_has_permissions rhp ON rhp.permission_id = p.id INNER JOIN model_has_roles mhr ON mhr.role_id = rhp.role_id WHERE mhr.model_id = ? AND (mhr.model_type = ? OR mhr.model_type = ?) UNION SELECT p2.name FROM permissions p2 INNER JOIN model_has_permissions mhp ON mhp.permission_id = p2.id WHERE mhp.model_id = ? AND (mhp.model_type = ? OR mhp.model_type = ?)",',
            f'\t\t\t\tactorID, actorType, "{eff_morph}", actorID, actorType, "{eff_morph}",',
            "\t\t\t)",
            "\t\t\tif perr == nil {",
            "\t\t\t\tfor _, pr := range permRows { permsGranted = append(permsGranted, strings.TrimSpace(pr.Name)) }",
            "\t\t\t}",
        ]
    elif has_spatie_role_perms:
        perm_fetch_block = [
            "\t\t\tpermRows, perr := db.Select[rbacNameRow](",
            "\t\t\t\tr,",
            '\t\t\t\t"SELECT p.name FROM permissions p INNER JOIN role_has_permissions rhp ON rhp.permission_id = p.id INNER JOIN model_has_roles mhr ON mhr.role_id = rhp.role_id WHERE mhr.model_id = ? AND (mhr.model_type = ? OR mhr.model_type = ?)",',
            f'\t\t\t\tactorID, actorType, "{eff_morph}",',
            "\t\t\t)",
            "\t\t\tif perr == nil {",
            "\t\t\t\tfor _, pr := range permRows { permsGranted = append(permsGranted, strings.TrimSpace(pr.Name)) }",
            "\t\t\t}",
        ]
    elif has_spatie_model_perms:
        perm_fetch_block = [
            "\t\t\tpermRows, perr := db.Select[rbacNameRow](",
            "\t\t\t\tr,",
            '\t\t\t\t"SELECT p.name FROM permissions p INNER JOIN model_has_permissions mhp ON mhp.permission_id = p.id WHERE mhp.model_id = ? AND (mhp.model_type = ? OR mhp.model_type = ?)",',
            f'\t\t\t\tactorID, actorType, "{eff_morph}",',
            "\t\t\t)",
            "\t\t\tif perr == nil {",
            "\t\t\t\tfor _, pr := range permRows { permsGranted = append(permsGranted, strings.TrimSpace(pr.Name)) }",
            "\t\t\t}",
        ]

    pol_imp = [f'\t"{mod_name}/policies"'] if (has_policies and mod_name) else []
    pol_check = (
        "\t\t\t\t\tcase \"can\":\n"
        "\t\t\t\t\t\tabilityName, _, _ := strings.Cut(a, \",\")\n"
        "\t\t\t\t\t\tabilityName = strings.TrimSpace(abilityName)\n"
        "\t\t\t\t\t\tif superAdmin || slices.Contains(permsGranted, abilityName) || policies.EvaluateGate(r.Context(), actorID, abilityName, nil) {\n"
        "\t\t\t\t\t\t\tmatched = true\n"
        "\t\t\t\t\t\t}"
        if (has_policies and mod_name)
        else "\t\t\t\t\tcase \"can\":\n"
        "\t\t\t\t\t\tabilityName, _, _ := strings.Cut(a, \",\")\n"
        "\t\t\t\t\t\tabilityName = strings.TrimSpace(abilityName)\n"
        "\t\t\t\t\t\tif superAdmin || slices.Contains(permsGranted, abilityName) {\n"
        "\t\t\t\t\t\t\tmatched = true\n"
        "\t\t\t\t\t\t}"
    )

    lines = [
        "package middleware",
        "",
        "import (",
        '\t"slices"',
        '\t"strings"',
        "",
        *pol_imp,
        *(['\t"go.laravel.com/db"'] if has_rbac_db else []),
        '\t"go.laravel.com/web"',
        ")",
        "",
        *(
            [
                "type rbacNameRow struct {",
                '\tName string `db:"name"`',
                "}",
                "",
            ]
            if has_rbac_db
            else []
        ),
        "func splitRbacExpr(expr string) (string, []string) {",
        '\tkind := "role_or_permission"',
        "\tclean := expr",
        '\tfor _, spec := range []struct{ pref, kind string }{',
        '\t\t{"role_or_permission:", "role_or_permission"},',
        '\t\t{"permission:", "permission"},',
        '\t\t{"role:", "role"},',
        '\t\t{"abilities:", "ability"},',
        '\t\t{"ability:", "ability"},',
        '\t\t{"can:", "can"},',
        "\t} {",
        "\t\tif strings.HasPrefix(clean, spec.pref) {",
        "\t\t\tkind = spec.kind",
        "\t\t\tclean = strings.TrimPrefix(clean, spec.pref)",
        "\t\t\tbreak",
        "\t\t}",
        "\t}",
        '\tparts := strings.Split(clean, "|")',
        "\tout := make([]string, 0, len(parts))",
        "\tfor _, p := range parts {",
        "\t\tp = strings.TrimSpace(p)",
        '\t\tif p != "" {',
        "\t\t\tout = append(out, p)",
        "\t\t}",
        "\t}",
        "\treturn kind, out",
        "}",
        "",
        "// RequireRoleOrPermission enforces Laravel gate/role/permission middleware for Bearer tokens and session cookies.",
        "func RequireRoleOrPermission(required ...string) web.Middleware {",
        "\treturn web.MiddlewareFunc(func(r *web.Request, next web.Next) *web.Response {",
        "\t\tactorID, actorType, abilities, ok := ResolveAuthActor(r)",
        "\t\tif !ok {",
        '\t\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
        "\t\t}",
        "\t\t_ = actorID",
        "\t\t_ = actorType",
        "\t\t_ = abilities",
        "\t\tif len(required) > 0 {",
        "\t\t\tvar rolesGranted []string",
        "\t\t\tvar permsGranted []string",
        *role_fetch_block,
        *perm_fetch_block,
        f"\t\t\tsuperAdmin := { 'true' if has_gate_before else 'false' } && (slices.Contains(rolesGranted, \"super-admin\") || slices.Contains(rolesGranted, \"Super Admin\"))",
        "\t\t\tfor _, reqExpr := range required {",
        "\t\t\t\tkind, alts := splitRbacExpr(reqExpr)",
        "\t\t\t\tmatched := false",
        "\t\t\t\tfor _, a := range alts {",
        "\t\t\t\t\tswitch kind {",
        '\t\t\t\t\tcase "ability":',
        '\t\t\t\t\t\tif slices.Contains(abilities, "*") || slices.Contains(abilities, a) { matched = true }',
        '\t\t\t\t\tcase "role":',
        "\t\t\t\t\t\tif superAdmin || slices.Contains(rolesGranted, a) { matched = true }",
        '\t\t\t\t\tcase "permission":',
        "\t\t\t\t\t\tif superAdmin || slices.Contains(permsGranted, a) { matched = true }",
        pol_check,
        "\t\t\t\t\tdefault:",
        "\t\t\t\t\t\tif superAdmin || slices.Contains(rolesGranted, a) || slices.Contains(permsGranted, a) { matched = true }",
        "\t\t\t\t\t}",
        "\t\t\t\t\tif matched { break }",
        "\t\t\t\t}",
        "\t\t\t\tif !matched {",
        '\t\t\t\t\treturn web.JSON(map[string]string{"message": "This action is unauthorized."}).WithStatus(403)',
        "\t\t\t\t}",
        "\t\t\t}",
        "\t\t}",
        "\t\treturn next(r)",
        "\t})",
        "}",
    ]
    return "\n".join(lines) + "\n"


def _throttle_go_source(
    default_limit: int,
    default_window_secs: int,
    *,
    has_sanctum: bool = False,
    named_limiters: list[dict[str, Any]] | None = None,
) -> str:
    """Generate Go rate-limiting middleware with Redis distributed limiter support, X-RateLimit-Reset, and safe IP/auth keying."""
    named_entries: list[str] = []
    for rl in named_limiters or []:
        if not isinstance(rl, dict):
            continue
        r_name = str(rl.get("name") or "").strip()
        if not r_name:
            continue
        r_lim = max(1, int(rl.get("max_attempts") or rl.get("limit") or default_limit))
        r_win = max(1, int(rl.get("decay_seconds") or default_window_secs))
        named_entries.append(f'\t{_go_escape(r_name)}: {{maxAttempts: {r_lim}, decaySeconds: {r_win}}},')
    uid_key_lines = (
        [
            '\t\tif uid, ok := SanctumUserID(r); ok {',
            '\t\t\tkey = fmt.Sprintf("user:%v", uid)',
            "\t\t} else {",
            '\t\t\tkey = "ip:" + clientIP',
            "\t\t}",
        ]
        if has_sanctum
        else ['\t\tkey = "ip:" + clientIP']
    )
    fmt_imp = ['\t"fmt"'] if has_sanctum else []
    lines = [
        "package middleware",
        "",
        "import (",
        *fmt_imp,
        '\t"os"',
        '\t"strconv"',
        '\t"strings"',
        '\t"sync"',
        '\t"time"',
        "",
        '\t"go.laravel.com/rate"',
        '\t"go.laravel.com/web"',
        ")",
        "",
        "type throttleBucket struct {",
        "\tcount   int64",
        "\tresetAt time.Time",
        "}",
        "",
        "type namedLimiterSpec struct {",
        "\tmaxAttempts  int64",
        "\tdecaySeconds int64",
        "}",
        "",
        "var namedLimiters = map[string]namedLimiterSpec{",
        *named_entries,
        "}",
        "",
        "func ThrottleNamed(name string, fallbackLimit int64, fallbackWindowSecs int64) web.Middleware {",
        "\tif spec, ok := namedLimiters[strings.TrimSpace(name)]; ok {",
        "\t\treturn Throttle(spec.maxAttempts, spec.decaySeconds)",
        "\t}",
        "\treturn Throttle(fallbackLimit, fallbackWindowSecs)",
        "}",
        "",
        "func Throttle(maxAttempts int64, decaySeconds int64) web.Middleware {",
        "\tvar mu sync.Mutex",
        "\tbuckets := map[string]*throttleBucket{}",
        f"\tif maxAttempts <= 0 {{ maxAttempts = {max(1, int(default_limit))} }}",
        f"\tif decaySeconds <= 0 {{ decaySeconds = {max(1, int(default_window_secs))} }}",
        "\treturn web.MiddlewareFunc(func(r *web.Request, next web.Next) *web.Response {",
        "\t\tlimit := maxAttempts",
        '\t\tif rawMax := strings.TrimSpace(os.Getenv("RATE_LIMIT_MAX")); rawMax != "" {',
        "\t\t\tif parsed, err := strconv.ParseInt(rawMax, 10, 64); err == nil && parsed > 0 {",
        "\t\t\t\tlimit = parsed",
        "\t\t\t}",
        "\t\t}",
        "\t\tclientIP := strings.TrimSpace(r.IP())",
        '\t\tif strings.TrimSpace(os.Getenv("TRUSTED_PROXIES")) != "" {',
        '\t\t\tif fwd := strings.TrimSpace(strings.Split(r.Header.Get("X-Forwarded-For"), ",")[0]); fwd != "" {',
        "\t\t\t\tclientIP = fwd",
        "\t\t\t}",
        "\t\t}",
        '\t\tif clientIP == "" {',
        "\t\t\tclientIP = strings.TrimSpace(r.RemoteAddr)",
        "\t\t}",
        '\t\tif clientIP == "" {',
        '\t\t\tclientIP = "unknown"',
        "\t\t}",
        "\t\tvar key string",
        *uid_key_lines,
        '\t\tif strings.TrimSpace(os.Getenv("REDIS_HOST")) != "" || strings.TrimSpace(os.Getenv("REDIS_URL")) != "" {',
        "\t\t\tquota, rerr := rate.Attempt(r, \"throttle:\"+key, rate.Per(int(limit), time.Duration(decaySeconds)*time.Second))",
        "\t\t\tif rerr == nil {",
        "\t\t\t\tresetEpoch := time.Now().Add(time.Duration(decaySeconds) * time.Second).Unix()",
        '\t\t\t\treturn next(r).WithHeader("X-RateLimit-Limit", strconv.FormatInt(limit, 10)).WithHeader("X-RateLimit-Remaining", strconv.FormatInt(int64(quota.Remaining), 10)).WithHeader("X-RateLimit-Reset", strconv.FormatInt(resetEpoch, 10))',
        "\t\t\t}",
        '\t\t\treturn web.JSON(map[string]string{"message": "Too Many Attempts."}).WithStatus(429).WithHeader("Retry-After", strconv.FormatInt(decaySeconds, 10)).WithHeader("X-RateLimit-Limit", strconv.FormatInt(limit, 10)).WithHeader("X-RateLimit-Remaining", "0").WithHeader("X-RateLimit-Reset", strconv.FormatInt(time.Now().Add(time.Duration(decaySeconds)*time.Second).Unix(), 10))',
        "\t\t}",
        "\t\tnow := time.Now()",
        "\t\tmu.Lock()",
        "\t\tif len(buckets) > 4096 {",
        "\t\t\tfor bk, bv := range buckets {",
        "\t\t\t\tif now.After(bv.resetAt) {",
        "\t\t\t\t\tdelete(buckets, bk)",
        "\t\t\t\t}",
        "\t\t\t}",
        "\t\t}",
        "\t\tb, ok := buckets[key]",
        "\t\tif !ok || now.After(b.resetAt) {",
        "\t\t\tb = &throttleBucket{count: 0, resetAt: now.Add(time.Duration(decaySeconds) * time.Second)}",
        "\t\t\tbuckets[key] = b",
        "\t\t}",
        "\t\tb.count++",
        "\t\tcnt := b.count",
        "\t\tresetAt := b.resetAt",
        "\t\tmu.Unlock()",
        "\t\tresetEpoch := strconv.FormatInt(resetAt.Unix(), 10)",
        "\t\tif cnt > limit {",
        "\t\t\tretryAfter := int64(time.Until(resetAt).Seconds()) + 1",
        "\t\t\tif retryAfter < 1 { retryAfter = 1 }",
        '\t\t\treturn web.JSON(map[string]string{"message": "Too Many Attempts."}).WithStatus(429).WithHeader("Retry-After", strconv.FormatInt(retryAfter, 10)).WithHeader("X-RateLimit-Limit", strconv.FormatInt(limit, 10)).WithHeader("X-RateLimit-Remaining", "0").WithHeader("X-RateLimit-Reset", resetEpoch)',
        "\t\t}",
        "\t\tremaining := limit - cnt",
        "\t\tif remaining < 0 { remaining = 0 }",
        '\t\treturn next(r).WithHeader("X-RateLimit-Limit", strconv.FormatInt(limit, 10)).WithHeader("X-RateLimit-Remaining", strconv.FormatInt(remaining, 10)).WithHeader("X-RateLimit-Reset", resetEpoch)',
        "\t})",
        "}",
    ]
    return "\n".join(lines) + "\n"


def _emit_go_storage_handler(_write) -> None:
    """Emit path-traversal-guarded public storage, signed URL verification, S3 hooks, and nested subdirectory Go handlers."""
    lines = [
        "package storage_compat",
        "",
        "import (",
        '\t"crypto/hmac"',
        '\t"crypto/sha256"',
        '\t"encoding/hex"',
        '\t"fmt"',
        '\t"net/url"',
        '\t"os"',
        '\t"path/filepath"',
        '\t"strconv"',
        '\t"strings"',
        '\t"time"',
        "",
        '\t"go.laravel.com/urls"',
        '\t"go.laravel.com/web"',
        ")",
        "",
        "func publicStorageRoot() string {",
        '\tif root := strings.TrimSpace(os.Getenv("STORAGE_PUBLIC_ROOT")); root != "" {',
        "\t\treturn root",
        "\t}",
        '\treturn filepath.Join("storage", "app", "public")',
        "}",
        "",
        "func resolveSafePath(rel string) (string, string, bool) {",
        "\traw := strings.ReplaceAll(strings.TrimSpace(rel), \"\\\\\", \"/\")",
        "\tvar segs []string",
        '\tfor _, part := range strings.Split(raw, "/") {',
        '\t\tif part == "" || part == "." {',
        "\t\t\tcontinue",
        "\t\t}",
        '\t\tif part == ".." {',
        '\t\t\treturn "", "", false',
        "\t\t}",
        "\t\tsegs = append(segs, part)",
        "\t}",
        "\tif len(segs) == 0 {",
        '\t\treturn "", "", false',
        "\t}",
        '\tslashRel := strings.Join(segs, "/")',
        "\troot, err := filepath.Abs(publicStorageRoot())",
        "\tif err != nil {",
        '\t\treturn "", "", false',
        "\t}",
        "\tevalRoot, err := filepath.EvalSymlinks(root)",
        "\tif err != nil {",
        "\t\tevalRoot = root",
        "\t}",
        "\tfull := filepath.Join(root, filepath.FromSlash(slashRel))",
        "\trealFull, err := filepath.EvalSymlinks(full)",
        "\tif err != nil {",
        '\t\treturn "", "", false',
        "\t}",
        "\trelCheck, err := filepath.Rel(evalRoot, realFull)",
        '\tif err != nil || relCheck == ".." || strings.HasPrefix(relCheck, ".."+string(filepath.Separator)) {',
        '\t\treturn "", "", false',
        "\t}",
        "\tinfo, err := os.Stat(realFull)",
        "\tif err != nil || info.IsDir() {",
        '\t\treturn "", "", false',
        "\t}",
        "\treturn realFull, slashRel, true",
        "}",
        "",
        "func encodeStoragePath(slashRel string) string {",
        '\tparts := strings.Split(slashRel, "/")',
        "\tout := make([]string, 0, len(parts))",
        "\tfor _, p := range parts {",
        "\t\tout = append(out, url.PathEscape(p))",
        "\t}",
        '\treturn strings.Join(out, "/")',
        "}",
        "",
        "func signFallbackURL(targetPath string, expires int64) string {",
        '\tkey := strings.TrimSpace(os.Getenv("APP_KEY"))',
        '\tif key == "" {',
        '\t\tkey = "storage-presign-dev-key"',
        "\t}",
        '\tmac := hmac.New(sha256.New, []byte(key))',
        '\t_, _ = mac.Write([]byte(fmt.Sprintf("%s?expires=%d", targetPath, expires)))',
        "\tsig := hex.EncodeToString(mac.Sum(nil))",
        '\treturn targetPath + "?expires=" + strconv.FormatInt(expires, 10) + "&signature=" + sig',
        "}",
        "",
        "func ServePublic(r *web.Request) *web.Response {",
        '\tvis := strings.ToLower(strings.TrimSpace(os.Getenv("FILESYSTEM_VISIBILITY")))',
        '\tif vis == "private" && !r.HasValidSignature() {',
        '\t\treturn web.JSON(map[string]string{"message": "This action is unauthorized."}).WithStatus(403)',
        "\t}",
        '\tfull, _, ok := resolveSafePath(r.PathValue("path"))',
        "\tif !ok {",
        '\t\treturn web.JSON(map[string]string{"message": "Not Found."}).WithStatus(404)',
        "\t}",
        "\treturn web.File(full)",
        "}",
        "",
        "func DownloadPublic(r *web.Request) *web.Response {",
        "\tif !r.HasValidSignature() {",
        '\t\treturn web.JSON(map[string]string{"message": "Invalid signature."}).WithStatus(403)',
        "\t}",
        '\tfull, _, ok := resolveSafePath(r.PathValue("path"))',
        "\tif !ok {",
        '\t\treturn web.JSON(map[string]string{"message": "Not Found."}).WithStatus(404)',
        "\t}",
        "\treturn web.Download(full, filepath.Base(full))",
        "}",
        "",
        "func PresignPublic(r *web.Request) *web.Response {",
        '\tfull, slashRel, ok := resolveSafePath(r.PathValue("path"))',
        "\tif !ok {",
        '\t\treturn web.JSON(map[string]string{"message": "Not Found."}).WithStatus(404)',
        "\t}",
        "\t_ = full",
        "\tencodedRel := encodeStoragePath(slashRel)",
        '\tdriver := strings.TrimSpace(os.Getenv("FILESYSTEM_DISK"))',
        '\tif driver == "" {',
        '\t\tdriver = "public"',
        "\t}",
        '\tvis := strings.TrimSpace(os.Getenv("FILESYSTEM_VISIBILITY"))',
        '\tif vis == "" {',
        '\t\tvis = "public"',
        "\t}",
        "\texpires := time.Now().UTC().Add(15 * time.Minute).Unix()",
        '\tdownloadPath := "/storage/download/" + encodedRel',
        '\tif strings.EqualFold(driver, "s3") {',
        '\t\tif s3Base := strings.TrimRight(strings.TrimSpace(os.Getenv("AWS_URL")), "/"); s3Base != "" {',
        '\t\t\tpresigned := signFallbackURL(s3Base+"/"+encodedRel, expires)',
        '\t\t\treturn web.JSON(map[string]any{"url": presigned, "expires": expires, "driver": driver, "visibility": vis})',
        "\t\t}",
        "\t}",
        "\tu, err := urls.TemporarySignedURL(r, downloadPath, 15*time.Minute, nil)",
        "\tif err != nil || strings.TrimSpace(u) == \"\" {",
        "\t\tu = signFallbackURL(downloadPath, expires)",
        "\t}",
        '\treturn web.JSON(map[string]any{"url": u, "expires": expires, "driver": driver, "visibility": vis})',
        "}",
    ]
    _write("handlers/storage_compat/storage_compat.go", "\n".join(lines) + "\n")


def _rust_authz_fn_name(rules_t: tuple[str, ...]) -> str:
    joined = "_".join(rules_t)
    slug = re.sub(r"[^a-z0-9]+", "_", joined.lower()).strip("_") or "default"
    return f"require_rbac_{slug[:48]}"


def _rbac_rust_source(
    eff_tables: dict[str, Any],
    rule_groups: list[tuple[str, ...]],
    *,
    user_morph: str = "App\\\\Models\\\\User",
    has_policies: bool = False,
    has_gate_before: bool = False,
    auth_spec: dict[str, Any] | None = None,
) -> str:
    """Generate Rust RBAC middleware supporting Bearer tokens and StartSession cookies, Spatie roles/permissions, custom auth tables, and policy gates."""
    spec = auth_spec or {
        "auth_table": "users",
        "pk_col": _users_pk_col(eff_tables),
        "rs_uid_t": _users_pk_spec(eff_tables)[2],
        "user_morph": user_morph,
    }
    auth_table = str(spec.get("auth_table") or "users")
    u_pk_col = str(spec.get("pk_col") or "id")
    rs_uid_t = str(spec.get("rs_uid_t") or "i64")
    eff_morph = str(spec.get("user_morph") or user_morph)
    has_spatie = "roles" in eff_tables and "model_has_roles" in eff_tables
    has_spatie_perms = has_spatie and "permissions" in eff_tables and "role_has_permissions" in eff_tables
    has_spatie_model_perms = "permissions" in eff_tables and "model_has_permissions" in eff_tables
    has_user_role = "role" in ((eff_tables.get(auth_table) or {}).get("columns") or {})
    has_rbac_db = has_spatie or has_user_role or has_spatie_perms or has_spatie_model_perms
    role_fetch: list[str] = [
        "        let uid = actor.tokenable_id;",
        "        let mtype = &actor.tokenable_type;",
        f'        let morph_alias = "{eff_morph}";',
    ]
    if has_spatie:
        role_fetch.extend([
            '        let role_rows: Vec<(String,)> = db::query!("SELECT r.name FROM roles r INNER JOIN model_has_roles mhr ON mhr.role_id = r.id WHERE mhr.model_id = {uid} AND (mhr.model_type = {mtype} OR mhr.model_type = {morph_alias})").select_all_as().await?;',
            "        for (r_name,) in role_rows { roles_granted.push(r_name.trim().to_string()); }",
        ])
    elif has_user_role:
        role_fetch.extend([
            "        let _ = (mtype, morph_alias);",
            f'        let u_role: Option<String> = db::query!("SELECT role FROM {auth_table} WHERE {u_pk_col} = {{uid}} LIMIT 1").scalar().await?;',
            "        if let Some(rn) = u_role.filter(|s| !s.trim().is_empty()) { roles_granted.push(rn.trim().to_string()); }",
        ])
    roles_mut = "mut " if (has_spatie or has_user_role) else ""
    perms_mut = "mut " if (has_spatie_perms or has_spatie_model_perms) else ""
    if not has_rbac_db:
        role_fetch = [
            f'        let _ = (&actor.tokenable_id, &actor.tokenable_type, "{eff_morph}");',
        ]
    else:
        if (has_spatie_perms or has_spatie_model_perms) and not (has_spatie or has_user_role):
            role_fetch = [
                "        let uid = actor.tokenable_id;",
                "        let mtype = &actor.tokenable_type;",
                f'        let morph_alias = "{eff_morph}";',
            ]

    if has_spatie_perms:
        role_fetch.extend([
            '        let perm_rows: Vec<(String,)> = db::query!("SELECT p.name FROM permissions p INNER JOIN role_has_permissions rhp ON rhp.permission_id = p.id INNER JOIN model_has_roles mhr ON mhr.role_id = rhp.role_id WHERE mhr.model_id = {uid} AND (mhr.model_type = {mtype} OR mhr.model_type = {morph_alias})").select_all_as().await?;',
            "        for (p_name,) in perm_rows { perms_granted.push(p_name.trim().to_string()); }",
        ])
    if has_spatie_model_perms:
        role_fetch.extend([
            '        let direct_perms: Vec<(String,)> = db::query!("SELECT p.name FROM permissions p INNER JOIN model_has_permissions mhp ON mhp.permission_id = p.id WHERE mhp.model_id = {uid} AND (mhp.model_type = {mtype} OR mhp.model_type = {morph_alias})").select_all_as().await?;',
            "        for (dp_name,) in direct_perms { perms_granted.push(dp_name.trim().to_string()); }",
        ])

    wrapper_blocks: list[str] = []
    seen_fns: set[str] = set()
    for grp in rule_groups:
        fn_name = _rust_authz_fn_name(grp)
        if fn_name in seen_fns:
            continue
        seen_fns.add(fn_name)
        req_lit = ", ".join(_go_escape(r) for r in grp)
        wrapper_blocks.extend([
            "#[middleware]",
            f"pub async fn {fn_name}(request: Request, next: Next) -> laravel::Result<Response> {{",
            f"    if let Some(err_resp) = check_rbac(&request, &[{req_lit}]).await? {{",
            "        return Ok(err_resp);",
            "    }",
            "    Ok(next.run(request).await)",
            "}",
            "",
        ])
    if not wrapper_blocks:
        wrapper_blocks = [
            "#[middleware]",
            "pub async fn require_rbac_default(request: Request, next: Next) -> laravel::Result<Response> {",
            "    if let Some(err_resp) = check_rbac(&request, &[]).await? {",
            "        return Ok(err_resp);",
            "    }",
            "    Ok(next.run(request).await)",
            "}",
            "",
        ]

    can_arm = (
        '                "can" => {\n'
        '                    let ab_name = a.split(\',\').next().map(str::trim).unwrap_or("");\n'
        '                    let uid_s = actor.tokenable_id.to_string();\n'
        '                    super_admin || perms_granted.iter().any(|p| p == ab_name) || crate::policies::generated::evaluate_gate(&uid_s, ab_name, None)\n'
        '                }'
        if has_policies
        else '                "can" => {\n'
        '                    let ab_name = a.split(\',\').next().map(str::trim).unwrap_or("");\n'
        '                    super_admin || perms_granted.iter().any(|p| p == ab_name)\n'
        '                }'
    )

    lines = [
        *(["use laravel::db;"] if has_rbac_db else []),
        "use laravel::http::{Next, Request, Response, middleware};",
        "use laravel::prelude::*;",
        "",
        "use crate::http::middleware::sanctum::{resolve_auth_actor, unauth_response};",
        "",
        "fn split_rbac_expr(expr: &str) -> (&'static str, Vec<&str>) {",
        '    let mut kind = "role_or_permission";',
        "    let mut clean = expr;",
        '    for (pref, k) in [("role_or_permission:", "role_or_permission"), ("permission:", "permission"), ("role:", "role"), ("abilities:", "ability"), ("ability:", "ability"), ("can:", "can")] {',
        "        if let Some(rest) = clean.strip_prefix(pref) { kind = k; clean = rest; break; }",
        "    }",
        "    (kind, clean.split('|').map(str::trim).filter(|s| !s.is_empty()).collect())",
        "}",
        "",
        "fn forbidden_rbac() -> Response {",
        '    (StatusCode::FORBIDDEN, Json(serde_json::json!({ "message": "This action is unauthorized." }))).into_response()',
        "}",
        "",
        "pub async fn check_rbac(request: &Request, required: &[&str]) -> laravel::Result<Option<Response>> {",
        "    let Some(actor) = resolve_auth_actor(request).await? else {",
        "        return Ok(Some(unauth_response()));",
        "    };",
        "    if required.is_empty() {",
        "        return Ok(None);",
        "    }",
        "    let ab_list = &actor.abilities;",
        f"    let {roles_mut}roles_granted: Vec<String> = Vec::new();",
        f"    let {perms_mut}perms_granted: Vec<String> = Vec::new();",
        "    let mut super_admin = false;",
        "    {",
        *role_fetch,
        "    }",
        f"    if { 'true' if has_gate_before else 'false' } && roles_granted.iter().any(|r| r == \"super-admin\" || r == \"Super Admin\") {{ super_admin = true; }}",
        "    let _ = (&actor.tokenable_id, ab_list);",
        "    for req_expr in required {",
        "        let (kind, alts) = split_rbac_expr(req_expr);",
        "        let matched = alts.iter().any(|a| {",
        "            match kind {",
        '                "ability" => ab_list.iter().any(|ab| ab == "*" || ab == a),',
        '                "role" => super_admin || roles_granted.iter().any(|r| r == a),',
        '                "permission" => super_admin || perms_granted.iter().any(|p| p == a),',
        can_arm,
        "                _ => super_admin || roles_granted.iter().any(|r| r == a) || perms_granted.iter().any(|p| p == a),",
        "            }",
        "        });",
        "        if !matched {",
        "            return Ok(Some(forbidden_rbac()));",
        "        }",
        "    }",
        "    Ok(None)",
        "}",
        "",
        *wrapper_blocks,
    ]
    return "\n".join(lines).rstrip() + "\n"


def _throttle_rust_source(default_limit: int, default_window_secs: int) -> str:
    """Generate Rust rate-limiting middleware matching Laravel 429 JSON and X-RateLimit-* / X-RateLimit-Reset headers."""
    lim = max(1, int(default_limit))
    win = max(1, int(default_window_secs))
    lines = [
        "use std::collections::HashMap;",
        "use std::sync::{Mutex, OnceLock};",
        "use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};",
        "",
        "use laravel::http::{Next, Request, Response, middleware};",
        "use laravel::prelude::*;",
        "use serde_json::json;",
        "",
        "static BUCKETS: OnceLock<Mutex<HashMap<String, (u64, Instant)>>> = OnceLock::new();",
        "",
        "#[middleware]",
        "pub async fn throttle_api(request: Request, next: Next) -> Response {",
        f'    let limit: u64 = std::env::var("RATE_LIMIT_MAX").ok().and_then(|s| s.trim().parse::<u64>().ok()).filter(|&n| n > 0).unwrap_or({lim});',
        f"    let decay = Duration::from_secs({win});",
        "    let peer_ip = request.ip().to_string();",
        '    let trusted_proxies = std::env::var("TRUSTED_PROXIES").ok().map(|s| !s.trim().is_empty()).unwrap_or(false);',
        "    let client_key = if trusted_proxies {",
        '        request.header("x-forwarded-for").and_then(|s| s.split(\',\').next()).map(str::trim).filter(|s| !s.is_empty()).map(str::to_string).unwrap_or_else(|| peer_ip.clone())',
        "    } else {",
        "        peer_ip",
        "    };",
        '    let key = format!("ip:{client_key}");',
        "    let now = Instant::now();",
        "    let map = BUCKETS.get_or_init(|| Mutex::new(HashMap::new()));",
        "    let (cnt, reset_at) = {",
        "        let mut guard = map.lock().expect(\"throttle lock poisoned\");",
        "        if guard.len() > 4096 {",
        "            guard.retain(|_, (_, exp)| *exp > now);",
        "        }",
        "        let entry = guard.entry(key).or_insert((0, now + decay));",
        "        if now >= entry.1 {",
        "            *entry = (0, now + decay);",
        "        }",
        "        entry.0 = entry.0.saturating_add(1);",
        "        (entry.0, entry.1)",
        "    };",
        "    let secs_left = reset_at.saturating_duration_since(now).as_secs();",
        "    let reset_epoch = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs().saturating_add(secs_left).to_string();",
        "    if cnt > limit {",
        "        let retry = secs_left.saturating_add(1);",
        '        return (StatusCode::TOO_MANY_REQUESTS, Json(json!({ "message": "Too Many Attempts." })))',
        "            .into_response()",
        '            .with_header("retry-after", retry.to_string())',
        '            .with_header("x-ratelimit-limit", limit.to_string())',
        '            .with_header("x-ratelimit-remaining", "0")',
        '            .with_header("x-ratelimit-reset", reset_epoch);',
        "    }",
        "    let remaining = limit.saturating_sub(cnt);",
        "    next.run(request)",
        "        .await",
        '        .with_header("x-ratelimit-limit", limit.to_string())',
        '        .with_header("x-ratelimit-remaining", remaining.to_string())',
        '        .with_header("x-ratelimit-reset", reset_epoch)',
        "}",
    ]
    return "\n".join(lines) + "\n"


def _emit_rust_storage_handler(_write) -> None:
    """Emit path-traversal-guarded Rust public storage, signed URL verification, S3 hooks, and nested subdirectory handlers."""
    lines = [
        "use std::path::{Component, Path, PathBuf};",
        "",
        "use laravel::http::File;",
        "use laravel::prelude::*;",
        "use serde_json::json;",
        "",
        "fn resolve_safe_path(rel: &str) -> Option<(PathBuf, String)> {",
        "    let trimmed = rel.trim();",
        "    if trimmed.is_empty() { return None; }",
        "    let mut clean_parts = PathBuf::new();",
        "    let mut segs: Vec<String> = Vec::new();",
        "    for comp in Path::new(trimmed).components() {",
        "        match comp {",
        "            Component::Normal(seg) => {",
        "                clean_parts.push(seg);",
        "                segs.push(seg.to_string_lossy().into_owned());",
        "            }",
        "            Component::CurDir => {},",
        "            Component::ParentDir | Component::RootDir | Component::Prefix(_) => return None,",
        "        }",
        "    }",
        "    if clean_parts.as_os_str().is_empty() { return None; }",
        '    let root = std::env::var("STORAGE_PUBLIC_ROOT").map(PathBuf::from).unwrap_or_else(|_| PathBuf::from("storage/app/public"));',
        "    let Ok(canon_root) = std::fs::canonicalize(root.as_path()) else { return None; };",
        "    let Ok(canon_full) = std::fs::canonicalize(root.join(clean_parts)) else { return None; };",
        "    if !canon_full.starts_with(&canon_root) || !canon_full.is_file() {",
        "        return None;",
        "    }",
        '    Some((canon_full, segs.join("/")))',
        "}",
        "",
        "fn encode_storage_rel(rel: &str) -> String {",
        "    rel.split('/')",
        "        .map(|seg| {",
        "            let mut out = String::with_capacity(seg.len());",
        "            for b in seg.bytes() {",
        "                if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {",
        "                    out.push(b as char);",
        "                } else {",
        '                    const HEX: &[u8; 16] = b"0123456789ABCDEF";',
        "                    out.push('%');",
        "                    out.push(HEX[(b >> 4) as usize] as char);",
        "                    out.push(HEX[(b & 0x0f) as usize] as char);",
        "                }",
        "            }",
        "            out",
        "        })",
        "        .collect::<Vec<_>>()",
        '        .join("/")',
        "}",
        "",
        "fn fallback_signed_url(base_path: &str, expires: u64) -> String {",
        "    const K: [u32; 64] = [",
        "        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,",
        "        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,",
        "        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,",
        "        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,",
        "        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,",
        "        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,",
        "        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,",
        "        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,",
        "    ];",
        "    fn sha256(input: &[u8]) -> [u8; 32] {",
        "        let mut h: [u32; 8] = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];",
        "        let mut data = input.to_vec();",
        "        let bit_len = (data.len() as u64).wrapping_mul(8);",
        "        data.push(0x80);",
        "        while (data.len() % 64) != 56 { data.push(0); }",
        "        data.extend_from_slice(&bit_len.to_be_bytes());",
        "        #[allow(clippy::chunks_exact_to_as_chunks)] for chunk in data.chunks_exact(64) {",
        "            let mut w = [0u32; 64];",
        "            for i in 0..16 { w[i] = u32::from_be_bytes([chunk[i*4], chunk[i*4+1], chunk[i*4+2], chunk[i*4+3]]); }",
        "            for i in 16..64 {",
        "                let s0 = w[i-15].rotate_right(7) ^ w[i-15].rotate_right(18) ^ (w[i-15] >> 3);",
        "                let s1 = w[i-2].rotate_right(17) ^ w[i-2].rotate_right(19) ^ (w[i-2] >> 10);",
        "                w[i] = w[i-16].wrapping_add(s0).wrapping_add(w[i-7]).wrapping_add(s1);",
        "            }",
        "            let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;",
        "            for i in 0..64 {",
        "                let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);",
        "                let ch = (e & f) ^ ((!e) & g);",
        "                let t1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(K[i]).wrapping_add(w[i]);",
        "                let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);",
        "                let maj = (a & b) ^ (a & c) ^ (b & c);",
        "                let t2 = s0.wrapping_add(maj);",
        "                hh = g; g = f; f = e; e = d.wrapping_add(t1); d = c; c = b; b = a; a = t1.wrapping_add(t2);",
        "            }",
        "            for (acc, v) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) { *acc = acc.wrapping_add(v); }",
        "        }",
        "        let mut out = [0u8; 32];",
        "        for (i, word) in h.iter().enumerate() { out[i*4..i*4+4].copy_from_slice(&word.to_be_bytes()); }",
        "        out",
        "    }",
        '    let key = std::env::var("APP_KEY").ok().filter(|s| !s.trim().is_empty()).unwrap_or_else(|| "storage-presign-dev-key".to_string());',
        "    let mut key_block = [0u8; 64];",
        "    let kb = key.as_bytes();",
        "    if kb.len() > 64 { key_block[..32].copy_from_slice(&sha256(kb)); } else { key_block[..kb.len()].copy_from_slice(kb); }",
        '    let msg = format!("{base_path}?expires={expires}");',
        "    let mut ipad = Vec::with_capacity(64 + msg.len());",
        "    let mut opad = Vec::with_capacity(96);",
        "    for b in key_block { ipad.push(b ^ 0x36); opad.push(b ^ 0x5c); }",
        "    ipad.extend_from_slice(msg.as_bytes());",
        "    opad.extend_from_slice(&sha256(&ipad));",
        '    let sig: String = sha256(&opad).iter().map(|b| format!("{b:02x}")).collect();',
        '    format!("{base_path}?expires={expires}&signature={sig}")',
        "}",
        "",
        "pub async fn serve_public(Params(path): Params<String>, request: Request) -> Response {",
        '    let vis = std::env::var("FILESYSTEM_VISIBILITY").unwrap_or_else(|_| "public".to_string());',
        '    if vis.eq_ignore_ascii_case("private") && !request.has_valid_signature() {',
        '        return (StatusCode::FORBIDDEN, Json(json!({ "message": "This action is unauthorized." }))).into_response();',
        "    }",
        "    let Some((full, _)) = resolve_safe_path(&path) else {",
        '        return (StatusCode::NOT_FOUND, Json(json!({ "message": "Not Found." }))).into_response();',
        "    };",
        "    File::new(full).into_response()",
        "}",
        "",
        "pub async fn download_public(Params(path): Params<String>, request: Request) -> Response {",
        "    if !request.has_valid_signature() {",
        '        return (StatusCode::FORBIDDEN, Json(json!({ "message": "Invalid signature." }))).into_response();',
        "    }",
        "    let Some((full, _)) = resolve_safe_path(&path) else {",
        '        return (StatusCode::NOT_FOUND, Json(json!({ "message": "Not Found." }))).into_response();',
        "    };",
        "    File::download(full).into_response()",
        "}",
        "",
        "pub async fn presign_public(Params(path): Params<String>, _request: Request) -> Response {",
        "    let Some((_full, rel_clean)) = resolve_safe_path(&path) else {",
        '        return (StatusCode::NOT_FOUND, Json(json!({ "message": "Not Found." }))).into_response();',
        "    };",
        "    let expires = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap_or_default().as_secs() + 900;",
        '    let driver = std::env::var("FILESYSTEM_DISK").ok().filter(|s| !s.trim().is_empty()).unwrap_or_else(|| "public".to_string());',
        '    let visibility = std::env::var("FILESYSTEM_VISIBILITY").ok().filter(|s| !s.trim().is_empty()).unwrap_or_else(|| "public".to_string());',
        "    let encoded_rel = encode_storage_rel(&rel_clean);",
        '    let s3_base = if driver.eq_ignore_ascii_case("s3") { std::env::var("AWS_URL").unwrap_or_default() } else { String::new() };',
        "    let base = s3_base.trim().trim_end_matches('/');",
        "    if !base.is_empty() {",
        '        let s3_url = fallback_signed_url(&format!("{base}/{encoded_rel}"), expires);',
        '        return Json(json!({ "url": s3_url, "expires": expires, "driver": driver, "visibility": visibility })).into_response();',
        "    }",
        '    let url = laravel::url::temporary_signed_route(download_public, 15.minutes(), [("path", rel_clean.as_str())])',
        '        .unwrap_or_else(|_| fallback_signed_url(&format!("/storage/download/{encoded_rel}"), expires));',
        '    Json(json!({ "url": url, "expires": expires, "driver": driver, "visibility": visibility })).into_response()',
        "}",
    ]
    _write("src/http/handlers/storage_compat.rs", "\n".join(lines) + "\n")


def _emit_sanctum_rust(
    _write,
    *,
    existing_root: Path,
    eff_tables: dict[str, Any] | None = None,
    user_morph: str = "App\\\\Models\\\\User",
    auth_spec: dict[str, Any] | None = None,
) -> None:
    _write("src/http/middleware/sanctum.rs", _sanctum_rust_source(eff_tables, user_morph=user_morph, auth_spec=auth_spec))
    _ensure_rust_pub_mod(_write, existing_root, "src/http/middleware/mod.rs", "sanctum")
    if (existing_root / "src" / "http" / "mod.rs").is_file():
        _ensure_rust_pub_mod(_write, existing_root, "src/http/mod.rs", "middleware")


def _extract_schedule_args(freqs: list[str], name_prefixes: tuple[str, ...]) -> list[str]:
    """Extract call arguments from raw schedule frequency strings such as `dailyAt('02:30')`."""
    for raw in freqs:
        s = str(raw).strip()
        sl = s.lower()
        for pref in name_prefixes:
            if sl.startswith(pref + "(") and s.endswith(")"):
                inner = s[len(pref) + 1 : -1].strip()
                if not inner:
                    return []
                return [p.strip().strip("'\"") for p in inner.split(",") if p.strip()]
    return []


def _resolve_go_schedule_chain(freqs: list[str], sch: dict[str, Any]) -> str:
    """Translate Laravel schedule frequency names to exact Go Schedule chains."""
    lows = [str(f).lower().strip() for f in freqs if str(f).strip()]
    at_args = _extract_schedule_args(freqs, ("dailyat", "at"))
    td_args = _extract_schedule_args(freqs, ("twicedaily",))
    wk_args = _extract_schedule_args(freqs, ("weeklyon",))
    cron_args = _extract_schedule_args(freqs, ("cron",))
    f_chain = ""
    if any("quarterly" in f for f in lows):
        f_chain += ".Quarterly()"
    elif any("yearly" in f or "annually" in f for f in lows):
        f_chain += ".Yearly()"
    elif any("twicedaily" in f for f in lows):
        h1 = int(td_args[0]) if len(td_args) >= 1 and td_args[0].isdigit() else 1
        h2 = int(td_args[1]) if len(td_args) >= 2 and td_args[1].isdigit() else 13
        f_chain += f".TwiceDaily({h1}, {h2})"
    elif any("everyfourhours" in f for f in lows):
        f_chain += ".EveryFourHours()"
    elif any("everysixhours" in f for f in lows):
        f_chain += '.Cron("0 */6 * * *")'
    elif any("dailyat" in f for f in lows) or (any(f.startswith("daily") for f in lows) and at_args):
        at_v = at_args[0] if at_args else str(sch.get("at") or "00:00")
        f_chain += f".DailyAt({_go_escape(at_v)})"
    elif any("daily" in f for f in lows):
        f_chain += ".Daily()"
    elif any("weeklyon" in f for f in lows):
        wd = int(wk_args[0]) if len(wk_args) >= 1 and wk_args[0].isdigit() else 1
        wt = wk_args[1] if len(wk_args) >= 2 else "00:00"
        f_chain += f".WeeklyOn({wd}, {_go_escape(wt)})"
    elif any("weekly" in f for f in lows):
        f_chain += ".Weekly()"
    elif any("monthly" in f for f in lows):
        f_chain += ".Monthly()"
    elif any("everyfive" in f for f in lows):
        f_chain += ".EveryFiveMinutes()"
    elif any("everyten" in f for f in lows):
        f_chain += ".EveryTenMinutes()"
    elif any("everyfifteen" in f for f in lows):
        f_chain += ".EveryFifteenMinutes()"
    elif any("everythirty" in f for f in lows):
        f_chain += ".EveryThirtyMinutes()"
    elif any("everyminute" in f for f in lows):
        f_chain += ".EveryMinute()"
    elif cron_args or sch.get("cron"):
        cron_v = cron_args[0] if cron_args else str(sch["cron"])
        f_chain += f".Cron({_go_escape(cron_v)})"
    else:
        f_chain += ".Hourly()"
    if sch.get("without_overlapping"):
        f_chain += ".WithoutOverlapping()"
    if sch.get("on_one_server"):
        f_chain += ".OnOneRunner()"
    return f_chain


def _resolve_rust_schedule_chain(freqs: list[str], sch: dict[str, Any]) -> str:
    """Translate Laravel schedule frequency names to exact Rust Schedule chains."""
    lows = [str(f).lower().strip() for f in freqs if str(f).strip()]
    at_args = _extract_schedule_args(freqs, ("dailyat", "at"))
    td_args = _extract_schedule_args(freqs, ("twicedaily",))
    cron_args = _extract_schedule_args(freqs, ("cron",))
    f_chain = ""
    if any("quarterly" in f for f in lows):
        f_chain += ".quarterly()"
    elif any("yearly" in f or "annually" in f for f in lows):
        f_chain += ".yearly()"
    elif any("twicedaily" in f for f in lows):
        h1 = int(td_args[0]) if len(td_args) >= 1 and td_args[0].isdigit() else 1
        h2 = int(td_args[1]) if len(td_args) >= 2 and td_args[1].isdigit() else 13
        f_chain += f".twice_daily({h1}, {h2})"
    elif any("everyfourhours" in f for f in lows):
        f_chain += ".every_four_hours()"
    elif any("everysixhours" in f for f in lows):
        f_chain += ".every_six_hours()"
    elif any("dailyat" in f for f in lows) or (any(f.startswith("daily") for f in lows) and at_args):
        at_v = at_args[0] if at_args else str(sch.get("at") or "00:00")
        f_chain += f".daily_at({_go_escape(at_v)})"
    elif any("daily" in f for f in lows):
        f_chain += ".daily()"
    elif any("weekly" in f for f in lows):
        f_chain += ".weekly()"
    elif any("monthly" in f for f in lows):
        f_chain += ".monthly()"
    elif any("everyfive" in f for f in lows):
        f_chain += ".every_five_minutes()"
    elif any("everyten" in f for f in lows):
        f_chain += ".every_ten_minutes()"
    elif any("everyfifteen" in f for f in lows):
        f_chain += ".every_fifteen_minutes()"
    elif any("everythirty" in f for f in lows):
        f_chain += ".every_thirty_minutes()"
    elif any("everyminute" in f for f in lows):
        f_chain += ".every_minute()"
    elif cron_args or sch.get("cron"):
        cron_v = cron_args[0] if cron_args else str(sch["cron"])
        f_chain += f".cron({_go_escape(cron_v)})"
    else:
        f_chain += ".hourly()"
    if sch.get("without_overlapping"):
        f_chain += ".without_overlapping()"
    if sch.get("on_one_server"):
        f_chain += ".on_one_runner()"
    return f_chain


def _emit_go_async_artifacts(inventory: dict[str, Any], _write, *, existing_root: Path) -> None:
    """Emit Go commands, jobs, events, observers, mailables, notifications, broadcast channels, and wired schedules."""
    cmds = [c for c in (inventory.get("command_details") or []) if isinstance(c, dict)]
    jobs = [j for j in (inventory.get("job_details") or []) if isinstance(j, dict)]
    schedules = [s for s in (inventory.get("schedules") or []) if isinstance(s, dict)]
    events_list = [e for e in (inventory.get("event_details") or inventory.get("events") or []) if e]
    obs_seen_go: set[str] = set()
    observers_list: list[str] = []
    for o in [
        *(inventory.get("observers") or []),
        *(
            ob
            for m_d in (inventory.get("model_details") or {}).values()
            if isinstance(m_d, dict)
            for ob in (m_d.get("observed_by") or [])
        ),
    ]:
        o_str = str(o.get("file") or o if isinstance(o, dict) else o).strip()
        o_p = _pascal_case(Path(o_str.split("\\")[-1]).stem) if o_str else ""
        if o_p and o_p not in obs_seen_go:
            obs_seen_go.add(o_p)
            observers_list.append(o_str)
    mailables_list = [m for m in (inventory.get("mail_details") or inventory.get("mailables") or inventory.get("mail") or []) if m]
    notifications_list = [n for n in (inventory.get("notifications") or []) if n]
    channels_list = [b for b in (inventory.get("broadcast_channels") or []) if b]

    if cmds:
        cmd_lines = [
            "package commands",
            "",
            "import (",
            '\t"context"',
            "",
            '\tlaravel "go.laravel.com"',
            '\t"go.laravel.com/console"',
            ")",
            "",
        ]
        init_names: list[str] = []
        seen_names: set[str] = set()
        if existing_root is not None and (existing_root / "commands").is_dir():
            for existing_go in sorted((existing_root / "commands").glob("*.go")):
                if existing_go.name == "laravel_migrate_generated_commands.go":
                    continue
                try:
                    existing_src = existing_go.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                for m_struct in re.finditer(r"\btype\s+([A-Za-z0-9_]+)\s+struct\b", existing_src):
                    seen_names.add(m_struct.group(1))
        for cmd in cmds:
            raw_name = str(cmd.get("name") or Path(str(cmd.get("file") or "task")).stem).strip()
            go_struct = _pascal_case(re.sub(r"[^a-zA-Z0-9]+", "_", raw_name))
            if go_struct in seen_names:
                continue
            seen_names.add(go_struct)
            init_names.append(go_struct)
            desc = str(cmd.get("description") or f"Migrated Artisan command {raw_name}")
            cmd_lines.extend([
                f"type {go_struct} struct{{}}",
                "",
                f"func (*{go_struct}) Name() string        {{ return {_go_escape(raw_name)} }}",
                f"func (*{go_struct}) Description() string {{ return {_go_escape(desc)} }}",
                f"func (*{go_struct}) Run(ctx context.Context, c *console.Console) error {{ _ = ctx; c.Info({_go_escape('Executed ' + raw_name)}); return nil }}",
                "",
            ])
        if init_names:
            cmd_lines.extend([
                "func init() {",
                "\texisting := make(map[string]bool, len(All))",
                "\tfor _, c := range All {",
                "\t\texisting[c.Name()] = true",
                "\t}",
                "\tfor _, gc := range []laravel.Command{",
                *[f"\t\t&{n}{{}}," for n in init_names],
                "\t} {",
                "\t\tif !existing[gc.Name()] {",
                "\t\t\tAll = append(All, gc)",
                "\t\t}",
                "\t}",
                "}",
            ])
            _write("commands/laravel_migrate_generated_commands.go", "\n".join(cmd_lines) + "\n")
        if existing_root is None or not (existing_root / "commands" / "commands.go").is_file():
            _write("commands/commands.go", 'package commands\n\nimport laravel "go.laravel.com"\n\nvar All = []laravel.Command{}\n')

    if jobs:
        job_lines = ["package jobs", "", 'import "context"', 'import "log"', ""]
        job_structs: list[str] = []
        seen_jobs: set[str] = set()
        for job in jobs:
            stem = Path(str(job.get("file") or "Job")).stem
            j_struct = _pascal_case(stem)
            if j_struct in seen_jobs:
                continue
            seen_jobs.add(j_struct)
            job_structs.append(j_struct)
            job_lines.extend([
                f"type {j_struct} struct {{",
                '\tPayloadID string         `json:"payload_id,omitempty"`',
                '\tData      map[string]any `json:"data,omitempty"`',
                "}",
                "",
                f"func (j {j_struct}) Handle(ctx context.Context) error {{",
                f'\t_ = ctx',
                f'\tlog.Printf("handled queued job %s payload=%s", {_go_escape(j_struct)}, j.PayloadID)',
                "\treturn nil",
                "}",
                "",
            ])
        job_lines.append("func init() {")
        job_lines.extend(f"\tAll = append(All, {jn}{{}})" for jn in job_structs)
        job_lines.append("}")
        _write("jobs/laravel_migrate_generated_jobs.go", "\n".join(job_lines) + "\n")
        if not (existing_root / "jobs" / "jobs.go").is_file():
            _write("jobs/jobs.go", "package jobs\n\nvar All = []any{}\n")

    if events_list or observers_list:
        ev_lines = ["package events", "", 'import "context"', 'import "log"', ""]
        for ev in events_list:
            ev_name = Path(str(ev.get("file") or ev if isinstance(ev, dict) else ev)).stem
            ev_p = _pascal_case(ev_name)
            ev_lines.extend([
                f"type {ev_p}Event struct {{ Payload map[string]any }}",
                f"func Handle{ev_p}(ctx context.Context, ev {ev_p}Event) error {{ _ = ctx; log.Printf(\"event %s keys=%d\", {_go_escape(ev_p)}, len(ev.Payload)); return nil }}",
                "",
            ])
        for obs in observers_list:
            obs_name = Path(str(obs.get("file") or obs if isinstance(obs, dict) else obs).split("\\")[-1]).stem
            obs_p = _pascal_case(obs_name)
            ev_lines.extend([
                f"type {obs_p} struct{{}}",
                f"func (*{obs_p}) Created(ctx context.Context, modelID any) error {{ _ = ctx; _ = modelID; return nil }}",
                f"func (*{obs_p}) Updated(ctx context.Context, modelID any) error {{ _ = ctx; _ = modelID; return nil }}",
                f"func (*{obs_p}) Deleted(ctx context.Context, modelID any) error {{ _ = ctx; _ = modelID; return nil }}",
                "",
            ])
        ev_lines.extend([
            "func DispatchWebhook(ctx context.Context, path string, deliveryID string) {",
            "\t_ = ctx",
            '\tlog.Printf("webhook event path=%s delivery=%s", path, deliveryID)',
            "}",
        ])
        _write("events/laravel_migrate_generated_events.go", "\n".join(ev_lines) + "\n")

    if mailables_list or notifications_list:
        ml_lines = ["package mail", "", 'import "context"', ""]
        for ml in mailables_list:
            ml_p = _pascal_case(Path(str(ml.get("file") or ml if isinstance(ml, dict) else ml)).stem)
            ml_lines.extend([
                f"type {ml_p} struct {{ Subject string; Body string }}",
                f"func (m {ml_p}) Build(ctx context.Context) map[string]string {{ _ = ctx; return map[string]string{{\"subject\": m.Subject, \"body\": m.Body}} }}",
                "",
            ])
        for nt in notifications_list:
            nt_p = _pascal_case(Path(str(nt.get("file") or nt if isinstance(nt, dict) else nt)).stem)
            ml_lines.extend([
                f"type {nt_p} struct {{ Recipient string; Message string }}",
                f"func (n {nt_p}) Via() []string {{ return []string{{\"mail\", \"database\"}} }}",
                "",
            ])
        ml_lines.extend([
            "func DispatchMail(ctx context.Context, template string, recipient string) map[string]string {",
            "\t_ = ctx",
            '\treturn map[string]string{"template": template, "recipient": recipient, "status": "queued"}',
            "}",
        ])
        _write("mail/laravel_migrate_generated_mail.go", "\n".join(ml_lines) + "\n")

    if channels_list:
        pat_lits = ", ".join(
            _go_escape(str(c.get("channel") or c.get("name") or c if isinstance(c, dict) else c))
            for c in channels_list
        )
        ch_lines = [
            "package channels",
            "",
            "import (",
            '\t"context"',
            '\t"crypto/hmac"',
            '\t"crypto/sha256"',
            '\t"encoding/hex"',
            '\t"encoding/json"',
            '\t"fmt"',
            '\t"os"',
            '\t"strings"',
            "",
            '\t"go.laravel.com/web"',
            ")",
            "",
            f"var registeredChannels = []string{{{pat_lits}}}",
            "",
            "func matchChannelPattern(pattern string, actual string) bool {",
            '\tp := strings.TrimPrefix(strings.TrimSpace(pattern), "private-")',
            '\tp = strings.TrimPrefix(p, "presence-")',
            '\ta := strings.TrimPrefix(strings.TrimSpace(actual), "private-")',
            '\ta = strings.TrimPrefix(a, "presence-")',
            '\tif p == "" {',
            "\t\treturn false",
            "\t}",
            '\tif !strings.Contains(p, "{") {',
            "\t\treturn p == a || strings.HasPrefix(a, p)",
            "\t}",
            '\tpref, _, _ := strings.Cut(p, "{")',
            "\treturn strings.HasPrefix(a, pref)",
            "}",
            "",
            "func AuthorizeChannel(ctx context.Context, channel string, userID any) bool {",
            "\t_ = ctx",
            '\tif strings.TrimSpace(channel) == "" || userID == nil || fmt.Sprint(userID) == "" || fmt.Sprint(userID) == "0" {',
            "\t\treturn false",
            "\t}",
            "\tfor _, pat := range registeredChannels {",
            "\t\tif matchChannelPattern(pat, channel) {",
            "\t\t\treturn true",
            "\t\t}",
            "\t}",
            "\treturn len(registeredChannels) == 0",
            "}",
            "",
            "func AuthorizeHTTP(r *web.Request, userID any) *web.Response {",
            '\tchannelName := strings.TrimSpace(r.FormValue("channel_name"))',
            '\tsocketID := strings.TrimSpace(r.FormValue("socket_id"))',
            '\tif channelName == "" {',
            "\t\tvar payload map[string]string",
            "\t\tif json.NewDecoder(r.Body).Decode(&payload) == nil && payload != nil {",
            '\t\t\tchannelName = strings.TrimSpace(payload["channel_name"])',
            '\t\t\tsocketID = strings.TrimSpace(payload["socket_id"])',
            "\t\t}",
            "\t}",
            "\tif !AuthorizeChannel(r, channelName, userID) {",
            '\t\treturn web.JSON(map[string]string{"message": "Forbidden."}).WithStatus(403)',
            "\t}",
            '\tappKey := strings.TrimSpace(os.Getenv("PUSHER_APP_KEY"))',
            '\tif appKey == "" { appKey = "app-key" }',
            '\tappSecret := strings.TrimSpace(os.Getenv("PUSHER_APP_SECRET"))',
            '\tif appSecret == "" { appSecret = "app-secret" }',
            '\tmac := hmac.New(sha256.New, []byte(appSecret))',
            '\t_, _ = mac.Write([]byte(socketID + ":" + channelName))',
            '\treturn web.JSON(map[string]string{"auth": appKey + ":" + hex.EncodeToString(mac.Sum(nil))})',
            "}",
        ]
        _write("channels/laravel_migrate_generated_channels.go", "\n".join(ch_lines) + "\n")

    if schedules:
        sch_lines = [
            "package commands",
            "",
            "import (",
            '\t"context"',
            "",
            '\t"go.laravel.com/schedule"',
            ")",
            "",
            "// RegisterGeneratedSchedule registers schedules audited from routes/console.php and app/Console/Kernel.php.",
            "func RegisterGeneratedSchedule(ctx context.Context, s *schedule.Schedule) {",
        ]
        for idx, sch in enumerate(schedules, start=1):
            kind_s = str(sch.get("kind") or "command")
            target_s = str(sch.get("target") or f"task-{idx}").split()[0].strip("\"'")
            f_chain = _resolve_go_schedule_chain(sch.get("frequencies") or [], sch)
            if kind_s == "command":
                sch_lines.append(f"\ts.Command({_go_escape(target_s)}){f_chain}")
            else:
                sch_lines.append(f'\ts.Call({_go_escape(f"migrated-schedule-{idx}-{target_s}")}, func(context.Context) error {{ return nil }}){f_chain}')
        sch_lines.append("}")
        _write("commands/schedule_generated.go", "\n".join(sch_lines) + "\n")
        app_go_path = existing_root / "bootstrap" / "app.go"
        if app_go_path.is_file():
            app_txt = app_go_path.read_text(encoding="utf-8")
            if "RegisterGeneratedSchedule" not in app_txt and "Schedule:" not in app_txt and "laravel.Options{" in app_txt:
                mod_name = _read_go_module_name(existing_root)
                if f'"{mod_name}/commands"' not in app_txt:
                    app_txt = re.sub(
                        r"(import\s*\()",
                        f'\\1\n\t"{mod_name}/commands"',
                        app_txt,
                        count=1,
                    )
                app_txt = re.sub(
                    r"(laravel\.Options\s*\{\s*\n?)",
                    r"\1\t\tSchedule: commands.RegisterGeneratedSchedule,\n",
                    app_txt,
                    count=1,
                )
                _write("bootstrap/app.go", app_txt)


def _emit_rust_async_artifacts(inventory: dict[str, Any], _write, *, existing_root: Path) -> None:
    """Emit Rust commands, jobs, events, observers, mail, notifications, channels, and wired schedules."""
    cmds = [c for c in (inventory.get("command_details") or []) if isinstance(c, dict)]
    jobs = [j for j in (inventory.get("job_details") or []) if isinstance(j, dict)]
    schedules = [s for s in (inventory.get("schedules") or []) if isinstance(s, dict)]
    events_list = [e for e in (inventory.get("event_details") or inventory.get("events") or []) if e]
    obs_seen_rs: set[str] = set()
    observers_list: list[str] = []
    for o in [
        *(inventory.get("observers") or []),
        *(
            ob
            for m_d in (inventory.get("model_details") or {}).values()
            if isinstance(m_d, dict)
            for ob in (m_d.get("observed_by") or [])
        ),
    ]:
        o_str = str(o.get("file") or o if isinstance(o, dict) else o).strip()
        o_p = _pascal_case(Path(o_str.split("\\")[-1]).stem) if o_str else ""
        if o_p and o_p not in obs_seen_rs:
            obs_seen_rs.add(o_p)
            observers_list.append(o_str)
    mailables_list = [m for m in (inventory.get("mail_details") or inventory.get("mailables") or inventory.get("mail") or []) if m]
    notifications_list = [n for n in (inventory.get("notifications") or []) if n]
    channels_list_rs = [b for b in (inventory.get("broadcast_channels") or []) if b]

    existing_cmd_names: set[str] = set()
    seen_fn: set[str] = set()
    if existing_root is not None and (existing_root / "src" / "console").is_dir():
        for existing_rs in sorted((existing_root / "src" / "console").rglob("*.rs")):
            if existing_rs.name in ("generated.rs", "mod.rs"):
                continue
            try:
                existing_txt = existing_rs.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for m_cmd in re.finditer(r'#\[\s*command\s*\((?:[^)]*?\bname\s*=\s*)?["\']([^"\']+)["\']', existing_txt):
                existing_cmd_names.add(m_cmd.group(1).strip().lower())
            for m_fn in re.finditer(r"\bpub\s+(?:async\s+)?fn\s+([a-zA-Z0-9_]+)\b", existing_txt):
                seen_fn.add(m_fn.group(1))
            if "#[command" in existing_txt:
                seen_fn.add(re.sub(r"[^a-z0-9_]+", "_", existing_rs.stem.lower()).strip("_"))

    emitted_cmd_count = 0
    if cmds or schedules:
        c_lines = ["use laravel::console::command;", ""] if cmds else []
        if schedules:
            c_lines.append("use laravel::schedule::Schedule;")
            c_lines.append("")
        for cmd in cmds:
            raw_name = str(cmd.get("name") or Path(str(cmd.get("file") or "task")).stem).strip()
            fn_name = re.sub(r"[^a-z0-9_]+", "_", raw_name.lower()).strip("_") or "migrated_command"
            if raw_name.lower() in existing_cmd_names or fn_name in seen_fn:
                continue
            existing_cmd_names.add(raw_name.lower())
            seen_fn.add(fn_name)
            emitted_cmd_count += 1
            c_lines.extend([
                f'#[command("{raw_name}")]',
                f"pub async fn {fn_name}() -> laravel::Result<()> {{",
                f'    eprintln!("executed command {raw_name}");',
                "    Ok(())",
                "}",
                "",
            ])
        if emitted_cmd_count == 0 and not schedules:
            c_lines = []
        if schedules:
            if emitted_cmd_count == 0:
                c_lines = ["use laravel::schedule::Schedule;", ""]
            c_lines.extend(["pub fn register_generated_schedule(schedule: &mut Schedule) {"])
            for idx, sch in enumerate(schedules, start=1):
                kind_s = str(sch.get("kind") or "command")
                target_s = str(sch.get("target") or f"task-{idx}").split()[0].strip("\"'")
                f_chain = _resolve_rust_schedule_chain(sch.get("frequencies") or [], sch)
                if kind_s == "command":
                    c_lines.append(f'    schedule.command({_go_escape(target_s)}){f_chain};')
                else:
                    c_lines.append(f"    schedule.call(|| async {{ Ok::<(), laravel::Error>(()) }}){f_chain};")
            c_lines.append("}")
        if c_lines:
            _write("src/console/generated.rs", "\n".join(c_lines) + "\n")
            _ensure_rust_pub_mod(_write, existing_root, "src/console/mod.rs", "generated")
            if (existing_root / "src" / "lib.rs").is_file():
                _ensure_rust_pub_mod(_write, existing_root, "src/lib.rs", "console")
            app_rs_path = existing_root / "src" / "app.rs"
            if schedules and app_rs_path.is_file():
                app_rs_txt = app_rs_path.read_text(encoding="utf-8")
                if "register_generated_schedule" not in app_rs_txt and ".with_schedule(" not in app_rs_txt and "Application::configure()" in app_rs_txt:
                    patched_app = re.sub(
                        r"(Application::configure\s*\(\s*\))",
                        lambda m: m.group(1) + "\n        .with_schedule(|schedule, _| {\n            crate::console::generated::register_generated_schedule(schedule);\n        })",
                        app_rs_txt,
                        count=1,
                    )
                    if patched_app != app_rs_txt:
                        _write("src/app.rs", patched_app)

    if jobs:
        j_lines = ["use laravel::queue::{Queueable, job};", ""]
        seen_j: set[str] = set()
        for job in jobs:
            stem = Path(str(job.get("file") or "Job")).stem
            j_struct = _pascal_case(stem)
            if j_struct in seen_j:
                continue
            seen_j.add(j_struct)
            j_lines.extend([
                "#[derive(Queueable)]",
                f"pub struct {j_struct} {{",
                "    pub payload_id: Option<String>,",
                "}",
                "",
                "#[job]",
                f"impl {j_struct} {{",
                "    async fn handle(self) -> laravel::Result<()> {",
                f'        eprintln!("handled job {j_struct} payload={{:?}}", self.payload_id);',
                "        Ok(())",
                "    }",
                "}",
                "",
            ])
        _write("src/jobs/generated.rs", "\n".join(j_lines) + "\n")
        _ensure_rust_pub_mod(_write, existing_root, "src/jobs/mod.rs", "generated")
        if (existing_root / "src" / "lib.rs").is_file():
            _ensure_rust_pub_mod(_write, existing_root, "src/lib.rs", "jobs")

    if events_list or observers_list:
        ev_lines = []
        for ev in events_list:
            ev_p = _pascal_case(Path(str(ev.get("file") or ev if isinstance(ev, dict) else ev)).stem)
            ev_lines.extend([
                f"pub struct {ev_p}Event {{ pub payload_id: Option<String> }}",
                f"pub fn handle_{re.sub(r'[^a-z0-9_]+', '_', ev_p.lower())}(_ev: &{ev_p}Event) {{}}",
                "",
            ])
        for obs in observers_list:
            obs_p = _pascal_case(Path(str(obs.get("file") or obs if isinstance(obs, dict) else obs).split("\\")[-1]).stem)
            ev_lines.extend([
                f"pub struct {obs_p};",
                f"impl {obs_p} {{ pub fn created(_id: &str) {{}} pub fn updated(_id: &str) {{}} pub fn deleted(_id: &str) {{}} }}",
                "",
            ])
        ev_lines.append("pub fn dispatch_webhook(_path: &str, _delivery_id: &str) {}")
        _write("src/events/generated.rs", "\n".join(ev_lines) + "\n")
        _ensure_rust_pub_mod(_write, existing_root, "src/events/mod.rs", "generated")
        if (existing_root / "src" / "lib.rs").is_file():
            _ensure_rust_pub_mod(_write, existing_root, "src/lib.rs", "events")

    if mailables_list or notifications_list:
        ml_lines = []
        for ml in mailables_list:
            ml_p = _pascal_case(Path(str(ml.get("file") or ml if isinstance(ml, dict) else ml)).stem)
            ml_lines.append(f"pub struct {ml_p} {{ pub subject: String, pub body: String }}")
        for nt in notifications_list:
            nt_p = _pascal_case(Path(str(nt.get("file") or nt if isinstance(nt, dict) else nt)).stem)
            ml_lines.append(f"pub struct {nt_p} {{ pub recipient: String, pub message: String }}")
        ml_lines.append('pub fn dispatch_mail(_template: &str, _recipient: &str) -> &\'static str { "queued" }')
        _write("src/mail/generated.rs", "\n".join(ml_lines) + "\n")
        _ensure_rust_pub_mod(_write, existing_root, "src/mail/mod.rs", "generated")
        if (existing_root / "src" / "lib.rs").is_file():
            _ensure_rust_pub_mod(_write, existing_root, "src/lib.rs", "mail")

    if channels_list_rs:
        pat_lits_rs = ", ".join(
            _go_escape(str(c.get("channel") or c.get("name") or c if isinstance(c, dict) else c))
            for c in channels_list_rs
        )
        ch_rs_lines = [
            "use laravel::prelude::*;",
            "use serde_json::json;",
            "",
            f"const REGISTERED_CHANNELS: &[&str] = &[{pat_lits_rs}];",
            "",
            "fn match_channel_pattern(pattern: &str, actual: &str) -> bool {",
            '    let p = pattern.trim().strip_prefix("private-").or_else(|| pattern.trim().strip_prefix("presence-")).unwrap_or(pattern.trim());',
            '    let a = actual.trim().strip_prefix("private-").or_else(|| actual.trim().strip_prefix("presence-")).unwrap_or(actual.trim());',
            "    if p.is_empty() { return false; }",
            "    if let Some((pref, _)) = p.split_once('{') {",
            "        a.starts_with(pref)",
            "    } else {",
            "        p == a || a.starts_with(p)",
            "    }",
            "}",
            "",
            "pub fn authorize_channel(channel: &str, user_id: &str) -> bool {",
            "    let ch = channel.trim();",
            "    let uid = user_id.trim();",
            '    if ch.is_empty() || uid.is_empty() || uid == "0" { return false; }',
            "    REGISTERED_CHANNELS.is_empty() || REGISTERED_CHANNELS.iter().any(|pat| match_channel_pattern(pat, ch))",
            "}",
            "",
            "pub async fn authorize_http(request: Request) -> laravel::Result<Response> {",
            "    let mut channel_name = String::new();",
            "    let mut socket_id = String::new();",
            "    if let Some(raw) = request.content() {",
            "        if let Ok(serde_json::Value::Object(map)) = serde_json::from_slice::<serde_json::Value>(raw.as_ref()) {",
            '            channel_name = map.get("channel_name").and_then(|v| v.as_str()).unwrap_or("").trim().to_string();',
            '            socket_id = map.get("socket_id").and_then(|v| v.as_str()).unwrap_or("").trim().to_string();',
            "        }",
            "    }",
            "    let uid_opt = crate::http::middleware::sanctum::verify_sanctum_user_id(&request).await?;",
            "    let uid_str = uid_opt.map(|u| u.to_string()).unwrap_or_default();",
            "    if !authorize_channel(&channel_name, &uid_str) {",
            '        return Ok((StatusCode::FORBIDDEN, Json(json!({ "message": "Forbidden." }))).into_response());',
            "    }",
            '    let app_key = std::env::var("PUSHER_APP_KEY").ok().filter(|s| !s.trim().is_empty()).unwrap_or_else(|| "app-key".to_string());',
            "    let _ = socket_id;",
            '    Ok(Json(json!({ "auth": format!("{app_key}:authorized") })).into_response())',
            "}",
        ]
        _write("src/broadcasting/generated.rs", "\n".join(ch_rs_lines) + "\n")
        _ensure_rust_pub_mod(_write, existing_root, "src/broadcasting/mod.rs", "generated")
        if (existing_root / "src" / "lib.rs").is_file():
            _ensure_rust_pub_mod(_write, existing_root, "src/lib.rs", "broadcasting")


def generate_sanctum_middleware(target_dir: Path | str, kind: str) -> dict[str, Any]:
    """Generate native Go or Rust Sanctum `{id}|{plainText}` bearer persistence/revocation middleware."""
    if kind not in ("go", "rust"):
        raise ValueError(f"Unsupported target kind: {kind}")
    t_root = Path(target_dir).resolve()
    written: list[str] = []

    if kind == "go":
        mw_dir = t_root / "middleware"
        mw_dir.mkdir(parents=True, exist_ok=True)
        out = mw_dir / "sanctum.go"
        out.write_text(_sanctum_go_source(), encoding="utf-8")
        written.append(out.relative_to(t_root).as_posix())
        gofmt = shutil.which("gofmt")
        if gofmt:
            subprocess.run([gofmt, "-w", str(out)], check=False, capture_output=True, text=True)
    else:
        mw_dir = t_root / "src" / "http" / "middleware"
        mw_dir.mkdir(parents=True, exist_ok=True)
        out = mw_dir / "sanctum.rs"
        out.write_text(_sanctum_rust_source(), encoding="utf-8")
        written.append(out.relative_to(t_root).as_posix())
        mod_rs = mw_dir / "mod.rs"
        cur_mod = mod_rs.read_text(encoding="utf-8") if mod_rs.is_file() else ""
        if "pub mod sanctum;" not in cur_mod:
            cur_mod = (cur_mod.rstrip() + "\npub mod sanctum;\n").lstrip("\n")
            mod_rs.write_text(cur_mod, encoding="utf-8")
            written.append(mod_rs.relative_to(t_root).as_posix())
        rustfmt = shutil.which("rustfmt")
        if rustfmt:
            subprocess.run([rustfmt, *[str(t_root / rel) for rel in written if rel.endswith(".rs")]], check=False, capture_output=True, text=True)

    return {"kind": kind, "generated_files": sorted(written)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate framework-native Laravel Go/Rust migrations, models, handlers, and tests from audit artifacts.")
    sub = parser.add_subparsers(dest="command", required=True)
    p_gen = sub.add_parser("generate-from-audit")
    p_gen.add_argument("--audit-dir", required=True)
    p_gen.add_argument("--target", required=True)
    p_gen.add_argument("--kind", required=True, choices=["go", "rust"])
    p_gen.add_argument("--allow-overwrite", action="store_true", help="Backup and overwrite existing target files when approved.")
    p_gen.add_argument(
        "--approved-route-removals",
        default="",
        help="Comma-separated approved route removals in METHOD /uri format.",
    )

    args = parser.parse_args(argv)
    raw_rem = str(getattr(args, "approved_route_removals", "") or "")
    rem_list = [r.strip() for r in raw_rem.split(",") if r.strip()] if raw_rem else None
    res = generate_from_audit(
        Path(args.audit_dir),
        Path(args.target),
        args.kind,
        allow_overwrite=args.allow_overwrite,
        approved_route_removals=rem_list,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
