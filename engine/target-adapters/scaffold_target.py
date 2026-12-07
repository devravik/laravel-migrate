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
    mm = dc.get("morph_map") or (inventory.get("model_details") or {}).get("morph_map") or {}
    if isinstance(mm, dict):
        for alias, target in mm.items():
            t_str = str(target).strip()
            if t_str == "App\\Models\\User" or t_str.endswith("\\User"):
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


def _users_pk_spec(eff_tables: dict[str, Any]) -> tuple[bool, str, str]:
    """Return (is_string_pk, go_type, rust_type) for users PK / tokenable_id (supports int & UUID/ULID PKs)."""
    u_cols = ((eff_tables.get("users") or {}).get("columns") or {})
    u_pk_col = _users_pk_col(eff_tables)
    u_pk = u_cols.get(u_pk_col) or u_cols.get("id") or {}
    u_type = str(u_pk.get("type") or "").upper()
    is_str = any(tok in u_type for tok in ("UUID", "ULID", "CHAR", "VARCHAR", "TEXT"))
    return (is_str, "string" if is_str else "int64", "String" if is_str else "i64")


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
        is_auth = any("sanctum" in m or m == "auth" or m.startswith("auth:") for m in mws)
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

    for m_rel, m_meta in (inventory.get("model_details") or {}).items():
        if not isinstance(m_meta, dict):
            continue
        stem = Path(str(m_rel)).stem.lower()
        if m_meta.get("table") == tbl or stem in (sing, tbl.lower()):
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

    tenant_col = next((tc for tc in ("tenant_id", "organization_id", "workspace_id") if tc in cols), None)
    has_tenant_id = tenant_col is not None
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
        go_rbac_route_groups: dict[tuple[str, ...], list[str]] = {}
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
            has_wire_proj: bool = bool(resource_wire_keys)
            default_per_page: int = int(traits.get("per_page") or 15)
            requires_sanctum: bool = traits["requires_sanctum"]
            route_authz_rules: list[str] = list(traits.get("route_authz_rules") or [])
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
                        upd_rules.append(f"model.Unique[models.{m_name}]().Ignore(&item)")
                    elif ur_norm.startswith("rule.Unique(") and ".Ignore(" not in ur_norm:
                        upd_rules.append(f"{ur_norm}.Ignore(&item)")
                    else:
                        upd_rules.append(ur_norm)
                if upd_rules:
                    update_rule_lines.append(f"\t\trule.Field(&form.{fp}, {', '.join(upd_rules)}),")

                # Handle FormRequest nullable/sometimes pointer -> non-pointer model column safely,
                # and ALWAYS keep UpdateForm fields pointer-typed so partial PATCH never zero-clobbers omitted columns.
                model_go_t, _ = _col_go_type(cn, cm, False, force_nullable=False)
                is_hashed_col = bool(cm.get("hashed_cast"))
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
                        check_nil = f"if form.{fp} != nil " if go_t.startswith("*") else ""
                        hashed_store_lines.extend([
                            f"\t{check_nil}{{",
                            f"\t\tif hashedVal, herr := hash.Make(ctx, {ptr_expr}); herr == nil {{ item.{fp} = &hashedVal }} else {{ return models.{m_name}{{}}, herr }}",
                            "\t}" if check_nil else "\t",
                        ])
                        update_val_lines.extend([
                            f"\tif form.{fp} != nil {{",
                            f'\t\thashedVal, herr := hash.Make(r, **form.{fp})' if go_t.startswith("*") else f'\t\thashedVal, herr := hash.Make(r, *form.{fp})',
                            f"\t\tif herr != nil {{ return web.Fail(herr) }}",
                            f'\t\tvals["{cn}"] = hashedVal',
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
            has_pats_go = "personal_access_tokens" in eff_tables
            tenant_mem_go = _detect_tenant_membership(eff_tables, tenant_col)
            if has_tenant_id and has_pats_go and not requires_sanctum:
                stdlib_set.update({"crypto/sha256", "crypto/subtle", "encoding/hex"})
            for ti in handler_type_imps:
                if "." not in ti:
                    stdlib_set.add(ti)
            h_imps = [f'\t"{i}"' for i in sorted(stdlib_set)] + ["", '\t"go.laravel.com/db"', '\t"go.laravel.com/model"']
            if has_hashed_cols_go:
                h_imps.append('\t"go.laravel.com/hash"')
            if has_tenant_id and requires_sanctum:
                h_imps.append(f'\t"{mod_name}/middleware"')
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
                wk_lit = ", ".join(_go_escape(wk) for wk in resource_wire_keys)
                h_lines.extend(
                    [
                        f"var resourceWireKeys = []string{{{wk_lit}}}",
                        "",
                        "func toResourceMap(v any) map[string]any {",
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
                        "\treturn out",
                        "}",
                        "",
                        f"func toResourceList(items []models.{m_name}) []map[string]any {{",
                        "\tout := make([]map[string]any, 0, len(items))",
                        "\tfor _, it := range items {",
                        "\t\tout = append(out, toResourceMap(it))",
                        "\t}",
                        "\treturn out",
                        "}",
                        "",
                    ]
                )

            def _go_single_res(var_expr: str) -> str:
                if not has_wire_proj:
                    return var_expr
                mapped = f"toResourceMap({var_expr})"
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
                        '\trequested := strings.TrimSpace(r.Header.Get("X-Tenant-ID"))',
                        '\tvar tidRaw string',
                        '\tif requested != "" {',
                        f'\t\tmemRow, merr := db.SelectOne[tScopeRow](r, "SELECT CAST({piv_c} AS CHAR) AS tid FROM {piv_t} WHERE {piv_u} = ? AND {piv_c} = ? LIMIT 1", uid, requested)',
                        f'\t\tif merr != nil {{ memRow, merr = db.SelectOne[tScopeRow](r, "SELECT CAST({piv_c} AS TEXT) AS tid FROM {piv_t} WHERE {piv_u} = ? AND {piv_c} = ? LIMIT 1", uid, requested) }}',
                        f'\t\tif merr != nil || strings.TrimSpace(memRow.TID) == "" {{ return {zero_t}, web.JSON(map[string]string{{"message": "This action is unauthorized."}}).WithStatus(403) }}',
                        "\t\ttidRaw = strings.TrimSpace(memRow.TID)",
                        "\t} else {",
                        f'\t\tmemRow, merr := db.SelectOne[tScopeRow](r, "SELECT CAST({piv_c} AS CHAR) AS tid FROM {piv_t} WHERE {piv_u} = ? LIMIT 1", uid)',
                        f'\t\tif merr != nil {{ memRow, merr = db.SelectOne[tScopeRow](r, "SELECT CAST({piv_c} AS TEXT) AS tid FROM {piv_t} WHERE {piv_u} = ? LIMIT 1", uid) }}',
                        f'\t\tif merr != nil || strings.TrimSpace(memRow.TID) == "" {{ return {zero_t}, web.JSON(map[string]string{{"message": "This action is unauthorized."}}).WithStatus(403) }}',
                        "\t\ttidRaw = strings.TrimSpace(memRow.TID)",
                        "\t}",
                    ]
                elif tenant_mem_go["user_has_col"] and (requires_sanctum or has_pats_go):
                    lookup_block = [
                        "\ttype tScopeRow struct { TID string `db:\"tid\"` }",
                        '\trequested := strings.TrimSpace(r.Header.Get("X-Tenant-ID"))',
                        f'\tuserRow, uerr := db.SelectOne[tScopeRow](r, "SELECT CAST({tenant_col} AS CHAR) AS tid FROM users WHERE {u_pk_col_t} = ? LIMIT 1", uid)',
                        f'\tif uerr != nil {{ userRow, uerr = db.SelectOne[tScopeRow](r, "SELECT CAST({tenant_col} AS TEXT) AS tid FROM users WHERE {u_pk_col_t} = ? LIMIT 1", uid) }}',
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
                        f'\t\treturn web.JSON(map[string]any{{{_go_escape(index_wrapper)}: page.Map(func(it models.{m_name}) map[string]any {{ return toResourceMap(it) }}).WithQueryString()}})'
                        if index_wrapper and has_wire_proj
                        else (
                            f'\t\treturn web.JSON(map[string]any{{{_go_escape(index_wrapper)}: page.WithQueryString()}})'
                            if index_wrapper
                            else (
                                f"\t\treturn web.JSON(page.Map(func(it models.{m_name}) map[string]any {{ return toResourceMap(it) }}).WithQueryString())"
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
                        f'\treturn web.JSON(map[string]any{{{_go_escape(index_wrapper)}: {"toResourceList(items)" if has_wire_proj else "items"}}})'
                        if index_wrapper
                        else f'\treturn web.JSON({"toResourceList(items)" if has_wire_proj else "items"})'
                    ),
                    "}",
                    "",
                ]
            )
            if has_single_pk:
                h_lines.extend(
                    [
                        "func Show(r *web.Request) *web.Response {",
                        *_go_base_query_lines("q"),
                        f"\titem, err := {go_from_route}",
                        "\tif err != nil {",
                        "\t\treturn web.Fail(err)",
                        "\t}",
                        *_go_slice_fix_lines("item"),
                        f"\treturn web.JSON({_go_single_res('item')})",
                        "}",
                        "",
                    ]
                )
            elif len(pk_cols) > 1:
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
            h_lines.extend(
                [
                    f"\tcreated, err := db.TransactionValue(r, func(ctx context.Context) (models.{m_name}, error) {{",
                    f"\t\titem := models.{m_name}{{{', '.join(assign_lines)}}}",
                    *ptr_unwrap_lines,
                    *hashed_store_lines,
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
                h_lines.extend(["", "func Update(r *web.Request) *web.Response {", *_go_base_query_lines("q"), f"\titem, err := {go_from_route}", "\tif err != nil {", "\t\treturn web.Fail(err)", "\t}"])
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
                comp_where = [
                    f'\tq = q.Where({_go_escape(c)}, "=", strings.TrimSpace(r.PathValue({_go_escape(c)})))'
                    for c in pk_cols
                ]
                comp_where_ref = [
                    f'\tqRef = qRef.Where({_go_escape(c)}, "=", strings.TrimSpace(r.PathValue({_go_escape(c)})))'
                    for c in pk_cols
                ]
                h_lines.extend(["", "func Update(r *web.Request) *web.Response {", *_go_base_query_lines("q"), *comp_where, "\titem, err := q.First(r)", "\tif err != nil {", "\t\treturn web.Fail(err)", "\t}"])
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
                go_rbac_route_groups.setdefault(tuple(route_authz_rules), [])
                if route_authz_rules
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
        sanctum_effective = bool(sanctum_detected_flag or sanctum_route_regs or go_rbac_route_groups or runtime_caps["has_rbac"])
        user_morph_go = _resolve_user_morph_type(inventory)
        csrf_except_go = _extract_csrf_except(inventory)
        has_policies_go = bool(inventory.get("policy_abilities"))
        has_gate_before_go = any(
            isinstance(ph, dict) and ph.get("has_before")
            for ph in (((inventory.get("roles_permissions") or {}).get("policy_hooks") or {}).values())
        )
        route_groups_meta = _collect_custom_and_redirect_routes(inventory, res_tables, sanctum_detected=sanctum_effective)
        cors_creds, cors_origins = _extract_cors_settings(inventory)
        has_api_custom = bool(route_groups_meta["api_custom"])
        has_web_routes = bool(
            route_groups_meta["web_custom"]
            or route_groups_meta["redirects"]
            or route_groups_meta["fallbacks"]
            or runtime_caps["has_csrf_cookie"]
            or runtime_caps["has_storage_compat"]
        )

        _emit_go_compat_artifacts(
            inventory,
            _write,
            existing_root=t_root,
            route_imports=route_imports,
            route_regs=route_regs,
            sanctum_route_regs=sanctum_route_regs,
            mod_name=mod_name,
        )

        if sanctum_effective:
            _emit_sanctum_go(_write, eff_tables=eff_tables, user_morph=user_morph_go)
            _emit_go_auth_handler(eff_tables, _write, user_morph=user_morph_go)
            auth_imp = f'\t"{mod_name}/handlers/auth"'
            if auth_imp not in route_imports:
                route_imports.append(auth_imp)
            if not any('"/login"' in r for r in route_regs):
                route_regs.append('\t__GRP__.Post("/login", auth.Login)')
            if not any('"/logout"' in r for r in sanctum_route_regs):
                sanctum_route_regs.append('\t__GRP__.Post("/logout", auth.Logout)')
            if not any('"/user"' in r for r in sanctum_route_regs):
                sanctum_route_regs.append('\t__GRP__.Get("/user", auth.User)')

        if runtime_caps["has_rbac"]:
            _write(
                "middleware/rbac.go",
                _rbac_go_source(
                    eff_tables,
                    user_morph=user_morph_go,
                    mod_name=mod_name,
                    has_policies=has_policies_go,
                    has_gate_before=has_gate_before_go,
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
                    if c_rbac:
                        tgt_list = go_rbac_route_groups.setdefault(c_rbac, [])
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
            rbac_blocks: list[str] = []
            for r_idx, (rules_t, grp_lines) in enumerate(sorted(go_rbac_route_groups.items())):
                args_lit = ", ".join(_go_escape(rule) for rule in rules_t)
                grp_var = f"rbacAPI{r_idx}"
                dedup_grp = _dedup_route_lines([ln.replace("__GRP__", grp_var) for ln in grp_lines], seen_go_routes, is_rust=False)
                if dedup_grp:
                    rbac_blocks.append(f"\t{grp_var} := authAPI.Middleware(middleware.RequireRoleOrPermission({args_lit}))")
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
                "use laravel::db::AnyTransaction;",
                "",
                "pub async fn migrate(tx: &mut AnyTransaction<'_>) -> laravel::Result<()> {",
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
            db_driver_rs = str(
                ((inventory.get("tenancy_and_databases") or {}).get("default_connection"))
                or ((inventory.get("database") or {}).get("driver"))
                or "postgresql"
            )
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
                "use laravel::db::AnyTransaction;",
                "",
                "pub async fn migrate(tx: &mut AnyTransaction<'_>) -> laravel::Result<()> {",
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
                "use laravel::db::AnyTransaction;",
                "",
                "pub async fn migrate(tx: &mut AnyTransaction<'_>) -> laravel::Result<()> {",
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
                morph_map = (inventory.get("data_compatibility") or {}).get("morph_map") or (inventory.get("model_details") or {}).get("morph_map") or {}
                morph_alias_rs = None
                if isinstance(morph_map, dict):
                    for mk, mv in morph_map.items():
                        mv_s = str(mv).strip()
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
        r_rbac_route_groups: dict[tuple[str, ...], list[str]] = {}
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
            default_per_page_rs: int = int(traits_rs.get("per_page") or 15)
            requires_sanctum_rs: bool = traits_rs["requires_sanctum"]
            route_authz_rules_rs: list[str] = list(traits_rs.get("route_authz_rules") or [])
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
            has_dec = any("DECIMAL" in str(cm.get("type") or "").upper() or "NUMERIC" in str(cm.get("type") or "").upper() for _, cm in writable_cols)
            input_fields: list[str] = []
            update_input_fields: list[str] = []
            sample_json_fields: list[str] = []
            req_rs_fields: list[str] = []
            filter_cols_rs, sort_cols_rs = _compute_filter_sort_cols(cols, traits_rs["hidden_cols"], traits_rs, pk_cols)
            has_restore_rs = bool(traits_rs.get("has_restore_action") and soft_deletes_rs and has_single_pk_rs)
            hashed_col_specs_rs: list[tuple[str, bool]] = []
            for cn, cm in writable_cols:
                raw_rs = col_rules.get(cn, [])
                raw_upd = upd_col_rules_rs.get(cn, [r for r in raw_rs if r != "required"])
                opt = ("nullable" in raw_rs) or ("sometimes" in raw_rs) or (not bool(cm.get("notnull", True)))
                rt, col_imps_rs = _col_rust_type(cn, cm, False, force_nullable=opt)
                if cm.get("hashed_cast"):
                    hashed_col_specs_rs.append((cn, rt.startswith("Option<")))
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
                                fn = "min_value" if is_num_c else ("min_items" if is_arr_c else "min_length")
                                attrs.append(f"{fn}({mm.group(0)})")
                        elif r.startswith("max:"):
                            pat_num = r"-?\d+(?:\.\d+)?" if is_num_c else r"-?\d+"
                            mm = re.match(pat_num, r.split(":", 1)[1].strip())
                            if mm:
                                fn = "max_value" if is_num_c else ("max_items" if is_arr_c else "max_length")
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
                        elif r.startswith(("required_if:", "required_unless:", "prohibited_if:", "prohibited_unless:")):
                            fn_r, rest_r = r.split(":", 1)
                            parts_r = [p.strip() for p in rest_r.split(",") if p.strip()]
                            if len(parts_r) >= 2 and parts_r[0] in writable_names_rs:
                                attrs.append(f"{fn_r}({parts_r[0]}, {_go_escape(parts_r[1])})")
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
                    upd_attrs.append(f'unique("{tbl}", "{cn}", ignore = route::<{m_name}>("id"){filter_clause})')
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
                rs_wk_lit = ", ".join(_go_escape(wk) for wk in resource_wire_keys_rs)
                rh_lines.extend([
                    f"const RESOURCE_WIRE_KEYS: &[&str] = &[{rs_wk_lit}];",
                    "",
                    f"fn to_resource_value(item: &{m_name}) -> serde_json::Value {{",
                    "    let src = serde_json::to_value(item).unwrap_or_else(|_| json!({}));",
                    "    let Some(obj) = src.as_object() else {",
                    "        return json!({});",
                    "    };",
                    "    let mut out = serde_json::Map::new();",
                    "    for k in RESOURCE_WIRE_KEYS {",
                    "        out.insert((*k).to_string(), obj.get(*k).cloned().unwrap_or(serde_json::Value::Null));",
                    "    }",
                    "    serde_json::Value::Object(out)",
                    "}",
                    "",
                ])

            def _rs_wrap_expr(val_expr: str) -> str:
                if not has_wire_proj_rs:
                    return val_expr
                proj = f"to_resource_value(&{val_expr})"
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

            def _rs_base_query(var_name: str = "q", include_request_tenant: bool = True, *, skip_soft_delete: bool = False) -> list[str]:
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
                rl.append(f"    let mut {var_name} = {m_name}::query();")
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
            rs_index_query_init = _rs_base_query("q", include_request_tenant=True, skip_soft_delete=soft_deletes_rs)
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
                        "                    let mut out = serde_json::Map::new();",
                        "                    for k in RESOURCE_WIRE_KEYS {",
                        "                        out.insert((*k).to_string(), obj.get(*k).cloned().unwrap_or(serde_json::Value::Null));",
                        "                    }",
                        "                    *item_val = serde_json::Value::Object(out);",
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
                        "    let projected: Vec<serde_json::Value> = items.iter().map(to_resource_value).collect();",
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
            if has_single_pk_rs:
                show_sig_rs = (
                    "pub async fn show(Params(params): Params<HashMap<String, String>>, request: Request) -> laravel::Result<Response> {"
                    if nested_p_rs
                    else f"pub async fn show(Params(id): Params<{lookup_rust_t}>, {'request' if (has_tenant_rs and tenant_col_rs) else '_request'}: Request) -> laravel::Result<Response> {{"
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
                    *_rs_base_query("q", include_request_tenant=True),
                    *comp_filters_rs,
                    f"    let item: {m_name} = q.first().await?.or_abort(404)?;",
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
                        f"    let hashed_upd_{h_cn}: Option<String> = match form.{h_cn}.as_ref() {{ Some(Some(v)) => Some(hash::make(v).await?.to_string()), _ => None }};"
                    )
                    extra_create_fields_rs.append(f"{h_cn}: hashed_{h_cn}")
                    extra_upd_chains_rs.append(f"if let Some(hv) = hashed_upd_{h_cn} {{ item.update().{h_cn}(Some(hv)).await?; }}")
                else:
                    hashed_prep_rs.append(f"    let hashed_{h_cn} = hash::make(&form.{h_cn}).await?.to_string();")
                    hashed_upd_prep_rs.append(
                        f"    let hashed_upd_{h_cn}: Option<String> = match form.{h_cn}.as_ref() {{ Some(v) => Some(hash::make(v).await?.to_string()), None => None }};"
                    )
                    extra_create_fields_rs.append(f"{h_cn}: hashed_{h_cn}")
                    extra_upd_chains_rs.append(f"if let Some(hv) = hashed_upd_{h_cn} {{ item.update().{h_cn}(hv).await?; }}")
            if has_tenant_rs and tenant_col_rs:
                tid_create_arg = "Some(tenant_val.clone())" if tenant_rs_col_opt else "tenant_val.clone()"
                extra_create_fields_rs.append(f"{tenant_col_rs}: {tid_create_arg}")
            if nested_p_rs:
                pid_create_arg = "Some(parent_val.clone())" if np_col_opt_rs else "parent_val.clone()"
                extra_create_fields_rs.append(f"{nested_p_rs['parent_fk']}: {pid_create_arg}")

            needs_req_store_rs = bool((has_tenant_rs and tenant_col_rs) or nested_p_rs)
            if needs_req_store_rs or has_hashed_cols_rs:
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
                        f"    let form: Update{m_name} = request.validate::<Update{m_name}>().await?;",
                        *hashed_upd_prep_rs,
                        f"    item.update().fill(&form){upd_extra_chain}.await?;",
                        *[f"    {ln}" for ln in extra_upd_chains_rs],
                        *_rs_base_query("q_ref", include_request_tenant=False),
                        f'    let refreshed: {m_name} = q_ref.filter(col("{pk_col}").eq(item.{pk_col}{".clone()" if _col_rust_type(pk_col, cols.get(pk_col, {}), True, force_nullable=False)[0] == "String" else ""})).first().await?.or_abort(404)?;',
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
                        f"    Ok(Json({_rs_wrap_expr('item')}).into_response())",
                        "}",
                    ])
                del_sig_rs = (
                    "pub async fn destroy(Params(params): Params<HashMap<String, String>>, request: Request) -> laravel::Result<Response> {"
                    if nested_p_rs
                    else f"pub async fn destroy(Params(id): Params<{lookup_rust_t}>, {'request' if (has_tenant_rs and tenant_col_rs) else '_request'}: Request) -> laravel::Result<Response> {{"
                )
                rh_lines.extend([
                    "",
                    del_sig_rs,
                    *upd_id_bind,
                    *_rs_base_query("q", include_request_tenant=True),
                    f'    let item: {m_name} = q.filter(col("{lookup_col_rs}").eq(id)).first().await?.or_abort(404)?;',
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
                        *_rs_base_query("q", include_request_tenant=True),
                        *comp_filters_rs,
                        f"    let mut item: {m_name} = q.first().await?.or_abort(404)?;",
                        f"    let form: Update{m_name} = request.validate::<Update{m_name}>().await?;",
                        "    item.update().fill(&form).await?;",
                        *_rs_base_query("q_ref", include_request_tenant=False),
                        *comp_filters_ref_rs,
                        f"    let refreshed: {m_name} = q_ref.first().await?.or_abort(404)?;",
                        f"    Ok(Json({_rs_wrap_expr('refreshed')}).into_response())",
                        "}",
                    ])
                else:
                    rh_lines.extend([
                        "",
                        "pub async fn update(Params(params): Params<HashMap<String, String>>, request: Request) -> laravel::Result<Response> {",
                        *_rs_base_query("q", include_request_tenant=True),
                        *comp_filters_rs,
                        f"    let item: {m_name} = q.first().await?.or_abort(404)?;",
                        f"    Ok(Json({_rs_wrap_expr('item')}).into_response())",
                        "}",
                    ])
                rh_lines.extend([
                    "",
                    "pub async fn destroy(Params(params): Params<HashMap<String, String>>, request: Request) -> laravel::Result<Response> {",
                    *_rs_base_query("q", include_request_tenant=True),
                    *comp_filters_rs,
                    f"    let item: {m_name} = q.first().await?.or_abort(404)?;",
                    "    db::transaction(async |_| item.delete().await).await?;",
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
                r_rbac_route_groups.setdefault(tuple(route_authz_rules_rs), [])
                if route_authz_rules_rs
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
        sanctum_effective_rs = bool(sanctum_detected_rs or r_sanctum_route_regs or r_rbac_route_groups or runtime_caps_rs["has_rbac"])
        route_groups_rs = _collect_custom_and_redirect_routes(inventory, res_tables, sanctum_detected=sanctum_effective_rs)
        cors_creds_rs, cors_origins_rs = _extract_cors_settings(inventory)
        has_api_custom_rs = bool(route_groups_rs["api_custom"])
        has_web_routes_rs = bool(
            route_groups_rs["web_custom"]
            or route_groups_rs["redirects"]
            or route_groups_rs["fallbacks"]
            or runtime_caps_rs["has_csrf_cookie"]
            or runtime_caps_rs["has_storage_compat"]
        )

        h_mod_txt = _emit_rust_compat_artifacts(
            inventory,
            _write,
            existing_root=t_root,
            h_mod_txt=h_mod_txt,
            r_route_imports=r_route_imports,
            r_route_regs=r_route_regs,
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
        if sanctum_detected_rs or r_sanctum_route_regs or r_rbac_route_groups or runtime_caps_rs["has_rbac"] or "personal_access_tokens" in eff_tables:
            _emit_sanctum_rust(_write, existing_root=t_root, eff_tables=eff_tables, user_morph=user_morph_rs)
            mw_mod_txt_rs = mw_mod_path_rs.read_text(encoding="utf-8") if mw_mod_path_rs.is_file() else mw_mod_txt_rs
            if not re.search(r"\b(?:pub\s+)?mod\s+sanctum\s*;", mw_mod_txt_rs):
                mw_mod_txt_rs += "\npub mod sanctum;\n"
            mw_added_any = True
            _emit_rust_auth_handler(eff_tables, _write, user_morph=user_morph_rs)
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

        if runtime_caps_rs["has_rbac"]:
            _write(
                "src/http/middleware/rbac.rs",
                _rbac_rust_source(
                    eff_tables,
                    list(r_rbac_route_groups.keys()),
                    user_morph=user_morph_rs,
                    has_policies=has_policies_rs,
                    has_gate_before=has_gate_before_rs,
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
                    if c_rbac:
                        tgt_list = r_rbac_route_groups.setdefault(c_rbac, [])
                    else:
                        tgt_list = r_sanctum_route_regs if cr["auth"] else r_route_regs
                    line = f"        {call_rs}"
                    tgt_list.append(line)
                    all_existing_rs = (*all_existing_rs, line)
                    added_custom_rs = True
                if added_custom_rs and "use crate::http::handlers::custom;" not in r_route_imports:
                    r_route_imports.append("use crate::http::handlers::custom;")

            r_mw_import: list[str] = []
            if r_sanctum_route_regs or r_rbac_route_groups:
                r_mw_import.append("use crate::http::middleware::sanctum::require_sanctum_bearer;")
            if runtime_caps_rs["has_throttle"]:
                r_mw_import.append("use crate::http::middleware::throttle::throttle_api;")
            rbac_fn_names_rs: list[str] = []
            for rules_t in sorted(r_rbac_route_groups.keys()):
                fn_rb = _rust_authz_fn_name(rules_t)
                if fn_rb not in rbac_fn_names_rs:
                    rbac_fn_names_rs.append(fn_rb)
            if rbac_fn_names_rs:
                r_mw_import.append(f"use crate::http::middleware::rbac::{{{', '.join(rbac_fn_names_rs)}}};")

            r_rbac_blocks: list[str] = []
            for rules_t, grp_lines in sorted(r_rbac_route_groups.items()):
                fn_rb = _rust_authz_fn_name(rules_t)
                r_rbac_blocks.append(f"        route.middleware({fn_rb}).group(|route| {{")
                r_rbac_blocks.extend("    " + ln for ln in grp_lines)
                r_rbac_blocks.append("        });")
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

            seen_rs_routes: set[tuple[str, str]] = {("GET", "/version"), ("GET", "/health")}
            dedup_pub_rs = _dedup_route_lines(r_route_regs, seen_rs_routes, is_rust=True)
            dedup_sanctum_rs = _dedup_route_lines(r_sanctum_route_regs, seen_rs_routes, is_rust=True)
            dedup_rbac_blocks: list[str] = []
            for rules_t, grp_lines in sorted(r_rbac_route_groups.items()):
                fn_rb = _rust_authz_fn_name(rules_t)
                filtered_grp = _dedup_route_lines(["    " + ln for ln in grp_lines], seen_rs_routes, is_rust=True)
                if filtered_grp:
                    dedup_rbac_blocks.append(f"        route.middleware({fn_rb}).group(|route| {{")
                    dedup_rbac_blocks.extend(filtered_grp)
                    dedup_rbac_blocks.append("        });")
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


def _sanctum_go_source(eff_tables: dict[str, Any] | None = None, user_morph: str = "App\\\\Models\\\\User") -> str:
    is_str_pk, go_uid_t, _ = _users_pk_spec(eff_tables or {})
    u_pk_col = _users_pk_col(eff_tables or {})
    uid_zero_check = 'uid != ""' if is_str_pk else "id > 0"
    uid_param = "id" if not is_str_pk else "uid"
    uid_ret = (
        f"func SanctumUserID(r *web.Request) ({go_uid_t}, bool) {{\n\t{uid_param}, ok := r.Value(sanctumUserIDKey).({go_uid_t})\n\treturn {uid_param}, ok && {uid_zero_check}\n}}"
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
                "// SanctumUserID returns the authenticated tokenable ID attached by RequireSanctumBearer.",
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
                "// RequireSanctumBearer authenticates Laravel Sanctum `{id}|{plainText}` tokens against personal_access_tokens and enforces optional abilities.",
                "func RequireSanctumBearer(requiredAbilities ...string) web.Middleware {",
                "\treturn web.MiddlewareFunc(func(r *web.Request, next web.Next) *web.Response {",
                '\t\tauthHdr := r.Header.Get("Authorization")',
                '\t\tif !strings.HasPrefix(authHdr, "Bearer ") {',
                '\t\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
                "\t\t}",
                '\t\trawToken := strings.TrimSpace(strings.TrimPrefix(authHdr, "Bearer "))',
                '\t\tidPart, secret, ok := strings.Cut(rawToken, "|")',
                '\t\tif !ok || secret == "" {',
                '\t\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
                "\t\t}",
                "\t\ttokenID, err := strconv.ParseInt(idPart, 10, 64)",
                "\t\tif err != nil || tokenID <= 0 {",
                '\t\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
                "\t\t}",
                "\t\trow, err := db.SelectOne[sanctumTokenRow](",
                "\t\t\tr,",
                '\t\t\t"SELECT tokenable_type, tokenable_id, token, abilities FROM personal_access_tokens WHERE id = ? AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)",',
                "\t\t\ttokenID,",
                "\t\t)",
                "\t\tif err != nil {",
                '\t\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
                "\t\t}",
                "\t\tsum := sha256.Sum256([]byte(secret))",
                "\t\tdigest := hex.EncodeToString(sum[:])",
                "\t\tif subtle.ConstantTimeCompare([]byte(digest), []byte(strings.ToLower(row.Token))) != 1 {",
                '\t\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
                "\t\t}",
                f'\t\tif strings.HasSuffix(row.TokenableType, "\\\\User") || row.TokenableType == "{user_morph}" {{',
                f'\t\t\tuserCnt, uerr := db.SelectOne[sanctumUserCount](r, "SELECT COUNT(*) AS cnt FROM users WHERE {u_pk_col} = ?", row.TokenableID)',
                "\t\t\tif uerr == nil && userCnt.Cnt == 0 {",
                '\t\t\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
                "\t\t\t}",
                "\t\t}",
                "\t\tvar abilities []string",
                '\t\tif row.Abilities != nil && strings.TrimSpace(*row.Abilities) != "" {',
                "\t\t\t_ = json.Unmarshal([]byte(*row.Abilities), &abilities)",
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
                '\t\t_, _ = db.Exec(r, "UPDATE personal_access_tokens SET last_used_at = CURRENT_TIMESTAMP WHERE id = ?", tokenID)',
                "\t\tctx := context.WithValue(r, sanctumUserIDKey, row.TokenableID)",
                "\t\tctx = context.WithValue(ctx, sanctumAbilitiesKey, abilities)",
                "\t\treturn next(r.WithContext(ctx))",
                "\t})",
                "}",
            ]
        )
        + "\n"
    )


def _sanctum_rust_source(eff_tables: dict[str, Any] | None = None, user_morph: str = "App\\\\Models\\\\User") -> str:
    _, _, rs_uid_t = _users_pk_spec(eff_tables or {})
    u_pk_col = _users_pk_col(eff_tables or {})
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
                "fn unauth_response() -> Response {",
                '    (StatusCode::UNAUTHORIZED, Json(serde_json::json!({ "message": "Unauthenticated." }))).into_response()',
                "}",
                "",
                "fn forbidden_ability_response() -> Response {",
                '    (StatusCode::FORBIDDEN, Json(serde_json::json!({ "message": "Invalid ability provided." }))).into_response()',
                "}",
                "",
                f"pub async fn verify_sanctum_user_id(request: &Request) -> laravel::Result<Option<{rs_uid_t}>> {{",
                '    let raw = request.header("authorization").unwrap_or("").trim();',
                '    let Some(token) = raw.strip_prefix("Bearer ").map(str::trim) else { return Ok(None); };',
                "    let Some((id_str, secret)) = token.split_once('|') else { return Ok(None); };",
                "    let Ok(token_id) = id_str.parse::<i64>() else { return Ok(None); };",
                "    if token_id <= 0 || secret.is_empty() { return Ok(None); }",
                "    let row: Option<SanctumTokenRow> = db::query!(",
                '        "SELECT tokenable_type, tokenable_id, token, abilities FROM personal_access_tokens WHERE id = {token_id} AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)"',
                "    ).select_one_as().await?;",
                "    let Some(tok_row) = row else { return Ok(None); };",
                "    let expected_hex = sha256_hex(secret.as_bytes());",
                "    if !constant_time_eq(expected_hex.as_bytes(), tok_row.token.to_ascii_lowercase().as_bytes()) {",
                "        return Ok(None);",
                "    }",
                "    Ok(Some(tok_row.tokenable_id))",
                "}",
                "",
                "pub async fn check_sanctum_token(request: &Request, required_abilities: &[&str]) -> laravel::Result<Option<Response>> {",
                '    let raw = request.header("authorization").unwrap_or("").trim();',
                '    let Some(token) = raw.strip_prefix("Bearer ").map(str::trim) else { return Ok(Some(unauth_response())); };',
                "    let Some((id_str, secret)) = token.split_once('|') else { return Ok(Some(unauth_response())); };",
                "    let Ok(token_id) = id_str.parse::<i64>() else { return Ok(Some(unauth_response())); };",
                "    if token_id <= 0 || secret.is_empty() { return Ok(Some(unauth_response())); }",
                "    let row: Option<SanctumTokenRow> = db::query!(",
                '        "SELECT tokenable_type, tokenable_id, token, abilities FROM personal_access_tokens WHERE id = {token_id} AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)"',
                "    ).select_one_as().await?;",
                "    let Some(tok_row) = row else { return Ok(Some(unauth_response())); };",
                "    let expected_hex = sha256_hex(secret.as_bytes());",
                "    if !constant_time_eq(expected_hex.as_bytes(), tok_row.token.to_ascii_lowercase().as_bytes()) {",
                "        return Ok(Some(unauth_response()));",
                "    }",
                f'    if tok_row.tokenable_type.ends_with("\\\\User") || tok_row.tokenable_type == "{user_morph}" {{',
                "        let uid = tok_row.tokenable_id;",
                f'        let cnt: Option<i64> = db::query!("SELECT COUNT(*) FROM users WHERE {u_pk_col} = {{uid}}").scalar().await?;',
                "        if cnt == Some(0) {",
                "            return Ok(Some(unauth_response()));",
                "        }",
                "    }",
                "    if !required_abilities.is_empty() {",
                '        let ab_list: Vec<String> = tok_row.abilities.as_deref().and_then(|s| serde_json::from_str(s).ok()).unwrap_or_default();',
                '        if !ab_list.iter().any(|a| a == "*") {',
                "            for req_ab in required_abilities {",
                "                if !ab_list.iter().any(|a| a == req_ab) {",
                "                    return Ok(Some(forbidden_ability_response()));",
                "                }",
                "            }",
                "        }",
                "    }",
                '    let _ = db::query!("UPDATE personal_access_tokens SET last_used_at = CURRENT_TIMESTAMP WHERE id = {token_id}").update().await;',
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
) -> None:
    """M76: Emit Go Crypt/Signed-URL helpers, Policy stubs, and constant-time HMAC inbound webhook handlers when audited."""
    dc = inventory.get("data_compatibility") or {}
    enc = dc.get("encryption") or {}
    auth_t = dc.get("auth_tokens") or {}
    needs_crypto = bool(enc.get("encrypted_model_fields") or enc.get("crypt_call_files") or auth_t.get("signed_url_files"))
    if needs_crypto:
        c_lines = [
            "package helpers",
            "",
            "import (",
            '\t"go.laravel.com/crypt"',
            '\t"go.laravel.com/hash"',
            '\t"go.laravel.com/web"',
            ")",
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
        wh_lines = [
            "package webhooks",
            "",
            "import (",
            '\t"crypto/hmac"',
            '\t"crypto/sha256"',
            '\t"crypto/subtle"',
            '\t"encoding/hex"',
            '\t"io"',
            '\t"os"',
            '\t"strings"',
            "",
            '\t"go.laravel.com/web"',
            ")",
            "",
            "// VerifyHMACSignature performs constant-time HMAC-SHA256 verification against WEBHOOK_SECRET.",
            "func VerifyHMACSignature(payload []byte, headerSig string, secret string) bool {",
            '\tif secret == "" || headerSig == "" {',
            "\t\treturn false",
            "\t}",
            '\tprovided := strings.TrimSpace(strings.TrimPrefix(headerSig, "sha256="))',
            "\tmac := hmac.New(sha256.New, []byte(secret))",
            "\t_, _ = mac.Write(payload)",
            "\texpected := hex.EncodeToString(mac.Sum(nil))",
            "\treturn subtle.ConstantTimeCompare([]byte(strings.ToLower(provided)), []byte(expected)) == 1",
            "}",
            "",
            "func HandleInbound(r *web.Request) *web.Response {",
            "\traw, err := io.ReadAll(r.Body)",
            "\tif err != nil {",
            "\t\treturn web.Fail(err)",
            "\t}",
            '\tsecret := os.Getenv("WEBHOOK_SECRET")',
            '\tpathLow := strings.ToLower(r.URL.Path)',
            '\tfor _, prov := range []struct{ key, env string }{{"stripe", "STRIPE_WEBHOOK_SECRET"}, {"github", "GITHUB_WEBHOOK_SECRET"}, {"shopify", "SHOPIFY_WEBHOOK_SECRET"}, {"paddle", "PADDLE_WEBHOOK_SECRET"}, {"lemon", "LEMON_SQUEEZY_WEBHOOK_SECRET"}} {',
            '\t\tif strings.Contains(pathLow, prov.key) {',
            '\t\t\tif ps := strings.TrimSpace(os.Getenv(prov.env)); ps != "" {',
            '\t\t\t\tsecret = ps',
            '\t\t\t}',
            '\t\t\tbreak',
            '\t\t}',
            '\t}',
            '\tsig := r.Header.Get("X-Webhook-Signature")',
            "\tif sig == \"\" {",
            '\t\tsig = r.Header.Get("X-Hub-Signature-256")',
            "\t}",
            '\tif sig == "" { sig = r.Header.Get("Stripe-Signature") }',
            "\tif !VerifyHMACSignature(raw, sig, secret) {",
            '\t\treturn web.JSON(map[string]string{"message": "Invalid webhook signature."}).WithStatus(401)',
            "\t}",
            '\tpayloadStr := strings.TrimSpace(string(raw))',
            '\teventType := "webhook.received"',
            '\tif strings.Contains(payloadStr, `"event"`) || strings.Contains(payloadStr, `"type"`) {',
            '\t\teventType = r.URL.Path',
            '\t}',
            '\treturn web.JSON(map[string]any{"accepted": true, "processed": true, "event": eventType, "payload_bytes": len(raw)})',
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
) -> str:
    """M76: Emit Rust Crypt/Signed-URL helpers, Policy stubs, and constant-time HMAC webhook handlers when audited."""
    dc = inventory.get("data_compatibility") or {}
    enc = dc.get("encryption") or {}
    auth_t = dc.get("auth_tokens") or {}
    if enc.get("encrypted_model_fields") or enc.get("crypt_call_files") or auth_t.get("signed_url_files"):
        c_lines = [
            "use laravel::http::Request;",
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
        wh_lines = [
            "use laravel::prelude::*;",
            "use serde_json::json;",
            "",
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
            "fn hmac_sha256_hex(secret: &[u8], payload: &[u8]) -> String {",
            "    let mut key_block = [0u8; 64];",
            "    if secret.len() > 64 { key_block[..32].copy_from_slice(&sha256_raw(secret)); } else { key_block[..secret.len()].copy_from_slice(secret); }",
            "    let mut ipad = Vec::with_capacity(64 + payload.len());",
            "    let mut opad = Vec::with_capacity(96);",
            "    for b in key_block { ipad.push(b ^ 0x36); opad.push(b ^ 0x5c); }",
            "    ipad.extend_from_slice(payload);",
            "    opad.extend_from_slice(&sha256_raw(&ipad));",
            '    sha256_raw(&opad).iter().map(|b| format!("{b:02x}")).collect()',
            "}",
            "",
            "fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {",
            "    if a.len() != b.len() { return false; }",
            "    a.iter().zip(b.iter()).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0",
            "}",
            "",
            "pub async fn handle_inbound(request: Request) -> laravel::Result<Response> {",
            '    let uri_low = request.uri().path().to_ascii_lowercase();',
            '    let mut secret = std::env::var("WEBHOOK_SECRET").unwrap_or_default();',
            '    for (prov, env_k) in [("stripe", "STRIPE_WEBHOOK_SECRET"), ("github", "GITHUB_WEBHOOK_SECRET"), ("shopify", "SHOPIFY_WEBHOOK_SECRET"), ("paddle", "PADDLE_WEBHOOK_SECRET")] {',
            '        if uri_low.contains(prov) {',
            '            if let Ok(pv) = std::env::var(env_k) {',
            '                if !pv.trim().is_empty() { secret = pv; }',
            '            }',
            '            break;',
            '        }',
            '    }',
            '    let sig_raw = request.header("x-webhook-signature").or_else(|| request.header("x-hub-signature-256")).or_else(|| request.header("stripe-signature")).unwrap_or("");',
            '    let provided = sig_raw.trim().strip_prefix("sha256=").unwrap_or(sig_raw.trim());',
            "    let raw_bytes: &[u8] = request.content().map_or(&[][..], |b| b.as_ref());",
            "    if secret.is_empty() || provided.is_empty() {",
            '        return Ok((StatusCode::UNAUTHORIZED, Json(json!({ "message": "Invalid webhook signature." }))).into_response());',
            "    }",
            "    let expected = hmac_sha256_hex(secret.as_bytes(), raw_bytes);",
            "    if !constant_time_eq(provided.to_ascii_lowercase().as_bytes(), expected.as_bytes()) {",
            '        return Ok((StatusCode::UNAUTHORIZED, Json(json!({ "message": "Invalid webhook signature." }))).into_response());',
            "    }",
            '    Ok(Json(json!({ "accepted": true, "processed": true, "event": uri_low, "payload_bytes": raw_bytes.len() })).into_response())',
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
) -> None:
    _write("middleware/sanctum.go", _sanctum_go_source(eff_tables, user_morph=user_morph))


def _emit_go_auth_handler(
    eff_tables: dict[str, Any],
    _write,
    *,
    user_morph: str = "App\\\\Models\\\\User",
) -> None:
    """Emit Go Sanctum login/logout/user endpoints verifying PHP $2y$ passwords and minting {id}|{plainText} tokens."""
    u_cols = (eff_tables.get("users") or {}).get("columns") or {}
    is_str_pk, go_uid_t, _ = _users_pk_spec(eff_tables)
    u_pk_col = _users_pk_col(eff_tables)
    uid_zero_expr = '""' if is_str_pk else "0"
    has_name = "name" in u_cols or not u_cols
    has_deleted = "deleted_at" in u_cols
    select_cols = f"{u_pk_col}, name, email, password" if has_name else f"{u_pk_col}, email, password"
    user_select_cols = f"{u_pk_col}, name, email" if has_name else f"{u_pk_col}, email"
    soft_clause = " AND deleted_at IS NULL" if has_deleted else ""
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
        "",
        "type authUserRow struct {",
        f'\tID       {go_uid_t} `db:"{u_pk_col}" json:"{u_pk_col}"`',
        *(['\tName     string `db:"name" json:"name"`'] if has_name else []),
        '\tEmail    string `db:"email" json:"email"`',
        '\tPassword string `db:"password" json:"-"`',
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
        "func Login(r *web.Request) *web.Response {",
        "\tform, err := r.Validate[LoginInput]()",
        "\tif err != nil {",
        "\t\treturn web.Fail(err)",
        "\t}",
        "\tu, err := db.SelectOne[authUserRow](",
        "\t\tr,",
        f'\t\t"SELECT {select_cols} FROM users WHERE LOWER(email) = ?{soft_clause} LIMIT 1",',
        "\t\tstrings.ToLower(strings.TrimSpace(form.Email)),",
        "\t)",
        "\tif err != nil || !hash.Check(form.Password, u.Password) {",
        "\t\treturn web.JSON(map[string]any{",
        '\t\t\t"message": "The provided credentials are incorrect.",',
        '\t\t\t"errors":  map[string][]string{"email": {"The provided credentials are incorrect."}},',
        "\t\t}).WithStatus(422)",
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
        f'\t\t"tokenable_type": "{user_morph}",',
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
        '\treturn web.JSON(map[string]any{"logged_out": true})',
        "}",
        "",
        "func User(r *web.Request) *web.Response {",
        "\t_, uid, ok := verifyBearerTokenOwner(r)",
        "\tif !ok {",
        '\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
        "\t}",
        f'\tu, err := db.SelectOne[authUserRow](r, "SELECT {user_select_cols}, \'\' AS password FROM users WHERE {u_pk_col} = ?{soft_clause} LIMIT 1", uid)',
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
) -> None:
    """Emit Go web/redirect/fallback/csrf-cookie/storage routes with session and CSRF middleware while preserving existing root routes."""
    web_custom = route_groups_meta.get("web_custom", [])
    redirects = route_groups_meta.get("redirects", [])
    fallbacks = route_groups_meta.get("fallbacks", [])
    has_stub_refs = any(not (wc.get("view") or wc.get("inertia")) for wc in web_custom)
    has_web_group_routes = bool(has_csrf_cookie or has_storage_compat or redirects or web_custom)
    has_web_pkg = bool(
        redirects
        or fallbacks
        or has_csrf_cookie
        or any(wc.get("view") or wc.get("inertia") for wc in web_custom)
    )
    has_inertia = any(wc.get("inertia") for wc in web_custom)
    std_imps = (
        ['\t"crypto/rand"', '\t"encoding/hex"', '\t"net/http"', '\t"strings"', ""]
        if has_csrf_cookie
        else (['\t"encoding/json"', '\t"os"', '\t"strings"', ""] if has_inertia else [])
    )
    if has_csrf_cookie and has_inertia:
        std_imps = ['\t"crypto/rand"', '\t"encoding/hex"', '\t"encoding/json"', '\t"net/http"', '\t"os"', '\t"strings"', ""]
    except_items = [str(e).strip().lstrip("/") for e in (csrf_except or []) if str(e).strip().lstrip("/") and str(e).strip() != "*"]
    except_lit = ", ".join(_go_escape(e) for e in except_items)
    csrf_expr = f"sdkmw.ValidateCSRFToken{{Except: []string{{{except_lit}}}}}" if except_items else "sdkmw.ValidateCSRFToken{}"
    route_var = "webGroup" if has_web_group_routes else "route"
    lines = [
        "package routes",
        "",
        "import (",
        *std_imps,
        *(['\tsdkmw "go.laravel.com/middleware"'] if has_web_group_routes else []),
        '\t"go.laravel.com/routing"',
        *(['\t"go.laravel.com/web"'] if has_web_pkg else []),
        *(
            [
                "",
                *([f'\t"{mod_name}/handlers/custom"'] if has_stub_refs else []),
                *([f'\t"{mod_name}/handlers/storage_compat"'] if has_storage_compat else []),
            ]
            if (has_stub_refs or has_storage_compat)
            else []
        ),
        ")",
        "",
        *(
            [
                "func renderInertiaOrShell(r *web.Request, component string, assetVersion string) *web.Response {",
                '\treqVer := strings.TrimSpace(r.Header.Get("X-Inertia-Version"))',
                '\tif r.Header.Get("X-Inertia") == "true" && assetVersion != "" && reqVer != "" && reqVer != assetVersion {',
                '\t\treturn web.NoContent().WithStatus(409).WithHeader("X-Inertia-Location", r.URL.RequestURI())',
                "\t}",
                '\tsharedAuth := map[string]any{"user": nil}',
                '\tpage := map[string]any{',
                '\t\t"component": component,',
                '\t\t"props": map[string]any{"auth": sharedAuth, "flash": map[string]any{}},',
                '\t\t"url": r.URL.Path,',
                '\t\t"version": assetVersion,',
                "\t}",
                '\tif r.Header.Get("X-Inertia") == "true" {',
                '\t\treturn web.JSON(page).WithHeader("X-Inertia", "true").WithHeader("Vary", "X-Inertia")',
                "\t}",
                '\tencoded, _ := json.Marshal(page)',
                '\thtml := `<!doctype html><html><body><div id="app" data-page=\'` + string(encoded) + `\'></div></body></html>`',
                '\treturn web.HTML(html)',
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
            "\t\tvar buf [20]byte",
            "\t\t_, _ = rand.Read(buf[:])",
            '\t\tisHTTPS := r.TLS != nil || strings.EqualFold(r.Header.Get("X-Forwarded-Proto"), "https")',
            "\t\treturn web.NoContent().WithCookie(&http.Cookie{",
            '\t\t\tName:     "XSRF-TOKEN",',
            "\t\t\tValue:    hex.EncodeToString(buf[:]),",
            '\t\t\tPath:     "/",',
            "\t\t\tHttpOnly: false,",
            "\t\t\tSecure:   isHTTPS,",
            "\t\t\tSameSite: http.SameSiteLaxMode,",
            "\t\t})",
            "\t})",
        ])
    if has_storage_compat:
        lines.append(f'\t{route_var}.Get("/storage/{{path...}}", storage_compat.ServePublic)')
        lines.append(f'\t{route_var}.Get("/storage/download/{{path...}}", storage_compat.DownloadPublic)')
        lines.append(f'\t{route_var}.Get("/storage/presign/{{path...}}", storage_compat.PresignPublic)')
    for rd in redirects:
        lines.append(
            f'\t{route_var}.Get({_go_escape(rd["from"])}, func(*web.Request) *web.Response {{ return web.Redirect({_go_escape(rd["to"])}).WithStatus({int(rd["status"])}) }})'
        )
    for wc in web_custom:
        u = "/" + wc["uri"].strip("/")
        if wc.get("inertia"):
            comp = str(wc["inertia"])
            lines.append(
                f'\t{route_var}.Get({_go_escape(u)}, func(r *web.Request) *web.Response {{ return renderInertiaOrShell(r, {_go_escape(comp)}, strings.TrimSpace(os.Getenv("INERTIA_ASSET_VERSION"))) }})'
            )
        elif wc.get("view"):
            comp = str(wc["view"])
            lines.append(
                f'\t{route_var}.Get({_go_escape(u)}, func(*web.Request) *web.Response {{ return web.HTML("<!doctype html><html><body data-view=\\"{comp}\\"></body></html>") }})'
            )
        else:
            fn_c = "Custom" + _pascal_case(f"{wc['method']}_{re.sub(r'[^a-zA-Z0-9]+', '_', wc['uri'].strip('/'))}")
            c_methods = [m.upper() for m in (wc.get("methods") or [wc["method"]]) if str(m).strip()]
            if wc["method"] == "ANY" or "ANY" in c_methods:
                lines.append(f'\t{route_var}.Any({_go_escape(u)}, custom.{fn_c})')
            else:
                m_go = {"GET": "Get", "POST": "Post", "PUT": "Put", "PATCH": "Patch", "DELETE": "Delete"}.get(wc["method"], "Get")
                lines.append(f'\t{route_var}.{m_go}({_go_escape(u)}, custom.{fn_c})')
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
) -> None:
    """Emit Rust Sanctum login/logout/user handlers verifying PHP $2y$ passwords and minting tokens."""
    u_cols = (eff_tables.get("users") or {}).get("columns") or {}
    _, _, rs_uid_t = _users_pk_spec(eff_tables)
    u_pk_col = _users_pk_col(eff_tables)
    has_name = "name" in u_cols or not u_cols
    has_deleted = "deleted_at" in u_cols
    select_cols = f"{u_pk_col}, name, email, password" if has_name else f"{u_pk_col}, email, password"
    soft_clause = " AND deleted_at IS NULL" if has_deleted else ""
    lines = [
        "use laravel::db;",
        "use laravel::hash;",
        "use laravel::prelude::*;",
        "use serde::Serialize;",
        "use serde_json::json;",
        "",
        "#[laravel::input]",
        "#[validate(anyone)]",
        "pub struct LoginInput {",
        "    #[validate(required, email)]",
        "    pub email: String,",
        "    #[validate(required)]",
        "    pub password: String,",
        "    pub device_name: Option<String>,",
        "}",
        "",
        "#[derive(db::FromRow, Serialize)]",
        "struct AuthUserRow {",
        f"    {u_pk_col}: {rs_uid_t},",
        *(["    name: String,"] if has_name else []),
        "    email: String,",
        "    #[serde(skip_serializing)]",
        "    password: String,",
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
        "pub async fn login(Valid(form): Valid<LoginInput>) -> laravel::Result<Response> {",
        "    let email = form.email.trim().to_ascii_lowercase();",
        "    let row: Option<AuthUserRow> = db::query!(",
        f'        "SELECT {select_cols} FROM users WHERE LOWER(email) = {{email}}{soft_clause} LIMIT 1"',
        "    ).select_one_as().await?;",
        "    let Some(u) = row else {",
        '        return Ok((StatusCode::UNPROCESSABLE_ENTITY, Json(json!({ "message": "The provided credentials are incorrect.", "errors": { "email": ["The provided credentials are incorrect."] } }))).into_response());',
        "    };",
        "    if !hash::check(&form.password, &u.password).await {",
        '        return Ok((StatusCode::UNPROCESSABLE_ENTITY, Json(json!({ "message": "The provided credentials are incorrect.", "errors": { "email": ["The provided credentials are incorrect."] } }))).into_response());',
        "    }",
        "    let plain_secret = laravel::str::random(40);",
        "    let hashed = sha256_hex_raw(plain_secret.as_bytes());",
        '    let dev_name = form.device_name.clone().unwrap_or_else(|| "api-token".to_string());',
        '    let tok_id = db::table("personal_access_tokens")',
        "        .insert_get_id(",
        "            db::values! {",
        f'                tokenable_type: "{user_morph}",',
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
        '    Ok(Json(json!({ "logged_out": true })).into_response())',
        "}",
        "",
        "pub async fn user(request: Request) -> laravel::Result<Response> {",
        "    let Some((_, user_id)) = verified_bearer_owner(&request).await? else {",
        '        return Ok((StatusCode::UNAUTHORIZED, Json(json!({ "message": "Unauthenticated." }))).into_response());',
        "    };",
        f'    let u: Option<AuthUserRow> = db::query!("SELECT {select_cols} FROM users WHERE {u_pk_col} = {{user_id}}{soft_clause} LIMIT 1").select_one_as().await?;',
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
) -> None:
    """Emit Rust web/redirect/fallback/csrf-cookie/storage routes and wire CSRF exceptions without overwriting existing root routes."""
    web_custom = route_groups_rs.get("web_custom", [])
    redirects = route_groups_rs.get("redirects", [])
    fallbacks = route_groups_rs.get("fallbacks", [])
    has_stub_refs = any(not (wc.get("view") or wc.get("inertia")) for wc in web_custom)
    has_view_json = any(wc.get("view") or wc.get("inertia") for wc in web_custom)
    has_inertia_rs = any(wc.get("inertia") for wc in web_custom)
    needs_req_rs = bool(has_csrf_cookie or has_inertia_rs)

    body_lines: list[str] = []
    if has_csrf_cookie:
        body_lines.extend([
            '    route.get("/sanctum/csrf-cookie", async |request: Request| {',
            "        let tok = laravel::str::random(40);",
            '        let is_https = request.header("x-forwarded-proto").is_some_and(|p| p.eq_ignore_ascii_case("https")) || std::env::var("APP_URL").unwrap_or_default().starts_with("https://");',
            '        let sec = if is_https { "; Secure" } else { "" };',
            '        StatusCode::NO_CONTENT.into_response().with_header("set-cookie", format!("XSRF-TOKEN={tok}; Path=/; SameSite=Lax{sec}"))',
            "    });",
        ])
    if has_storage_compat:
        body_lines.append('    route.get("/storage/{*path}", storage_compat::serve_public);')
        body_lines.append('    route.get("/storage/download/{*path}", storage_compat::download_public);')
        body_lines.append('    route.get("/storage/presign/{*path}", storage_compat::presign_public);')
    for rd in redirects:
        if int(rd["status"]) == 301:
            body_lines.append(f'    route.permanent_redirect({_go_escape(rd["from"])}, {_go_escape(rd["to"])});')
        else:
            body_lines.append(f'    route.redirect({_go_escape(rd["from"])}, {_go_escape(rd["to"])});')
    for wc in web_custom:
        u = "/" + wc["uri"].strip("/")
        if wc.get("inertia"):
            comp = str(wc["inertia"])
            body_lines.extend([
                f'    route.get({_go_escape(u)}, async |request: Request| {{',
                '        let asset_ver = std::env::var("INERTIA_ASSET_VERSION").unwrap_or_default();',
                '        if request.header("x-inertia") == Some("true") && !asset_ver.is_empty() {',
                '            if let Some(rv) = request.header("x-inertia-version") {',
                '                if rv != asset_ver {',
                '                    return StatusCode::CONFLICT.into_response().with_header("x-inertia-location", request.uri().to_string());',
                '                }',
                '            }',
                '        }',
                f'        let page = json!({{ "component": {_go_escape(comp)}, "props": {{ "auth": {{ "user": serde_json::Value::Null }}, "flash": {{}} }}, "url": request.uri().path(), "version": asset_ver }});',
                '        if request.header("x-inertia") == Some("true") {',
                '            return Json(page).into_response().with_header("x-inertia", "true").with_header("vary", "X-Inertia");',
                '        }',
                '        let body = format!("<!doctype html><html><body><div id=\\"app\\" data-page=\'{page}\'></div></body></html>");',
                '        body.into_response().with_header("content-type", "text/html; charset=utf-8")',
                "    });",
            ])
        elif wc.get("view"):
            comp = str(wc["view"])
            body_lines.append(
                f'    route.get({_go_escape(u)}, async || "<!doctype html><html><body data-view=\\"{comp}\\"></body></html>".into_response().with_header("content-type", "text/html; charset=utf-8"));'
            )
        else:
            fn_c = re.sub(r"[^a-z0-9_]+", "_", f"custom_{wc['method'].lower()}_{wc['uri'].strip('/')}").strip("_")
            c_methods = [m.upper() for m in (wc.get("methods") or [wc["method"]]) if str(m).strip()]
            if wc["method"] == "ANY" or "ANY" in c_methods:
                body_lines.append(f'    route.any({_go_escape(u)}, custom::{fn_c});')
            else:
                m_rs = {"GET": "get", "POST": "post", "PUT": "put", "PATCH": "patch", "DELETE": "delete"}.get(wc["method"], "get")
                body_lines.append(f'    route.{m_rs}({_go_escape(u)}, custom::{fn_c});')
    if fallbacks:
        body_lines.append("    route.fallback(async || laravel::abort(404));")

    has_root_override = any(
        (wc.get("uri") or "").strip("/") == "" and wc.get("method", "GET") == "GET" for wc in web_custom
    ) or any((rd.get("from") or "").strip("/") == "" for rd in redirects)

    existing_web_path = existing_root / "src" / "routes" / "web.rs" if existing_root is not None else None
    if existing_web_path is not None and existing_web_path.is_file() and not has_root_override:
        existing_web = existing_web_path.read_text(encoding="utf-8")
        needed_imps = [
            *(['use laravel::http::Request;'] if has_csrf_cookie and "Request" not in existing_web else []),
            *(["use serde_json::json;"] if has_view_json and "serde_json::json" not in existing_web else []),
            *(["use crate::http::handlers::custom;"] if has_stub_refs and "handlers::custom" not in existing_web else []),
            *(["use crate::http::handlers::storage_compat;"] if has_storage_compat and "handlers::storage_compat" not in existing_web else []),
        ]
        if "laravel::prelude::*" not in existing_web:
            needed_imps.insert(0, "use laravel::prelude::*;")
        missing_lines = [ln for ln in body_lines if ln.strip() not in existing_web]
        if missing_lines and re.search(r"pub\s+fn\s+routes\s*\(", existing_web):
            patched_web = existing_web
            needed_imps_dyn = [
                *(["use laravel::http::Request;"] if needs_req_rs and "Request" not in existing_web else []),
                *(["use serde_json::json;"] if has_inertia_rs and "serde_json::json" not in existing_web else []),
                *(["use crate::http::handlers::custom;"] if has_stub_refs and "handlers::custom" not in existing_web else []),
                *(["use crate::http::handlers::storage_compat;"] if has_storage_compat and "handlers::storage_compat" not in existing_web else []),
            ]
            if "laravel::prelude::*" not in existing_web:
                needed_imps_dyn.insert(0, "use laravel::prelude::*;")
            if needed_imps_dyn:
                patched_web = "\n".join(needed_imps_dyn) + "\n" + patched_web
            patched_web = re.sub(
                r"(pub\s+fn\s+routes\s*\([^)]*\)\s*\{\s*\n?)",
                lambda m: m.group(1) + "\n".join(missing_lines) + "\n",
                patched_web,
                count=1,
            )
            _write("src/routes/web.rs", patched_web)
        elif not re.search(r"pub\s+fn\s+routes\s*\(", existing_web):
            lines = [
                "use laravel::prelude::*;",
                *(["use laravel::http::Request;"] if needs_req_rs else []),
                *(["use serde_json::json;"] if has_inertia_rs else []),
                *(["use crate::http::handlers::custom;"] if has_stub_refs else []),
                *(["use crate::http::handlers::storage_compat;"] if has_storage_compat else []),
                "",
                "pub fn routes(route: &mut Router) {",
                *body_lines,
                "}",
            ]
            _write("src/routes/web.rs", "\n".join(lines) + "\n")
    else:
        lines = [
            "use laravel::prelude::*;",
            *(["use laravel::http::Request;"] if needs_req_rs else []),
            *(["use serde_json::json;"] if has_inertia_rs else []),
            *(["use crate::http::handlers::custom;"] if has_stub_refs else []),
            *(["use crate::http::handlers::storage_compat;"] if has_storage_compat else []),
            "",
            "pub fn routes(route: &mut Router) {",
            *body_lines,
            "}",
        ]
        _write("src/routes/web.rs", "\n".join(lines) + "\n")

    except_items = [str(e).strip().lstrip("/") for e in (csrf_except or []) if str(e).strip().lstrip("/") and str(e).strip() != "*"]
    app_rs_path = existing_root / "src" / "app.rs" if existing_root is not None else None
    if except_items and app_rs_path is not None and app_rs_path.is_file():
        app_txt = app_rs_path.read_text(encoding="utf-8")
        if "PreventRequestForgery" not in app_txt:
            lit_arr = ", ".join(_go_escape(e) for e in except_items)
            if ".with_middleware(" in app_txt:
                patched_app = re.sub(
                    r"(\.with_middleware\s*\(\s*\|([^,]+),\s*[^|]+\|\s*\{\s*\n?)",
                    lambda m: (
                        m.group(1)
                        + f"        {m.group(2).strip()}.replace(laravel::http::middleware::PreventRequestForgery::new().except([{lit_arr}]));\n"
                    ),
                    app_txt,
                    count=1,
                )
            else:
                patched_app = re.sub(
                    r"((?:laravel::foundation::)?Application::configure\s*\(\s*\))",
                    lambda m: (
                        m.group(1)
                        + f"\n        .with_middleware(|middleware, _| {{\n            middleware.replace(laravel::http::middleware::PreventRequestForgery::new().except([{lit_arr}]));\n        }})"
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
) -> str:
    """Generate Go RBAC middleware supporting Spatie role/direct permissions, users.role, policy gates, and Sanctum abilities."""
    has_spatie = "roles" in eff_tables and "model_has_roles" in eff_tables
    has_spatie_role_perms = has_spatie and "permissions" in eff_tables and "role_has_permissions" in eff_tables
    has_spatie_model_perms = "permissions" in eff_tables and "model_has_permissions" in eff_tables
    has_user_role = "role" in ((eff_tables.get("users") or {}).get("columns") or {})
    u_pk_col = _users_pk_col(eff_tables)
    role_fetch_block: list[str] = []
    perm_fetch_block: list[str] = []
    if has_spatie:
        role_fetch_block = [
            "\t\t\troleRows, rerr := db.Select[rbacNameRow](",
            "\t\t\t\tr,",
            '\t\t\t\t"SELECT r.name FROM roles r INNER JOIN model_has_roles mhr ON mhr.role_id = r.id WHERE mhr.model_id = ? AND (mhr.model_type = ? OR mhr.model_type = ?)",',
            f'\t\t\t\trow.TokenableID, row.TokenableType, "{user_morph}",',
            "\t\t\t)",
            "\t\t\tif rerr == nil {",
            "\t\t\t\tfor _, rr := range roleRows {",
            "\t\t\t\t\trolesGranted = append(rolesGranted, strings.TrimSpace(rr.Name))",
            "\t\t\t\t}",
            "\t\t\t}",
        ]
    elif has_user_role:
        role_fetch_block = [
            f'\t\t\tif ur, uerr := db.SelectOne[rbacNameRow](r, "SELECT role AS name FROM users WHERE {u_pk_col} = ?", row.TokenableID); uerr == nil && strings.TrimSpace(ur.Name) != "" {{',
            "\t\t\t\trolesGranted = append(rolesGranted, strings.TrimSpace(ur.Name))",
            "\t\t\t}",
        ]

    if has_spatie_role_perms and has_spatie_model_perms:
        perm_fetch_block = [
            "\t\t\tpermRows, perr := db.Select[rbacNameRow](",
            "\t\t\t\tr,",
            '\t\t\t\t"SELECT p.name FROM permissions p INNER JOIN role_has_permissions rhp ON rhp.permission_id = p.id INNER JOIN model_has_roles mhr ON mhr.role_id = rhp.role_id WHERE mhr.model_id = ? AND (mhr.model_type = ? OR mhr.model_type = ?) UNION SELECT p2.name FROM permissions p2 INNER JOIN model_has_permissions mhp ON mhp.permission_id = p2.id WHERE mhp.model_id = ? AND (mhp.model_type = ? OR mhp.model_type = ?)",',
            f'\t\t\t\trow.TokenableID, row.TokenableType, "{user_morph}", row.TokenableID, row.TokenableType, "{user_morph}",',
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
            f'\t\t\t\trow.TokenableID, row.TokenableType, "{user_morph}",',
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
            f'\t\t\t\trow.TokenableID, row.TokenableType, "{user_morph}",',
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
        "\t\t\t\t\t\tif superAdmin || slices.Contains(permsGranted, abilityName) || policies.EvaluateGate(r.Context(), row.TokenableID, abilityName, nil) {\n"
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
        '\t"crypto/sha256"',
        '\t"crypto/subtle"',
        '\t"encoding/hex"',
        '\t"encoding/json"',
        '\t"slices"',
        '\t"strconv"',
        '\t"strings"',
        "",
        *pol_imp,
        '\t"go.laravel.com/db"',
        '\t"go.laravel.com/web"',
        ")",
        "",
        "type rbacNameRow struct {",
        '\tName string `db:"name"`',
        "}",
        "",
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
        "// RequireRoleOrPermission enforces Laravel gate/role/permission middleware without allowing token wildcard bypasses.",
        "func RequireRoleOrPermission(required ...string) web.Middleware {",
        "\treturn web.MiddlewareFunc(func(r *web.Request, next web.Next) *web.Response {",
        '\t\tauthHdr := r.Header.Get("Authorization")',
        '\t\tif !strings.HasPrefix(authHdr, "Bearer ") {',
        '\t\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
        "\t\t}",
        '\t\tidPart, secret, ok := strings.Cut(strings.TrimSpace(strings.TrimPrefix(authHdr, "Bearer ")), "|")',
        "\t\ttokenID, err := strconv.ParseInt(idPart, 10, 64)",
        '\t\tif !ok || secret == "" || err != nil || tokenID <= 0 {',
        '\t\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
        "\t\t}",
        "\t\trow, err := db.SelectOne[sanctumTokenRow](",
        "\t\t\tr,",
        '\t\t\t"SELECT tokenable_type, tokenable_id, token, abilities FROM personal_access_tokens WHERE id = ? AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)",',
        "\t\t\ttokenID,",
        "\t\t)",
        "\t\tif err != nil {",
        '\t\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
        "\t\t}",
        "\t\tsum := sha256.Sum256([]byte(secret))",
        "\t\tif subtle.ConstantTimeCompare([]byte(hex.EncodeToString(sum[:])), []byte(strings.ToLower(row.Token))) != 1 {",
        '\t\t\treturn web.JSON(map[string]string{"message": "Unauthenticated."}).WithStatus(401)',
        "\t\t}",
        "\t\tif len(required) > 0 {",
        "\t\t\tvar abilities []string",
        '\t\t\tif row.Abilities != nil && strings.TrimSpace(*row.Abilities) != "" {',
        "\t\t\t\t_ = json.Unmarshal([]byte(*row.Abilities), &abilities)",
        "\t\t\t}",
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
    """Emit path-traversal-guarded public storage, download, and presigned URL Go handlers."""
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
        "func resolveSafePath(rel string) (string, bool) {",
        '\tcleaned := filepath.Clean("/" + strings.TrimSpace(rel))',
        '\ttrimmed := strings.TrimPrefix(cleaned, "/")',
        '\tif trimmed == "" || trimmed == "." || strings.Contains(trimmed, "..") {',
        '\t\treturn "", false',
        "\t}",
        "\troot, err := filepath.Abs(publicStorageRoot())",
        "\tif err != nil {",
        '\t\treturn "", false',
        "\t}",
        "\tevalRoot, err := filepath.EvalSymlinks(root)",
        "\tif err != nil {",
        "\t\tevalRoot = root",
        "\t}",
        "\tfull := filepath.Join(root, trimmed)",
        "\trealFull, err := filepath.EvalSymlinks(full)",
        "\tif err != nil {",
        '\t\treturn "", false',
        "\t}",
        "\trelCheck, err := filepath.Rel(evalRoot, realFull)",
        '\tif err != nil || relCheck == ".." || strings.HasPrefix(relCheck, ".."+string(filepath.Separator)) {',
        '\t\treturn "", false',
        "\t}",
        "\tinfo, err := os.Stat(realFull)",
        "\tif err != nil || info.IsDir() {",
        '\t\treturn "", false',
        "\t}",
        "\treturn realFull, true",
        "}",
        "",
        "func ServePublic(r *web.Request) *web.Response {",
        '\tfull, ok := resolveSafePath(r.PathValue("path"))',
        "\tif !ok {",
        '\t\treturn web.JSON(map[string]string{"message": "Not Found."}).WithStatus(404)',
        "\t}",
        "\treturn web.File(full)",
        "}",
        "",
        "func DownloadPublic(r *web.Request) *web.Response {",
        '\tfull, ok := resolveSafePath(r.PathValue("path"))',
        "\tif !ok {",
        '\t\treturn web.JSON(map[string]string{"message": "Not Found."}).WithStatus(404)',
        "\t}",
        "\treturn web.Download(full, filepath.Base(full))",
        "}",
        "",
        "func PresignPublic(r *web.Request) *web.Response {",
        '\tfull, ok := resolveSafePath(r.PathValue("path"))',
        "\tif !ok {",
        '\t\treturn web.JSON(map[string]string{"message": "Not Found."}).WithStatus(404)',
        "\t}",
        '\texpires := time.Now().UTC().Add(15 * time.Minute).Unix()',
        '\tkey := strings.TrimSpace(os.Getenv("APP_KEY"))',
        '\tif key == "" { key = "storage-presign-dev-key" }',
        '\tmac := hmac.New(sha256.New, []byte(key))',
        '\t_, _ = mac.Write([]byte(fmt.Sprintf("%s:%d", filepath.Base(full), expires)))',
        '\tsig := hex.EncodeToString(mac.Sum(nil))',
        '\tu := "/storage/download/" + url.PathEscape(filepath.Base(full)) + "?expires=" + strconv.FormatInt(expires, 10) + "&signature=" + sig',
        '\treturn web.JSON(map[string]any{"url": u, "expires": expires, "driver": strings.TrimSpace(os.Getenv("FILESYSTEM_DISK"))})',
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
) -> str:
    """Generate Rust RBAC middleware supporting Spatie role/direct permissions, users.role, policy gates, and Sanctum abilities."""
    has_spatie = "roles" in eff_tables and "model_has_roles" in eff_tables
    has_spatie_perms = has_spatie and "permissions" in eff_tables and "role_has_permissions" in eff_tables
    has_spatie_model_perms = "permissions" in eff_tables and "model_has_permissions" in eff_tables
    has_user_role = "role" in ((eff_tables.get("users") or {}).get("columns") or {})
    u_pk_col = _users_pk_col(eff_tables)
    _, _, rs_uid_t = _users_pk_spec(eff_tables)
    role_fetch: list[str] = [
        "        let uid = tok_row.tokenable_id;",
        "        let mtype = &tok_row.tokenable_type;",
        f'        let morph_alias = "{user_morph}";',
    ]
    if has_spatie:
        role_fetch.extend([
            '        let role_rows: Vec<(String,)> = db::query!("SELECT r.name FROM roles r INNER JOIN model_has_roles mhr ON mhr.role_id = r.id WHERE mhr.model_id = {uid} AND (mhr.model_type = {mtype} OR mhr.model_type = {morph_alias})").select_all_as().await?;',
            "        for (r_name,) in role_rows { roles_granted.push(r_name.trim().to_string()); }",
        ])
    elif has_user_role:
        role_fetch.extend([
            "        let _ = (mtype, morph_alias);",
            f'        let u_role: Option<String> = db::query!("SELECT role FROM users WHERE {u_pk_col} = {{uid}} LIMIT 1").scalar().await?;',
            "        if let Some(rn) = u_role.filter(|s| !s.trim().is_empty()) { roles_granted.push(rn.trim().to_string()); }",
        ])
    roles_mut = "mut " if (has_spatie or has_user_role) else ""
    perms_mut = "mut " if (has_spatie_perms or has_spatie_model_perms) else ""
    if not has_spatie and not has_user_role and not has_spatie_perms and not has_spatie_model_perms:
        role_fetch = [
            "        let _ = (&tok_row.tokenable_id, &tok_row.tokenable_type, " + f'"{user_morph}");',
        ]
    else:
        if has_spatie_perms or has_spatie_model_perms:
            if not has_spatie and not has_user_role:
                role_fetch = [
                    "        let uid = tok_row.tokenable_id;",
                    "        let mtype = &tok_row.tokenable_type;",
                    f'        let morph_alias = "{user_morph}";',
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
        '                    let uid_s = tok_row.tokenable_id.to_string();\n'
        '                    super_admin || perms_granted.iter().any(|p| p == ab_name) || crate::policies::generated::evaluate_gate(&uid_s, ab_name, None)\n'
        '                }'
        if has_policies
        else '                "can" => {\n'
        '                    let ab_name = a.split(\',\').next().map(str::trim).unwrap_or("");\n'
        '                    super_admin || perms_granted.iter().any(|p| p == ab_name)\n'
        '                }'
    )

    lines = [
        "use laravel::db;",
        "use laravel::http::{Next, Request, Response, middleware};",
        "use laravel::prelude::*;",
        "",
        "use crate::http::middleware::sanctum::check_sanctum_token;",
        "",
        "#[derive(db::FromRow)]",
        "struct RbacTokenRow {",
        "    tokenable_type: String,",
        f"    tokenable_id: {rs_uid_t},",
        "    abilities: Option<String>,",
        "}",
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
        "    if let Some(err_resp) = check_sanctum_token(request, &[]).await? {",
        "        return Ok(Some(err_resp));",
        "    }",
        "    if required.is_empty() {",
        "        return Ok(None);",
        "    }",
        '    let raw = request.header("authorization").unwrap_or("").trim();',
        '    let token = raw.strip_prefix("Bearer ").map(str::trim).unwrap_or("");',
        "    let Some((id_str, _)) = token.split_once('|') else { return Ok(Some(forbidden_rbac())); };",
        "    let Ok(token_id) = id_str.parse::<i64>() else { return Ok(Some(forbidden_rbac())); };",
        '    let row: Option<RbacTokenRow> = db::query!("SELECT tokenable_type, tokenable_id, abilities FROM personal_access_tokens WHERE id = {token_id} AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP) LIMIT 1").select_one_as().await?;',
        "    let Some(tok_row) = row else { return Ok(Some(forbidden_rbac())); };",
        '    let ab_list: Vec<String> = tok_row.abilities.as_deref().and_then(|s| serde_json::from_str(s).ok()).unwrap_or_default();',
        f"    let {roles_mut}roles_granted: Vec<String> = Vec::new();",
        f"    let {perms_mut}perms_granted: Vec<String> = Vec::new();",
        "    let mut super_admin = false;",
        "    {",
        *role_fetch,
        "    }",
        f"    if { 'true' if has_gate_before else 'false' } && roles_granted.iter().any(|r| r == \"super-admin\" || r == \"Super Admin\") {{ super_admin = true; }}",
        "    let _ = &tok_row.tokenable_id;",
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
    """M89: Emit path-traversal-guarded Rust public storage & download handler."""
    lines = [
        "use std::path::{Component, Path, PathBuf};",
        "",
        "use laravel::http::File;",
        "use laravel::prelude::*;",
        "use serde_json::json;",
        "",
        "fn resolve_safe_path(rel: &str) -> Option<PathBuf> {",
        "    let trimmed = rel.trim();",
        "    if trimmed.is_empty() { return None; }",
        "    let mut clean_parts = PathBuf::new();",
        "    for comp in Path::new(trimmed).components() {",
        "        match comp {",
        "            Component::Normal(seg) => clean_parts.push(seg),",
        "            Component::CurDir => {},",
        "            Component::ParentDir | Component::RootDir | Component::Prefix(_) => return None,",
        "        }",
        "    }",
        "    if clean_parts.as_os_str().is_empty() { return None; }",
        '    let root = std::env::var("STORAGE_PUBLIC_ROOT").map(PathBuf::from).unwrap_or_else(|_| PathBuf::from("storage/app/public"));',
        "    let Ok(canon_root) = std::fs::canonicalize(&root) else { return None; };",
        "    let Ok(canon_full) = std::fs::canonicalize(root.join(&clean_parts)) else { return None; };",
        "    if !canon_full.starts_with(&canon_root) || !canon_full.is_file() {",
        "        return None;",
        "    }",
        "    Some(canon_full)",
        "}",
        "",
        "pub async fn serve_public(Params(path): Params<String>) -> Response {",
        "    let Some(full) = resolve_safe_path(&path) else {",
        '        return (StatusCode::NOT_FOUND, Json(json!({ "message": "Not Found." }))).into_response();',
        "    };",
        "    File::new(full).into_response()",
        "}",
        "",
        "pub async fn download_public(Params(path): Params<String>) -> Response {",
        "    let Some(full) = resolve_safe_path(&path) else {",
        '        return (StatusCode::NOT_FOUND, Json(json!({ "message": "Not Found." }))).into_response();',
        "    };",
        "    File::download(full).into_response()",
        "}",
        "",
        "pub async fn presign_public(Params(path): Params<String>) -> Response {",
        "    let Some(full) = resolve_safe_path(&path) else {",
        '        return (StatusCode::NOT_FOUND, Json(json!({ "message": "Not Found." }))).into_response();',
        "    };",
        "    let expires = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap_or_default().as_secs() + 900;",
        '    let driver = std::env::var("FILESYSTEM_DISK").unwrap_or_else(|_| "public".to_string());',
        "    let fname = full.file_name().and_then(|s| s.to_str()).unwrap_or(\"file\");",
        '    Json(json!({ "url": format!("/storage/download/{fname}?expires={expires}"), "expires": expires, "driver": driver })).into_response()',
        "}",
    ]
    _write("src/http/handlers/storage_compat.rs", "\n".join(lines) + "\n")


def _emit_sanctum_rust(
    _write,
    *,
    existing_root: Path,
    eff_tables: dict[str, Any] | None = None,
    user_morph: str = "App\\\\Models\\\\User",
) -> None:
    _write("src/http/middleware/sanctum.rs", _sanctum_rust_source(eff_tables, user_morph=user_morph))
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
    observers_list = [o for o in (inventory.get("observers") or []) if o]
    mailables_list = [m for m in (inventory.get("mailables") or []) if m]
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
        if not (existing_root / "commands" / "commands.go").is_file():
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
            obs_name = Path(str(obs.get("file") or obs if isinstance(obs, dict) else obs)).stem
            obs_p = _pascal_case(obs_name)
            ev_lines.extend([
                f"type {obs_p} struct{{}}",
                f"func (*{obs_p}) Created(ctx context.Context, modelID any) error {{ _ = ctx; _ = modelID; return nil }}",
                f"func (*{obs_p}) Updated(ctx context.Context, modelID any) error {{ _ = ctx; _ = modelID; return nil }}",
                f"func (*{obs_p}) Deleted(ctx context.Context, modelID any) error {{ _ = ctx; _ = modelID; return nil }}",
                "",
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
        _write("mail/laravel_migrate_generated_mail.go", "\n".join(ml_lines) + "\n")

    if channels_list:
        ch_lines = ["package channels", "", 'import "context"', ""]
        ch_lines.append("func AuthorizeChannel(ctx context.Context, channel string, userID any) bool {")
        ch_lines.append('\t_ = ctx')
        ch_lines.append('\treturn channel != "" && userID != nil')
        ch_lines.append("}")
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
    """Emit Rust commands, jobs, events, mail, notifications, channels, and wired schedules."""
    cmds = [c for c in (inventory.get("command_details") or []) if isinstance(c, dict)]
    jobs = [j for j in (inventory.get("job_details") or []) if isinstance(j, dict)]
    schedules = [s for s in (inventory.get("schedules") or []) if isinstance(s, dict)]
    events_list = [e for e in (inventory.get("event_details") or inventory.get("events") or []) if e]
    observers_list = [o for o in (inventory.get("observers") or []) if o]
    mailables_list = [m for m in (inventory.get("mailables") or []) if m]
    notifications_list = [n for n in (inventory.get("notifications") or []) if n]

    if cmds or schedules:
        c_lines = ["use laravel::console::command;", ""]
        if schedules:
            c_lines.append("use laravel::schedule::Schedule;")
            c_lines.append("")
        seen_fn: set[str] = set()
        for cmd in cmds:
            raw_name = str(cmd.get("name") or Path(str(cmd.get("file") or "task")).stem).strip()
            fn_name = re.sub(r"[^a-z0-9_]+", "_", raw_name.lower()).strip("_") or "migrated_command"
            if fn_name in seen_fn:
                continue
            seen_fn.add(fn_name)
            c_lines.extend([
                f'#[command("{raw_name}")]',
                f"pub async fn {fn_name}() -> laravel::Result<()> {{",
                f'    eprintln!("executed command {raw_name}");',
                "    Ok(())",
                "}",
                "",
            ])
        if schedules:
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
            obs_p = _pascal_case(Path(str(obs.get("file") or obs if isinstance(obs, dict) else obs)).stem)
            ev_lines.extend([
                f"pub struct {obs_p};",
                f"impl {obs_p} {{ pub fn created(_id: &str) {{}} pub fn updated(_id: &str) {{}} pub fn deleted(_id: &str) {{}} }}",
                "",
            ])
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
        _write("src/mail/generated.rs", "\n".join(ml_lines) + "\n")
        _ensure_rust_pub_mod(_write, existing_root, "src/mail/mod.rs", "generated")
        if (existing_root / "src" / "lib.rs").is_file():
            _ensure_rust_pub_mod(_write, existing_root, "src/lib.rs", "mail")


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
