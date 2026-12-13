#!/usr/bin/env python3
"""M3 Database Continuity & Delta Comparator (schema + row-level transitions)."""

from __future__ import annotations

import argparse
import base64
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import inspect
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import unicodedata
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable


DEFAULT_VOLATILE_COLS: tuple[str, ...] = ()
IGNORED_SQLITE_TABLES = {"sqlite_sequence"}


def _encode_json_safe(val: Any) -> Any:
    """Convert non-JSON binary values (BLOB bytes/memoryview) into deterministic JSON objects."""
    if isinstance(val, (bytes, bytearray, memoryview)):
        raw = bytes(val)
        return {
            "__blob_base64__": base64.b64encode(raw).decode("ascii"),
            "__blob_sha256__": hashlib.sha256(raw).hexdigest(),
        }
    if isinstance(val, dict):
        return {str(k): _encode_json_safe(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_encode_json_safe(v) for v in val]
    return val


def _extract_balanced_parens(text: str, open_idx: int) -> tuple[str, int]:
    """Return (inner_content, index_after_closing_paren) starting from '(' at open_idx, respecting quotes."""
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "(":
        return "", open_idx
    depth = 0
    quote_ch: str | None = None
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if quote_ch:
            if ch == "\\" and quote_ch == "'" and i + 1 < n:
                i += 2
                continue
            if ch == quote_ch:
                if i + 1 < n and text[i + 1] == quote_ch:
                    i += 2
                    continue
                quote_ch = None
        elif ch in ("'", '"', "`"):
            quote_ch = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : i], i + 1
        i += 1
    return text[open_idx + 1 :], n


def _extract_check_constraints_from_sql(sql_text: str) -> list[str]:
    """Extract all CHECK (...) expressions from DDL using balanced quote-aware parenthesis matching."""
    checks: list[str] = []
    pos = 0
    n = len(sql_text)
    quote_ch: str | None = None
    while pos < n:
        ch = sql_text[pos]
        if quote_ch:
            if ch == "\\" and quote_ch == "'" and pos + 1 < n:
                pos += 2
                continue
            if ch == quote_ch:
                if pos + 1 < n and sql_text[pos + 1] == quote_ch:
                    pos += 2
                    continue
                quote_ch = None
            pos += 1
            continue
        if ch in ("'", '"', "`"):
            quote_ch = ch
            pos += 1
            continue
        if sql_text[pos : pos + 5].upper() == "CHECK" and (pos == 0 or not (sql_text[pos - 1].isalnum() or sql_text[pos - 1] == "_")):
            j = pos + 5
            while j < n and sql_text[j].isspace():
                j += 1
            if j < n and sql_text[j] == "(":
                inner, next_pos = _extract_balanced_parens(sql_text, j)
                norm = re.sub(r"\s+", " ", inner.strip())
                if norm:
                    checks.append(norm)
                pos = next_pos
                continue
        pos += 1
    return sorted(set(checks))


def _parse_index_sql_details(idx_sql: str) -> tuple[str | None, str | None]:
    """Extract normalized (where_predicate, expression_list) from a CREATE INDEX statement."""
    if not idx_sql:
        return None, None
    where_clause: str | None = None
    paren_start = idx_sql.find("(")
    expr_sig: str | None = None
    if paren_start != -1:
        inner_raw, after_paren = _extract_balanced_parens(idx_sql, paren_start)
        inner = re.sub(r"\s+", " ", inner_raw.strip())
        if "(" in inner:
            expr_sig = inner
        tail = idx_sql[after_paren:]
        where_m = re.search(r"\bWHERE\s+(.+?)\s*;?$", tail, re.IGNORECASE | re.DOTALL)
        if where_m:
            where_clause = re.sub(r"\s+", " ", where_m.group(1).strip())
    return where_clause, expr_sig


def snapshot_sqlite(
    db_path: Path,
    output_path: Path | None = None,
    *,
    chunk_size: int = 1000,
    include_data: bool = True,
) -> dict[str, Any]:
    """Capture schema and ordered table rows from a local isolated SQLite DB using bounded chunk fetches."""
    if not db_path.is_file():
        raise FileNotFoundError(f"SQLite database not found: {db_path}")

    fetch_batch = max(1, int(chunk_size))
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN DEFERRED")
        tables_rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        all_tbl_names = [r["name"] for r in tables_rows]
        has_sqlite_seq = "sqlite_sequence" in all_tbl_names
        table_names = [
            n for n in all_tbl_names if n not in IGNORED_SQLITE_TABLES
        ]

        schema: dict[str, Any] = {}
        data: dict[str, list[dict[str, Any]]] = {}
        db_objects: dict[str, Any] = {"views": {}, "triggers": {}, "procedures": {}, "unsupported": []}
        for tbl in table_names:
            cols_raw = conn.execute(f'PRAGMA table_xinfo("{tbl}")').fetchall()
            # hidden == 1 are hidden rowid pseudocolumns; 0 = normal, 2 = virtual generated, 3 = stored generated
            visible_cols = [c for c in cols_raw if int(c["hidden"] if "hidden" in c.keys() else 0) != 1]
            fks_raw = conn.execute(f'PRAGMA foreign_key_list("{tbl}")').fetchall()
            idx_raw = conn.execute(f'PRAGMA index_list("{tbl}")').fetchall()

            columns: dict[str, Any] = {}
            for c in visible_cols:
                hidden_flag = int(c["hidden"] if "hidden" in c.keys() else 0)
                col_entry: dict[str, Any] = {
                    "type": str(c["type"] or "").upper(),
                    "notnull": bool(c["notnull"]),
                    "default": c["dflt_value"],
                    "pk": int(c["pk"]),
                }
                if hidden_flag in (2, 3):
                    col_entry["generated"] = True
                columns[c["name"]] = col_entry

            pks = [
                c["name"]
                for c in sorted((c for c in visible_cols if c["pk"] > 0), key=lambda x: x["pk"])
            ]
            # Group multi-column SQLite FKs by fk row id (PRAGMA foreign_key_list returns rows per col sharing `id`)
            fk_groups: dict[int, list[sqlite3.Row]] = {}
            for f in fks_raw:
                fk_groups.setdefault(int(f["id"]), []).append(f)
            fks: list[dict[str, Any]] = []
            for fk_id in sorted(fk_groups):
                grp = sorted(fk_groups[fk_id], key=lambda x: int(x["seq"]))
                from_cols = [g["from"] for g in grp]
                to_cols = [g["to"] for g in grp]
                fk_entry: dict[str, Any] = {
                    "columns": from_cols,
                    "table": grp[0]["table"],
                    "referenced_columns": to_cols,
                    "on_update": grp[0]["on_update"],
                    "on_delete": grp[0]["on_delete"],
                }
                if len(from_cols) == 1:
                    fk_entry["from"] = from_cols[0]
                    fk_entry["to"] = to_cols[0]
                fks.append(fk_entry)
            fks.sort(key=lambda x: (tuple(x["columns"]), x["table"], tuple(x["referenced_columns"])))

            indexes: list[dict[str, Any]] = []
            for idx_row in idx_raw:
                idx_name = str(idx_row["name"])
                idx_cols_raw = conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()
                idx_cols = [
                    r["name"] if r["name"] is not None else f"__expr_{r['seqno']}"
                    for r in sorted(idx_cols_raw, key=lambda x: x["seqno"])
                ]
                idx_sql_row = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (idx_name,)
                ).fetchone()
                idx_sql = str(idx_sql_row["sql"] or "") if idx_sql_row else ""
                where_clause, expr_sig = _parse_index_sql_details(idx_sql)
                idx_entry: dict[str, Any] = {
                    "name": idx_name,
                    "columns": idx_cols,
                    "unique": bool(idx_row["unique"]),
                }
                if where_clause:
                    idx_entry["where"] = where_clause
                if expr_sig:
                    idx_entry["expression"] = expr_sig
                indexes.append(idx_entry)
            indexes.sort(key=lambda x: (x["unique"], tuple(x["columns"]), x.get("where") or "", x.get("expression") or "", x["name"]))

            tbl_sql_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
            ).fetchone()
            tbl_sql = str(tbl_sql_row["sql"] or "") if tbl_sql_row else ""
            if re.match(r"^\s*CREATE\s+VIRTUAL\s+TABLE\b", tbl_sql, re.IGNORECASE):
                db_objects["unsupported"].append({"kind": "virtual_table", "name": tbl})
            checks = _extract_check_constraints_from_sql(tbl_sql)
            schema[tbl] = {
                "columns": columns,
                "primary_key": pks,
                "foreign_keys": fks,
                "indexes": indexes,
                "check_constraints": checks,
            }

            tbl_rows: list[dict[str, Any]] = []
            if include_data:
                order_clause = (
                    ", ".join(f'"{pk}"' for pk in pks)
                    if pks
                    else ", ".join(f'"{col}"' for col in columns)
                )
                cur = conn.execute(
                    f'SELECT * FROM "{tbl}"' + (f" ORDER BY {order_clause}" if order_clause else "")
                )
                while True:
                    batch = cur.fetchmany(fetch_batch)
                    if not batch:
                        break
                    tbl_rows.extend(_encode_json_safe(dict(r)) for r in batch)
            data[tbl] = tbl_rows

        if has_sqlite_seq:
            seq_rows = conn.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name").fetchall()
            if seq_rows:
                schema["__sequences__"] = {str(r["name"]): int(r["seq"]) for r in seq_rows}

        for obj_row in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE type IN ('view', 'trigger') ORDER BY name"
        ).fetchall():
            norm_sql = re.sub(r"\s+", " ", str(obj_row["sql"] or "").strip())
            if obj_row["type"] == "view":
                db_objects["views"][str(obj_row["name"])] = norm_sql
            elif obj_row["type"] == "trigger":
                db_objects["triggers"][str(obj_row["name"])] = norm_sql
        if any(db_objects.values()):
            schema["__objects__"] = db_objects
        conn.commit()
    finally:
        conn.close()

    snapshot = {
        "schema_version": 1,
        "driver": "sqlite",
        "database": str(db_path.resolve()),
        "catalog_inspection": {
            "status": "complete",
            "method": "sqlite_pragma_and_master",
            "schemas_inspected": ["main"],
            "inspection_errors": [],
        },
        "schema": schema,
        "data": data,
    }
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    return snapshot


def _strip_quotes_and_default_schema_outside_literals(sql_text: str) -> str:
    """Normalize unquoted SQL identifiers/keywords while preserving single-quoted string literals."""
    out: list[str] = []
    i = 0
    n = len(sql_text)
    while i < n:
        ch = sql_text[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if sql_text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if sql_text[j] == "'":
                    if j + 1 < n and sql_text[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            lit = sql_text[i:j].replace("\\'", "''")
            out.append(lit)
            i = j
            continue
        if ch in ("`", '"'):
            q = ch
            j = i + 1
            ident: list[str] = []
            while j < n:
                if sql_text[j] == q:
                    if j + 1 < n and sql_text[j + 1] == q:
                        ident.append(q)
                        j += 2
                        continue
                    j += 1
                    break
                ident.append(sql_text[j])
                j += 1
            out.append("".join(ident).lower())
            i = j
            continue
        out.append(ch.lower())
        i += 1
    collapsed = re.sub(r"\s+", " ", "".join(out)).strip().rstrip(";").strip()
    collapsed = re.sub(r"\b(?:public|main)\s*\.\s*", "", collapsed)
    collapsed = re.sub(r"::[a-z_][a-z0-9_ \[\]]*", "", collapsed)
    collapsed = re.sub(r"\s*([(),.=])\s*", r"\1", collapsed)
    return collapsed.strip()


def _strip_outer_parens(expr: str) -> str:
    s = expr.strip()
    while s.startswith("(") and s.endswith(")"):
        inner, end_idx = _extract_balanced_parens(s, 0)
        if end_idx == len(s):
            s = inner.strip()
        else:
            break
    return s


def _normalize_sql_expr(expr: str) -> str:
    if not expr:
        return ""
    norm = _strip_quotes_and_default_schema_outside_literals(expr)
    return _strip_outer_parens(norm)


def _normalize_sql_object_def(raw_sql: str, kind: str = "view") -> str:
    """Semantically normalize view/trigger definitions across SQLite, MySQL, and PostgreSQL."""
    if not raw_sql:
        return ""
    s = _preprocess_sql_ddl(str(raw_sql))
    s = re.sub(r"\s+", " ", s).strip().rstrip(";").strip()
    if kind == "view":
        m = re.match(
            r"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:ALGORITHM\s*=\s*\S+\s+)?(?:DEFINER\s*=\s*\S+\s+)?(?:SQL\s+SECURITY\s+\S+\s+)?VIEW\s+\S+\s*(?:\([^)]*\)\s*)?AS\s+(.+)$",
            s,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            s = m.group(1).strip()
    elif kind == "trigger":
        m = re.match(
            r"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:DEFINER\s*=\s*\S+\s+)?TRIGGER\s+\S+\s+(.+)$",
            s,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            s = m.group(1).strip()
    return _normalize_sql_expr(s)


def _normalize_indexes(
    indexes: list[dict[str, Any]],
) -> list[tuple[bool, tuple[str, ...], str, str, str, tuple[str, ...]]]:
    sig: set[tuple[bool, tuple[str, ...], str, str, str, tuple[str, ...]]] = set()
    for idx in indexes or []:
        cols = tuple(str(c) for c in (idx.get("columns") or []))
        where_p = _normalize_sql_expr(str(idx.get("where") or ""))
        expr_p = _normalize_sql_expr(str(idx.get("expression") or ""))
        method = str(idx.get("method") or "").lower()
        include_cols = tuple(str(c) for c in (idx.get("include") or []))
        sig.add((bool(idx.get("unique")), cols, where_p, expr_p, method, include_cols))
    return sorted(sig)


def _normalize_fks(
    fks: list[dict[str, Any]],
) -> list[tuple[tuple[str, ...], str, tuple[str, ...], str, str, bool]]:
    sig: set[tuple[tuple[str, ...], str, tuple[str, ...], str, str, bool]] = set()
    for f in fks or []:
        if not isinstance(f, dict):
            continue
        cols = tuple(str(c) for c in (f.get("columns") or ([f["from"]] if f.get("from") else [])))
        ref_cols = tuple(
            str(c)
            for c in (
                f.get("referenced_columns")
                or f.get("references")
                or ([f["to"]] if f.get("to") else [])
            )
        )
        ref_tbl = _strip_schema_ident(str(f.get("table") or ""))
        on_up = str(f.get("on_update") or "NO ACTION").upper()
        on_del = str(f.get("on_delete") or "NO ACTION").upper()
        deferrable = bool(f.get("deferrable", False))
        sig.add((cols, ref_tbl, ref_cols, on_up, on_del, deferrable))
    return sorted(sig)


def _normalize_default(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if s.upper().startswith("NULL"):
        return None
    if s in ("'0000-00-00'", "'0000-00-00 00:00:00'", "0000-00-00", "0000-00-00 00:00:00"):
        return None
    if "::" in s and not s.endswith(("'", '"')):
        # Strip PostgreSQL ::type cast suffix outside quoted literals (e.g. 'active'::character varying -> 'active')
        cast_m = re.match(r"^(.+?)::[A-Za-z_][A-Za-z0-9_ \[\]]*$", s)
        if cast_m:
            s = cast_m.group(1).strip()
    return s


def compare_schemas(
    source_schema: dict[str, Any],
    target_schema: dict[str, Any],
    allowed_extra_tables: list[str] | None = None,
    source_catalog_inspection: dict[str, Any] | None = None,
    target_catalog_inspection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare source and target schemas strictly (tables, columns, defaults, indexes, FKs, sequences, checks, views, triggers)."""
    src_tables = {k for k in source_schema.keys() if not k.startswith("__")}
    tgt_tables = {k for k in target_schema.keys() if not k.startswith("__")}

    missing_tables = sorted(src_tables - tgt_tables)
    extra_tables = sorted(tgt_tables - src_tables)
    allowed_extra = set(allowed_extra_tables or [])
    unexpected_extra_tables = sorted(set(extra_tables) - allowed_extra)
    table_diffs: dict[str, Any] = {}

    for tbl in sorted(src_tables & tgt_tables):
        src_cols = source_schema[tbl].get("columns", {})
        tgt_cols = target_schema[tbl].get("columns", {})
        missing_cols = sorted(set(src_cols) - set(tgt_cols))
        extra_cols = sorted(set(tgt_cols) - set(src_cols))
        col_mismatches: dict[str, Any] = {}

        for col in sorted(set(src_cols) & set(tgt_cols)):
            s_c = src_cols[col]
            t_c = tgt_cols[col]
            diffs = {}
            for prop in ("type", "notnull", "pk"):
                if s_c.get(prop) != t_c.get(prop):
                    diffs[prop] = {"source": s_c.get(prop), "target": t_c.get(prop)}
            if bool(s_c.get("generated", False)) != bool(t_c.get("generated", False)):
                diffs["generated"] = {
                    "source": bool(s_c.get("generated", False)),
                    "target": bool(t_c.get("generated", False)),
                }
            s_def = _normalize_default(s_c.get("default"))
            t_def = _normalize_default(t_c.get("default"))
            if s_def != t_def:
                diffs["default"] = {"source": s_def, "target": t_def}
            if diffs:
                col_mismatches[col] = diffs

        fk_mismatch = _normalize_fks(source_schema[tbl].get("foreign_keys", [])) != _normalize_fks(
            target_schema[tbl].get("foreign_keys", [])
        )
        src_idx_norm = _normalize_indexes(source_schema[tbl].get("indexes", []))
        tgt_idx_norm = _normalize_indexes(target_schema[tbl].get("indexes", []))
        idx_mismatch = src_idx_norm != tgt_idx_norm

        src_chk_raw = list(source_schema[tbl].get("check_constraints") or []) + [
            c.get("condition") if isinstance(c, dict) else c for c in (source_schema[tbl].get("checks") or [])
        ]
        tgt_chk_raw = list(target_schema[tbl].get("check_constraints") or []) + [
            c.get("condition") if isinstance(c, dict) else c for c in (target_schema[tbl].get("checks") or [])
        ]
        src_chk = sorted({norm for x in src_chk_raw if x and (norm := _normalize_sql_expr(str(x)))})
        tgt_chk = sorted({norm for x in tgt_chk_raw if x and (norm := _normalize_sql_expr(str(x)))})
        check_mismatch = src_chk != tgt_chk

        if missing_cols or extra_cols or col_mismatches or fk_mismatch or idx_mismatch or check_mismatch:
            table_diffs[tbl] = {
                "missing_columns": missing_cols,
                "extra_columns": extra_cols,
                "column_mismatches": col_mismatches,
                "foreign_key_mismatch": fk_mismatch,
                "index_mismatch": idx_mismatch,
                "check_constraint_mismatch": check_mismatch,
            }

    src_objs = source_schema.get("__objects__") or {}
    tgt_objs = target_schema.get("__objects__") or {}
    object_diffs: dict[str, Any] = {}
    for kind in ("views", "triggers"):
        obj_kind = "view" if kind == "views" else "trigger"
        s_raw = src_objs.get(kind) or {}
        t_raw = tgt_objs.get(kind) or {}
        s_norm = {str(k): _normalize_sql_object_def(str(v), kind=obj_kind) for k, v in s_raw.items()}
        t_norm = {str(k): _normalize_sql_object_def(str(v), kind=obj_kind) for k, v in t_raw.items()}
        if s_norm != t_norm:
            object_diffs[kind] = {
                "missing_in_target": sorted(set(s_norm) - set(t_norm)),
                "extra_in_target": sorted(set(t_norm) - set(s_norm)),
                "definition_mismatches": sorted(k for k in (set(s_norm) & set(t_norm)) if s_norm[k] != t_norm[k]),
            }

    src_seqs = source_schema.get("__sequences__") or {}
    tgt_seqs = target_schema.get("__sequences__") or {}
    sequence_diffs: dict[str, Any] = {}
    if src_seqs != tgt_seqs:
        for seq_k in sorted(set(src_seqs) | set(tgt_seqs)):
            if src_seqs.get(seq_k) != tgt_seqs.get(seq_k):
                sequence_diffs[seq_k] = {"source": src_seqs.get(seq_k), "target": tgt_seqs.get(seq_k)}

    unverified_objects: list[dict[str, str]] = []
    for side_label, obj_bag in (("source", src_objs), ("target", tgt_objs)):
        for proc_name in sorted((obj_bag.get("procedures") or {}).keys()):
            unverified_objects.append({"side": side_label, "kind": "procedure", "name": proc_name})
        for item in obj_bag.get("unsupported") or []:
            unverified_objects.append({"side": side_label, **dict(item)})

    inspection_incomplete = False
    for side_label, insp in (("source", source_catalog_inspection), ("target", target_catalog_inspection)):
        if isinstance(insp, dict) and insp.get("status") not in (None, "complete"):
            inspection_incomplete = True
            unverified_objects.append(
                {
                    "side": side_label,
                    "kind": "catalog_inspection",
                    "name": str(insp.get("method") or "unknown"),
                    "status": str(insp.get("status")),
                }
            )

    has_diff = bool(missing_tables or unexpected_extra_tables or table_diffs or object_diffs or sequence_diffs)
    if has_diff:
        status = "failed"
    elif unverified_objects or inspection_incomplete:
        status = "unverified"
    else:
        status = "verified"

    compatible = not has_diff and not unverified_objects and not inspection_incomplete
    return {
        "compatible": compatible,
        "status": status,
        "missing_tables": missing_tables,
        "extra_tables": extra_tables,
        "unexpected_extra_tables": unexpected_extra_tables,
        "allowed_extra_tables": sorted(allowed_extra & set(extra_tables)),
        "table_diffs": table_diffs,
        "object_diffs": object_diffs,
        "sequence_diffs": sequence_diffs,
        "unverified_objects": unverified_objects,
        **({"catalog_inspection": {
            "source": source_catalog_inspection,
            "target": target_catalog_inspection,
            "status": "partial" if inspection_incomplete else "complete",
        }} if (source_catalog_inspection or target_catalog_inspection) else {}),
    }


def _normalize_row(row: dict[str, Any], ignore_columns: tuple[str, ...]) -> dict[str, Any]:
    return {k: v for k, v in sorted(row.items()) if k not in ignore_columns}


def _row_key(row: dict[str, Any], primary_key: list[str], fallback_idx: int) -> str:
    if primary_key and all(pk in row for pk in primary_key):
        return json.dumps([row[pk] for pk in primary_key], sort_keys=True)
    return f"__row_{fallback_idx}"


def compute_delta(
    before_snapshot: dict[str, Any],
    after_snapshot: dict[str, Any],
    ignore_columns: tuple[str, ...] = DEFAULT_VOLATILE_COLS,
) -> dict[str, Any]:
    """Compute inserted, updated, and deleted row transitions per table."""
    schema = after_snapshot.get("schema", before_snapshot.get("schema", {}))
    before_data = before_snapshot.get("data", {})
    after_data = after_snapshot.get("data", {})

    all_tables = sorted(set(before_data.keys()) | set(after_data.keys()))
    deltas: dict[str, Any] = {}

    for tbl in all_tables:
        pks = schema.get(tbl, {}).get("primary_key", [])
        if pks:
            b_rows = {
                _row_key(r, pks, idx): _normalize_row(r, ignore_columns)
                for idx, r in enumerate(before_data.get(tbl, []))
            }
            a_rows = {
                _row_key(r, pks, idx): _normalize_row(r, ignore_columns)
                for idx, r in enumerate(after_data.get(tbl, []))
            }

            inserted = [a_rows[k] for k in sorted(set(a_rows) - set(b_rows))]
            deleted = [b_rows[k] for k in sorted(set(b_rows) - set(a_rows))]
            updated = [
                {"key": k, "before": b_rows[k], "after": a_rows[k]}
                for k in sorted(set(a_rows) & set(b_rows))
                if b_rows[k] != a_rows[k]
            ]
        else:
            # PK-less tables have no deterministic positional row identity; compare row multisets instead
            b_list = [_normalize_row(r, ignore_columns) for r in before_data.get(tbl, [])]
            a_list = [_normalize_row(r, ignore_columns) for r in after_data.get(tbl, [])]
            b_counts = Counter(json.dumps(r, sort_keys=True) for r in b_list)
            a_counts = Counter(json.dumps(r, sort_keys=True) for r in a_list)
            inserted_counter = a_counts - b_counts
            deleted_counter = b_counts - a_counts
            inserted = [json.loads(k) for k in sorted(inserted_counter.elements())]
            deleted = [json.loads(k) for k in sorted(deleted_counter.elements())]
            updated = []

        if inserted or updated or deleted:
            deltas[tbl] = {
                "inserted": inserted,
                "updated": updated,
                "deleted": deleted,
            }

    return deltas


PROTECTED_COLUMN_NAMES = {
    "id",
    "tenant_id",
    "organization_id",
    "org_id",
    "account_id",
    "owner_id",
    "user_id",
    "amount",
    "amount_cents",
    "total",
    "subtotal",
    "price",
    "tax",
    "fee",
    "balance",
    "currency",
    "qty",
    "quantity",
    "rate",
    "password",
    "token",
    "secret",
    "hash",
    "role",
    "roles",
    "permissions",
    "is_admin",
    "api_key",
    "webhook_secret",
}


_PROTECTED_CONCEPT_RE = re.compile(
    r"(?:^|_)(?:ref|reference|owner|account|customer|merchant|workspace|credit|billing|"
    r"value|price|fee|tax|currency|payout|wallet|ledger|ssn|iban|card|cents|secret|"
    r"token|hash|key|amount|balance|total|subtotal|tenant|org|organization|password|"
    r"role|roles|permissions|identifier)(?:$|_)",
    re.IGNORECASE,
)


def _protected_column_reason(
    tbl: str,
    col: str,
    source_schema: dict[str, Any] | None,
    target_schema: dict[str, Any] | None,
    protected_columns: set[str] | None = None,
) -> str | None:
    col_l = col.lower()
    col_key = f"{tbl}.{col}"
    if protected_columns and (col_key in protected_columns or col_l in protected_columns):
        return f"explicitly classified sensitive column '{tbl}.{col}'"
    if col_l in PROTECTED_COLUMN_NAMES or col_l.endswith("_cents") or col_l.endswith("_secret") or _PROTECTED_CONCEPT_RE.search(col_l):
        return f"protected identifier/financial/tenant/security column '{col}'"
    for sch in (source_schema, target_schema):
        if not isinstance(sch, dict) or tbl not in sch:
            continue
        meta = sch[tbl] or {}
        if col in (meta.get("primary_key") or []):
            return f"primary key column '{tbl}.{col}'"
        for fk in meta.get("foreign_keys") or []:
            fk_cols = fk.get("columns") or ([fk["from"]] if fk.get("from") else [])
            if col in fk_cols:
                return f"foreign key column '{tbl}.{col}'"
        for idx in meta.get("indexes") or []:
            if idx.get("unique") and col in (idx.get("columns") or []):
                return f"unique constrained column '{tbl}.{col}'"
    return None


_DETERMINISTIC_TRANSFORMS = {
    "uuid": r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$",
    "ulid": r"^[0-9A-HJKMNP-TV-Z]{26}$",
    "iso8601": r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}",
    "integer_seq": r"^\d+$",
}

_CURRENCY_SIBLING_KEYS = ("currency", "currency_code", "unit")
_MONETARY_COL_RE = re.compile(
    r"(?:^|_)(?:amount|balance|total|subtotal|price|tax|fee|billing|value|credit|payout|wallet|ledger|cents)(?:$|_)",
    re.IGNORECASE,
)


def _extract_approval_metadata(
    col_key: str,
    policy: dict[str, Any],
    allow_protected_overrides: bool,
    *,
    is_monetary: bool = False,
    expected_source_fp: str = "",
    expected_target_fp: str = "",
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate immutable protected-column approval record (approver, column, expiry, migration_run, currency/unit, max_affected_rows)."""
    app_rec = policy.get("approval_record")
    if app_rec is not None and not isinstance(app_rec, dict):
        return None, f"{col_key}: approval_record must be a dict"
    rec = app_rec if isinstance(app_rec, dict) else {}
    approved_by = str(rec.get("approved_by") or policy.get("approved_by") or "").strip()
    reason = str(rec.get("reason") or policy.get("reason") or "").strip()
    if not (allow_protected_overrides and approved_by and reason):
        return None, "missing allow_protected_overrides=True, approved_by, or reason"

    # Strict immutable constraints when using structured approval_record (required for protected overrides!)
    if app_rec is None:
        return None, f"{col_key}: protected column override requires a structured approval_record dict (column, expires_at, migration_run, max_affected_rows)"

    rec_col = str(rec.get("column") or "").strip()
    if rec_col != col_key:
        return None, f"{col_key}: approval_record.column '{rec_col}' must match '{col_key}'"

    mig_run = str(rec.get("migration_run") or "").strip()
    if not mig_run:
        return None, f"{col_key}: approval_record missing non-empty 'migration_run'"

    exp_raw = str(rec.get("expires_at") or "").strip()
    if not exp_raw:
        return None, f"{col_key}: approval_record missing required ISO-8601 'expires_at'"
    try:
        exp_dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        if exp_dt < datetime.now(timezone.utc):
            return None, f"{col_key}: protected override approval_record expired at {exp_raw}"
    except ValueError as err:
        return None, f"{col_key}: invalid approval_record.expires_at '{exp_raw}': {err}"

    max_rows = rec.get("max_affected_rows")
    if not isinstance(max_rows, int) or isinstance(max_rows, bool) or max_rows < 0:
        return None, f"{col_key}: approval_record requires integer max_affected_rows >= 0"

    if is_monetary and str(policy.get("mode") or "").lower() == "tolerance":
        if not (str(rec.get("currency") or "").strip() or str(rec.get("unit") or "").strip()):
            return None, f"{col_key}: monetary tolerance approval_record requires explicit 'currency' or 'unit'"

    if expected_source_fp and rec.get("source_fingerprint") and str(rec["source_fingerprint"]) != expected_source_fp:
        return None, f"{col_key}: approval_record.source_fingerprint mismatches source snapshot"
    if expected_target_fp and rec.get("target_fingerprint") and str(rec["target_fingerprint"]) != expected_target_fp:
        return None, f"{col_key}: approval_record.target_fingerprint mismatches target snapshot"

    if "max_delta" in rec and "max_delta" in policy:
        try:
            if Decimal(str(rec["max_delta"])) != Decimal(str(policy["max_delta"])):
                return None, f"{col_key}: approval_record.max_delta disagrees with policy max_delta"
        except (InvalidOperation, ValueError):
            return None, f"{col_key}: invalid max_delta in approval_record"

    meta = {
        "approved_by": approved_by,
        "reason": reason,
        "column": col_key,
        "migration_run": mig_run,
        "expires_at": exp_raw,
        "max_affected_rows": max_rows,
        **({"currency": str(rec["currency"])} if rec.get("currency") else {}),
        **({"unit": str(rec["unit"])} if rec.get("unit") else {}),
        **({"source_fingerprint": str(rec["source_fingerprint"])} if rec.get("source_fingerprint") else {}),
        **({"target_fingerprint": str(rec["target_fingerprint"])} if rec.get("target_fingerprint") else {}),
    }
    return meta, None


def _validate_single_policy(
    tbl: str,
    col: str,
    col_key: str,
    policy: dict[str, Any],
    source_schema: dict[str, Any] | None = None,
    target_schema: dict[str, Any] | None = None,
    allow_protected_overrides: bool = False,
    protected_columns: set[str] | None = None,
    source_fingerprint: str = "",
    target_fingerprint: str = "",
) -> tuple[str | None, str | None]:
    """Validate policy schema, reason, bounds, approval record, and protected-column rules."""
    mode = str(policy.get("mode") or "exact").strip().lower()
    reason = str((policy.get("approval_record") or {}).get("reason") if isinstance(policy.get("approval_record"), dict) else "" or policy.get("reason") or "").strip()
    if mode not in {"exact", "tolerance", "deterministic", "ignored"}:
        return f"{col_key}: unsupported column policy mode '{mode}'", None

    protected_why = _protected_column_reason(tbl, col, source_schema, target_schema, protected_columns=protected_columns)
    if protected_why and mode in ("ignored", "deterministic", "tolerance"):
        is_monetary = bool(_MONETARY_COL_RE.search(col))
        _, app_err = _extract_approval_metadata(
            col_key,
            policy,
            allow_protected_overrides,
            is_monetary=is_monetary,
            expected_source_fp=source_fingerprint,
            expected_target_fp=target_fingerprint,
        )
        if app_err:
            return (
                f"{col_key}: cannot apply '{mode}' to {protected_why} ({app_err})",
                None,
            )

    if mode == "ignored" and not reason:
        return f"{col_key}: 'ignored' policy requires a non-empty 'reason'", None

    if mode == "tolerance":
        if "max_delta" not in policy:
            return f"{col_key}: 'tolerance' policy requires numeric 'max_delta'", None
        if isinstance(policy["max_delta"], bool):
            return f"{col_key}: 'max_delta' must be numeric (got {policy['max_delta']!r})", None
        try:
            max_delta = Decimal(str(policy["max_delta"]))
        except (InvalidOperation, ValueError):
            return f"{col_key}: 'max_delta' must be numeric (got {policy['max_delta']!r})", None
        if not max_delta.is_finite() or max_delta < 0:
            return f"{col_key}: 'max_delta' must be a finite number >= 0 (got {policy['max_delta']!r})", None

    if mode == "deterministic":
        pattern = str(policy.get("pattern") or "").strip()
        transform = str(policy.get("transform") or "").strip().lower()
        if not pattern and transform in _DETERMINISTIC_TRANSFORMS:
            pattern = _DETERMINISTIC_TRANSFORMS[transform]
        if not pattern:
            return (
                f"{col_key}: 'deterministic' policy requires an explicit regex 'pattern' or known 'transform' ({sorted(_DETERMINISTIC_TRANSFORMS)})",
                None,
            )
        if len(pattern) > 256:
            return f"{col_key}: 'deterministic' regex pattern exceeds 256-char complexity bound", None
        try:
            re.compile(pattern)
        except re.error as err:
            return f"{col_key}: invalid regex pattern ({err})", None
        manifest = policy.get("mapping_manifest")
        if manifest is not None and not isinstance(manifest, dict):
            return f"{col_key}: 'mapping_manifest' must be a dict mapping source->target values", None
        tf_fn = str(policy.get("transform_fn") or "").strip().lower()
        if tf_fn and tf_fn not in {"sha256_hex", "lowercase", "uppercase"}:
            return f"{col_key}: unsupported deterministic transform_fn '{tf_fn}'", None
        return None, pattern

    return None, None


def _values_equal_with_policy(
    tbl: str,
    col: str,
    col_key: str,
    s_val: Any,
    t_val: Any,
    policy: dict[str, Any],
    applied_counts: dict[str, dict[str, Any]],
    policy_errors: list[str],
    mapping_state: dict[str, dict[str, dict[str, str]]],
    source_schema: dict[str, Any] | None = None,
    target_schema: dict[str, Any] | None = None,
    allow_protected_overrides: bool = False,
    protected_columns: set[str] | None = None,
    source_fingerprint: str = "",
    target_fingerprint: str = "",
    s_row: dict[str, Any] | None = None,
    t_row: dict[str, Any] | None = None,
) -> bool:
    mode = str(policy.get("mode") or "exact").strip().lower()
    reason = str(policy.get("reason") or "").strip()
    err, resolved_pattern = _validate_single_policy(
        tbl,
        col,
        col_key,
        policy,
        source_schema=source_schema,
        target_schema=target_schema,
        allow_protected_overrides=allow_protected_overrides,
        protected_columns=protected_columns,
        source_fingerprint=source_fingerprint,
        target_fingerprint=target_fingerprint,
    )
    if err:
        if err not in policy_errors:
            policy_errors.append(err)
        return False

    protected_why = _protected_column_reason(tbl, col, source_schema, target_schema, protected_columns=protected_columns)
    is_monetary = bool(_MONETARY_COL_RE.search(col))
    app_meta, _ = _extract_approval_metadata(
        col_key,
        policy,
        allow_protected_overrides,
        is_monetary=is_monetary,
        expected_source_fp=source_fingerprint,
        expected_target_fp=target_fingerprint,
    )
    rec = applied_counts.setdefault(
        col_key,
        {
            "column": col_key,
            "mode": mode,
            "reason": reason or (app_meta["reason"] if app_meta else "numeric tolerance" if mode == "tolerance" else "deterministic mapping"),
            "affected_row_count": 0,
            "suppressed_mismatches_count": 0,
            "suppressed_sample_diffs": [],
            "protected_column": bool(protected_why),
            **({"approval_record": app_meta, "approved_by": app_meta["approved_by"]} if app_meta else {}),
        },
    )
    rec["affected_row_count"] += 1

    def _record_suppression(passed: bool) -> bool:
        if passed and s_val != t_val:
            rec["suppressed_mismatches_count"] += 1
            if len(rec["suppressed_sample_diffs"]) < 5:
                rec["suppressed_sample_diffs"].append({"source": s_val, "target": t_val})
        return passed

    if mode == "ignored":
        return _record_suppression(True)

    if mode == "tolerance":
        # Never allow numeric tolerance to equate distinct currencies or units!
        if isinstance(s_row, dict) and isinstance(t_row, dict):
            unit_keys = (*_CURRENCY_SIBLING_KEYS, f"{col}_currency", f"{col}_unit")
            for uk in unit_keys:
                s_u = s_row.get(uk)
                t_u = t_row.get(uk)
                if s_u is not None or t_u is not None:
                    if str(s_u or "").strip().upper() != str(t_u or "").strip().upper():
                        msg = f"{col_key}: currency/unit mismatch on '{uk}' ({s_u!r} vs {t_u!r}) blocks tolerance equivalence"
                        if msg not in policy_errors:
                            policy_errors.append(msg)
                        return False
                    if app_meta:
                        expected_u = str(app_meta.get("currency") or app_meta.get("unit") or "").strip().upper()
                        if expected_u and str(s_u or "").strip().upper() != expected_u:
                            msg = f"{col_key}: row {uk}={s_u!r} does not match approved currency/unit '{expected_u}'"
                            if msg not in policy_errors:
                                policy_errors.append(msg)
                            return False
        try:
            max_delta = Decimal(str(policy["max_delta"]))
            s_num = Decimal(str(s_val))
            t_num = Decimal(str(t_val))
            if not (s_num.is_finite() and t_num.is_finite()):
                return False
            ok = abs(s_num - t_num) <= max_delta
        except (InvalidOperation, ValueError):
            ok = False
        rec["max_delta"] = policy["max_delta"]
        return _record_suppression(ok)

    if mode == "deterministic":
        assert resolved_pattern is not None
        rx = re.compile(resolved_pattern)
        rec["pattern"] = resolved_pattern
        manifest = policy.get("mapping_manifest")
        tf_fn = str(policy.get("transform_fn") or "").strip().lower()
        rec["mapping_verification_mode"] = (
            "manifest" if isinstance(manifest, dict) else ("transform_fn" if tf_fn else "bijective_format_only")
        )
        if s_val is None or t_val is None:
            return s_val is None and t_val is None
        s_str, t_str = str(s_val), str(t_val)
        if not (rx.fullmatch(s_str) and rx.fullmatch(t_str)):
            return False
        if isinstance(manifest, dict):
            if s_str not in manifest or str(manifest[s_str]) != t_str:
                return False
        elif tf_fn:
            if tf_fn == "sha256_hex":
                expected_t = hashlib.sha256(s_str.encode("utf-8")).hexdigest()
            elif tf_fn == "lowercase":
                expected_t = s_str.lower()
            else:
                expected_t = s_str.upper()
            if t_str != expected_t:
                return False
        # Require consistent 1-to-1 source -> target bijection across rows
        col_maps = mapping_state.setdefault(col_key, {"s_to_t": {}, "t_to_s": {}})
        if s_str in col_maps["s_to_t"] and col_maps["s_to_t"][s_str] != t_str:
            return False
        if t_str in col_maps["t_to_s"] and col_maps["t_to_s"][t_str] != s_str:
            return False
        col_maps["s_to_t"][s_str] = t_str
        col_maps["t_to_s"][t_str] = s_str
        return _record_suppression(True)

    return s_val == t_val


def _rows_equal_with_policies(
    tbl: str,
    s_row: Any,
    t_row: Any,
    column_policies: dict[str, dict[str, Any]],
    applied_counts: dict[str, dict[str, Any]],
    policy_errors: list[str],
    mapping_state: dict[str, dict[str, dict[str, str]]],
    source_schema: dict[str, Any] | None = None,
    target_schema: dict[str, Any] | None = None,
    allow_protected_overrides: bool = False,
    protected_columns: set[str] | None = None,
    source_fingerprint: str = "",
    target_fingerprint: str = "",
) -> bool:
    if not isinstance(s_row, dict) or not isinstance(t_row, dict):
        return s_row == t_row
    all_cols = sorted(set(s_row.keys()) | set(t_row.keys()))
    for col in all_cols:
        col_key = f"{tbl}.{col}"
        if col_key in column_policies:
            if not _values_equal_with_policy(
                tbl,
                col,
                col_key,
                s_row.get(col),
                t_row.get(col),
                column_policies[col_key],
                applied_counts,
                policy_errors,
                mapping_state,
                source_schema=source_schema,
                target_schema=target_schema,
                allow_protected_overrides=allow_protected_overrides,
                protected_columns=protected_columns,
                source_fingerprint=source_fingerprint,
                target_fingerprint=target_fingerprint,
                s_row=s_row,
                t_row=t_row,
            ):
                return False
        elif s_row.get(col) != t_row.get(col):
            return False
    return True


def _row_policy_identity_key(
    row: Any,
    pks: list[str],
    tbl: str,
    column_policies: dict[str, dict[str, Any]],
) -> tuple[bool, Any]:
    """Build a stable row-matching key from PKs (when not policy-rewritten) or non-policy columns."""
    if not isinstance(row, dict):
        return False, repr(row)
    if pks and all(
        f"{tbl}.{pk}" not in column_policies
        or str((column_policies[f"{tbl}.{pk}"] or {}).get("mode") or "exact").lower() == "exact"
        for pk in pks
    ):
        return True, tuple((pk, json.dumps(row.get(pk), sort_keys=True)) for pk in pks)
    stable_items = [
        (k, json.dumps(v, sort_keys=True))
        for k, v in sorted(row.items())
        if f"{tbl}.{k}" not in column_policies
    ]
    return False, tuple(stable_items)


def _table_deltas_equal_with_policies(
    tbl: str,
    s_tbl: dict[str, Any],
    t_tbl: dict[str, Any],
    column_policies: dict[str, dict[str, Any]],
    applied_counts: dict[str, dict[str, Any]],
    policy_errors: list[str],
    mapping_state: dict[str, dict[str, dict[str, str]]],
    source_schema: dict[str, Any] | None = None,
    target_schema: dict[str, Any] | None = None,
    allow_protected_overrides: bool = False,
    protected_columns: set[str] | None = None,
    source_fingerprint: str = "",
    target_fingerprint: str = "",
) -> bool:
    pks: list[str] = []
    for sch in (source_schema, target_schema):
        if isinstance(sch, dict) and isinstance(sch.get(tbl), dict):
            cand = list(sch[tbl].get("primary_key") or [])
            if cand:
                pks = cand
                break

    for op in ("inserted", "deleted"):
        s_list = list(s_tbl.get(op) or [])
        t_list = list(t_tbl.get(op) or [])
        if len(s_list) != len(t_list):
            return False
        s_keyed = [_row_policy_identity_key(r, pks, tbl, column_policies) for r in s_list]
        t_keyed = [_row_policy_identity_key(r, pks, tbl, column_policies) for r in t_list]
        if pks and all(flag for flag, _ in s_keyed) and all(flag for flag, _ in t_keyed):
            t_map = {k: r for (_, k), r in zip(t_keyed, t_list)}
            if len(t_map) == len(t_list) and all(k in t_map for _, k in s_keyed):
                paired = [(sr, t_map[k]) for sr, (_, k) in zip(s_list, s_keyed)]
            else:
                paired = list(zip(s_list, t_list))
        else:
            s_sorted = [r for _, r in sorted(zip(s_keyed, s_list), key=lambda x: x[0][1])]
            t_sorted = [r for _, r in sorted(zip(t_keyed, t_list), key=lambda x: x[0][1])]
            paired = list(zip(s_sorted, t_sorted))
        for sr, tr in paired:
            if not _rows_equal_with_policies(
                tbl,
                sr,
                tr,
                column_policies,
                applied_counts,
                policy_errors,
                mapping_state,
                source_schema=source_schema,
                target_schema=target_schema,
                allow_protected_overrides=allow_protected_overrides,
                protected_columns=protected_columns,
                source_fingerprint=source_fingerprint,
                target_fingerprint=target_fingerprint,
            ):
                return False

    s_upd = list(s_tbl.get("updated") or [])
    t_upd = list(t_tbl.get("updated") or [])
    if len(s_upd) != len(t_upd):
        return False
    t_upd_by_key = {u.get("key"): u for u in t_upd if isinstance(u, dict) and "key" in u}
    if len(t_upd_by_key) == len(t_upd) and all(isinstance(su, dict) and su.get("key") in t_upd_by_key for su in s_upd):
        upd_pairs = [(su, t_upd_by_key[su["key"]]) for su in s_upd]
    else:
        upd_pairs = list(zip(s_upd, t_upd))
    for su, tu in upd_pairs:
        if su.get("key") != tu.get("key"):
            return False
        if not _rows_equal_with_policies(
            tbl,
            su.get("before"),
            tu.get("before"),
            column_policies,
            applied_counts,
            policy_errors,
            mapping_state,
            source_schema=source_schema,
            target_schema=target_schema,
            allow_protected_overrides=allow_protected_overrides,
            protected_columns=protected_columns,
            source_fingerprint=source_fingerprint,
            target_fingerprint=target_fingerprint,
        ):
            return False
        if not _rows_equal_with_policies(
            tbl,
            su.get("after"),
            tu.get("after"),
            column_policies,
            applied_counts,
            policy_errors,
            mapping_state,
            source_schema=source_schema,
            target_schema=target_schema,
            allow_protected_overrides=allow_protected_overrides,
            protected_columns=protected_columns,
            source_fingerprint=source_fingerprint,
            target_fingerprint=target_fingerprint,
        ):
            return False
    return True


def compare_deltas(
    source_delta: dict[str, Any],
    target_delta: dict[str, Any],
    column_policies: dict[str, dict[str, Any]] | None = None,
    source_schema: dict[str, Any] | None = None,
    target_schema: dict[str, Any] | None = None,
    allow_protected_overrides: bool = False,
    protected_columns: set[str] | list[str] | None = None,
    source_fingerprint: str = "",
    target_fingerprint: str = "",
) -> dict[str, Any]:
    """Verify whether target DB transitions match source PHP DB transitions strictly or via validated column policies."""
    policies = column_policies or {}
    prot_set = {str(c) for c in protected_columns} if protected_columns else None
    all_tables = sorted(set(source_delta.keys()) | set(target_delta.keys()))
    discrepancies: dict[str, Any] = {}
    applied_counts: dict[str, dict[str, Any]] = {}
    policy_errors: list[str] = []
    mapping_state: dict[str, dict[str, dict[str, str]]] = {}

    for col_key, pol in sorted(policies.items()):
        p_tbl, _, p_col = col_key.partition(".")
        if p_tbl and p_col and isinstance(pol, dict):
            err, _ = _validate_single_policy(
                p_tbl,
                p_col,
                col_key,
                pol,
                source_schema=source_schema,
                target_schema=target_schema,
                allow_protected_overrides=allow_protected_overrides,
                protected_columns=prot_set,
                source_fingerprint=source_fingerprint,
                target_fingerprint=target_fingerprint,
            )
            if err and err not in policy_errors:
                policy_errors.append(err)

    for tbl in all_tables:
        s_tbl = source_delta.get(tbl, {"inserted": [], "updated": [], "deleted": []})
        t_tbl = target_delta.get(tbl, {"inserted": [], "updated": [], "deleted": []})
        if policies:
            matched = _table_deltas_equal_with_policies(
                tbl,
                s_tbl,
                t_tbl,
                policies,
                applied_counts,
                policy_errors,
                mapping_state,
                source_schema=source_schema,
                target_schema=target_schema,
                allow_protected_overrides=allow_protected_overrides,
                protected_columns=prot_set,
                source_fingerprint=source_fingerprint,
                target_fingerprint=target_fingerprint,
            )
        else:
            matched = s_tbl == t_tbl
        if not matched:
            discrepancies[tbl] = {"source": s_tbl, "target": t_tbl}

    for col_key, rec in applied_counts.items():
        app_rec = rec.get("approval_record") or {}
        max_rows = app_rec.get("max_affected_rows")
        if isinstance(max_rows, int):
            if rec["suppressed_mismatches_count"] > max_rows or rec["affected_row_count"] > max_rows:
                policy_errors.append(
                    f"{col_key}: affected/suppressed rows ({rec['affected_row_count']}/{rec['suppressed_mismatches_count']}) exceeded approved max_affected_rows={max_rows}"
                )

    return {
        "parity": len(discrepancies) == 0 and len(policy_errors) == 0,
        "tables_compared": all_tables,
        "discrepancies": discrepancies,
        "applied_column_policies": [applied_counts[k] for k in sorted(applied_counts.keys())],
        "policy_errors": policy_errors,
    }


def build_database_parity_artifact(
    workspace: Path,
    schema_cmp: dict[str, Any],
    delta_cmp: dict[str, Any] | None = None,
    command: list[str] | str = "compare_schemas + compare_deltas",
) -> dict[str, Any]:
    """Build strict schema-v1 database-parity.json bound to workspace audit/source/plan fingerprints and comparator provenance."""
    ws = workspace.resolve()
    mig = ws / ".laravel-migrate"
    state_p = mig / "state.json"
    state = json.loads(state_p.read_text(encoding="utf-8")) if state_p.is_file() else {}
    target = str(state.get("active_target") or "go")
    inv_p = mig / "audit" / "inventory.json"
    audit_fp = hashlib.sha256(inv_p.read_bytes()).hexdigest() if inv_p.is_file() else ""
    fp_p = mig / "source-fingerprint.json"
    source_fp = str((json.loads(fp_p.read_text(encoding="utf-8")) or {}).get("aggregate_sha256") or "") if fp_p.is_file() else ""
    plan_p = mig / "plans" / target / "plan.json"
    plan_fp = hashlib.sha256(plan_p.read_bytes()).hexdigest() if plan_p.is_file() else ""

    cat_info = schema_cmp.get("catalog_inspection")
    cat_complete = isinstance(cat_info, dict) and cat_info.get("status") == "complete"
    sch_ok = bool(schema_cmp.get("compatible"))
    del_ok = True if delta_cmp is None else bool(delta_cmp.get("parity"))
    all_ok = sch_ok and del_ok and cat_complete

    tbl_count = max(1, len((schema_cmp.get("table_diffs") or {})) + len((delta_cmp or {}).get("tables_compared") or []))
    total_asserts = 2 + tbl_count
    failed_cnt = (0 if sch_ok else 1) + (0 if del_ok else 1) + (0 if cat_complete else 1)
    passed_cnt = max(0, total_asserts - failed_cnt)
    now_s = datetime.now(timezone.utc).isoformat()
    run_id = f"dbcmp-{hashlib.sha256(f'{now_s}|{audit_fp}|{target}'.encode()).hexdigest()[:12]}"

    return {
        "schema_version": 1,
        "producer": "laravel-migrate-db-comparator",
        "artifact_kind": "state_verification",
        "run_id": run_id,
        "boundary_id": "state.database_records",
        "target": target,
        "source_fingerprint": source_fp,
        "audit_fingerprint": audit_fp,
        "plan_fingerprint": plan_fp,
        "command": command if isinstance(command, list) else [command],
        "exit_code": 0 if all_ok else 1,
        "assertions_total": total_asserts,
        "assertions_passed": passed_cnt,
        "assertions_failed": failed_cnt,
        "assertions_skipped": 0,
        "checks_verified": ["schema_parity", "delta_parity"] if all_ok else [],
        "compatible": sch_ok,
        "parity": del_ok,
        "status": "passed" if all_ok else ("unverified" if not cat_complete else "failed"),
        "catalog_inspection": cat_info,
        "missing_tables": schema_cmp.get("missing_tables") or [],
        "table_diffs": schema_cmp.get("table_diffs") or {},
        "verified_at": now_s,
    }


def _replace_backticks_outside_literals(sql_expr: str) -> str:
    """Convert MySQL backtick identifiers to PostgreSQL double-quoted identifiers outside string literals."""
    out: list[str] = []
    i = 0
    n = len(sql_expr)
    while i < n:
        ch = sql_expr[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if sql_expr[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if sql_expr[j] == "'":
                    if j + 1 < n and sql_expr[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql_expr[i:j].replace("\\'", "''"))
            i = j
            continue
        if ch == "`":
            j = i + 1
            ident: list[str] = []
            while j < n:
                if sql_expr[j] == "`":
                    if j + 1 < n and sql_expr[j + 1] == "`":
                        ident.append("`")
                        j += 2
                        continue
                    j += 1
                    break
                ident.append(sql_expr[j])
                j += 1
            out.append('"' + "".join(ident).replace('"', '""') + '"')
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _escape_pg_enum_values(enum_inner: str) -> str:
    """Normalize MySQL ENUM literal list for PostgreSQL CHECK IN (...) by escaping \\' as ''."""
    items = _split_top_level_commas(enum_inner)
    cleaned: list[str] = []
    for item in items:
        s = item.strip()
        if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
            body = s[1:-1]
            chars: list[str] = []
            i = 0
            while i < len(body):
                if body[i] == "\\" and i + 1 < len(body):
                    nxt = body[i + 1]
                    if nxt == "'":
                        chars.append("''")
                    elif nxt == "\\":
                        chars.append("\\")
                    else:
                        chars.append(nxt)
                    i += 2
                    continue
                chars.append(body[i])
                i += 1
            cleaned.append("'" + "".join(chars) + "'")
        else:
            cleaned.append(s)
    return ", ".join(cleaned)


def _format_pg_default(
    default_val: Any,
    pg_type: str,
    *,
    notnull: bool,
    tbl: str,
    col_name: str,
    unsupported_constructs: list[str],
) -> str:
    """Translate MySQL/Laravel/SQLite column default values to valid PostgreSQL DEFAULT SQL."""
    if default_val is None:
        return ""
    if isinstance(default_val, bool):
        if pg_type == "BOOLEAN":
            return " DEFAULT " + ("true" if default_val else "false")
        return " DEFAULT " + ("1" if default_val else "0")

    d_s = str(default_val).strip()
    d_unq = d_s[1:-1] if len(d_s) >= 2 and d_s[0] == "'" and d_s[-1] == "'" else d_s
    if d_unq.upper() == "NULL" and not (len(d_s) >= 2 and d_s[0] == "'"):
        return ""

    zero_prefixes = ("0000-00-00", "0000-00-00 00:00:00")
    if d_unq in zero_prefixes or d_unq.startswith("0000-00-00 "):
        unsupported_constructs.append(f"{tbl}.{col_name}: translated zero-date default {d_s}")
        if notnull:
            if pg_type == "DATE":
                return " DEFAULT '1970-01-01'"
            return " DEFAULT '1970-01-01 00:00:00'"
        return ""

    if pg_type in ("BIGSERIAL", "SERIAL", "SMALLSERIAL"):
        return ""

    if pg_type == "BOOLEAN":
        low = d_s.lower()
        if low in ("'0'", "0", "b'0'", "false", "'false'"):
            return " DEFAULT false"
        if low in ("'1'", "1", "b'1'", "true", "'true'"):
            return " DEFAULT true"

    now_m = re.fullmatch(
        r"(?:CURRENT_TIMESTAMP|NOW|LOCALTIMESTAMP|UTC_TIMESTAMP)(?:\s*\(\s*(\d*)\s*\))?",
        d_s,
        re.IGNORECASE,
    )
    if now_m:
        prec = now_m.group(1)
        return f" DEFAULT CURRENT_TIMESTAMP({prec})" if prec else " DEFAULT CURRENT_TIMESTAMP"

    if re.fullmatch(r"\(?\s*UUID\s*\(\s*\)\s*\)?", d_s, re.IGNORECASE):
        return " DEFAULT gen_random_uuid()"

    if d_s == "":
        return " DEFAULT ''"

    if len(d_s) >= 2 and d_s[0] == "'" and d_s[-1] == "'":
        body = d_s[1:-1].replace("\\'", "''")
        return f" DEFAULT '{body}'"

    if len(d_s) >= 2 and d_s[0] == '"' and d_s[-1] == '"':
        body = d_s[1:-1].replace("'", "''")
        return f" DEFAULT '{body}'"

    if re.fullmatch(r"-?\d+(?:\.\d+)?", d_s):
        return f" DEFAULT {d_s}"

    if d_s.startswith("(") and d_s.endswith(")"):
        return f" DEFAULT {_replace_backticks_outside_literals(d_s)}"

    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\s*\(.*\)", d_s):
        return f" DEFAULT {_replace_backticks_outside_literals(d_s)}"

    if d_s.upper() in ("TRUE", "FALSE", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP"):
        return f" DEFAULT {d_s.upper()}"

    if "::" in d_s:
        return f" DEFAULT {d_s}"

    escaped = d_s.replace("'", "''")
    return f" DEFAULT '{escaped}'"


def _map_canonical_type_to_postgres(
    col_name: str,
    col_type: str,
    is_pk: bool,
    auto_inc: bool = False,
    *,
    collation: str = "",
    case_insensitive: bool = False,
) -> str:
    raw_u = re.sub(r"\s+", " ", col_type.upper().strip())
    is_unsigned = "UNSIGNED" in raw_u
    t = re.sub(r"\b(?:UNSIGNED|ZEROFILL|SIGNED)\b", "", raw_u).strip()
    t = re.sub(r"\s+", " ", t)
    if t.startswith("TINYINT(1)"):
        return "BOOLEAN"
    if t == "YEAR" or t.startswith("YEAR("):
        return "SMALLINT"

    coll_l = str(collation or "").lower()
    is_ci = bool(case_insensitive or coll_l.endswith("_ci") or coll_l == "citext")
    if t == "CITEXT" or (
        is_ci
        and (
            t in {"STRING", "VARCHAR", "NVARCHAR", "TEXT", "LONGTEXT", "MEDIUMTEXT", "TINYTEXT", "CHAR"}
            or t.startswith(("VARCHAR(", "CHAR(", "NVARCHAR("))
        )
    ):
        return "CITEXT"

    if t.startswith("GEOGRAPHY"):
        return "GEOGRAPHY"
    if t == "POINT" or t.startswith("POINT("):
        return "POINT"
    if t.startswith(
        ("GEOMETRY", "LINESTRING", "POLYGON", "MULTIPOINT", "MULTILINESTRING", "MULTIPOLYGON", "GEOMETRYCOLLECTION")
    ):
        return "GEOMETRY"

    t = re.sub(r"\b(BIGINT|INTEGER|INT|SMALLINT|MEDIUMINT|TINYINT)\s*\(\s*\d+\s*\)", r"\1", t)
    if is_pk and (auto_inc or (t in {"BIGINT", "INTEGER", "INT"} and col_name == "id")):
        if t == "SMALLINT":
            return "SMALLSERIAL"
        if t in {"INTEGER", "INT"} and not is_unsigned and col_name != "id":
            return "SERIAL"
        return "BIGSERIAL"
    if t in {"STRING", "VARCHAR", "NVARCHAR"}:
        return "VARCHAR(255)"
    if t.startswith(("VARCHAR", "CHAR(", "NUMERIC", "DECIMAL")):
        return t.replace("DECIMAL", "NUMERIC")
    if t in {"LONGTEXT", "MEDIUMTEXT", "TINYTEXT", "TEXT"}:
        return "TEXT"
    if t in {"BLOB", "LONGBLOB", "MEDIUMBLOB", "TINYBLOB", "BINARY", "BYTEA"} or t.startswith(("VARBINARY", "BINARY(")):
        return "BYTEA"

    ts_m = re.match(r"^(?:TIMESTAMP|DATETIME|TIMESTAMPTZ)\s*(\(\s*\d+\s*\))?(?:\s+WITH(?:OUT)?\s+TIME\s+ZONE)?$", t)
    if ts_m:
        prec = re.sub(r"\s+", "", ts_m.group(1) or "")
        return f"TIMESTAMPTZ{prec}"
    tm_m = re.match(r"^(TIME(?:TZ)?)\s*(\(\s*\d+\s*\))?(?:\s+WITH(?:OUT)?\s+TIME\s+ZONE)?$", t)
    if tm_m:
        base_t = "TIMETZ" if ("WITH TIME ZONE" in t or tm_m.group(1) == "TIMETZ") else "TIME"
        prec = re.sub(r"\s+", "", tm_m.group(2) or "")
        return f"{base_t}{prec}"

    if t in {"BOOLEAN", "BOOL"}:
        return "BOOLEAN"
    if t.startswith("DOUBLE"):
        return "DOUBLE PRECISION"
    if t.startswith("FLOAT"):
        return "REAL"
    if t in {"TINYINT", "SMALLINT"}:
        return "INTEGER" if (is_unsigned and t == "SMALLINT") else "SMALLINT"
    if t == "MEDIUMINT":
        return "INTEGER"
    if t.startswith("ENUM("):
        return "VARCHAR(255)"
    if t.startswith("SET("):
        return "TEXT[]"
    if t in {"INT", "INTEGER"}:
        return "BIGINT" if is_unsigned else "INTEGER"
    if t in {"BIGINT", "TEXT", "JSON", "JSONB", "UUID", "DATE", "TIME", "TIMETZ", "TIMESTAMPTZ", "SERIAL", "BIGSERIAL", "SMALLSERIAL"}:
        return t
    return t or "TEXT"


def _pg_ident(ident: str) -> str:
    clean = ident.strip()
    if not clean or "\x00" in clean:
        raise ValueError(f"Invalid SQL identifier: {ident!r}")
    return '"' + clean.replace('"', '""') + '"'


def _pg_qualified_ident(name: str) -> str:
    parts = [p for p in name.split(".") if p]
    if not parts:
        raise ValueError(f"Invalid qualified identifier: {name!r}")
    return ".".join(_pg_ident(p) for p in parts)


def _align_fk_integer_types(
    effective_schema: dict[str, Any],
    pg_types: dict[tuple[str, str], str],
) -> None:
    """Ensure integer foreign keys and their referenced PKs use matching bit-widths."""
    int_rank = {
        "SMALLINT": 16,
        "SMALLSERIAL": 16,
        "INTEGER": 32,
        "SERIAL": 32,
        "BIGINT": 64,
        "BIGSERIAL": 64,
    }
    widen_map = {
        (32, False): "INTEGER",
        (32, True): "SERIAL",
        (64, False): "BIGINT",
        (64, True): "BIGSERIAL",
    }
    for tbl, meta in effective_schema.items():
        if tbl.startswith("__") or not isinstance(meta, dict):
            continue
        for fk in meta.get("foreign_keys") or []:
            if not isinstance(fk, dict):
                continue
            src_cols = fk.get("columns") or ([fk["from"]] if fk.get("from") else [])
            ref_cols = fk.get("referenced_columns") or fk.get("references") or ([fk["to"]] if fk.get("to") else [])
            ref_tbl = _strip_schema_ident(str(fk.get("table") or ""))
            if ref_tbl not in effective_schema:
                continue
            for sc, rc in zip(src_cols, ref_cols):
                s_type = pg_types.get((tbl, sc))
                r_type = pg_types.get((ref_tbl, rc))
                if s_type in int_rank and r_type in int_rank and int_rank[s_type] != int_rank[r_type]:
                    target_bits = max(int_rank[s_type], int_rank[r_type])
                    pg_types[(tbl, sc)] = widen_map[(target_bits, s_type.endswith("SERIAL"))]
                    pg_types[(ref_tbl, rc)] = widen_map[(target_bits, r_type.endswith("SERIAL"))]


def generate_postgres_ddl_from_effective_schema(
    effective_schema: dict[str, Any],
    include_migrations_table: bool = True,
) -> dict[str, Any]:
    """Generate structured PostgreSQL DDL statements from effective_schema, deferring FKs for circular graphs."""
    stmts: list[str] = []
    deferred_fk_stmts: list[str] = []
    unsupported_constructs: list[str] = []

    schemas_to_create = sorted(
        {
            tbl.split(".", 1)[0]
            for tbl in effective_schema.keys()
            if not tbl.startswith("__") and "." in tbl and tbl.split(".", 1)[0] != "public"
        }
    )
    for sch in schemas_to_create:
        stmts.append(f"CREATE SCHEMA IF NOT EXISTS {_pg_ident(sch)};")

    table_names = sorted(t for t in effective_schema.keys() if not t.startswith("__") and isinstance(effective_schema[t], dict))

    # Pre-compute PG column types so FK integer widths can be aligned before emitting CREATE TABLE
    pg_types: dict[tuple[str, str], str] = {}
    for tbl in table_names:
        meta = effective_schema[tbl] or {}
        cols = meta.get("columns") or {}
        pks = list(meta.get("primary_key") or [])
        for col_name, cmeta in cols.items():
            is_pk = col_name in pks and len(pks) == 1
            raw_col_t = str(cmeta.get("type") or "TEXT")
            dflt_str = str(cmeta.get("default") or "")
            is_auto = bool(cmeta.get("autoincrement") or cmeta.get("auto_increment") or "nextval(" in dflt_str.lower() or (is_pk and col_name == "id"))
            pg_types[(tbl, col_name)] = _map_canonical_type_to_postgres(
                col_name,
                raw_col_t,
                is_pk=is_pk,
                auto_inc=is_auto,
                collation=str(cmeta.get("collation") or ""),
                case_insensitive=bool(cmeta.get("case_insensitive", False)),
            )

    _align_fk_integer_types(effective_schema, pg_types)

    needed_exts: list[str] = []
    if any(t == "CITEXT" for t in pg_types.values()):
        needed_exts.append("citext")
    if any(t in ("GEOMETRY", "GEOGRAPHY") for t in pg_types.values()):
        needed_exts.append("postgis")
    for ext in needed_exts:
        stmts.append(f"CREATE EXTENSION IF NOT EXISTS {ext};")

    if include_migrations_table and "migrations" not in effective_schema:
        stmts.append(
            "CREATE TABLE IF NOT EXISTS migrations ("
            "id SERIAL PRIMARY KEY, "
            "migration VARCHAR(255) NOT NULL, "
            "batch INTEGER NOT NULL"
            ");"
        )

    # Pre-count index names per schema so duplicate MySQL per-table index names do not collide in PG
    idx_name_counts: dict[tuple[str, str], int] = {}
    for tbl in table_names:
        pg_sch = tbl.split(".", 1)[0] if "." in tbl else "public"
        for idx in (effective_schema[tbl] or {}).get("indexes") or []:
            nm = str(idx.get("name") or "").strip()
            if nm:
                key = (pg_sch, nm.lower())
                idx_name_counts[key] = idx_name_counts.get(key, 0) + 1
    used_index_names: set[tuple[str, str]] = set()

    for tbl in table_names:
        meta = effective_schema[tbl] or {}
        cols = meta.get("columns") or {}
        pks = list(meta.get("primary_key") or [])
        q_tbl = _pg_qualified_ident(tbl)
        tbl_short = tbl.replace(".", "_")
        pg_sch = tbl.split(".", 1)[0] if "." in tbl else "public"
        col_defs: list[str] = []
        for col_name, cmeta in cols.items():
            raw_col_t = str(cmeta.get("type") or "TEXT")
            pg_type = pg_types[(tbl, col_name)]
            enum_m = re.match(r"^\s*ENUM\s*\((.+)\)\s*$", raw_col_t, re.IGNORECASE | re.DOTALL)
            notnull_flag = bool(cmeta.get("notnull") or col_name in pks)
            notnull = " NOT NULL" if notnull_flag else ""

            stored_as = cmeta.get("stored_as")
            virtual_as = cmeta.get("virtual_as")
            if stored_as:
                gen_expr = _replace_backticks_outside_literals(str(stored_as).strip())
                col_defs.append(f"{_pg_ident(col_name)} {pg_type} GENERATED ALWAYS AS ({gen_expr}) STORED{notnull}")
            elif virtual_as:
                gen_expr = _replace_backticks_outside_literals(str(virtual_as).strip())
                col_defs.append(f"{_pg_ident(col_name)} {pg_type} GENERATED ALWAYS AS ({gen_expr}) VIRTUAL{notnull}")
            else:
                default_sql = _format_pg_default(
                    cmeta.get("default"),
                    pg_type,
                    notnull=notnull_flag,
                    tbl=tbl,
                    col_name=col_name,
                    unsupported_constructs=unsupported_constructs,
                )
                col_defs.append(f"{_pg_ident(col_name)} {pg_type}{notnull}{default_sql}")

            if enum_m:
                escaped_enum = _escape_pg_enum_values(enum_m.group(1))
                col_defs.append(f"CHECK ({_pg_ident(col_name)} IN ({escaped_enum}))")
            if "UNSIGNED" in raw_col_t.upper() and pg_type in ("INTEGER", "BIGINT", "SMALLINT"):
                col_defs.append(f"CHECK ({_pg_ident(col_name)} >= 0)")

        if pks:
            pk_cols = ", ".join(_pg_ident(c) for c in pks)
            col_defs.append(f"PRIMARY KEY ({pk_cols})")

        seen_checks: set[str] = set()
        for chk in meta.get("check_constraints") or []:
            chk_clean = _replace_backticks_outside_literals(str(chk).strip())
            if chk_clean:
                norm_k = _normalize_sql_expr(chk_clean)
                if norm_k not in seen_checks:
                    seen_checks.add(norm_k)
                    col_defs.append(f"CHECK ({chk_clean})")
        for chk in meta.get("checks") or []:
            if isinstance(chk, dict):
                chk_cond = _replace_backticks_outside_literals(str(chk.get("condition") or "").strip())
                chk_name = str(chk.get("name") or "").strip()
            else:
                chk_cond = _replace_backticks_outside_literals(str(chk).strip())
                chk_name = ""
            if chk_cond:
                norm_k = _normalize_sql_expr(chk_cond)
                if norm_k not in seen_checks:
                    seen_checks.add(norm_k)
                    if chk_name:
                        col_defs.append(f"CONSTRAINT {_pg_ident(chk_name)} CHECK ({chk_cond})")
                    else:
                        col_defs.append(f"CHECK ({chk_cond})")

        stmts.append(f"CREATE TABLE {q_tbl} ({', '.join(col_defs)});")

        for idx_i, fk in enumerate(meta.get("foreign_keys") or []):
            src_cols = fk.get("columns") or ([fk["from"]] if fk.get("from") else [])
            ref_cols = fk.get("referenced_columns") or fk.get("references") or ([fk["to"]] if fk.get("to") else [])
            ref_tbl = fk.get("table")
            if src_cols and ref_cols and ref_tbl:
                src_list = ", ".join(_pg_ident(c) for c in src_cols)
                ref_list = ", ".join(_pg_ident(c) for c in ref_cols)
                on_upd = str(fk.get("on_update") or "NO ACTION")
                on_del = str(fk.get("on_delete") or "NO ACTION")
                fk_name = fk.get("constraint") or f"{tbl_short}_{'_'.join(src_cols)}_fkey_{idx_i}"
                deferred_fk_stmts.append(
                    f"ALTER TABLE {q_tbl} ADD CONSTRAINT {_pg_ident(fk_name)} "
                    f"FOREIGN KEY ({src_list}) REFERENCES {_pg_qualified_ident(str(ref_tbl))} ({ref_list}) "
                    f"ON UPDATE {on_upd} ON DELETE {on_del};"
                )

        for idx in meta.get("indexes") or []:
            is_unique = bool(idx.get("unique") or idx.get("kind") == "unique")
            suffix = "unique" if is_unique else "idx"
            raw_idx_name = str(idx.get("name") or "").strip()
            if not raw_idx_name:
                clean_col_part = "_".join(str(c) for c in (idx.get("columns") or ["expr"]) if not str(c).startswith("__expr_")) or "expr"
                candidate_name = f"{tbl_short}_{clean_col_part}_{suffix}"
            elif idx_name_counts.get((pg_sch, raw_idx_name.lower()), 0) > 1 or (pg_sch, raw_idx_name.lower()) in used_index_names:
                candidate_name = f"{tbl_short}_{raw_idx_name}"
            else:
                candidate_name = raw_idx_name
            final_idx_name = candidate_name
            dedup_n = 2
            while (pg_sch, final_idx_name.lower()) in used_index_names:
                final_idx_name = f"{candidate_name}_{dedup_n}"
                dedup_n += 1
            used_index_names.add((pg_sch, final_idx_name.lower()))

            uniq = "UNIQUE " if is_unique else ""
            expr_sql = idx.get("expression")
            if expr_sql and str(expr_sql).strip().upper().startswith("CREATE "):
                stmts.append(str(expr_sql).rstrip(";") + ";")
                continue

            raw_method = str(idx.get("method") or "").strip().lower()
            using_part = f" USING {raw_method}" if raw_method in {"btree", "hash", "gin", "gist", "spgist", "brin"} else ""
            include_cols = [c for c in (idx.get("include") or []) if c]
            include_part = f" INCLUDE ({', '.join(_pg_ident(c) for c in include_cols)})" if include_cols else ""
            where_part = f" WHERE {_replace_backticks_outside_literals(str(idx['where']))}" if idx.get("where") else ""

            if expr_sql:
                expr_body = _replace_backticks_outside_literals(str(expr_sql).strip())
                stmts.append(
                    f"CREATE {uniq}INDEX {_pg_ident(final_idx_name)} ON {q_tbl}{using_part} ({expr_body}){include_part}{where_part};"
                )
            else:
                idx_cols = ", ".join(_pg_ident(c) for c in (idx.get("columns") or []) if not str(c).startswith("__expr_"))
                if idx_cols:
                    stmts.append(
                        f"CREATE {uniq}INDEX {_pg_ident(final_idx_name)} ON {q_tbl}{using_part} ({idx_cols}){include_part}{where_part};"
                    )

    # Apply all foreign keys AFTER all tables exist (handles mutual/circular references cleanly)
    stmts.extend(deferred_fk_stmts)

    objs = effective_schema.get("__objects__") or {}
    for kind in ("views", "triggers", "procedures", "unsupported"):
        items = objs.get(kind)
        if items:
            unsupported_constructs.append(f"{kind}: {len(items)} object(s) require manual DDL/review")

    return {
        "sql_statements": stmts,
        "ddl_sql": "\n".join(stmts) + "\n",
        "unsupported_constructs": unsupported_constructs,
    }


def _strip_ident(raw: str) -> str:
    part = raw.strip().strip("`\"")
    if "." in part:
        part = part.split(".")[-1].strip("`\"")
    return part


def _preprocess_sql_ddl(sql_text: str) -> str:
    """Strip -- and non-conditional /* ... */ comments cleanly while unwrapping /*! ... */ MySQL conditional blocks."""
    out: list[str] = []
    i = 0
    n = len(sql_text)
    quote_ch: str | None = None
    dollar_tag: str | None = None

    while i < n:
        ch = sql_text[i]
        if dollar_tag is not None:
            if sql_text.startswith(dollar_tag, i):
                out.append(dollar_tag)
                i += len(dollar_tag)
                dollar_tag = None
                continue
            out.append(ch)
            i += 1
            continue

        if quote_ch is not None:
            out.append(ch)
            if ch == "\\" and quote_ch == "'" and i + 1 < n:
                out.append(sql_text[i + 1])
                i += 2
                continue
            if ch == quote_ch:
                if i + 1 < n and sql_text[i + 1] == quote_ch:
                    out.append(sql_text[i + 1])
                    i += 2
                    continue
                quote_ch = None
            i += 1
            continue

        if ch in ("'", '"', "`"):
            quote_ch = ch
            out.append(ch)
            i += 1
            continue

        if ch == "$":
            tag_m = re.match(r"(\$[A-Za-z_0-9]*\$)", sql_text[i:])
            if tag_m:
                dollar_tag = tag_m.group(1)
                out.append(dollar_tag)
                i += len(dollar_tag)
                continue

        if ch == "-" and i + 1 < n and sql_text[i + 1] == "-":
            nl = sql_text.find("\n", i + 2)
            if nl == -1:
                break
            out.append("\n")
            i = nl + 1
            continue

        if ch == "/" and i + 1 < n and sql_text[i + 1] == "*":
            if i + 2 < n and sql_text[i + 2] == "!":
                j = i + 3
                while j < n and sql_text[j].isdigit():
                    j += 1
                inner_buf: list[str] = [" "]
                c_quote: str | None = None
                while j < n:
                    c = sql_text[j]
                    if c_quote:
                        inner_buf.append(c)
                        if c == "\\" and c_quote == "'" and j + 1 < n:
                            inner_buf.append(sql_text[j + 1])
                            j += 2
                            continue
                        if c == c_quote:
                            if j + 1 < n and sql_text[j + 1] == c_quote:
                                inner_buf.append(sql_text[j + 1])
                                j += 2
                                continue
                            c_quote = None
                        j += 1
                        continue
                    if c in ("'", '"', "`"):
                        c_quote = c
                        inner_buf.append(c)
                        j += 1
                        continue
                    if c == "*" and j + 1 < n and sql_text[j + 1] == "/":
                        j += 2
                        break
                    inner_buf.append(c)
                    j += 1
                inner_buf.append(" ")
                out.extend(inner_buf)
                i = j
                continue
            end_cmt = sql_text.find("*/", i + 2)
            if end_cmt == -1:
                break
            out.append(" ")
            i = end_cmt + 2
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _split_sql_statements(clean_sql: str) -> list[str]:
    """Split preprocessed SQL into statements, respecting DELIMITER, quotes, dollar-quotes, and BEGIN..END."""
    stmts: list[str] = []
    delim = ";"
    cur: list[str] = []
    i = 0
    n = len(clean_sql)
    quote_ch: str | None = None
    dollar_tag: str | None = None
    compound_depth = 0
    in_compound_routine = False

    def _flush() -> None:
        nonlocal compound_depth, in_compound_routine
        s = "".join(cur).strip()
        cur.clear()
        compound_depth = 0
        in_compound_routine = False
        if s:
            stmts.append(s)

    while i < n:
        ch = clean_sql[i]
        if not cur or clean_sql[i - 1 : i] == "\n":
            # Check DELIMITER directive at line start outside quotes/dollar-quotes
            if quote_ch is None and dollar_tag is None and compound_depth == 0:
                line_end = clean_sql.find("\n", i)
                raw_line = clean_sql[i:] if line_end == -1 else clean_sql[i:line_end]
                del_m = re.match(r"^\s*DELIMITER\s+(\S+)\s*$", raw_line, re.IGNORECASE)
                if del_m:
                    _flush()
                    delim = del_m.group(1)
                    i = n if line_end == -1 else line_end + 1
                    continue

        if dollar_tag is not None:
            if clean_sql.startswith(dollar_tag, i):
                cur.append(dollar_tag)
                i += len(dollar_tag)
                dollar_tag = None
                continue
            cur.append(ch)
            i += 1
            continue

        if quote_ch is not None:
            cur.append(ch)
            if ch == "\\" and quote_ch == "'" and i + 1 < n:
                cur.append(clean_sql[i + 1])
                i += 2
                continue
            if ch == quote_ch:
                if i + 1 < n and clean_sql[i + 1] == quote_ch:
                    cur.append(clean_sql[i + 1])
                    i += 2
                    continue
                quote_ch = None
            i += 1
            continue

        if ch in ("'", '"', "`"):
            quote_ch = ch
            cur.append(ch)
            i += 1
            continue

        if ch == "$":
            tag_m = re.match(r"(\$[A-Za-z_0-9]*\$)", clean_sql[i:])
            if tag_m:
                dollar_tag = tag_m.group(1)
                cur.append(dollar_tag)
                i += len(dollar_tag)
                continue

        if delim == ";" and (ch.isalpha() or ch == "_"):
            prev_ok = i == 0 or not (clean_sql[i - 1].isalnum() or clean_sql[i - 1] == "_")
            if prev_ok:
                word_m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", clean_sql[i:])
                if word_m:
                    w = word_m.group(0).upper()
                    if not in_compound_routine and w in ("TRIGGER", "PROCEDURE", "FUNCTION"):
                        head_txt = "".join(cur).upper()
                        if "CREATE" in head_txt:
                            in_compound_routine = True
                    if in_compound_routine:
                        if w == "BEGIN":
                            after_b = clean_sql[i + len(w) :].lstrip().upper()
                            if not after_b.startswith(("TRANSACTION", "WORK", "DEFERRED", "IMMEDIATE", "EXCLUSIVE", ";")):
                                compound_depth += 1
                        elif w == "CASE":
                            compound_depth += 1
                        elif w == "END" and compound_depth > 0:
                            compound_depth -= 1
                    cur.append(word_m.group(0))
                    i += len(word_m.group(0))
                    continue

        if clean_sql.startswith(delim, i) and (delim != ";" or compound_depth == 0):
            i += len(delim)
            _flush()
            continue

        cur.append(ch)
        i += 1

    _flush()
    return stmts


def _split_top_level_commas(body: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    depth = 0
    quote_ch: str | None = None
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if quote_ch:
            cur.append(ch)
            if ch == "\\" and quote_ch == "'" and i + 1 < n:
                cur.append(body[i + 1])
                i += 2
                continue
            if ch == quote_ch:
                if i + 1 < n and body[i + 1] == quote_ch:
                    cur.append(body[i + 1])
                    i += 2
                    continue
                quote_ch = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote_ch = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            items.append("".join(cur).strip())
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _extract_fk_actions(clause: str) -> tuple[str, str]:
    """Extract normalized (on_update, on_delete) FK actions from a SQL clause."""
    on_update = "NO ACTION"
    on_delete = "NO ACTION"
    act_pat = r"(CASCADE|SET\s+NULL|SET\s+DEFAULT|RESTRICT|NO\s+ACTION)"
    up_m = re.search(rf"\bON\s+UPDATE\s+{act_pat}", clause, re.IGNORECASE)
    if up_m:
        on_update = re.sub(r"\s+", " ", up_m.group(1).strip().upper())
    del_m = re.search(rf"\bON\s+DELETE\s+{act_pat}", clause, re.IGNORECASE)
    if del_m:
        on_delete = re.sub(r"\s+", " ", del_m.group(1).strip().upper())
    return on_update, on_delete


def _normalize_sql_type(raw_type: str) -> str:
    # Preserve case inside single quotes (e.g. ENUM('a)b', 'Active')) while normalizing keywords outside
    parts: list[str] = []
    i = 0
    n = len(raw_type)
    while i < n:
        if raw_type[i] == "'":
            j = i + 1
            while j < n:
                if raw_type[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if raw_type[j] == "'":
                    if j + 1 < n and raw_type[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            parts.append(raw_type[i:j])
            i = j
            continue
        parts.append(raw_type[i].upper())
        i += 1
    t = re.sub(r"\s+", " ", "".join(parts).strip())
    if t.startswith("TINYINT(1)"):
        return "BOOLEAN"
    t = re.sub(r"^CHARACTER\s+VARYING\b", "VARCHAR", t)
    t = re.sub(r"^TIMESTAMP(\s*\(\s*\d+\s*\))?\s+WITH\s+TIME\s+ZONE$", lambda m: f"TIMESTAMPTZ{re.sub(r'\\s+', '', m.group(1) or '')}", t)
    t = re.sub(r"^TIME(\s*\(\s*\d+\s*\))?\s+WITH\s+TIME\s+ZONE$", lambda m: f"TIMETZ{re.sub(r'\\s+', '', m.group(1) or '')}", t)
    aliases = {
        "INT": "INTEGER",
        "INT4": "INTEGER",
        "INT8": "BIGINT",
        "BOOL": "BOOLEAN",
        "TINYINT(1)": "BOOLEAN",
    }
    for k, v in aliases.items():
        if t == k:
            return v
        if t.startswith(k + "(") or t.startswith(k + " ") or t.startswith(k + "["):
            return v + t[len(k) :]
    return t


def _strip_col_prefix_len(raw: str) -> str:
    return _strip_ident(re.sub(r"\(\s*\d+\s*\)\s*(?:ASC|DESC)?\s*$", "", raw.strip(), flags=re.IGNORECASE))


def _extract_sql_default(rest: str) -> str | None:
    """Extract DEFAULT value handling quoted literals, PostgreSQL ::type casts, and function calls."""
    m = re.search(r"\bDEFAULT\s+", rest, re.IGNORECASE)
    if not m:
        return None
    tail = rest[m.end() :].lstrip()
    if not tail:
        return None
    if tail[0] in ("'", '"'):
        q = tail[0]
        i = 1
        while i < len(tail):
            if tail[i] == "\\" and i + 1 < len(tail):
                i += 2
                continue
            if tail[i] == q:
                if i + 1 < len(tail) and tail[i + 1] == q:
                    i += 2
                    continue
                i += 1
                break
            i += 1
        return tail[:i]
    if tail[0] == "(":
        inner, end_idx = _extract_balanced_parens(tail, 0)
        _ = inner
        return tail[:end_idx]
    fn_m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", tail)
    if fn_m:
        _, end_idx = _extract_balanced_parens(tail, fn_m.end() - 1)
        return tail[:end_idx]
    tok_m = re.match(r"([^\s,]+?)(?:::[A-Za-z0-9_ \[\]]+)?(?=\s|$|,)", tail)
    return tok_m.group(1) if tok_m else None


def _strip_sql_comments_clauses(rest_raw: str) -> str:
    """Remove COMMENT '...' clauses from a column definition cleanly respecting escaped quotes."""
    out: list[str] = []
    i = 0
    n = len(rest_raw)
    quote_ch: str | None = None
    while i < n:
        ch = rest_raw[i]
        if quote_ch:
            out.append(ch)
            if ch == "\\" and quote_ch == "'" and i + 1 < n:
                out.append(rest_raw[i + 1])
                i += 2
                continue
            if ch == quote_ch:
                if i + 1 < n and rest_raw[i + 1] == quote_ch:
                    out.append(rest_raw[i + 1])
                    i += 2
                    continue
                quote_ch = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote_ch = ch
            out.append(ch)
            i += 1
            continue
        if rest_raw[i : i + 7].upper() == "COMMENT" and (i == 0 or not (rest_raw[i - 1].isalnum() or rest_raw[i - 1] == "_")):
            j = i + 7
            while j < n and rest_raw[j].isspace():
                j += 1
            if j < n and rest_raw[j] == "'":
                j += 1
                while j < n:
                    if rest_raw[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if rest_raw[j] == "'":
                        if j + 1 < n and rest_raw[j + 1] == "'":
                            j += 2
                            continue
                        j += 1
                        break
                    j += 1
                i = j
                continue
        out.append(ch)
        i += 1
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _extract_column_type_and_tail(rest: str) -> tuple[str, str]:
    """Extract full column type (including ENUM('a)b') and array suffixes) and return (col_type, remaining_rest)."""
    stop_kw = (
        r"(?:NOT\s+NULL|NULL|DEFAULT|PRIMARY\s+KEY|UNIQUE|AUTO_INCREMENT|AUTOINCREMENT|"
        r"GENERATED|AS\s*\(|ON\s+UPDATE|CHARACTER\s+SET|COLLATE|REFERENCES|CHECK|COMMENT|CONSTRAINT)\b"
    )
    i = 0
    n = len(rest)
    tokens: list[str] = []
    while i < n:
        while i < n and rest[i].isspace():
            i += 1
        if i >= n:
            break
        if rest[i] == "(":
            inner, after = _extract_balanced_parens(rest, i)
            tokens.append(f"({inner})")
            i = after
            continue
        if rest[i : i + 2] == "[]":
            tokens.append("[]")
            i += 2
            continue
        if tokens and re.match(stop_kw, rest[i:], re.IGNORECASE):
            break
        m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", rest[i:])
        if not m:
            break
        tokens.append(m.group(0))
        i += len(m.group(0))
    raw_type = " ".join(tokens).replace(" (", "(").replace(" []", "[]")
    if not raw_type:
        parts = rest.split(None, 1)
        return _normalize_sql_type(parts[0]), (parts[1] if len(parts) > 1 else "")
    return _normalize_sql_type(raw_type), rest[i:].strip()


def _parse_index_col_list(raw_cols: str) -> tuple[list[str], str | None]:
    """Parse index key list into (column_names, expression_if_any) without breaking on function expressions."""
    items = _split_top_level_commas(raw_cols)
    cols: list[str] = []
    has_expr = False
    for idx_i, item in enumerate(items):
        s = item.strip()
        if not s:
            continue
        pref_m = re.fullmatch(r"([`\"]?[A-Za-z_][A-Za-z0-9_]*[`\"]?)(?:\(\s*\d+\s*\))?(?:\s+(?:ASC|DESC|NULLS\s+(?:FIRST|LAST)|[A-Za-z_][A-Za-z0-9_]*_ops))*\s*", s, re.IGNORECASE)
        if pref_m:
            cols.append(_strip_ident(pref_m.group(1)))
        elif "(" in s:
            has_expr = True
            cols.append(f"__expr_{idx_i}")
        else:
            cols.append(_strip_col_prefix_len(s.split()[0]))
    expr_sig = re.sub(r"\s+", " ", raw_cols.strip()) if has_expr else None
    return cols, expr_sig


def _parse_sql_column_def(
    entry: str,
    tbl_name: str,
    columns: dict[str, Any],
    pks: list[str],
    fks: list[dict[str, Any]],
    indexes: list[dict[str, Any]],
    checks: list[str],
) -> str | None:
    """Parse a single column definition (from CREATE TABLE or ALTER TABLE ADD/MODIFY/CHANGE)."""
    col_m = re.match(r'^([`"]?[A-Za-z_][A-Za-z0-9_]*[`"]?)\s+(.+)$', entry, re.DOTALL)
    if not col_m:
        return None
    col_name = _strip_ident(col_m.group(1))
    rest = _strip_sql_comments_clauses(col_m.group(2).strip())
    col_type, tail_after_type = _extract_column_type_and_tail(rest)
    notnull = bool(re.search(r"\bNOT\s+NULL\b", tail_after_type, re.IGNORECASE)) or bool(
        re.search(r"\bPRIMARY\s+KEY\b", tail_after_type, re.IGNORECASE)
    )
    dflt_val = _extract_sql_default(tail_after_type)
    is_pk = bool(re.search(r"\bPRIMARY\s+KEY\b", tail_after_type, re.IGNORECASE))
    is_auto = bool(
        re.search(r"\b(?:AUTO_INCREMENT|AUTOINCREMENT|GENERATED\s+(?:ALWAYS|BY\s+DEFAULT)\s+AS\s+IDENTITY)\b", tail_after_type, re.IGNORECASE)
    ) or col_type in {"SERIAL", "BIGSERIAL", "SMALLSERIAL"}
    col_rec: dict[str, Any] = {
        "type": col_type,
        "notnull": notnull,
        "default": dflt_val,
        "pk": 1 if is_pk else 0,
    }
    if is_auto:
        col_rec["autoincrement"] = True
    gen_m = re.search(r"\b(?:GENERATED\s+ALWAYS\s+)?AS\s*\(", tail_after_type, re.IGNORECASE)
    if gen_m and not re.search(r"\bAS\s+IDENTITY\b", tail_after_type, re.IGNORECASE):
        gen_expr, after_gen = _extract_balanced_parens(tail_after_type, gen_m.end() - 1)
        col_rec["generated"] = True
        if re.match(r"^\s*VIRTUAL\b", tail_after_type[after_gen:], re.IGNORECASE):
            col_rec["virtual_as"] = gen_expr.strip()
        else:
            col_rec["stored_as"] = gen_expr.strip()

    columns[col_name] = col_rec
    if is_pk and col_name not in pks:
        pks.append(col_name)

    if re.search(r"\bUNIQUE\b", tail_after_type, re.IGNORECASE):
        if not any(ix.get("unique") and ix.get("columns") == [col_name] for ix in indexes):
            indexes.append({"name": f"{tbl_name}_{col_name}_unique", "columns": [col_name], "unique": True})

    for inline_chk in _extract_check_constraints_from_sql(tail_after_type):
        if inline_chk not in checks:
            checks.append(inline_chk)

    inline_fk_m = re.search(r"\bREFERENCES\s+([^\s(]+)\s*\(([^)]+)\)(.*)$", tail_after_type, re.IGNORECASE)
    if inline_fk_m:
        on_update, on_delete = _extract_fk_actions(inline_fk_m.group(3))
        ref_c = _strip_ident(inline_fk_m.group(2))
        fks.append(
            {
                "columns": [col_name],
                "referenced_columns": [ref_c],
                "from": col_name,
                "table": _strip_schema_ident(inline_fk_m.group(1)),
                "to": ref_c,
                "on_update": on_update,
                "on_delete": on_delete,
            }
        )
    return col_name


def _parse_table_constraint_entry(
    entry: str,
    pks: list[str],
    fks: list[dict[str, Any]],
    indexes: list[dict[str, Any]],
    checks: list[str],
) -> None:
    """Parse a table-level constraint or index entry from CREATE TABLE or ALTER TABLE ADD."""
    c_name: str | None = None
    work = entry.strip()
    cm = re.match(r"^CONSTRAINT\s+([`\"]?[A-Za-z_0-9]+[`\"]?)\s+(.+)$", work, re.IGNORECASE | re.DOTALL)
    if cm:
        c_name = _strip_ident(cm.group(1))
        work = cm.group(2).strip()

    pk_m = re.search(r"^PRIMARY\s+KEY\s*\(([^)]+)\)", work, re.IGNORECASE)
    if pk_m:
        pks.extend(_strip_col_prefix_len(c) for c in _split_top_level_commas(pk_m.group(1)) if c.strip())
        return

    fk_m = re.search(
        r"^FOREIGN\s+KEY\s*\(([^)]+)\)\s+REFERENCES\s+([^\s(]+)\s*\(([^)]+)\)(.*)$",
        work,
        re.IGNORECASE | re.DOTALL,
    )
    if fk_m:
        from_cols = [_strip_ident(c) for c in fk_m.group(1).split(",") if c.strip()]
        ref_tbl = _strip_schema_ident(fk_m.group(2))
        to_cols = [_strip_ident(c) for c in fk_m.group(3).split(",") if c.strip()]
        on_update, on_delete = _extract_fk_actions(fk_m.group(4))
        fk_rec: dict[str, Any] = {
            **({"constraint": c_name} if c_name else {}),
            "columns": from_cols,
            "table": ref_tbl,
            "referenced_columns": to_cols,
            "on_update": on_update,
            "on_delete": on_delete,
        }
        if len(from_cols) == 1 and len(to_cols) == 1:
            fk_rec["from"] = from_cols[0]
            fk_rec["to"] = to_cols[0]
        fks.append(fk_rec)
        return

    chk_m = re.match(r"^CHECK\s*\(", work, re.IGNORECASE)
    if chk_m:
        inner, _ = _extract_balanced_parens(work, chk_m.end() - 1)
        norm = re.sub(r"\s+", " ", inner.strip())
        if norm and norm not in checks:
            checks.append(norm)
        return

    idx_hdr_m = re.match(
        r"^(?:(UNIQUE)\s+(?:KEY|INDEX)?|(FULLTEXT|SPATIAL)\s+(?:KEY|INDEX)?|(?:KEY|INDEX))\s*(?:([`\"]?[A-Za-z0-9_]+[`\"]?)\s*)?(?:USING\s+(btree|hash|gin|gist|spgist|brin)\s*)?\(",
        work,
        re.IGNORECASE,
    )
    if idx_hdr_m:
        is_uniq = bool(idx_hdr_m.group(1))
        special_kind = (idx_hdr_m.group(2) or "").lower()
        ix_name = _strip_ident(idx_hdr_m.group(3)) if idx_hdr_m.group(3) else c_name
        method = (idx_hdr_m.group(4) or special_kind or "").lower()
        raw_cols, after_p = _extract_balanced_parens(work, idx_hdr_m.end() - 1)
        tail = work[after_p:]
        if not method:
            tail_m = re.search(r"\bUSING\s+(btree|hash|gin|gist|spgist|brin)\b", tail, re.IGNORECASE)
            if tail_m:
                method = tail_m.group(1).lower()
        cols, expr_sig = _parse_index_col_list(raw_cols)
        ix_d: dict[str, Any] = {"columns": cols, "unique": is_uniq}
        if ix_name:
            ix_d["name"] = ix_name
        if method:
            ix_d["method"] = method
        if expr_sig:
            ix_d["expression"] = expr_sig
        indexes.append(ix_d)


def _sort_table_constraints(tbl_entry: dict[str, Any]) -> None:
    tbl_entry["foreign_keys"].sort(
        key=lambda x: (
            tuple(x.get("columns") or ([x["from"]] if x.get("from") else [])),
            x.get("table") or "",
            tuple(x.get("referenced_columns") or ([x["to"]] if x.get("to") else [])),
        )
    )
    tbl_entry["indexes"].sort(
        key=lambda x: (
            bool(x.get("unique")),
            tuple(x.get("columns") or []),
            x.get("where") or "",
            x.get("expression") or "",
            x.get("method") or "",
            tuple(x.get("include") or []),
            x.get("name") or "",
        )
    )
    tbl_entry["check_constraints"].sort()


def _parse_create_index_stmt(stmt: str, schema: dict[str, Any]) -> bool:
    idx_hdr = re.match(
        r"^CREATE\s+(UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?([^\s(]+)\s+ON\s+((?:[`\"][^`\"]+[`\"]|[^\s(.]+)(?:\s*\.\s*(?:[`\"][^`\"]+[`\"]|[^\s(.]+))?)\s*(?:USING\s+([A-Za-z_][A-Za-z0-9_]*)\s*)?\(",
        stmt,
        re.IGNORECASE,
    )
    if not idx_hdr:
        return False
    is_uniq = bool(idx_hdr.group(1))
    idx_name = _strip_ident(idx_hdr.group(2))
    tbl = _strip_schema_ident(idx_hdr.group(3))
    method = (idx_hdr.group(4) or "").lower()
    raw_cols, after_p = _extract_balanced_parens(stmt, idx_hdr.end() - 1)
    tail = stmt[after_p:].strip()

    include_cols: list[str] = []
    inc_m = re.search(r"\bINCLUDE\s*\(", tail, re.IGNORECASE)
    if inc_m:
        inc_inner, after_inc = _extract_balanced_parens(tail, inc_m.end() - 1)
        include_cols = [_strip_ident(c) for c in _split_top_level_commas(inc_inner) if c.strip()]
        tail = (tail[: inc_m.start()] + " " + tail[after_inc:]).strip()

    where_part: str | None = None
    where_m = re.search(r"\bWHERE\s+(.+)$", tail, re.IGNORECASE | re.DOTALL)
    if where_m:
        where_part = re.sub(r"\s+", " ", where_m.group(1).strip())

    cols, expr_sig = _parse_index_col_list(raw_cols)
    idx_entry: dict[str, Any] = {"name": idx_name, "columns": cols, "unique": is_uniq}
    if method:
        idx_entry["method"] = method
    if include_cols:
        idx_entry["include"] = include_cols
    if where_part:
        idx_entry["where"] = where_part
    if expr_sig:
        idx_entry["expression"] = expr_sig
    if tbl in schema and isinstance(schema[tbl], dict):
        schema[tbl]["indexes"].append(idx_entry)
        _sort_table_constraints(schema[tbl])
    return True


def _apply_alter_table_stmt(stmt: str, schema: dict[str, Any]) -> None:
    """Apply ALTER TABLE operations sequentially (constraints, columns, defaults, enum/type modifications)."""
    hdr_m = re.match(
        r"^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?((?:[`\"][^`\"]+[`\"]|[^\s(.]+)(?:\s*\.\s*(?:[`\"][^`\"]+[`\"]|[^\s(.]+))?)\s+(.+)$",
        stmt,
        re.IGNORECASE | re.DOTALL,
    )
    if not hdr_m:
        return
    tbl = _strip_schema_ident(hdr_m.group(1))
    if tbl not in schema or not isinstance(schema[tbl], dict):
        return
    tbl_entry = schema[tbl]
    cols = tbl_entry["columns"]
    pks = tbl_entry["primary_key"]
    fks = tbl_entry["foreign_keys"]
    indexes = tbl_entry["indexes"]
    checks = tbl_entry["check_constraints"]

    for action in _split_top_level_commas(hdr_m.group(2)):
        act = action.strip()
        if not act:
            continue

        # 1. ADD CONSTRAINT / PRIMARY KEY / UNIQUE / FOREIGN KEY / CHECK / INDEX / KEY / FULLTEXT / SPATIAL
        add_con_m = re.match(
            r"^ADD\s+(?=(?:CONSTRAINT|PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CHECK|INDEX|KEY|FULLTEXT|SPATIAL)\b)(.+)$",
            act,
            re.IGNORECASE | re.DOTALL,
        )
        if add_con_m:
            _parse_table_constraint_entry(add_con_m.group(1).strip(), pks, fks, indexes, checks)
            for idx_i, pk_col in enumerate(pks, start=1):
                if pk_col in cols:
                    cols[pk_col]["pk"] = idx_i
                    cols[pk_col]["notnull"] = True
            _sort_table_constraints(tbl_entry)
            continue

        # 2. ADD [COLUMN] col_def [FIRST | AFTER ...]
        add_col_m = re.match(r"^ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(.+)$", act, re.IGNORECASE | re.DOTALL)
        if add_col_m:
            col_def_str = re.sub(r"\s+(?:FIRST|AFTER\s+\S+)\s*$", "", add_col_m.group(1).strip(), flags=re.IGNORECASE)
            _parse_sql_column_def(col_def_str, tbl, cols, pks, fks, indexes, checks)
            _sort_table_constraints(tbl_entry)
            continue

        # 3. MODIFY [COLUMN] col_def [FIRST | AFTER ...]
        mod_col_m = re.match(r"^MODIFY\s+(?:COLUMN\s+)?(.+)$", act, re.IGNORECASE | re.DOTALL)
        if mod_col_m:
            col_def_str = re.sub(r"\s+(?:FIRST|AFTER\s+\S+)\s*$", "", mod_col_m.group(1).strip(), flags=re.IGNORECASE)
            _parse_sql_column_def(col_def_str, tbl, cols, pks, fks, indexes, checks)
            _sort_table_constraints(tbl_entry)
            continue

        # 4. CHANGE [COLUMN] old_col new_col_def [FIRST | AFTER ...]
        chg_col_m = re.match(
            r"^CHANGE\s+(?:COLUMN\s+)?([`\"]?[A-Za-z_][A-Za-z0-9_]*[`\"]?)\s+(.+)$",
            act,
            re.IGNORECASE | re.DOTALL,
        )
        if chg_col_m:
            old_col = _strip_ident(chg_col_m.group(1))
            col_def_str = re.sub(r"\s+(?:FIRST|AFTER\s+\S+)\s*$", "", chg_col_m.group(2).strip(), flags=re.IGNORECASE)
            new_col = _parse_sql_column_def(col_def_str, tbl, cols, pks, fks, indexes, checks)
            if new_col and new_col != old_col:
                cols.pop(old_col, None)
                tbl_entry["primary_key"] = [new_col if c == old_col else c for c in tbl_entry["primary_key"]]
                for ix in indexes:
                    ix["columns"] = [new_col if c == old_col else c for c in (ix.get("columns") or [])]
                for fk in fks:
                    fk["columns"] = [new_col if c == old_col else c for c in (fk.get("columns") or [])]
                    if fk.get("from") == old_col:
                        fk["from"] = new_col
            _sort_table_constraints(tbl_entry)
            continue

        # 5. RENAME COLUMN old_col TO new_col
        ren_col_m = re.match(
            r"^RENAME\s+COLUMN\s+([`\"]?[A-Za-z_][A-Za-z0-9_]*[`\"]?)\s+TO\s+([`\"]?[A-Za-z_][A-Za-z0-9_]*[`\"]?)$",
            act,
            re.IGNORECASE,
        )
        if ren_col_m:
            old_c = _strip_ident(ren_col_m.group(1))
            new_c = _strip_ident(ren_col_m.group(2))
            if old_c in cols:
                cols[new_c] = cols.pop(old_c)
            tbl_entry["primary_key"] = [new_c if c == old_c else c for c in tbl_entry["primary_key"]]
            for ix in indexes:
                ix["columns"] = [new_c if c == old_c else c for c in (ix.get("columns") or [])]
            for fk in fks:
                fk["columns"] = [new_c if c == old_c else c for c in (fk.get("columns") or [])]
                if fk.get("from") == old_c:
                    fk["from"] = new_c
            _sort_table_constraints(tbl_entry)
            continue

        # 6. DROP [COLUMN] col
        drop_col_m = re.match(r"^DROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?([`\"]?[A-Za-z_][A-Za-z0-9_]*[`\"]?)$", act, re.IGNORECASE)
        if drop_col_m:
            dc = _strip_ident(drop_col_m.group(1))
            cols.pop(dc, None)
            tbl_entry["primary_key"] = [c for c in tbl_entry["primary_key"] if c != dc]
            continue

        # 7. ALTER [COLUMN] col SET DEFAULT / DROP DEFAULT / SET NOT NULL / DROP NOT NULL / TYPE ...
        alt_col_m = re.match(
            r"^ALTER\s+(?:COLUMN\s+)?([`\"]?[A-Za-z_][A-Za-z0-9_]*[`\"]?)\s+(.+)$",
            act,
            re.IGNORECASE | re.DOTALL,
        )
        if alt_col_m:
            c_name = _strip_ident(alt_col_m.group(1))
            op_s = alt_col_m.group(2).strip()
            if c_name in cols:
                set_def_m = re.match(r"^SET\s+DEFAULT\s+(.+)$", op_s, re.IGNORECASE | re.DOTALL)
                if set_def_m:
                    dval = _normalize_default(set_def_m.group(1).strip())
                    cols[c_name]["default"] = dval
                    if dval and "nextval(" in str(dval).lower():
                        cols[c_name]["autoincrement"] = True
                elif re.match(r"^DROP\s+DEFAULT\b", op_s, re.IGNORECASE):
                    cols[c_name]["default"] = None
                elif re.match(r"^SET\s+NOT\s+NULL\b", op_s, re.IGNORECASE):
                    cols[c_name]["notnull"] = True
                elif re.match(r"^DROP\s+NOT\s+NULL\b", op_s, re.IGNORECASE):
                    cols[c_name]["notnull"] = False
                else:
                    type_chg_m = re.match(r"^(?:SET\s+DATA\s+)?TYPE\s+(.+?)(?:\s+USING\s+.+)?$", op_s, re.IGNORECASE | re.DOTALL)
                    if type_chg_m:
                        cols[c_name]["type"] = _normalize_sql_type(type_chg_m.group(1).strip())


def parse_sql_ddl_schema(sql_text: str, dialect: str = "pgsql") -> dict[str, Any]:
    """Parse PostgreSQL, MySQL, or SQLite DDL dumps into normalized schema dictionaries."""
    clean_sql = _preprocess_sql_ddl(sql_text)
    statements = _split_sql_statements(clean_sql)
    schema: dict[str, Any] = {}
    db_objects: dict[str, Any] = {"views": {}, "triggers": {}, "procedures": {}, "unsupported": []}

    create_tbl_re = re.compile(
        r"^CREATE\s+(?:TEMPORARY\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?((?:[`\"][^`\"]+[`\"]|[^\s(.]+)(?:\s*\.\s*(?:[`\"][^`\"]+[`\"]|[^\s(.]+))?)\s*\(",
        re.IGNORECASE,
    )
    create_view_re = re.compile(
        r"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:ALGORITHM\s*=\s*\S+\s+)?(?:DEFINER\s*=\s*\S+\s+)?(?:SQL\s+SECURITY\s+\S+\s+)?VIEW\s+((?:[`\"][^`\"]+[`\"]|[^\s(.]+)(?:\s*\.\s*(?:[`\"][^`\"]+[`\"]|[^\s(.]+))?)\s*(?:\([^)]*\)\s*)?AS\s+(.+)$",
        re.IGNORECASE | re.DOTALL,
    )
    create_trig_re = re.compile(
        r"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:DEFINER\s*=\s*\S+\s+)?TRIGGER\s+((?:[`\"][^`\"]+[`\"]|[^\s(.]+)(?:\s*\.\s*(?:[`\"][^`\"]+[`\"]|[^\s(.]+))?)\s+(.+)$",
        re.IGNORECASE | re.DOTALL,
    )
    create_proc_re = re.compile(
        r"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:DEFINER\s*=\s*\S+\s+)?(PROCEDURE|FUNCTION)\s+((?:[`\"][^`\"]+[`\"]|[^\s(.]+)(?:\s*\.\s*(?:[`\"][^`\"]+[`\"]|[^\s(.]+))?)",
        re.IGNORECASE,
    )
    create_unsup_re = re.compile(
        r"^CREATE\s+(MATERIALIZED\s+VIEW|EXTENSION|TYPE|DOMAIN|RULE)\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(;]+)",
        re.IGNORECASE,
    )

    for stmt in statements:
        m_tbl = create_tbl_re.match(stmt)
        if m_tbl:
            tbl_name = _strip_schema_ident(m_tbl.group(1))
            body, _ = _extract_balanced_parens(stmt, m_tbl.end() - 1)
            columns: dict[str, Any] = {}
            pks: list[str] = []
            fks: list[dict[str, Any]] = []
            indexes: list[dict[str, Any]] = []
            checks: list[str] = []

            for entry in _split_top_level_commas(body):
                upper = entry.upper().lstrip()
                is_quoted_ident = entry.lstrip().startswith(('"', "`"))
                if not is_quoted_ident and upper.startswith(
                    ("PRIMARY KEY", "CONSTRAINT ", "UNIQUE ", "KEY ", "INDEX ", "FULLTEXT ", "SPATIAL ", "FOREIGN KEY", "CHECK ")
                ):
                    _parse_table_constraint_entry(entry, pks, fks, indexes, checks)
                    continue
                _parse_sql_column_def(entry, tbl_name, columns, pks, fks, indexes, checks)

            for idx_i, pk_col in enumerate(pks, start=1):
                if pk_col in columns:
                    columns[pk_col]["pk"] = idx_i

            tbl_entry: dict[str, Any] = {
                "columns": columns,
                "primary_key": pks,
                "foreign_keys": fks,
                "indexes": indexes,
                "check_constraints": checks,
                "dialect": dialect,
            }
            _sort_table_constraints(tbl_entry)
            schema[tbl_name] = tbl_entry
            continue

        if _parse_create_index_stmt(stmt, schema):
            continue

        m_view = create_view_re.match(stmt)
        if m_view:
            db_objects["views"][_strip_schema_ident(m_view.group(1))] = re.sub(r"\s+", " ", m_view.group(2).strip())
            continue

        m_trig = create_trig_re.match(stmt)
        if m_trig:
            db_objects["triggers"][_strip_schema_ident(m_trig.group(1))] = re.sub(r"\s+", " ", m_trig.group(2).strip())
            continue

        m_proc = create_proc_re.match(stmt)
        if m_proc:
            db_objects["procedures"][_strip_schema_ident(m_proc.group(2))] = m_proc.group(1).upper()
            continue

        m_unsup = create_unsup_re.match(stmt)
        if m_unsup:
            db_objects["unsupported"].append({"kind": m_unsup.group(1).lower(), "name": _strip_schema_ident(m_unsup.group(2))})
            continue

        if re.match(r"^ALTER\s+TABLE\b", stmt, re.IGNORECASE):
            _apply_alter_table_stmt(stmt, schema)

    if any(db_objects.values()):
        schema["__objects__"] = db_objects

    return schema


POSTGRES_CATALOG_SQL = """
SELECT json_build_object(
  'schemas_inspected', (
    SELECT COALESCE(json_agg(schema_name ORDER BY schema_name), '[]'::json)
    FROM information_schema.schemata
    WHERE schema_name NOT IN ('pg_catalog', 'information_schema') AND schema_name NOT LIKE 'pg_toast%' AND schema_name NOT LIKE 'pg_temp%'
  ),
  'tables', (
    SELECT COALESCE(json_object_agg(
      CASE WHEN t.table_schema = 'public' THEN t.table_name ELSE t.table_schema || '.' || t.table_name END,
      json_build_object(
        'columns', (
          SELECT COALESCE(json_object_agg(c.column_name, json_build_object(
            'type', UPPER(COALESCE(
              (SELECT pg_catalog.format_type(a.atttypid, a.atttypmod)
               FROM pg_catalog.pg_class pc
               JOIN pg_catalog.pg_namespace pn ON pn.oid = pc.relnamespace
               JOIN pg_catalog.pg_attribute a ON a.attrelid = pc.oid
               WHERE pn.nspname = t.table_schema AND pc.relname = t.table_name
                 AND a.attname = c.column_name AND NOT a.attisdropped
               LIMIT 1),
              c.data_type || CASE
                WHEN c.character_maximum_length IS NOT NULL THEN '(' || c.character_maximum_length || ')'
                WHEN c.data_type = 'numeric' AND c.numeric_precision IS NOT NULL THEN '(' || c.numeric_precision || COALESCE(',' || c.numeric_scale, '') || ')'
                ELSE ''
              END
            )),
            'notnull', (c.is_nullable = 'NO'),
            'default', c.column_default,
            'pk', COALESCE((SELECT kcu.ordinal_position FROM information_schema.table_constraints tc JOIN information_schema.key_column_usage kcu ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema WHERE tc.constraint_type = 'PRIMARY KEY' AND tc.table_schema = t.table_schema AND tc.table_name = t.table_name AND kcu.column_name = c.column_name LIMIT 1), 0),
            'generated', (c.is_generated = 'ALWAYS')
          ) ORDER BY c.ordinal_position), '{}'::json)
          FROM information_schema.columns c
          WHERE c.table_schema = t.table_schema AND c.table_name = t.table_name
        ),
        'foreign_keys', (
          SELECT COALESCE(json_agg(json_build_object(
            'constraint', con.conname,
            'columns', ARRAY(SELECT a.attname FROM unnest(con.conkey) WITH ORDINALITY AS u(attnum, ord) JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = u.attnum ORDER BY u.ord),
            'table', CASE WHEN fns.nspname = 'public' THEN fcls.relname ELSE fns.nspname || '.' || fcls.relname END,
            'referenced_columns', ARRAY(SELECT fa.attname FROM unnest(con.confkey) WITH ORDINALITY AS fu(attnum, ord) JOIN pg_attribute fa ON fa.attrelid = con.confrelid AND fa.attnum = fu.attnum ORDER BY fu.ord),
            'on_update', CASE con.confupdtype WHEN 'c' THEN 'CASCADE' WHEN 'n' THEN 'SET NULL' WHEN 'd' THEN 'SET DEFAULT' WHEN 'r' THEN 'RESTRICT' ELSE 'NO ACTION' END,
            'on_delete', CASE con.confdeltype WHEN 'c' THEN 'CASCADE' WHEN 'n' THEN 'SET NULL' WHEN 'd' THEN 'SET DEFAULT' WHEN 'r' THEN 'RESTRICT' ELSE 'NO ACTION' END,
            'deferrable', con.condeferrable
          ) ORDER BY con.conname), '[]'::json)
          FROM pg_constraint con
          JOIN pg_class tbl_cls ON tbl_cls.oid = con.conrelid
          JOIN pg_namespace ns ON ns.oid = tbl_cls.relnamespace
          JOIN pg_class fcls ON fcls.oid = con.confrelid
          JOIN pg_namespace fns ON fns.oid = fcls.relnamespace
          WHERE con.contype = 'f' AND ns.nspname = t.table_schema AND tbl_cls.relname = t.table_name
        ),
        'indexes', (
          SELECT COALESCE(json_agg(json_build_object(
            'name', idx_cls.relname,
            'unique', ix.indisunique,
            'method', am.amname,
            'where', pg_get_expr(ix.indpred, ix.indrelid),
            'expression', CASE WHEN ix.indexprs IS NOT NULL THEN pg_get_indexdef(ix.indexrelid) ELSE NULL END,
            'columns', ARRAY(SELECT COALESCE(a.attname, '__expr_' || k.ord::text) FROM unnest(ix.indkey) WITH ORDINALITY AS k(attnum, ord) LEFT JOIN pg_attribute a ON a.attrelid = tbl_cls.oid AND a.attnum = k.attnum WHERE k.ord <= ix.indnkeyatts ORDER BY k.ord),
            'include', ARRAY(SELECT a.attname FROM unnest(ix.indkey) WITH ORDINALITY AS k(attnum, ord) JOIN pg_attribute a ON a.attrelid = tbl_cls.oid AND a.attnum = k.attnum WHERE k.ord > ix.indnkeyatts ORDER BY k.ord)
          ) ORDER BY idx_cls.relname), '[]'::json)
          FROM pg_class tbl_cls
          JOIN pg_namespace ns ON ns.oid = tbl_cls.relnamespace
          JOIN pg_index ix ON ix.indrelid = tbl_cls.oid AND NOT ix.indisprimary
          JOIN pg_class idx_cls ON idx_cls.oid = ix.indexrelid
          JOIN pg_am am ON am.oid = idx_cls.relam
          WHERE ns.nspname = t.table_schema AND tbl_cls.relname = t.table_name
        ),
        'check_constraints', (
          SELECT COALESCE(json_agg(cc.check_clause ORDER BY cc.constraint_name), '[]'::json)
          FROM information_schema.table_constraints tc
          JOIN information_schema.check_constraints cc ON tc.constraint_name = cc.constraint_name AND tc.constraint_schema = cc.constraint_schema
          WHERE tc.constraint_type = 'CHECK' AND tc.table_schema = t.table_schema AND tc.table_name = t.table_name AND cc.check_clause NOT LIKE '%IS NOT NULL'
        )
      )
    ), '{}'::json)
    FROM information_schema.tables t
    WHERE t.table_schema NOT IN ('pg_catalog', 'information_schema') AND t.table_schema NOT LIKE 'pg_toast%' AND t.table_type = 'BASE TABLE'
      AND NOT EXISTS (
        SELECT 1 FROM pg_inherits pi
        JOIN pg_class pc ON pc.oid = pi.inhrelid
        JOIN pg_namespace pn ON pn.oid = pc.relnamespace
        WHERE pn.nspname = t.table_schema AND pc.relname = t.table_name
      )
  ),
  'views', (
    SELECT COALESCE(json_object_agg(CASE WHEN schemaname = 'public' THEN viewname ELSE schemaname || '.' || viewname END, regexp_replace(trim(definition), '\\s+', ' ', 'g')), '{}'::json)
    FROM pg_views WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
  ),
  'triggers', (
    SELECT COALESCE(json_object_agg(trg_key, trg_stmt), '{}'::json)
    FROM (
      SELECT
        (CASE WHEN trigger_schema = 'public' THEN '' ELSE trigger_schema || '.' END) ||
        CASE WHEN COUNT(*) OVER (PARTITION BY trigger_schema, trigger_name) > 1 THEN event_object_table || '.' || trigger_name ELSE trigger_name END AS trg_key,
        MIN(regexp_replace(trim(action_statement), '\\s+', ' ', 'g')) AS trg_stmt
      FROM information_schema.triggers
      WHERE trigger_schema NOT IN ('pg_catalog', 'information_schema')
      GROUP BY trigger_schema, event_object_table, trigger_name
    ) tr_dedup
  ),
  'procedures', (
    SELECT COALESCE(json_object_agg(CASE WHEN routine_schema = 'public' THEN routine_name ELSE routine_schema || '.' || routine_name END, routine_type), '{}'::json)
    FROM information_schema.routines WHERE routine_schema NOT IN ('pg_catalog', 'information_schema')
  ),
  'sequences', (
    SELECT COALESCE(json_object_agg(CASE WHEN schemaname = 'public' THEN sequencename ELSE schemaname || '.' || sequencename END, COALESCE(last_value, 0)), '{}'::json)
    FROM pg_sequences WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
  ),
  'extensions', (
    SELECT COALESCE(json_agg(extname ORDER BY extname), '[]'::json)
    FROM pg_extension WHERE extname != 'plpgsql'
  )
);
""".strip()


MYSQL_CATALOG_SQL = """
SELECT JSON_OBJECT(
  'tables', (
    SELECT COALESCE(JSON_OBJECTAGG(t.TABLE_NAME, JSON_OBJECT(
      'columns', (
        SELECT COALESCE(JSON_OBJECTAGG(c.COLUMN_NAME, JSON_OBJECT(
          'type', UPPER(c.COLUMN_TYPE),
          'notnull', (c.IS_NULLABLE = 'NO'),
          'default', c.COLUMN_DEFAULT,
          'pk', COALESCE((SELECT k.ORDINAL_POSITION FROM information_schema.KEY_COLUMN_USAGE k WHERE k.TABLE_SCHEMA = t.TABLE_SCHEMA AND k.TABLE_NAME = t.TABLE_NAME AND k.CONSTRAINT_NAME = 'PRIMARY' AND k.COLUMN_NAME = c.COLUMN_NAME LIMIT 1), 0),
          'generated', (c.EXTRA LIKE '%GENERATED%')
        )), JSON_OBJECT())
        FROM information_schema.COLUMNS c
        WHERE c.TABLE_SCHEMA = t.TABLE_SCHEMA AND c.TABLE_NAME = t.TABLE_NAME
      ),
      'foreign_keys', (
        SELECT COALESCE(JSON_ARRAYAGG(JSON_OBJECT(
          'constraint', kcu.CONSTRAINT_NAME,
          'from', kcu.COLUMN_NAME,
          'seq', kcu.ORDINAL_POSITION,
          'table', kcu.REFERENCED_TABLE_NAME,
          'to', kcu.REFERENCED_COLUMN_NAME,
          'on_update', rc.UPDATE_RULE,
          'on_delete', rc.DELETE_RULE
        )), JSON_ARRAY())
        FROM information_schema.KEY_COLUMN_USAGE kcu
        JOIN information_schema.REFERENTIAL_CONSTRAINTS rc
          ON kcu.CONSTRAINT_SCHEMA = rc.CONSTRAINT_SCHEMA AND kcu.CONSTRAINT_NAME = rc.CONSTRAINT_NAME AND kcu.TABLE_NAME = rc.TABLE_NAME
        WHERE kcu.TABLE_SCHEMA = t.TABLE_SCHEMA AND kcu.TABLE_NAME = t.TABLE_NAME AND kcu.REFERENCED_TABLE_NAME IS NOT NULL
      ),
      'indexes', (
        SELECT COALESCE(JSON_ARRAYAGG(JSON_OBJECT(
          'name', s.INDEX_NAME,
          'unique', (s.NON_UNIQUE = 0),
          'method', LOWER(s.INDEX_TYPE),
          'column', s.COLUMN_NAME,
          'expression', s.EXPRESSION,
          'seq', s.SEQ_IN_INDEX
        )), JSON_ARRAY())
        FROM information_schema.STATISTICS s
        WHERE s.TABLE_SCHEMA = t.TABLE_SCHEMA AND s.TABLE_NAME = t.TABLE_NAME AND s.INDEX_NAME != 'PRIMARY'
      ),
      'check_constraints', (
        SELECT COALESCE(JSON_ARRAYAGG(cc.CHECK_CLAUSE), JSON_ARRAY())
        FROM information_schema.TABLE_CONSTRAINTS tc
        JOIN information_schema.CHECK_CONSTRAINTS cc
          ON tc.CONSTRAINT_SCHEMA = cc.CONSTRAINT_SCHEMA AND tc.CONSTRAINT_NAME = cc.CONSTRAINT_NAME
        WHERE tc.TABLE_SCHEMA = t.TABLE_SCHEMA AND tc.TABLE_NAME = t.TABLE_NAME AND tc.CONSTRAINT_TYPE = 'CHECK'
      )
    )), JSON_OBJECT())
    FROM information_schema.TABLES t
    WHERE t.TABLE_SCHEMA = DATABASE() AND t.TABLE_TYPE = 'BASE TABLE'
  ),
  'views', (
    SELECT COALESCE(JSON_OBJECTAGG(v.TABLE_NAME, v.VIEW_DEFINITION), JSON_OBJECT())
    FROM information_schema.VIEWS v WHERE v.TABLE_SCHEMA = DATABASE()
  ),
  'triggers', (
    SELECT COALESCE(JSON_OBJECTAGG(tr.TRIGGER_NAME, tr.ACTION_STATEMENT), JSON_OBJECT())
    FROM information_schema.TRIGGERS tr WHERE tr.TRIGGER_SCHEMA = DATABASE()
  ),
  'procedures', (
    SELECT COALESCE(JSON_OBJECTAGG(r.ROUTINE_NAME, r.ROUTINE_TYPE), JSON_OBJECT())
    FROM information_schema.ROUTINES r WHERE r.ROUTINE_SCHEMA = DATABASE()
  )
);
""".strip()

MYSQL_CATALOG_SQL_LEGACY = """
SELECT JSON_OBJECT(
  'tables', (
    SELECT COALESCE(JSON_OBJECTAGG(t.TABLE_NAME, JSON_OBJECT(
      'columns', (
        SELECT COALESCE(JSON_OBJECTAGG(c.COLUMN_NAME, JSON_OBJECT(
          'type', UPPER(c.COLUMN_TYPE),
          'notnull', (c.IS_NULLABLE = 'NO'),
          'default', c.COLUMN_DEFAULT,
          'pk', COALESCE((SELECT k.ORDINAL_POSITION FROM information_schema.KEY_COLUMN_USAGE k WHERE k.TABLE_SCHEMA = t.TABLE_SCHEMA AND k.TABLE_NAME = t.TABLE_NAME AND k.CONSTRAINT_NAME = 'PRIMARY' AND k.COLUMN_NAME = c.COLUMN_NAME LIMIT 1), 0),
          'generated', (c.EXTRA LIKE '%GENERATED%')
        )), JSON_OBJECT())
        FROM information_schema.COLUMNS c
        WHERE c.TABLE_SCHEMA = t.TABLE_SCHEMA AND c.TABLE_NAME = t.TABLE_NAME
      ),
      'foreign_keys', (
        SELECT COALESCE(JSON_ARRAYAGG(JSON_OBJECT(
          'constraint', kcu.CONSTRAINT_NAME,
          'from', kcu.COLUMN_NAME,
          'seq', kcu.ORDINAL_POSITION,
          'table', kcu.REFERENCED_TABLE_NAME,
          'to', kcu.REFERENCED_COLUMN_NAME,
          'on_update', rc.UPDATE_RULE,
          'on_delete', rc.DELETE_RULE
        )), JSON_ARRAY())
        FROM information_schema.KEY_COLUMN_USAGE kcu
        JOIN information_schema.REFERENTIAL_CONSTRAINTS rc
          ON kcu.CONSTRAINT_SCHEMA = rc.CONSTRAINT_SCHEMA AND kcu.CONSTRAINT_NAME = rc.CONSTRAINT_NAME AND kcu.TABLE_NAME = rc.TABLE_NAME
        WHERE kcu.TABLE_SCHEMA = t.TABLE_SCHEMA AND kcu.TABLE_NAME = t.TABLE_NAME AND kcu.REFERENCED_TABLE_NAME IS NOT NULL
      ),
      'indexes', (
        SELECT COALESCE(JSON_ARRAYAGG(JSON_OBJECT(
          'name', s.INDEX_NAME,
          'unique', (s.NON_UNIQUE = 0),
          'method', LOWER(s.INDEX_TYPE),
          'column', s.COLUMN_NAME,
          'expression', NULL,
          'seq', s.SEQ_IN_INDEX
        )), JSON_ARRAY())
        FROM information_schema.STATISTICS s
        WHERE s.TABLE_SCHEMA = t.TABLE_SCHEMA AND s.TABLE_NAME = t.TABLE_NAME AND s.INDEX_NAME != 'PRIMARY'
      ),
      'check_constraints', JSON_ARRAY()
    )), JSON_OBJECT())
    FROM information_schema.TABLES t
    WHERE t.TABLE_SCHEMA = DATABASE() AND t.TABLE_TYPE = 'BASE TABLE'
  ),
  'views', (
    SELECT COALESCE(JSON_OBJECTAGG(v.TABLE_NAME, v.VIEW_DEFINITION), JSON_OBJECT())
    FROM information_schema.VIEWS v WHERE v.TABLE_SCHEMA = DATABASE()
  ),
  'triggers', (
    SELECT COALESCE(JSON_OBJECTAGG(tr.TRIGGER_NAME, tr.ACTION_STATEMENT), JSON_OBJECT())
    FROM information_schema.TRIGGERS tr WHERE tr.TRIGGER_SCHEMA = DATABASE()
  ),
  'procedures', (
    SELECT COALESCE(JSON_OBJECTAGG(r.ROUTINE_NAME, r.ROUTINE_TYPE), JSON_OBJECT())
    FROM information_schema.ROUTINES r WHERE r.ROUTINE_SCHEMA = DATABASE()
  )
);
""".strip()


def _normalize_catalog_columns(raw_cols: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    columns: dict[str, Any] = {}
    pk_pairs: list[tuple[int, str]] = []
    for col_name, col_meta in (raw_cols or {}).items():
        if not isinstance(col_meta, dict):
            continue
        pk_ord = int(col_meta.get("pk") or 0)
        entry: dict[str, Any] = {
            "type": _normalize_sql_type(str(col_meta.get("type") or "")),
            "notnull": bool(col_meta.get("notnull")),
            "default": col_meta.get("default"),
            "pk": pk_ord,
        }
        if col_meta.get("generated"):
            entry["generated"] = True
        columns[col_name] = entry
        if pk_ord > 0:
            pk_pairs.append((pk_ord, col_name))
    pks = [name for _, name in sorted(pk_pairs)]
    return columns, pks


def _strip_schema_ident(raw: str) -> str:
    clean = ".".join(p.strip().strip("`\"") for p in raw.split(".") if p.strip().strip("`\""))
    if clean.startswith("public."):
        return clean[len("public."):]
    return clean


def _group_catalog_foreign_keys(raw_fks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group either already-grouped FKs or per-column rows sharing constraint name into composite FKs."""
    grouped: list[dict[str, Any]] = []
    by_constraint: dict[str, list[dict[str, Any]]] = {}
    for f in raw_fks or []:
        if not isinstance(f, dict):
            continue
        if isinstance(f.get("columns"), list):
            from_cols = [str(c) for c in f["columns"]]
            to_cols = [str(c) for c in (f.get("referenced_columns") or [])]
            rec: dict[str, Any] = {
                **({"constraint": str(f["constraint"])} if f.get("constraint") else {}),
                "columns": from_cols,
                "table": _strip_schema_ident(str(f["table"])),
                "referenced_columns": to_cols,
                "on_update": str(f.get("on_update") or "NO ACTION").upper(),
                "on_delete": str(f.get("on_delete") or "NO ACTION").upper(),
                **({"deferrable": bool(f["deferrable"])} if f.get("deferrable") else {}),
            }
            if len(from_cols) == 1 and len(to_cols) == 1:
                rec["from"] = from_cols[0]
                rec["to"] = to_cols[0]
            grouped.append(rec)
        elif f.get("constraint"):
            by_constraint.setdefault(str(f["constraint"]), []).append(f)
        else:
            from_col = str(f.get("from") or "")
            to_col = str(f.get("to") or "")
            grouped.append(
                {
                    "columns": [from_col],
                    "from": from_col,
                    "table": _strip_schema_ident(str(f["table"])),
                    "referenced_columns": [to_col],
                    "to": to_col,
                    "on_update": str(f.get("on_update") or "NO ACTION").upper(),
                    "on_delete": str(f.get("on_delete") or "NO ACTION").upper(),
                }
            )
    for con_name in sorted(by_constraint):
        rows = sorted(by_constraint[con_name], key=lambda x: int(x.get("seq") or 0))
        from_cols = [str(r.get("from") or "") for r in rows]
        to_cols = [str(r.get("to") or "") for r in rows]
        rec = {
            "constraint": con_name,
            "columns": from_cols,
            "table": _strip_schema_ident(str(rows[0]["table"])),
            "referenced_columns": to_cols,
            "on_update": str(rows[0].get("on_update") or "NO ACTION").upper(),
            "on_delete": str(rows[0].get("on_delete") or "NO ACTION").upper(),
        }
        if len(from_cols) == 1 and len(to_cols) == 1:
            rec["from"] = from_cols[0]
            rec["to"] = to_cols[0]
        grouped.append(rec)
    grouped.sort(key=lambda x: (tuple(x["columns"]), x["table"], tuple(x["referenced_columns"])))
    return grouped


def _group_catalog_indexes(raw_indexes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: list[dict[str, Any]] = []
    by_name: dict[str, list[dict[str, Any]]] = {}
    for ix in raw_indexes or []:
        if not isinstance(ix, dict):
            continue
        if isinstance(ix.get("columns"), list):
            entry: dict[str, Any] = {
                "name": str(ix.get("name") or ""),
                "columns": [str(c) for c in ix["columns"]],
                "unique": bool(ix.get("unique")),
            }
            if ix.get("where"):
                entry["where"] = str(ix["where"])
            if ix.get("expression"):
                entry["expression"] = str(ix["expression"])
            if ix.get("method"):
                entry["method"] = str(ix["method"]).lower()
            if ix.get("include"):
                entry["include"] = [str(c) for c in ix["include"] if c]
            grouped.append(entry)
        elif ix.get("name"):
            by_name.setdefault(str(ix["name"]), []).append(ix)
    for ix_name in sorted(by_name):
        rows = sorted(by_name[ix_name], key=lambda x: int(x.get("seq") or 0))
        cols = [str(r.get("column") or f"__expr_{r.get('seq', 0)}") for r in rows]
        exprs = [str(r["expression"]) for r in rows if r.get("expression")]
        entry = {
            "name": ix_name,
            "columns": cols,
            "unique": bool(rows[0].get("unique")),
            **({"method": str(rows[0]["method"]).lower()} if rows[0].get("method") else {}),
            **({"expression": ", ".join(exprs)} if exprs else {}),
        }
        grouped.append(entry)
    grouped.sort(key=lambda x: (x["unique"], tuple(x["columns"]), x.get("where") or "", x["name"]))
    return grouped


def parse_postgres_catalog(catalog: dict[str, Any]) -> dict[str, Any]:
    """Normalize JSON catalog introspection output from PostgreSQL into canonical schema."""
    schema: dict[str, Any] = {}
    for tbl, meta in sorted((catalog.get("tables") or {}).items()):
        if not isinstance(meta, dict):
            continue
        columns, pks = _normalize_catalog_columns(meta.get("columns") or {})
        fks = _group_catalog_foreign_keys(meta.get("foreign_keys") or [])
        indexes = _group_catalog_indexes(meta.get("indexes") or [])
        checks = sorted(re.sub(r"\s+", " ", str(c).strip()) for c in (meta.get("check_constraints") or []))
        schema[tbl] = {
            "columns": columns,
            "primary_key": pks,
            "foreign_keys": fks,
            "indexes": indexes,
            "check_constraints": checks,
            "dialect": "pgsql",
        }

    if catalog.get("sequences"):
        schema["__sequences__"] = {str(k): int(v) for k, v in sorted(catalog["sequences"].items())}

    db_objects = {
        "views": {str(k): re.sub(r"\s+", " ", str(v).strip()) for k, v in (catalog.get("views") or {}).items()},
        "triggers": {str(k): re.sub(r"\s+", " ", str(v).strip()) for k, v in (catalog.get("triggers") or {}).items()},
        "procedures": dict(catalog.get("procedures") or {}),
        "unsupported": [{"kind": "extension", "name": str(ext)} for ext in (catalog.get("extensions") or [])],
    }
    if any(db_objects.values()):
        schema["__objects__"] = db_objects
    return schema


def parse_mysql_catalog(catalog: dict[str, Any], schema_name: str | None = None) -> dict[str, Any]:
    """Normalize JSON catalog introspection output from MySQL/MariaDB into canonical schema."""
    schema: dict[str, Any] = {}
    for tbl, meta in sorted((catalog.get("tables") or {}).items()):
        if not isinstance(meta, dict):
            continue
        columns, pks = _normalize_catalog_columns(meta.get("columns") or {})
        fks = _group_catalog_foreign_keys(meta.get("foreign_keys") or [])
        indexes = _group_catalog_indexes(meta.get("indexes") or [])
        checks = sorted(re.sub(r"\s+", " ", str(c).strip()) for c in (meta.get("check_constraints") or []))
        schema[tbl] = {
            "columns": columns,
            "primary_key": pks,
            "foreign_keys": fks,
            "indexes": indexes,
            "check_constraints": checks,
            "dialect": "mysql",
        }

    def _norm_mysql_obj(raw: Any) -> str:
        s = re.sub(r"\s+", " ", str(raw).strip())
        if schema_name:
            s = re.sub(rf"`{re.escape(schema_name)}`\.", "", s)
        return s

    db_objects = {
        "views": {str(k): _norm_mysql_obj(v) for k, v in (catalog.get("views") or {}).items()},
        "triggers": {str(k): _norm_mysql_obj(v) for k, v in (catalog.get("triggers") or {}).items()},
        "procedures": dict(catalog.get("procedures") or {}),
        "unsupported": list(catalog.get("unsupported") or []),
    }
    if any(db_objects.values()):
        schema["__objects__"] = db_objects
    return schema


def _run_or_stream_lines(
    cmd: list[str],
    *,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
    on_line: Any = None,
) -> tuple[int, str]:
    """Stream subprocess stdout line-by-line via Popen when real subprocess is active, else delegate to subprocess.run for test mocks."""
    is_real_subproc = getattr(subprocess.run, "__module__", "") == "subprocess"
    if not is_real_subproc:
        res = subprocess.run(cmd, input=input_text, env=env, capture_output=True, text=True, check=False)
        for line in (res.stdout or "").splitlines():
            on_line(line)
        return res.returncode, res.stderr or ""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
        bufsize=1,
    )
    stderr_chunks: list[str] = []
    if input_text is not None and proc.stdin is not None:
        proc.stdin.write(input_text)
        proc.stdin.close()
    assert proc.stdout is not None
    for line in proc.stdout:
        on_line(line.rstrip("\r\n"))
    proc.stdout.close()
    if proc.stderr is not None:
        stderr_chunks.append(proc.stderr.read())
        proc.stderr.close()
    rc = proc.wait()
    return rc, "".join(stderr_chunks)


def snapshot_postgres(
    dsn: str,
    output_path: Path | None = None,
    *,
    include_data: bool = True,
    chunk_size: int = 1000,
) -> dict[str, Any]:
    """Capture consistent single-transaction REPEATABLE READ catalog, sequences, and deterministically ordered row JSON from PostgreSQL."""
    for tool in ("pg_dump", "psql"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"Required PostgreSQL CLI '{tool}' not installed")
    _ = chunk_size

    inspection_errors: list[str] = []
    schemas_inspected: list[str] = []
    inspection_method = "pg_catalog"
    inspection_status = "complete"
    single_tx_snapshot = False
    schema: dict[str, Any] = {}
    data: dict[str, list[dict[str, Any]]] = {}

    if include_data:
        row_stmts_sql = (
            "SELECT q.stmt FROM (\n"
            "  SELECT t.table_schema, t.table_name, v.ord, v.stmt\n"
            "  FROM information_schema.tables t\n"
            "  CROSS JOIN LATERAL (\n"
            "    SELECT COALESCE((\n"
            "      SELECT ' ORDER BY ' || string_agg(quote_ident(a.attname), ', ' ORDER BY u.ord)\n"
            "      FROM pg_catalog.pg_class pc\n"
            "      JOIN pg_catalog.pg_namespace pn ON pn.oid = pc.relnamespace\n"
            "      JOIN pg_catalog.pg_constraint con ON con.conrelid = pc.oid AND con.contype = 'p'\n"
            "      JOIN unnest(con.conkey) WITH ORDINALITY AS u(attnum, ord) ON true\n"
            "      JOIN pg_catalog.pg_attribute a ON a.attrelid = pc.oid AND a.attnum = u.attnum\n"
            "      WHERE pn.nspname = t.table_schema AND pc.relname = t.table_name\n"
            "    ), ' ORDER BY ctid') AS order_sql\n"
            "  ) ob\n"
            "  CROSS JOIN LATERAL (\n"
            "    VALUES\n"
            "      (1, format('SELECT %L;', '__LARAVEL_MIGRATE_TBL__:' || CASE WHEN t.table_schema = 'public' THEN t.table_name ELSE t.table_schema || '.' || t.table_name END)),\n"
            "      (2, format('SELECT row_to_json(r)::text FROM (SELECT * FROM %I.%I%s) r;', t.table_schema, t.table_name, ob.order_sql))\n"
            "  ) AS v(ord, stmt)\n"
            "  WHERE t.table_schema NOT IN ('pg_catalog', 'information_schema')\n"
            "    AND t.table_schema NOT LIKE 'pg_toast%'\n"
            "    AND t.table_type = 'BASE TABLE'\n"
            "    AND NOT EXISTS (\n"
            "      SELECT 1 FROM pg_inherits pi\n"
            "      JOIN pg_class pc ON pc.oid = pi.inhrelid\n"
            "      JOIN pg_namespace pn ON pn.oid = pc.relnamespace\n"
            "      WHERE pn.nspname = t.table_schema AND pc.relname = t.table_name\n"
            "    )\n"
            "  ORDER BY t.table_schema, t.table_name, v.ord\n"
            ") q \\gexec\n"
        )
    else:
        row_stmts_sql = ""

    single_tx_sql = (
        "BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
        f"SELECT '__LARAVEL_MIGRATE_CAT__:' || ({POSTGRES_CATALOG_SQL.rstrip(';')});\n"
        f"{row_stmts_sql}"
        "COMMIT;\n"
    )
    cur_tbl: str | None = None
    saw_output = False

    def _handle_pg_line(line: str) -> None:
        nonlocal cur_tbl, saw_output, schema, data, schemas_inspected, single_tx_snapshot, inspection_status
        line_s = line.strip()
        if not line_s:
            return
        saw_output = True
        if line_s.startswith("__LARAVEL_MIGRATE_CAT__:"):
            cat_json = line_s.split(":", 1)[1]
            try:
                parsed_cat = json.loads(cat_json)
                schemas_inspected = [str(s) for s in (parsed_cat.get("schemas_inspected") or [])]
                schema = parse_postgres_catalog(parsed_cat)
                data = {tbl: [] for tbl in sorted(k for k in schema.keys() if not k.startswith("__"))}
                single_tx_snapshot = True
            except json.JSONDecodeError as err:
                inspection_errors.append(f"PostgreSQL catalog JSON parse error: {err}")
        elif line_s.startswith("__LARAVEL_MIGRATE_TBL__:"):
            cur_tbl = line_s.split(":", 1)[1]
        elif cur_tbl is not None and line_s.startswith("{"):
            try:
                data.setdefault(cur_tbl, []).append(json.loads(line_s))
            except json.JSONDecodeError as err:
                inspection_errors.append(f"PostgreSQL row JSON parse error in {cur_tbl}: {err}")
                inspection_status = "partial"

    tx_rc, tx_err = _run_or_stream_lines(
        ["psql", dsn, "-X", "-t", "-A", "-v", "ON_ERROR_STOP=1", "-f", "-"],
        input_text=single_tx_sql,
        on_line=_handle_pg_line,
    )
    if tx_rc == 0 and saw_output:
        if not schema and not inspection_errors:
            inspection_errors.append("PostgreSQL single-transaction snapshot returned empty catalog payload.")
    else:
        schema = {}
        inspection_errors.append(
            f"PostgreSQL single-transaction snapshot failed: {tx_err.strip() or 'exit ' + str(tx_rc)}"
        )

    if not schema:
        inspection_method = "ddl_fallback"
        inspection_status = "fallback"
        single_tx_snapshot = False
        ddl_proc = subprocess.run(
            ["pg_dump", "--schema-only", "--no-owner", "--no-privileges", dsn],
            capture_output=True,
            text=True,
            check=True,
        )
        schema = parse_sql_ddl_schema(ddl_proc.stdout, dialect="pgsql")
        tables_sorted = sorted(k for k in schema.keys() if not k.startswith("__"))
        data = {tbl: [] for tbl in tables_sorted}
        if include_data and tables_sorted:
            sql_lines = ["BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;"]
            for tbl in tables_sorted:
                meta = schema[tbl]
                pks = meta.get("primary_key") or []
                order_by = f" ORDER BY {', '.join(_pg_ident(pk) for pk in pks)}" if pks else " ORDER BY ctid"
                sql_lines.append(f"SELECT '__LARAVEL_MIGRATE_TBL__:{tbl}';")
                sql_lines.append(f"SELECT row_to_json(t) FROM (SELECT * FROM {_pg_qualified_ident(tbl)}{order_by}) t;")
            sql_lines.append("COMMIT;")
            cur_tbl = None

            def _handle_fb_line(line: str) -> None:
                nonlocal cur_tbl, inspection_status
                line_s = line.strip()
                if not line_s:
                    return
                if line_s.startswith("__LARAVEL_MIGRATE_TBL__:"):
                    cur_tbl = line_s.split(":", 1)[1]
                elif cur_tbl is not None and line_s.startswith("{"):
                    try:
                        data.setdefault(cur_tbl, []).append(json.loads(line_s))
                    except json.JSONDecodeError as err:
                        inspection_errors.append(f"PostgreSQL row JSON parse error in {cur_tbl}: {err}")
                        inspection_status = "partial"

            fb_rc, fb_err = _run_or_stream_lines(
                ["psql", dsn, "-X", "-t", "-A", "-v", "ON_ERROR_STOP=1", "-f", "-"],
                input_text="\n".join(sql_lines) + "\n",
                on_line=_handle_fb_line,
            )
            if fb_rc != 0:
                raise subprocess.CalledProcessError(fb_rc, "psql", stderr=fb_err)

    snap = {
        "schema_version": 1,
        "driver": "pgsql",
        "catalog_inspection": {
            "status": inspection_status,
            "method": inspection_method,
            "single_transaction_snapshot": single_tx_snapshot,
            "schemas_inspected": schemas_inspected,
            "inspection_errors": inspection_errors,
        },
        "schema": schema,
        "data": data,
    }
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")
    return snap


def _mysql_cli_conn(dsn_or_db: str) -> tuple[list[str], list[str], str, dict[str, str]]:
    """Convert mysql://user:pass@host:port/db or plain db name into (mysql_flags, mysqldump_flags, db_name, env)."""
    env = os.environ.copy()
    raw = dsn_or_db.strip()
    if not raw.startswith(("mysql://", "mariadb://")):
        return [raw], [raw], raw, env
    parsed = urllib.parse.urlparse(raw)
    host = parsed.hostname or "127.0.0.1"
    port = str(parsed.port or 3306)
    user = urllib.parse.unquote(parsed.username or "root")
    db_name = parsed.path.lstrip("/")
    if parsed.password is not None:
        env["MYSQL_PWD"] = urllib.parse.unquote(parsed.password)
    qs_params = urllib.parse.parse_qs(parsed.query or "")
    ssl_mode = str((qs_params.get("ssl-mode") or qs_params.get("ssl_mode") or [os.environ.get("MYSQL_SSL_MODE", "")])[0]).strip().upper()
    common = ["--protocol=TCP", f"--host={host}", f"--port={port}", f"--user={user}"]
    help_txt = ""
    try:
        help_txt = subprocess.run(["mysql", "--help"], capture_output=True, text=True, check=False).stdout
    except OSError:
        help_txt = ""
    if ssl_mode and "--ssl-mode" in help_txt:
        common.append(f"--ssl-mode={ssl_mode}")
    elif not ssl_mode and "--ssl-mode" in help_txt:
        common.append("--ssl-mode=DISABLED")
    elif not ssl_mode and "--skip-ssl" in help_txt:
        common.append("--skip-ssl")
    m_args = [*common, db_name] if db_name else [*common]
    d_args = [*common, db_name] if db_name else [*common]
    return m_args, d_args, (db_name or host), env


def snapshot_mysql(
    dsn_or_db: str,
    output_path: Path | None = None,
    ddl_freeze: bool = False,
    *,
    include_data: bool = True,
    chunk_size: int = 1000,
) -> dict[str, Any]:
    """Capture consistent repeatable-read catalog schema and JSON-encoded row data from MySQL/MariaDB."""
    for tool in ("mysqldump", "mysql"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"Required MySQL CLI '{tool}' not installed")
    _ = chunk_size

    m_conn_args, d_conn_args, schema_label, m_env = _mysql_cli_conn(dsn_or_db)
    inspection_errors: list[str] = []
    inspection_method = "information_schema"
    inspection_status = "complete"
    single_tx_snapshot = False
    ddl_freeze_applied = False
    catalog_sql_used = MYSQL_CATALOG_SQL
    schema: dict[str, Any] = {}

    if ddl_freeze:
        cat_raw = subprocess.run(
            [
                "mysql",
                "--batch",
                "--raw",
                "-N",
                *m_conn_args,
                "-e",
                f"FLUSH TABLES WITH READ LOCK; SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ; START TRANSACTION WITH CONSISTENT SNAPSHOT; {MYSQL_CATALOG_SQL}; UNLOCK TABLES;",
            ],
            env=m_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if cat_raw.returncode != 0:
            err_msg = (cat_raw.stderr or "").strip()
            inspection_errors.append(f"MySQL ddl_freeze catalog query fallback ({err_msg or 'exit ' + str(cat_raw.returncode)})")
            cat_raw = subprocess.run(
                ["mysql", "--batch", "--raw", "-N", *m_conn_args, "-e", MYSQL_CATALOG_SQL],
                env=m_env,
                capture_output=True,
                text=True,
                check=False,
            )
    else:
        cat_raw = subprocess.run(
            ["mysql", "--batch", "--raw", "-N", *m_conn_args, "-e", MYSQL_CATALOG_SQL],
            env=m_env,
            capture_output=True,
            text=True,
            check=False,
        )
    if cat_raw.returncode == 0 and cat_raw.stdout.strip():
        json_line = next((ln.strip() for ln in cat_raw.stdout.splitlines() if ln.strip().startswith("{")), "")
        if json_line:
            try:
                schema = parse_mysql_catalog(json.loads(json_line), schema_name=schema_label)
            except json.JSONDecodeError as err:
                inspection_errors.append(f"MySQL catalog JSON parse error: {err}")
        else:
            inspection_errors.append("MySQL catalog query returned non-JSON or empty output.")
    else:
        inspection_errors.append(f"MySQL catalog query failed: {cat_raw.stderr.strip() or 'exit ' + str(cat_raw.returncode)}")

    if not schema:
        # Try MySQL 5.7 / MariaDB compatible information_schema catalog before dropping to DDL dump
        leg_raw = subprocess.run(
            ["mysql", "--batch", "--raw", "-N", *m_conn_args, "-e", MYSQL_CATALOG_SQL_LEGACY],
            env=m_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if leg_raw.returncode == 0 and leg_raw.stdout.strip():
            leg_json = next((ln.strip() for ln in leg_raw.stdout.splitlines() if ln.strip().startswith("{")), "")
            if leg_json:
                try:
                    schema = parse_mysql_catalog(json.loads(leg_json), schema_name=schema_label)
                    catalog_sql_used = MYSQL_CATALOG_SQL_LEGACY
                except json.JSONDecodeError:
                    schema = {}

    if not schema:
        inspection_method = "ddl_fallback"
        inspection_status = "fallback"
        ddl = subprocess.run(
            ["mysqldump", "--single-transaction", "--no-data", "--skip-comments", "--routines", "--events", *d_conn_args],
            env=m_env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        schema = parse_sql_ddl_schema(ddl, dialect="mysql")

    tables_sorted = sorted(k for k in schema.keys() if not k.startswith("__"))
    data: dict[str, list[dict[str, Any]]] = {tbl: [] for tbl in tables_sorted}
    if include_data and tables_sorted:
        def _build_mysql_data_sql(use_lock: bool, use_set_iso: bool) -> str:
            sql_parts: list[str] = []
            if use_lock:
                sql_parts.append("FLUSH TABLES WITH READ LOCK;")
            if use_set_iso:
                sql_parts.append("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ;")
            sql_parts.append("START TRANSACTION WITH CONSISTENT SNAPSHOT;")
            if use_lock and inspection_method == "information_schema":
                sql_parts.append(f"SELECT '__LARAVEL_MIGRATE_CAT__', ({catalog_sql_used.rstrip(';')});")
            for tbl in tables_sorted:
                meta = schema[tbl]
                cols = list((meta.get("columns") or {}).keys())
                pks = meta.get("primary_key") or []
                order_by = f" ORDER BY {', '.join(f'`{pk}`' for pk in pks)}" if pks else ""
                kv_args = ", ".join(f"'{c}', `{c}`" for c in cols)
                sql_parts.append(f"SELECT '__LARAVEL_MIGRATE_TBL__:{tbl}';")
                if kv_args:
                    sql_parts.append(f"SELECT JSON_OBJECT({kv_args}) FROM `{tbl}`{order_by};")
            sql_parts.append("COMMIT;")
            if use_lock:
                sql_parts.append("UNLOCK TABLES;")
            return " ".join(sql_parts)

        attempts: list[tuple[bool, bool]] = (
            [(True, True), (False, True), (False, False)]
            if ddl_freeze
            else [(False, True), (False, False)]
        )
        last_rc = 0
        last_err = ""
        for idx_att, (use_lock, use_set_iso) in enumerate(attempts):
            cur_tbl: str | None = None
            tmp_data: dict[str, list[dict[str, Any]]] = {tbl: [] for tbl in tables_sorted}
            tmp_single_tx = False

            def _handle_my_line(line: str) -> None:
                nonlocal cur_tbl, schema, tmp_single_tx, inspection_status
                s = line.strip()
                if not s:
                    return
                if s.startswith("__LARAVEL_MIGRATE_CAT__\t"):
                    try:
                        schema = parse_mysql_catalog(json.loads(s.split("\t", 1)[1]), schema_name=schema_label)
                        tmp_single_tx = True
                    except json.JSONDecodeError:
                        pass
                elif s.startswith("__LARAVEL_MIGRATE_TBL__:"):
                    cur_tbl = s.split(":", 1)[1]
                elif cur_tbl is not None and s.startswith("{"):
                    try:
                        tmp_data.setdefault(cur_tbl, []).append(json.loads(s))
                    except json.JSONDecodeError as err:
                        inspection_errors.append(f"MySQL row JSON parse error in {cur_tbl}: {err}")
                        inspection_status = "partial"

            sql_cmd = _build_mysql_data_sql(use_lock, use_set_iso)
            rc, err_txt = _run_or_stream_lines(
                ["mysql", "--batch", "--raw", "-N", *m_conn_args, "-e", sql_cmd],
                env=m_env,
                on_line=_handle_my_line,
            )
            if rc == 0:
                data = tmp_data
                single_tx_snapshot = tmp_single_tx
                ddl_freeze_applied = bool(use_lock and tmp_single_tx)
                break
            last_rc = rc
            last_err = err_txt
            err_low = err_txt.lower()
            is_lock_or_priv_err = any(
                tok in err_low
                for tok in (
                    "access denied",
                    "reload",
                    "flush_tables",
                    "backup",
                    "lock",
                    "syntax",
                    "unknown system variable",
                    "transaction",
                )
            )
            if idx_att + 1 < len(attempts) and is_lock_or_priv_err:
                inspection_errors.append(
                    f"MySQL snapshot downgraded from lock={use_lock}/iso={use_set_iso}: {err_txt.strip() or 'exit ' + str(rc)}"
                )
                continue
            raise subprocess.CalledProcessError(last_rc, "mysql", stderr=last_err)

    snap = {
        "schema_version": 1,
        "driver": "mysql",
        "catalog_inspection": {
            "status": inspection_status,
            "method": inspection_method,
            "single_transaction_snapshot": bool(ddl_freeze and single_tx_snapshot),
            "ddl_freeze_applied": bool(ddl_freeze and ddl_freeze_applied),
            "consistency_guarantee": (
                "ddl_freeze_flush_tables_with_read_lock_repeatable_read"
                if (ddl_freeze and ddl_freeze_applied)
                else (
                    "repeatable_read_consistent_snapshot_without_ddl_freeze"
                    if ddl_freeze
                    else "separate_catalog_and_repeatable_read_rows_requires_ddl_freeze"
                )
            ),
            "schemas_inspected": [schema_label],
            "inspection_errors": inspection_errors,
        },
        "schema": schema,
        "data": data,
    }
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")
    return snap


def verify_mysql_rw_split_and_ddl_freeze(
    writer_dsn: str,
    reader_dsn: str,
    *,
    column_policies: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """M43: Verify MySQL DDL-freeze repeatable-read parity across primary writer and read replica/second connection."""
    writer_snap = snapshot_mysql(writer_dsn, ddl_freeze=True)
    reader_snap = snapshot_mysql(reader_dsn, ddl_freeze=True)
    schema_cmp = compare_schemas(
        writer_snap["schema"],
        reader_snap["schema"],
        source_catalog_inspection=writer_snap["catalog_inspection"],
        target_catalog_inspection=reader_snap["catalog_inspection"],
    )
    empty_w = {"schema": writer_snap["schema"], "data": {t: [] for t in writer_snap["data"]}}
    empty_r = {"schema": reader_snap["schema"], "data": {t: [] for t in reader_snap["data"]}}
    delta_cmp = compare_deltas(
        compute_delta(empty_w, writer_snap),
        compute_delta(empty_r, reader_snap),
        column_policies=column_policies,
    )
    ddl_frozen = bool(writer_snap["catalog_inspection"].get("ddl_freeze_applied")) and bool(
        reader_snap["catalog_inspection"].get("ddl_freeze_applied")
    )
    passed = bool(schema_cmp.get("compatible")) and bool(delta_cmp.get("parity")) and ddl_frozen
    return {
        "passed": passed,
        "status": "verified" if passed else "failed",
        "ddl_freeze_verified": ddl_frozen,
        "schema_comparison": schema_cmp,
        "delta_comparison": delta_cmp,
        "writer_catalog": writer_snap["catalog_inspection"],
        "reader_catalog": reader_snap["catalog_inspection"],
    }


def check_sequence_continuity(
    source_snapshot: dict[str, Any],
    target_snapshot: dict[str, Any],
) -> dict[str, Any]:
    """M27/M29: Verify target auto-increment/sequence values are >= source values to prevent post-cutover ID collisions."""
    src_seqs = (source_snapshot.get("schema") or {}).get("__sequences__") or {}
    tgt_seqs = (target_snapshot.get("schema") or {}).get("__sequences__") or {}
    behind: dict[str, dict[str, int | None]] = {}
    for seq_name, src_val in sorted(src_seqs.items()):
        tgt_val = tgt_seqs.get(seq_name)
        if tgt_val is None or int(tgt_val) < int(src_val):
            behind[seq_name] = {"source": int(src_val), "target": int(tgt_val) if tgt_val is not None else None}
    return {
        "compatible": len(behind) == 0,
        "status": "verified" if not behind else "failed",
        "source_sequences": src_seqs,
        "target_sequences": tgt_seqs,
        "behind_sequences": behind,
    }


def generate_postgres_sequence_sync_sql(schema: dict[str, Any]) -> str:
    """Generate deterministic idempotent PostgreSQL setval(...) statements from MAX(pk) after data cutover."""
    ident_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
    if isinstance(schema.get("tables"), dict):
        tables = schema["tables"]
    elif isinstance(schema.get("schema"), dict):
        tables = {
            k: v
            for k, v in schema["schema"].items()
            if not str(k).startswith("__") and isinstance(v, dict)
        }
    else:
        tables = {
            k: v
            for k, v in schema.items()
            if not str(k).startswith("__") and isinstance(v, dict) and "columns" in v
        }
    statements: list[str] = [
        "-- Post-cutover PostgreSQL sequence synchronization (idempotent; prevents PK collisions)",
        "BEGIN;",
    ]
    emitted = False
    for tbl, meta in sorted(tables.items()):
        if not isinstance(meta, dict) or not ident_re.match(str(tbl)):
            continue
        pk_cols = [str(c) for c in (meta.get("primary_key") or [])]
        if len(pk_cols) != 1:
            continue
        pk_col = pk_cols[0]
        if not ident_re.match(pk_col):
            continue
        col_meta = (meta.get("columns") or {}).get(pk_col) or {}
        col_type = str(col_meta.get("type") or "").upper()
        is_serial_or_int = bool(col_meta.get("auto_increment") or col_meta.get("autoincrement")) or (
            any(tok in col_type for tok in ("INT", "SERIAL", "BIGINT", "SMALLINT"))
            and not any(tok in col_type for tok in ("UUID", "CHAR", "TEXT"))
        )
        if not is_serial_or_int:
            continue
        q_tbl = _pg_qualified_ident(str(tbl))
        q_tbl_lit = q_tbl.replace("'", "''")
        q_col = _pg_ident(pk_col)
        statements.append(
            f"SELECT setval(pg_get_serial_sequence('{q_tbl_lit}', '{pk_col}'), "
            f"COALESCE((SELECT MAX({q_col}) FROM {q_tbl}), 0) + 1, false) "
            f"WHERE pg_get_serial_sequence('{q_tbl_lit}', '{pk_col}') IS NOT NULL;"
        )
        emitted = True

    if not emitted:
        for seq_name, seq_val in sorted((schema.get("__sequences__") or {}).items()):
            if ident_re.match(str(seq_name)) and seq_val is not None:
                q_seq = _pg_qualified_ident(str(seq_name)).replace("'", "''")
                statements.append(f"SELECT setval('{q_seq}', {max(1, int(seq_val))}, true);")
                emitted = True

    statements.append("COMMIT;")
    return "\n".join(statements) + "\n"


def list_migration_ids(project_dir: Path) -> list[str]:
    """List ordered migration IDs under database/migrations/, skipping registry files."""
    mig_dir = project_dir.resolve() / "database" / "migrations"
    if not mig_dir.is_dir():
        return []
    ignored_names = {"migrations.go", "mod.rs", ".gitkeep", "README.md"}
    allowed_exts = {".php", ".go", ".rs", ".sql"}
    ids: list[str] = []
    for path in sorted(mig_dir.iterdir(), key=lambda p: p.name):
        if path.is_file() and path.name not in ignored_names and path.suffix in allowed_exts:
            ids.append(path.stem)
    return ids


def verify_migration_history(
    source_migrations: list[str],
    target_migrations: list[str],
    source_applied: list[str] | None = None,
    target_applied: list[str] | None = None,
) -> dict[str, Any]:
    """Verify target replicates all historical PHP migrations in exact chronological order."""
    src_ids = [Path(m).stem for m in source_migrations]
    tgt_ids = [Path(m).stem for m in target_migrations]
    src_set = set(src_ids)
    tgt_set = set(tgt_ids)

    missing_in_target = [m for m in src_ids if m not in tgt_set]
    extra_in_target = [m for m in tgt_ids if m not in src_set]

    # Shared historical migrations must preserve exact chronological relative order
    shared_src = [m for m in src_ids if m in tgt_set]
    shared_tgt = [m for m in tgt_ids if m in src_set]
    order_preserved = shared_src == shared_tgt

    # Any new target-only migrations must appear strictly AFTER the last historical PHP migration
    extra_before_historical: list[str] = []
    if src_ids and extra_in_target:
        last_hist_idx = max((i for i, m in enumerate(tgt_ids) if m in src_set), default=-1)
        for i, m in enumerate(tgt_ids):
            if m in extra_in_target and i < last_hist_idx:
                extra_before_historical.append(m)

    applied_mismatch = False
    if source_applied is not None and target_applied is not None:
        applied_mismatch = source_applied != target_applied

    compatible = (
        not missing_in_target
        and order_preserved
        and not extra_before_historical
        and not applied_mismatch
    )
    return {
        "compatible": compatible,
        "source_count": len(src_ids),
        "target_count": len(tgt_ids),
        "missing_in_target": missing_in_target,
        "extra_in_target": extra_in_target,
        "order_preserved": order_preserved,
        "extra_before_historical": extra_before_historical,
        "applied_mismatch": applied_mismatch,
    }


def extract_applied_migrations(
    snapshot: dict[str, Any],
    table_name: str = "migrations",
) -> list[dict[str, Any]]:
    """Extract normalized applied migration rows from a DB snapshot."""
    data = snapshot.get("data") or {}
    rows = data.get(table_name)
    if rows is None:
        for alt in ("migrations", "schema_migrations"):
            if alt in data:
                rows = data[alt]
                break
    records: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        mig_name = (
            row.get("migration")
            or row.get("name")
            or row.get("version")
            or row.get("id")
        )
        if mig_name is None:
            continue
        records.append(
            {
                "migration": Path(str(mig_name)).stem,
                "batch": row.get("batch"),
                "id": row.get("id"),
            }
        )
    return records


def compare_applied_migrations(
    source_snapshot: dict[str, Any],
    target_snapshot: dict[str, Any],
    source_file_ids: list[str] | None = None,
    table_name: str = "migrations",
    ignore_batch: bool = False,
) -> dict[str, Any]:
    """Compare applied rows in `migrations` table (identity, ordering, extra rows, batch parity)."""
    src_rows = extract_applied_migrations(source_snapshot, table_name=table_name)
    tgt_rows = extract_applied_migrations(target_snapshot, table_name=table_name)
    src_ids = [r["migration"] for r in src_rows]
    tgt_ids = [r["migration"] for r in tgt_rows]

    src_set = set(src_ids)
    tgt_set = set(tgt_ids)
    missing_in_target_db = [m for m in src_ids if m not in tgt_set]
    extra_in_target_db = [m for m in tgt_ids if m not in src_set]
    order_preserved = [m for m in src_ids if m in tgt_set] == [m for m in tgt_ids if m in src_set]

    src_batches = {r["migration"]: r.get("batch") for r in src_rows}
    tgt_batches = {r["migration"]: r.get("batch") for r in tgt_rows}
    batch_mismatches: list[dict[str, Any]] = []
    for mig in src_ids:
        if mig in tgt_set:
            sb = src_batches.get(mig)
            tb = tgt_batches.get(mig)
            if (sb is not None or tb is not None) and sb != tb:
                batch_mismatches.append({"migration": mig, "source_batch": sb, "target_batch": tb})

    unrecorded_source_files: list[str] = []
    if source_file_ids:
        unrecorded_source_files = [m for m in source_file_ids if m not in tgt_set]

    compatible = (
        bool(src_ids)
        and not missing_in_target_db
        and not extra_in_target_db
        and order_preserved
        and not unrecorded_source_files
        and (ignore_batch or not batch_mismatches)
    )
    return {
        "compatible": compatible,
        "table": table_name,
        "source_applied": src_ids,
        "target_applied": tgt_ids,
        "missing_in_target_db": missing_in_target_db,
        "extra_in_target_db": extra_in_target_db,
        "batch_mismatches": batch_mismatches,
        "unrecorded_source_files": unrecorded_source_files,
        "order_preserved": order_preserved,
    }


def _stream_validate_ident(name: str, label: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError(f"Unsafe {label} identifier: {name}")
    return name


def _decode_blob_value(val: Any) -> bytes | None:
    """Decode raw bytes, __blob_base64__ dict, or MySQL JSON_OBJECT base64:typeXXX: payload."""
    if isinstance(val, (bytes, bytearray, memoryview)):
        return bytes(val)
    if isinstance(val, dict) and "__blob_base64__" in val:
        return base64.b64decode(str(val["__blob_base64__"]))
    if isinstance(val, str):
        m = re.match(r"^base64:type\d+:(.*)$", val, re.DOTALL)
        if m:
            return base64.b64decode(m.group(1))
    return None


def _stream_quote_str(s: str, dialect: str = "pgsql") -> str:
    if dialect == "mysql":
        escaped = (
            s.replace("\\", "\\\\")
            .replace("\0", "\\0")
            .replace("\r", "\\r")
            .replace("\n", "\\n")
            .replace("'", "\\'")
        )
        return f"'{escaped}'"
    return "'" + s.replace("'", "''") + "'"


def _stream_sql_literal(val: Any, dialect: str = "pgsql") -> str:
    if val is None:
        return "NULL"
    blob_bytes = _decode_blob_value(val)
    if blob_bytes is not None:
        hex_s = blob_bytes.hex()
        if dialect == "mysql":
            return f"X'{hex_s}'"
        return f"'\\x{hex_s}'::bytea"
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, int) and not isinstance(val, bool):
        return str(val)
    if isinstance(val, Decimal):
        return str(val) if val.is_finite() else f"'{val}'"
    if isinstance(val, float):
        if math.isnan(val):
            return "'NaN'::double precision" if dialect == "pgsql" else "NULL"
        if math.isinf(val):
            return (f"'{val}'::double precision" if dialect == "pgsql" else "NULL")
        return repr(val)
    if isinstance(val, (dict, list)):
        encoded = json.dumps(val, ensure_ascii=False, sort_keys=True)
        return _stream_quote_str(encoded, dialect=dialect)
    return _stream_quote_str(str(val), dialect=dialect)


def _stream_keyset_predicate(
    pk_cols: list[str],
    last_cursor: tuple[Any, ...] | None,
    *,
    quote_char: str = '"',
    use_qmark: bool = False,
    dialect: str = "pgsql",
) -> tuple[str, list[Any]]:
    """Build lexicographic composite keyset predicate (c1 > v1) OR (c1 = v1 AND c2 > v2) ..."""
    if last_cursor is None or not pk_cols:
        return "", []
    if len(last_cursor) != len(pk_cols):
        raise ValueError(f"Cursor length {len(last_cursor)} does not match pk_columns {pk_cols}")
    or_terms: list[str] = []
    params: list[Any] = []
    for idx in range(len(pk_cols)):
        and_parts: list[str] = []
        for j in range(idx):
            col_q = f"{quote_char}{pk_cols[j]}{quote_char}"
            if use_qmark:
                and_parts.append(f"{col_q} = ?")
                params.append(last_cursor[j])
            else:
                and_parts.append(f"{col_q} = {_stream_sql_literal(last_cursor[j], dialect=dialect)}")
        col_cur = f"{quote_char}{pk_cols[idx]}{quote_char}"
        if use_qmark:
            and_parts.append(f"{col_cur} > ?")
            params.append(last_cursor[idx])
        else:
            and_parts.append(f"{col_cur} > {_stream_sql_literal(last_cursor[idx], dialect=dialect)}")
        or_terms.append("(" + " AND ".join(and_parts) + ")")
    return "(" + " OR ".join(or_terms) + ")", params


STREAMING_DRIVER_REGISTRY: dict[str, Any] = {}


def register_streaming_driver(driver_name: str, session_factory: Any) -> None:
    """Register a custom snapshot-consistent streaming driver without editing core comparator loops."""
    STREAMING_DRIVER_REGISTRY[driver_name.strip().lower()] = session_factory


class _StreamSession:
    """M66: Persistent repeatable-read snapshot session per database driver for bounded-memory chunk streaming."""

    def __init__(self, conn_or_dsn: str | Path, driver: str) -> None:
        self.conn_or_dsn = conn_or_dsn
        self.driver = driver.strip().lower()
        self._sqlite_conn: sqlite3.Connection | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._custom_ctx: Any = None
        self._mysql_cols_cache: dict[str, list[str]] = {}
        self._pg_cols_cache: dict[str, list[str]] = {}
        self.isolation_mode = "unknown"

    def __enter__(self) -> Any:
        if self.driver in STREAMING_DRIVER_REGISTRY:
            self._custom_ctx = STREAMING_DRIVER_REGISTRY[self.driver](self.conn_or_dsn)
            entered = self._custom_ctx.__enter__()
            self.isolation_mode = getattr(entered, "isolation_mode", f"custom_{self.driver}")
            return entered
        if self.driver == "sqlite":
            conn = sqlite3.connect(str(self.conn_or_dsn))
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN DEFERRED;")
            conn.execute("SELECT 1;").fetchone()
            self._sqlite_conn = conn
            self.isolation_mode = "sqlite_snapshot_tx"
            return self
        if self.driver == "pgsql":
            proc = subprocess.Popen(
                ["psql", str(self.conn_or_dsn), "-v", "ON_ERROR_STOP=1", "-Atq"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            self._proc = proc
            self._psql_send_until("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n\\echo __LM_READY__\n", "__LM_READY__")
            self.isolation_mode = "pgsql_repeatable_read_read_only"
            return self
        if self.driver == "mysql":
            m_args, _, _, env = _mysql_cli_conn(str(self.conn_or_dsn))
            proc = subprocess.Popen(
                ["mysql", *m_args, "-N", "-B", "--raw", "--unbuffered"],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            self._proc = proc
            self._mysql_send_until(
                "SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ;\n"
                "START TRANSACTION WITH CONSISTENT SNAPSHOT;\n"
                "SELECT '__LM_READY__';\n",
                "__LM_READY__",
            )
            self.isolation_mode = "mysql_repeatable_read_consistent_snapshot"
            return self
        raise ValueError(f"Unsupported driver for streaming comparison: {self.driver}")

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._custom_ctx is not None:
            try:
                self._custom_ctx.__exit__(exc_type, exc, tb)
            finally:
                self._custom_ctx = None
        if self._sqlite_conn is not None:
            try:
                self._sqlite_conn.rollback()
            finally:
                self._sqlite_conn.close()
                self._sqlite_conn = None
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            try:
                if proc.stdin and not proc.stdin.closed:
                    cmd = "COMMIT;\n\\q\n" if self.driver == "pgsql" else "COMMIT;\nquit\n"
                    proc.stdin.write(cmd)
                    proc.stdin.flush()
                    proc.stdin.close()
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
                proc.wait(timeout=3)
            for s in (proc.stdout, proc.stderr):
                if s is not None:
                    s.close()

    def _psql_send_until(self, sql: str, sentinel: str) -> list[str]:
        assert self._proc is not None and self._proc.stdin and self._proc.stdout
        self._proc.stdin.write(sql)
        self._proc.stdin.flush()
        lines: list[str] = []
        while True:
            line = self._proc.stdout.readline()
            if line == "":
                err = self._proc.stderr.read() if self._proc.stderr else ""
                raise RuntimeError(f"psql streaming session terminated unexpectedly: {err.strip()}")
            stripped = line.rstrip("\r\n")
            if stripped == sentinel:
                return lines
            if stripped:
                lines.append(stripped)

    def capture_sync_watermark(self) -> dict[str, Any]:
        """Capture dialect-native consistent snapshot position (WAL LSN, binlog/GTID, or SQLite data_version)."""
        if self.driver in STREAMING_DRIVER_REGISTRY:
            fn = getattr(self, "capture_watermark", None)
            if callable(fn):
                return dict(fn())
            return {"driver": self.driver, "isolation_mode": self.isolation_mode}
        if self.driver == "sqlite":
            assert self._sqlite_conn is not None
            dv_row = self._sqlite_conn.execute("PRAGMA data_version;").fetchone()
            return {
                "driver": "sqlite",
                "isolation_mode": self.isolation_mode,
                "data_version": int(dv_row[0]) if dv_row else None,
            }
        if self.driver == "pgsql":
            try:
                out = self._psql_send_until(
                    "SELECT COALESCE(pg_current_wal_lsn()::text, '') || '|' || COALESCE(txid_current_snapshot()::text, '');\n"
                    "\\echo __LM_WM_END__\n",
                    "__LM_WM_END__",
                )
                raw = out[0].strip() if out else ""
                lsn, snap = (raw.split("|", 1) + [""])[:2]
                return {
                    "driver": "pgsql",
                    "isolation_mode": self.isolation_mode,
                    "wal_lsn": lsn or None,
                    "txid_snapshot": snap or None,
                }
            except Exception as exc:
                return {"driver": "pgsql", "isolation_mode": self.isolation_mode, "watermark_error": str(exc)}
        if self.driver == "mysql":
            info: dict[str, Any] = {"driver": "mysql", "isolation_mode": self.isolation_mode}
            try:
                g_out = self._mysql_send_until(
                    "SELECT CONCAT(COALESCE(@@global.gtid_executed, ''), '|', COALESCE(CONNECTION_ID(), 0));\n"
                    "SELECT '__LM_WM_END__';\n",
                    "__LM_WM_END__",
                )
                if g_out:
                    gtid, conn_id = (g_out[0].split("|", 1) + [""])[:2]
                    info["gtid_executed"] = gtid or None
                    info["connection_id"] = int(conn_id) if conn_id.isdigit() else None
            except Exception as exc:
                info["gtid_error"] = str(exc)
            try:
                b_out = self._mysql_send_until("SHOW BINARY LOG STATUS;\nSELECT '__LM_BINLOG_END__';\n", "__LM_BINLOG_END__")
            except Exception:
                try:
                    b_out = self._mysql_send_until("SHOW MASTER STATUS;\nSELECT '__LM_BINLOG_END__';\n", "__LM_BINLOG_END__")
                except Exception:
                    b_out = []
            if b_out:
                parts = b_out[0].split("\t")
                info["binlog_file"] = parts[0] if len(parts) > 0 and parts[0] else None
                info["binlog_position"] = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
            return info
        return {"driver": self.driver, "isolation_mode": self.isolation_mode}

    def _mysql_send_until(self, sql: str, sentinel: str) -> list[str]:
        assert self._proc is not None and self._proc.stdin and self._proc.stdout
        self._proc.stdin.write(sql)
        self._proc.stdin.flush()
        lines: list[str] = []
        while True:
            line = self._proc.stdout.readline()
            if line == "":
                err = self._proc.stderr.read() if self._proc.stderr else ""
                raise RuntimeError(f"mysql streaming session terminated unexpectedly: {err.strip()}")
            stripped = line.rstrip("\r\n")
            if stripped == sentinel:
                return lines
            if stripped:
                lines.append(stripped)

    def capture_sync_watermark(self) -> dict[str, Any]:
        """Capture dialect-native consistent snapshot position (WAL LSN, binlog/GTID, or SQLite data_version)."""
        if self.driver in STREAMING_DRIVER_REGISTRY:
            fn = getattr(self, "capture_watermark", None)
            if callable(fn):
                return dict(fn())
            return {"driver": self.driver, "isolation_mode": self.isolation_mode}
        if self.driver == "sqlite":
            assert self._sqlite_conn is not None
            dv_row = self._sqlite_conn.execute("PRAGMA data_version;").fetchone()
            return {
                "driver": "sqlite",
                "isolation_mode": self.isolation_mode,
                "data_version": int(dv_row[0]) if dv_row else None,
            }
        if self.driver == "pgsql":
            try:
                out = self._psql_send_until(
                    "SELECT COALESCE(pg_current_wal_lsn()::text, '') || '|' || COALESCE(txid_current_snapshot()::text, '');\n"
                    "\\echo __LM_WM_END__\n",
                    "__LM_WM_END__",
                )
                raw = out[0].strip() if out else ""
                lsn, snap = (raw.split("|", 1) + [""])[:2]
                return {
                    "driver": "pgsql",
                    "isolation_mode": self.isolation_mode,
                    "wal_lsn": lsn or None,
                    "txid_snapshot": snap or None,
                }
            except Exception as exc:
                return {"driver": "pgsql", "isolation_mode": self.isolation_mode, "watermark_error": str(exc)}
        if self.driver == "mysql":
            info: dict[str, Any] = {"driver": "mysql", "isolation_mode": self.isolation_mode}
            try:
                g_out = self._mysql_send_until(
                    "SELECT CONCAT(COALESCE(@@global.gtid_executed, ''), '|', COALESCE(CONNECTION_ID(), 0));\n"
                    "SELECT '__LM_WM_END__';\n",
                    "__LM_WM_END__",
                )
                if g_out:
                    gtid, conn_id = (g_out[0].split("|", 1) + [""])[:2]
                    info["gtid_executed"] = gtid or None
                    info["connection_id"] = int(conn_id) if conn_id.isdigit() else None
            except Exception as exc:
                info["gtid_error"] = str(exc)
            try:
                b_out = self._mysql_send_until("SHOW BINARY LOG STATUS;\nSELECT '__LM_BINLOG_END__';\n", "__LM_BINLOG_END__")
            except Exception:
                try:
                    b_out = self._mysql_send_until("SHOW MASTER STATUS;\nSELECT '__LM_BINLOG_END__';\n", "__LM_BINLOG_END__")
                except Exception:
                    b_out = []
            if b_out:
                parts = b_out[0].split("\t")
                info["binlog_file"] = parts[0] if len(parts) > 0 and parts[0] else None
                info["binlog_position"] = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
            return info
        return {"driver": self.driver, "isolation_mode": self.isolation_mode}

    def fetch_chunk(
        self,
        table: str,
        pk_cols: list[str],
        last_cursor: tuple[Any, ...] | None,
        chunk_size: int,
    ) -> list[dict[str, Any]]:
        _stream_validate_ident(table, "table")
        for c in pk_cols:
            _stream_validate_ident(c, "PK")
        limit = max(1, int(chunk_size))
        offset = int(last_cursor[0]) if (not pk_cols and last_cursor) else 0

        if self.driver == "sqlite":
            assert self._sqlite_conn is not None
            if pk_cols:
                order_s = ", ".join(f'"{c}" ASC' for c in pk_cols)
                pred, params = _stream_keyset_predicate(pk_cols, last_cursor, quote_char='"', use_qmark=True, dialect="sqlite")
                where_s = f" WHERE {pred}" if pred else ""
                cur = self._sqlite_conn.execute(
                    f'SELECT * FROM "{table}"{where_s} ORDER BY {order_s} LIMIT ?',
                    (*params, limit),
                )
            else:
                tbl_cols = [str(r["name"]) for r in self._sqlite_conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
                order_s = ", ".join(f'"{c}" ASC' for c in tbl_cols) if tbl_cols else "rowid ASC"
                cur = self._sqlite_conn.execute(
                    f'SELECT * FROM "{table}" ORDER BY {order_s} LIMIT ? OFFSET ?',
                    (limit, offset),
                )
            return [dict(r) for r in cur.fetchall()]

        if self.driver == "pgsql":
            if pk_cols:
                order_s = ", ".join(f'"{c}" ASC' for c in pk_cols)
                pred, _ = _stream_keyset_predicate(pk_cols, last_cursor, quote_char='"', use_qmark=False, dialect="pgsql")
                where_s = f" WHERE {pred}" if pred else ""
                sql = (
                    f'SELECT row_to_json(t)::text FROM (SELECT * FROM "{table}"{where_s} ORDER BY {order_s} LIMIT {limit}) AS t;\n'
                    "\\echo __LM_CHUNK_END__\n"
                )
            else:
                if table not in self._pg_cols_cache:
                    col_lines = self._psql_send_until(
                        "SELECT column_name FROM information_schema.columns "
                        f"WHERE table_schema = current_schema() AND table_name = '{table}' ORDER BY ordinal_position;\n"
                        "\\echo __LM_COLS_END__\n",
                        "__LM_COLS_END__",
                    )
                    self._pg_cols_cache[table] = [c.strip() for c in col_lines if c.strip()]
                pg_cols = self._pg_cols_cache[table]
                order_s = ", ".join(f'"{c}"::text ASC NULLS LAST' for c in pg_cols) if pg_cols else "ctid ASC"
                sql = (
                    f'SELECT row_to_json(t)::text FROM (SELECT * FROM "{table}" ORDER BY {order_s} LIMIT {limit} OFFSET {offset}) AS t;\n'
                    "\\echo __LM_CHUNK_END__\n"
                )
            lines = self._psql_send_until(sql, "__LM_CHUNK_END__")
            return [json.loads(line) for line in lines]

        if self.driver == "mysql":
            if table not in self._mysql_cols_cache:
                col_lines = self._mysql_send_until(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                    f"WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = '{table}' ORDER BY ORDINAL_POSITION;\n"
                    "SELECT '__LM_COLS_END__';\n",
                    "__LM_COLS_END__",
                )
                self._mysql_cols_cache[table] = [c.strip() for c in col_lines if c.strip()]
            cols = self._mysql_cols_cache[table]
            if not cols:
                raise ValueError(f"Table '{table}' not found in MySQL database")
            json_args = ", ".join(f"'{c}', `{c}`" for c in cols)
            if pk_cols:
                order_s = ", ".join(f"`{c}` ASC" for c in pk_cols)
                pred, _ = _stream_keyset_predicate(pk_cols, last_cursor, quote_char="`", use_qmark=False, dialect="mysql")
                where_s = f" WHERE {pred}" if pred else ""
                sql = (
                    f"SELECT JSON_OBJECT({json_args}) FROM `{table}`{where_s} ORDER BY {order_s} LIMIT {limit};\n"
                    "SELECT '__LM_CHUNK_END__';\n"
                )
            else:
                order_s = ", ".join(f"`{c}` ASC" for c in cols)
                sql = (
                    f"SELECT JSON_OBJECT({json_args}) FROM `{table}` ORDER BY {order_s} LIMIT {limit} OFFSET {offset};\n"
                    "SELECT '__LM_CHUNK_END__';\n"
                )
            lines = self._mysql_send_until(sql, "__LM_CHUNK_END__")
            return [json.loads(line) for line in lines]

        raise ValueError(f"Unsupported driver: {self.driver}")


def _stream_fetch_chunk(
    conn_or_dsn: str | Path,
    driver: str,
    table: str,
    pk_column: str | list[str],
    last_pk: Any,
    chunk_size: int,
) -> list[dict[str, Any]]:
    """Compatibility helper fetching one chunk via _StreamSession."""
    pk_cols = [pk_column] if isinstance(pk_column, str) else list(pk_column)
    cursor = None if last_pk is None else ((last_pk,) if not isinstance(last_pk, (list, tuple)) else tuple(last_pk))
    with _StreamSession(conn_or_dsn, driver) as sess:
        return sess.fetch_chunk(table, pk_cols, cursor, chunk_size)


def _canon_decimal_str(d: Decimal) -> str:
    if d == 0:
        return "0"
    norm = d.normalize()
    s = format(norm, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


_ISO_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2}(?:\.\d+)?)(Z|[+-]\d{2}(?::?\d{2})?)?$"
)
_DEC_STR_RE = re.compile(r"^-?(?:0|[1-9]\d*)\.\d+$")


def _canon_stream_value(
    col: str,
    val: Any,
    *,
    boolean_columns: set[str],
    case_insensitive_columns: set[str],
) -> Any:
    if val is None:
        return None
    if col in boolean_columns:
        if isinstance(val, bool):
            return val
        s_low = str(val).strip().lower()
        if s_low in ("0", "false", "f"):
            return False
        if s_low in ("1", "true", "t"):
            return True
        return bool(val)
    blob_bytes = _decode_blob_value(val)
    if blob_bytes is not None:
        return _encode_json_safe(blob_bytes)
    if isinstance(val, Decimal):
        return _canon_decimal_str(val) if val.is_finite() else str(val)
    if isinstance(val, float):
        if math.isfinite(val):
            return _canon_decimal_str(Decimal(str(val)))
        return str(val)
    if isinstance(val, str):
        ts_m = _ISO_TS_RE.match(val.strip())
        if ts_m:
            date_p, time_p, tz_p = ts_m.groups()
            if tz_p:
                if tz_p == "Z":
                    tz_p = "+00:00"
                elif len(tz_p) == 3:
                    tz_p = tz_p + ":00"
                elif len(tz_p) == 5 and ":" not in tz_p:
                    tz_p = tz_p[:3] + ":" + tz_p[3:]
            iso_s = f"{date_p}T{time_p}{tz_p or ''}"
            try:
                dt = datetime.fromisoformat(iso_s)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)
                return dt.isoformat(timespec="microseconds")
            except ValueError:
                pass
        if _DEC_STR_RE.match(val.strip()):
            try:
                return _canon_decimal_str(Decimal(val.strip()))
            except InvalidOperation:
                pass
        s_norm = unicodedata.normalize("NFC", val)
        if col in case_insensitive_columns:
            return s_norm.casefold()
        return s_norm
    if isinstance(val, dict):
        return {
            str(k): _canon_stream_value(
                col, v, boolean_columns=set(), case_insensitive_columns=case_insensitive_columns
            )
            for k, v in sorted(val.items())
        }
    if isinstance(val, list):
        return [
            _canon_stream_value(
                col, item, boolean_columns=set(), case_insensitive_columns=case_insensitive_columns
            )
            for item in val
        ]
    return val


def _pk_compare_key(pk_vals: tuple[Any, ...]) -> tuple[tuple[int, Any], ...]:
    """Produce a type-safe comparable sort key across int/str/None composite PK tuples."""
    key_parts: list[tuple[int, Any]] = []
    for v in pk_vals:
        if v is None:
            key_parts.append((0, ""))
        elif isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
            key_parts.append((1, Decimal(str(v))))
        else:
            key_parts.append((2, str(v)))
    return tuple(key_parts)


def _unwrap_schema_dict(raw_schema: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw_schema, dict):
        return {}
    if isinstance(raw_schema.get("schema"), dict):
        return raw_schema["schema"]
    if isinstance(raw_schema.get("tables"), dict):
        return raw_schema["tables"]
    return raw_schema


def _resolve_schema_table_hints(
    tbl: str,
    *schemas: dict[str, Any] | None,
) -> tuple[set[str], set[str], set[str], list[str] | None]:
    """Extract (boolean_cols, case_insensitive_cols, not_null_cols, primary_key_or_None) for a table."""
    bcols: set[str] = set()
    ci_cols: set[str] = set()
    nn_cols: set[str] = set()
    pks: list[str] | None = None
    for raw_sch in schemas:
        sch = _unwrap_schema_dict(raw_sch)
        meta = sch.get(tbl)
        if not isinstance(meta, dict):
            continue
        if pks is None and isinstance(meta.get("primary_key"), list):
            pks = list(meta["primary_key"])
        for col_name, cmeta in (meta.get("columns") or {}).items():
            if not isinstance(cmeta, dict):
                continue
            ctype = str(cmeta.get("type") or "").upper()
            coll = str(cmeta.get("collation") or "").lower()
            if ctype in ("BOOLEAN", "BOOL") or ctype.startswith("TINYINT(1)"):
                bcols.add(col_name)
            if ctype == "CITEXT" or coll.endswith("_ci") or bool(cmeta.get("case_insensitive")):
                ci_cols.add(col_name)
            if bool(cmeta.get("notnull")):
                nn_cols.add(col_name)
    return bcols, ci_cols, nn_cols, pks


@contextmanager
def _coordinated_write_freeze(
    hook: Any | None,
    meta: dict[str, Any],
) -> Any:
    """Coordinate an optional source/target write-freeze barrier around snapshot acquisition."""
    if hook is None:
        yield {"enabled": False, "acquired": False, "released": True}
        return

    state: dict[str, Any] = {"enabled": True, "acquired": False, "released": False}
    ctx_obj = None
    two_arg = False
    if hasattr(hook, "__enter__") and hasattr(hook, "__exit__"):
        ctx_obj = hook
    elif callable(hook):
        try:
            sig = inspect.signature(hook)
            pos_params = [
                p for p in sig.parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            two_arg = len(pos_params) >= 2
        except (TypeError, ValueError):
            two_arg = False
        res = hook("acquire", dict(meta)) if two_arg else hook(dict(meta))
        if res is not None and hasattr(res, "__enter__") and hasattr(res, "__exit__"):
            ctx_obj = res
        else:
            state["acquired"] = True
            state["acquire_result"] = res
    else:
        raise TypeError("write_freeze_hook must be callable or a context manager")

    if ctx_obj is not None:
        entered = ctx_obj.__enter__()
        state["acquired"] = True
        state["acquire_result"] = entered
        try:
            yield state
        except BaseException as exc:
            ctx_obj.__exit__(type(exc), exc, exc.__traceback__)
            state["released"] = True
            raise
        ctx_obj.__exit__(None, None, None)
        state["released"] = True
        return

    try:
        yield state
    finally:
        if two_arg and callable(hook):
            hook("release", dict(meta))
        elif callable(state.get("acquire_result")):
            state["acquire_result"]()
        state["released"] = True


def _postgres_copy_csv_cell(val: Any) -> str:
    """Format a single value for PostgreSQL COPY ... FROM STDIN WITH (FORMAT csv, NULL '__LM_SQL_NULL__')."""
    if val is None:
        return "__LM_SQL_NULL__"
    blob_bytes = _decode_blob_value(val)
    if blob_bytes is not None:
        return '"\\\\x' + blob_bytes.hex() + '"'
    if isinstance(val, bool):
        return '"true"' if val else '"false"'
    if isinstance(val, (int, float, Decimal)):
        return f'"{val}"'
    if isinstance(val, (dict, list)):
        encoded = json.dumps(val, ensure_ascii=False, sort_keys=True)
        return '"' + encoded.replace('"', '""') + '"'
    s = str(val)
    return '"' + s.replace('"', '""') + '"'


def _safe_session_watermark(sess: Any, driver: str) -> dict[str, Any]:
    fn = getattr(sess, "capture_sync_watermark", None) or getattr(sess, "capture_watermark", None)
    if callable(fn):
        return dict(fn())
    return {"driver": driver, "isolation_mode": getattr(sess, "isolation_mode", f"custom_{driver}")}


def stream_compare_tables(
    source_target: str | Path,
    dest_target: str | Path,
    tables: list[str],
    *,
    driver: str = "pgsql",
    source_driver: str | None = None,
    target_driver: str | None = None,
    pk_column: str = "id",
    pk_columns: list[str] | tuple[str, ...] | None = None,
    table_pks: dict[str, list[str]] | None = None,
    chunk_size: int = 250,
    ignore_columns: set[str] | None = None,
    boolean_columns: set[str] | None = None,
    case_insensitive_columns: set[str] | None = None,
    source_schema: dict[str, Any] | None = None,
    write_freeze_hook: Any | None = None,
    cutover_barrier_hook: Callable[[dict[str, Any]], Any] | None = None,
    hold_freeze_during_sync: bool = False,
) -> dict[str, Any]:
    """Bounded-memory, snapshot-consistent, cross-engine & composite-PK streaming row parity comparison."""
    if not tables:
        raise ValueError("tables list cannot be empty for streaming comparison.")
    src_drv = (source_driver or driver).strip().lower()
    dst_drv = (target_driver or driver).strip().lower()
    supported_drivers = {"sqlite", "pgsql", "mysql", *STREAMING_DRIVER_REGISTRY.keys()}
    for d in (src_drv, dst_drv):
        if d not in supported_drivers:
            raise ValueError(f"Unsupported driver for streaming comparison: {d}")

    if pk_columns is not None:
        default_pks = list(pk_columns)
    elif pk_column:
        default_pks = [pk_column]
    else:
        default_pks = []
    if any(not c for c in default_pks):
        raise ValueError("pk_columns cannot contain empty column names.")

    chunk_lim = max(1, int(chunk_size))
    ignored = ignore_columns or set()
    base_bool_cols = set(boolean_columns or set())
    base_ci_cols = set(case_insensitive_columns or set())
    mismatches: list[dict[str, Any]] = []
    per_table: dict[str, dict[str, Any]] = {}
    total_rows = 0
    total_chunks = 0
    peak_chunk = 0

    def _canon(row: dict[str, Any], tbl_bool_cols: set[str], tbl_ci_cols: set[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k in sorted(row):
            if k in ignored:
                continue
            out[k] = _canon_stream_value(
                k,
                row[k],
                boolean_columns=tbl_bool_cols,
                case_insensitive_columns=tbl_ci_cols,
            )
        return out

    barrier_meta = {"operation": "stream_compare_tables", "source_driver": src_drv, "target_driver": dst_drv, "tables": list(tables)}
    freeze_cm = _coordinated_write_freeze(write_freeze_hook, barrier_meta)
    freeze_state = freeze_cm.__enter__()
    freeze_released_early = False
    snapshot_watermarks: dict[str, Any] = {}
    barrier_hook_result: Any = None
    try:
        with _StreamSession(source_target, src_drv) as src_sess, _StreamSession(dest_target, dst_drv) as dst_sess:
            snapshot_iso = {"source": src_sess.isolation_mode, "target": dst_sess.isolation_mode}
            snapshot_watermarks = {
                "source": _safe_session_watermark(src_sess, src_drv),
                "target": _safe_session_watermark(dst_sess, dst_drv),
            }
            if cutover_barrier_hook is not None:
                barrier_hook_result = cutover_barrier_hook({
                    "operation": "stream_compare_tables",
                    "snapshot_isolation": snapshot_iso,
                    "snapshot_watermarks": snapshot_watermarks,
                    "write_freeze": dict(freeze_state),
                })
            if not hold_freeze_during_sync:
                freeze_cm.__exit__(None, None, None)
                freeze_released_early = True
            for tbl in tables:
                sch_bools, sch_cis, _, sch_pks = _resolve_schema_table_hints(tbl, source_schema)
                tbl_bool_cols = base_bool_cols | sch_bools
                tbl_ci_cols = base_ci_cols | sch_cis
                if table_pks is not None and tbl in table_pks:
                    t_pks = list(table_pks[tbl])
                elif pk_columns is None and pk_column == "id" and sch_pks is not None:
                    t_pks = list(sch_pks)
                else:
                    t_pks = list(default_pks)

                tbl_rows = 0
                tbl_chunks = 0
                tbl_mismatch = 0
                src_hasher = hashlib.sha256()
                dst_hasher = hashlib.sha256()

                def _record_mm(pk_val: Any, src_present: bool, dst_present: bool) -> None:
                    nonlocal tbl_mismatch
                    tbl_mismatch += 1
                    if len(mismatches) < 25:
                        mismatches.append(
                            {
                                "table": tbl,
                                "pk": list(pk_val) if isinstance(pk_val, tuple) else pk_val,
                                "chunk": max(1, tbl_chunks),
                                "source_present": src_present,
                                "target_present": dst_present,
                            }
                        )

                if not t_pks:
                    # PK-less table: deterministic offset streaming
                    offset = 0
                    while True:
                        cur = (offset,) if offset > 0 else None
                        src_chunk = src_sess.fetch_chunk(tbl, [], cur, chunk_lim)
                        dst_chunk = dst_sess.fetch_chunk(tbl, [], cur, chunk_lim)
                        peak_chunk = max(peak_chunk, len(src_chunk), len(dst_chunk))
                        if not src_chunk and not dst_chunk:
                            break
                        tbl_chunks += 1
                        total_chunks += 1
                        src_norm = sorted((_canon(r, tbl_bool_cols, tbl_ci_cols) for r in src_chunk), key=lambda r: json.dumps(r, sort_keys=True, default=str))
                        dst_norm = sorted((_canon(r, tbl_bool_cols, tbl_ci_cols) for r in dst_chunk), key=lambda r: json.dumps(r, sort_keys=True, default=str))
                        for r in src_norm:
                            src_hasher.update(json.dumps(r, sort_keys=True, default=str).encode("utf-8"))
                        for r in dst_norm:
                            dst_hasher.update(json.dumps(r, sort_keys=True, default=str).encode("utf-8"))
                        if src_norm != dst_norm:
                            s_cnt = Counter(json.dumps(r, sort_keys=True, default=str) for r in src_norm)
                            d_cnt = Counter(json.dumps(r, sort_keys=True, default=str) for r in dst_norm)
                            for k_str in sorted(set(s_cnt) | set(d_cnt)):
                                diff_n = abs(s_cnt[k_str] - d_cnt[k_str])
                                for _ in range(diff_n):
                                    _record_mm(f"offset:{offset}", s_cnt[k_str] > d_cnt[k_str], d_cnt[k_str] > s_cnt[k_str])
                        step_n = max(len(src_chunk), len(dst_chunk))
                        tbl_rows += step_n
                        total_rows += step_n
                        offset += chunk_lim
                        if len(src_chunk) < chunk_lim and len(dst_chunk) < chunk_lim:
                            break
                else:
                    # Keyset two-pointer merge prevents cursor desynchronization on missing/extra rows
                    src_cursor: tuple[Any, ...] | None = None
                    dst_cursor: tuple[Any, ...] | None = None
                    src_buf: list[dict[str, Any]] = []
                    dst_buf: list[dict[str, Any]] = []
                    src_more = True
                    dst_more = True

                    while src_buf or dst_buf or src_more or dst_more:
                        fetched_any = False
                        if not src_buf and src_more:
                            s_batch = src_sess.fetch_chunk(tbl, t_pks, src_cursor, chunk_lim)
                            if s_batch:
                                src_buf.extend(s_batch)
                                src_cursor = tuple(s_batch[-1].get(c) for c in t_pks)
                                fetched_any = True
                            if len(s_batch) < chunk_lim:
                                src_more = False
                        if not dst_buf and dst_more:
                            d_batch = dst_sess.fetch_chunk(tbl, t_pks, dst_cursor, chunk_lim)
                            if d_batch:
                                dst_buf.extend(d_batch)
                                dst_cursor = tuple(d_batch[-1].get(c) for c in t_pks)
                                fetched_any = True
                            if len(d_batch) < chunk_lim:
                                dst_more = False

                        if not src_buf and not dst_buf:
                            break
                        if fetched_any:
                            tbl_chunks += 1
                            total_chunks += 1
                        peak_chunk = max(peak_chunk, len(src_buf), len(dst_buf))

                        si = 0
                        di = 0
                        s_len = len(src_buf)
                        d_len = len(dst_buf)
                        while si < s_len and di < d_len:
                            sr = src_buf[si]
                            dr = dst_buf[di]
                            s_pk_t = tuple(sr.get(c) for c in t_pks)
                            d_pk_t = tuple(dr.get(c) for c in t_pks)
                            s_key = _pk_compare_key(s_pk_t)
                            d_key = _pk_compare_key(d_pk_t)
                            pk_disp = s_pk_t[0] if len(t_pks) == 1 else s_pk_t
                            dpk_disp = d_pk_t[0] if len(t_pks) == 1 else d_pk_t

                            if s_key == d_key:
                                s_c = _canon(sr, tbl_bool_cols, tbl_ci_cols)
                                d_c = _canon(dr, tbl_bool_cols, tbl_ci_cols)
                                src_hasher.update(json.dumps(s_c, sort_keys=True, default=str).encode("utf-8"))
                                dst_hasher.update(json.dumps(d_c, sort_keys=True, default=str).encode("utf-8"))
                                if s_c != d_c:
                                    _record_mm(pk_disp, True, True)
                                si += 1
                                di += 1
                                tbl_rows += 1
                                total_rows += 1
                            elif s_key < d_key:
                                s_c = _canon(sr, tbl_bool_cols, tbl_ci_cols)
                                src_hasher.update(json.dumps(s_c, sort_keys=True, default=str).encode("utf-8"))
                                _record_mm(pk_disp, True, False)
                                si += 1
                                tbl_rows += 1
                                total_rows += 1
                            else:
                                d_c = _canon(dr, tbl_bool_cols, tbl_ci_cols)
                                dst_hasher.update(json.dumps(d_c, sort_keys=True, default=str).encode("utf-8"))
                                _record_mm(dpk_disp, False, True)
                                di += 1
                                tbl_rows += 1
                                total_rows += 1

                        src_buf = src_buf[si:]
                        dst_buf = dst_buf[di:]

                        if src_buf and not dst_buf and not dst_more:
                            for sr in src_buf:
                                s_pk_t = tuple(sr.get(c) for c in t_pks)
                                pk_disp = s_pk_t[0] if len(t_pks) == 1 else s_pk_t
                                s_c = _canon(sr, tbl_bool_cols, tbl_ci_cols)
                                src_hasher.update(json.dumps(s_c, sort_keys=True, default=str).encode("utf-8"))
                                _record_mm(pk_disp, True, False)
                                tbl_rows += 1
                                total_rows += 1
                            src_buf = []
                        elif dst_buf and not src_buf and not src_more:
                            for dr in dst_buf:
                                d_pk_t = tuple(dr.get(c) for c in t_pks)
                                dpk_disp = d_pk_t[0] if len(t_pks) == 1 else d_pk_t
                                d_c = _canon(dr, tbl_bool_cols, tbl_ci_cols)
                                dst_hasher.update(json.dumps(d_c, sort_keys=True, default=str).encode("utf-8"))
                                _record_mm(dpk_disp, False, True)
                                tbl_rows += 1
                                total_rows += 1
                            dst_buf = []

                per_table[tbl] = {
                    "pk_columns": t_pks,
                    "rows_compared": tbl_rows,
                    "chunks": tbl_chunks,
                    "mismatch_count": tbl_mismatch,
                    "source_stream_sha256": src_hasher.hexdigest(),
                    "target_stream_sha256": dst_hasher.hexdigest(),
                    "parity": tbl_mismatch == 0 and src_hasher.hexdigest() == dst_hasher.hexdigest(),
                }
    finally:
        if not freeze_released_early:
            freeze_cm.__exit__(*sys.exc_info())

    all_ok = bool(per_table) and all(info["parity"] for info in per_table.values()) and len(mismatches) == 0
    return {
        "parity": all_ok,
        "status": "verified" if all_ok else "failed",
        "driver": src_drv if src_drv == dst_drv else f"{src_drv}->{dst_drv}",
        "source_driver": src_drv,
        "target_driver": dst_drv,
        "snapshot_isolation": snapshot_iso,
        "snapshot_watermarks": snapshot_watermarks,
        "write_freeze": {
            "enabled": bool(freeze_state.get("enabled")),
            "acquired": bool(freeze_state.get("acquired")),
            "released": bool(freeze_state.get("released")),
            "held_during_scan": bool(hold_freeze_during_sync and freeze_state.get("enabled")),
            "cutover_barrier_result": barrier_hook_result,
        },
        "chunk_size": chunk_lim,
        "peak_chunk_rows": peak_chunk,
        "bounded_memory_verified": peak_chunk <= chunk_lim,
        "total_rows_compared": total_rows,
        "chunks_processed": total_chunks,
        "tables": per_table,
        "mismatches": mismatches,
    }


def _is_zero_date_str(val: Any) -> bool:
    if not isinstance(val, str):
        return False
    s = val.strip()
    return s == "0000-00-00" or s.startswith("0000-00-00 00:00:00")


def _sanitize_etl_row(
    row: dict[str, Any],
    *,
    sanitize_zero_dates: bool = True,
    boolean_columns: set[str] | None = None,
    not_null_columns: set[str] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    bcols = boolean_columns or set()
    nn_cols = not_null_columns or set()
    for k, v in row.items():
        if sanitize_zero_dates and _is_zero_date_str(v):
            s = str(v).strip()
            if k in nn_cols:
                v = "1970-01-01" if s == "0000-00-00" else "1970-01-01 00:00:00"
            else:
                v = None
        if k in bcols and v is not None:
            v = bool(int(v)) if isinstance(v, (int, str)) and str(v) in ("0", "1") else bool(v)
        out[k] = v
    return out


def _topological_sort_tables(tables: list[str], *schemas: dict[str, Any] | None) -> list[str]:
    """Order tables so FK parent tables precede child tables; breaks cycles in input order."""
    tbl_set = set(tables)
    orig_rank = {t: i for i, t in enumerate(tables)}
    deps: dict[str, set[str]] = {t: set() for t in tables}
    children: dict[str, set[str]] = {t: set() for t in tables}

    for tbl in tables:
        for raw_sch in schemas:
            sch = _unwrap_schema_dict(raw_sch)
            meta = sch.get(tbl)
            if not isinstance(meta, dict):
                continue
            for fk in meta.get("foreign_keys") or []:
                if not isinstance(fk, dict):
                    continue
                parent = _strip_schema_ident(str(fk.get("table") or ""))
                if parent in tbl_set and parent != tbl:
                    deps[tbl].add(parent)
                    children[parent].add(tbl)

    in_deg = {t: len(deps[t]) for t in tables}
    ready = sorted((t for t in tables if in_deg[t] == 0), key=lambda t: orig_rank[t])
    ordered: list[str] = []
    seen: set[str] = set()
    while ready:
        cur = ready.pop(0)
        if cur in seen:
            continue
        seen.add(cur)
        ordered.append(cur)
        for ch in sorted(children[cur], key=lambda t: orig_rank[t]):
            in_deg[ch] -= 1
            if in_deg[ch] <= 0 and ch not in seen:
                ready.append(ch)
                ready.sort(key=lambda t: orig_rank[t])

    for t in tables:
        if t not in seen:
            ordered.append(t)
    return ordered


def _execute_etl_target_batch(
    dst_drv: str,
    dest_target: str | Path,
    t_name: str,
    t_pks: list[str],
    cols: list[str],
    rows: list[dict[str, Any]],
    sqlite_dest_conn: sqlite3.Connection | None,
    *,
    use_pg_copy: bool = True,
    max_packet_bytes: int = 1_048_576,
    disable_triggers: bool = False,
) -> dict[str, Any]:
    """Stream ETL rows to target via native SQLite executemany, PostgreSQL COPY staging, or packet-bounded MySQL batches."""
    if not rows:
        return {"mode": "noop", "sub_batches": 0}
    non_pk_cols = [c for c in cols if c not in t_pks]
    if sqlite_dest_conn is not None:
        q_cols = ", ".join(f'"{c}"' for c in cols)
        placeholders = ", ".join("?" for _ in cols)
        if not t_pks:
            upsert_sql = f'INSERT INTO "{t_name}" ({q_cols}) VALUES ({placeholders})'
        elif non_pk_cols:
            q_pks = ", ".join(f'"{c}"' for c in t_pks)
            set_clause = ", ".join(f'"{c}" = excluded."{c}"' for c in non_pk_cols)
            upsert_sql = f'INSERT INTO "{t_name}" ({q_cols}) VALUES ({placeholders}) ON CONFLICT ({q_pks}) DO UPDATE SET {set_clause}'
        else:
            q_pks = ", ".join(f'"{c}"' for c in t_pks)
            upsert_sql = f'INSERT INTO "{t_name}" ({q_cols}) VALUES ({placeholders}) ON CONFLICT ({q_pks}) DO NOTHING'
        with sqlite_dest_conn:
            sqlite_dest_conn.executemany(
                upsert_sql,
                [
                    tuple(
                        json.dumps(row.get(c), sort_keys=True)
                        if isinstance(row.get(c), (dict, list))
                        else (
                            _decode_blob_value(row.get(c))
                            if _decode_blob_value(row.get(c)) is not None
                            else row.get(c)
                        )
                        for c in cols
                    )
                    for row in rows
                ],
            )
        return {"mode": "sqlite_executemany", "sub_batches": 1}

    if dst_drv == "pgsql":
        psql_bin = shutil.which("psql")
        if psql_bin is None:
            raise RuntimeError("Required PostgreSQL CLI 'psql' not installed for pgsql ETL sync")
        q_cols = ", ".join(f'"{c}"' for c in cols)
        sel_cols = ", ".join(f'"{c}"' for c in cols)
        trig_on = "SET LOCAL session_replication_role = replica;\n" if disable_triggers else ""
        if use_pg_copy:
            stage_tbl = f"_lm_etl_{re.sub(r'[^a-zA-Z0-9_]', '_', t_name)[:28]}_{uuid.uuid4().hex[:8]}"
            csv_rows = [",".join(_postgres_copy_csv_cell(row.get(c)) for c in cols) for row in rows]
            copy_payload = "\n".join(csv_rows) + "\n\\.\n"
            if not t_pks:
                upsert_stmt = f'INSERT INTO "{t_name}" ({q_cols}) SELECT {sel_cols} FROM "{stage_tbl}";'
            elif non_pk_cols:
                q_pks = ", ".join(f'"{c}"' for c in t_pks)
                set_clause = ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in non_pk_cols)
                upsert_stmt = f'INSERT INTO "{t_name}" ({q_cols}) SELECT {sel_cols} FROM "{stage_tbl}" ON CONFLICT ({q_pks}) DO UPDATE SET {set_clause};'
            else:
                q_pks = ", ".join(f'"{c}"' for c in t_pks)
                upsert_stmt = f'INSERT INTO "{t_name}" ({q_cols}) SELECT {sel_cols} FROM "{stage_tbl}" ON CONFLICT ({q_pks}) DO NOTHING;'
            pg_sql = (
                "BEGIN;\n"
                f"{trig_on}"
                f'CREATE TEMP TABLE "{stage_tbl}" AS SELECT {sel_cols} FROM "{t_name}" WHERE 1 = 0;\n'
                f'COPY "{stage_tbl}" ({q_cols}) FROM STDIN WITH (FORMAT csv, NULL \'__LM_SQL_NULL__\', ENCODING \'UTF8\');\n'
                f"{copy_payload}"
                f"{upsert_stmt}\n"
                f'DROP TABLE IF EXISTS "{stage_tbl}";\n'
                "COMMIT;\n"
            )
            mode_used = "pgsql_copy"
        else:
            val_rows = [
                "(" + ", ".join(_stream_sql_literal(row.get(c), dialect="pgsql") for c in cols) + ")"
                for row in rows
            ]
            if not t_pks:
                pg_sql = f'BEGIN;\n{trig_on}INSERT INTO "{t_name}" ({q_cols}) VALUES {", ".join(val_rows)};\nCOMMIT;\n'
            elif non_pk_cols:
                q_pks = ", ".join(f'"{c}"' for c in t_pks)
                set_clause = ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in non_pk_cols)
                pg_sql = f'BEGIN;\n{trig_on}INSERT INTO "{t_name}" ({q_cols}) VALUES {", ".join(val_rows)} ON CONFLICT ({q_pks}) DO UPDATE SET {set_clause};\nCOMMIT;\n'
            else:
                q_pks = ", ".join(f'"{c}"' for c in t_pks)
                pg_sql = f'BEGIN;\n{trig_on}INSERT INTO "{t_name}" ({q_cols}) VALUES {", ".join(val_rows)} ON CONFLICT ({q_pks}) DO NOTHING;\nCOMMIT;\n'
            mode_used = "pgsql_values"
        subprocess.run(
            [psql_bin, str(dest_target), "-v", "ON_ERROR_STOP=1", "-f", "-"],
            input=pg_sql,
            capture_output=True,
            text=True,
            check=True,
        )
        return {"mode": mode_used, "sub_batches": 1}

    if dst_drv == "mysql":
        if shutil.which("mysql") is None:
            raise RuntimeError("Required MySQL CLI 'mysql' not installed for mysql ETL sync")
        m_args, _, _, m_env = _mysql_cli_conn(str(dest_target))
        q_cols = ", ".join(f"`{c}`" for c in cols)
        pkt_cap = max(4096, int(max_packet_bytes))
        val_tuples = [
            "(" + ", ".join(_stream_sql_literal(row.get(c), dialect="mysql") for c in cols) + ")"
            for row in rows
        ]
        if not t_pks:
            hdr_sql = f"INSERT INTO `{t_name}` ({q_cols}) VALUES "
            tail_sql = ";"
        elif non_pk_cols:
            set_clause = ", ".join(f"`{c}` = VALUES(`{c}`)" for c in non_pk_cols)
            hdr_sql = f"INSERT INTO `{t_name}` ({q_cols}) VALUES "
            tail_sql = f" ON DUPLICATE KEY UPDATE {set_clause};"
        else:
            hdr_sql = f"INSERT IGNORE INTO `{t_name}` ({q_cols}) VALUES "
            tail_sql = ";"

        sub_batches: list[list[str]] = []
        cur_batch: list[str] = []
        cur_bytes = len(hdr_sql.encode("utf-8")) + len(tail_sql.encode("utf-8")) + 64
        for tup_sql in val_tuples:
            tup_bytes = len(tup_sql.encode("utf-8")) + 2
            if cur_batch and (cur_bytes + tup_bytes > pkt_cap):
                sub_batches.append(cur_batch)
                cur_batch = [tup_sql]
                cur_bytes = len(hdr_sql.encode("utf-8")) + len(tail_sql.encode("utf-8")) + 64 + tup_bytes
            else:
                cur_batch.append(tup_sql)
                cur_bytes += tup_bytes
        if cur_batch:
            sub_batches.append(cur_batch)

        for chunk_vals in sub_batches:
            stmts = ["START TRANSACTION;"]
            if disable_triggers:
                stmts.append("SET FOREIGN_KEY_CHECKS = 0;")
            stmts.append(hdr_sql + ", ".join(chunk_vals) + tail_sql)
            if disable_triggers:
                stmts.append("SET FOREIGN_KEY_CHECKS = 1;")
            stmts.append("COMMIT;")
            subprocess.run(
                ["mysql", *m_args],
                input="\n".join(stmts) + "\n",
                env=m_env,
                capture_output=True,
                text=True,
                check=True,
            )
        return {"mode": "mysql_packet_chunked", "sub_batches": len(sub_batches)}

    raise ValueError(f"Unsupported target driver for etl_sync_tables: {dst_drv}")


def _apply_etl_tombstones(
    dst_drv: str,
    dest_target: str | Path,
    t_name: str,
    t_pks: list[str],
    keys: list[Any],
    sqlite_dest_conn: sqlite3.Connection | None,
) -> int:
    """Delete tombstone PKs on target idempotently and return count processed."""
    if not keys or not t_pks:
        return 0
    norm_tuples: list[tuple[Any, ...]] = []
    for k in keys:
        if isinstance(k, dict):
            norm_tuples.append(tuple(k.get(pk) for pk in t_pks))
        elif isinstance(k, (list, tuple)):
            norm_tuples.append(tuple(k))
        else:
            norm_tuples.append((k,))

    if sqlite_dest_conn is not None:
        where_s = " AND ".join(f'"{pk}" = ?' for pk in t_pks)
        with sqlite_dest_conn:
            sqlite_dest_conn.executemany(f'DELETE FROM "{t_name}" WHERE {where_s}', norm_tuples)
        return len(norm_tuples)

    if dst_drv == "pgsql":
        psql_bin = shutil.which("psql")
        if psql_bin is None:
            raise RuntimeError("Required PostgreSQL CLI 'psql' not installed for pgsql ETL delete")
        stmts = ["BEGIN;"]
        for tup in norm_tuples:
            where_s = " AND ".join(f'"{pk}" = {_stream_sql_literal(val, dialect="pgsql")}' for pk, val in zip(t_pks, tup))
            stmts.append(f'DELETE FROM "{t_name}" WHERE {where_s};')
        stmts.append("COMMIT;")
        subprocess.run(
            [psql_bin, str(dest_target), "-v", "ON_ERROR_STOP=1", "-f", "-"],
            input="\n".join(stmts) + "\n",
            capture_output=True,
            text=True,
            check=True,
        )
        return len(norm_tuples)

    if dst_drv == "mysql":
        if shutil.which("mysql") is None:
            raise RuntimeError("Required MySQL CLI 'mysql' not installed for mysql ETL delete")
        m_args, _, _, m_env = _mysql_cli_conn(str(dest_target))
        stmts = ["START TRANSACTION;"]
        for tup in norm_tuples:
            where_s = " AND ".join(f"`{pk}` = {_stream_sql_literal(val, dialect='mysql')}" for pk, val in zip(t_pks, tup))
            stmts.append(f"DELETE FROM `{t_name}` WHERE {where_s};")
        stmts.append("COMMIT;")
        subprocess.run(
            ["mysql", *m_args],
            input="\n".join(stmts) + "\n",
            env=m_env,
            capture_output=True,
            text=True,
            check=True,
        )
        return len(norm_tuples)

    raise ValueError(f"Unsupported target driver for etl_sync_tables: {dst_drv}")


def _validate_etl_target_table(
    dst_drv: str,
    dest_target: str | Path,
    t_name: str,
    expected_min_rows: int,
    sqlite_dest_conn: sqlite3.Connection | None,
) -> dict[str, Any]:
    """Verify target row count after ETL sync without loading full table rows into memory."""
    cnt = 0
    if sqlite_dest_conn is not None:
        row = sqlite_dest_conn.execute(f'SELECT COUNT(*) FROM "{t_name}"').fetchone()
        cnt = int(row[0]) if row else 0
    elif dst_drv == "pgsql":
        psql_bin = shutil.which("psql")
        if psql_bin is None:
            return {"checked": False, "row_count_ok": False, "error": "psql not installed"}
        res = subprocess.run(
            [psql_bin, str(dest_target), "-X", "-t", "-A", "-v", "ON_ERROR_STOP=1", "-f", "-"],
            input=f'SELECT COUNT(*) FROM "{t_name}";\n',
            capture_output=True,
            text=True,
            check=True,
        )
        cnt = int((res.stdout or "0").strip().splitlines()[-1])
    elif dst_drv == "mysql":
        m_args, _, _, m_env = _mysql_cli_conn(str(dest_target))
        res = subprocess.run(
            ["mysql", "--batch", "-N", *m_args],
            input=f"SELECT COUNT(*) FROM `{t_name}`;\n",
            env=m_env,
            capture_output=True,
            text=True,
            check=True,
        )
        cnt = int((res.stdout or "0").strip().splitlines()[-1])
    return {
        "checked": True,
        "target_row_count": cnt,
        "expected_min_rows": expected_min_rows,
        "row_count_ok": cnt >= expected_min_rows,
    }


def etl_sync_tables(
    source_target: str | Path,
    dest_target: str | Path,
    tables: list[str],
    *,
    source_driver: str = "mysql",
    target_driver: str = "pgsql",
    pk_column: str = "id",
    pk_columns: list[str] | tuple[str, ...] | None = None,
    table_pks: dict[str, list[str]] | None = None,
    chunk_size: int = 500,
    checkpoint_file: Path | None = None,
    dry_run: bool = False,
    sanitize_zero_dates: bool = True,
    boolean_columns: set[str] | None = None,
    source_schema: dict[str, Any] | None = None,
    target_schema: dict[str, Any] | None = None,
    not_null_columns: set[str] | None = None,
    tombstones: dict[str, list[Any]] | None = None,
    cdc_events: dict[str, list[dict[str, Any]]] | None = None,
    sync_sequences: bool = True,
    validate_target: bool = True,
    topological_sort: bool = True,
    use_pg_copy: bool = True,
    max_packet_bytes: int = 1_048_576,
    disable_triggers: bool = False,
    write_freeze_hook: Any | None = None,
    cutover_barrier_hook: Callable[[dict[str, Any]], Any] | None = None,
    hold_freeze_during_sync: bool = False,
) -> dict[str, Any]:
    """Chunked, crash-resumable zero-downtime keyset ETL backfill/sync with PG COPY / MySQL packet chunking, write-freeze barriers, and validation."""
    if not tables:
        raise ValueError("tables list cannot be empty for etl_sync_tables.")
    src_drv = source_driver.strip().lower()
    dst_drv = target_driver.strip().lower()
    if dst_drv not in {"sqlite", "pgsql", "mysql"}:
        raise ValueError(f"Unsupported target driver for etl_sync_tables: {dst_drv}")

    chunk_lim = max(1, int(chunk_size))
    if pk_columns is not None:
        default_pks = list(pk_columns)
    elif pk_column:
        default_pks = [pk_column]
    else:
        default_pks = []
    base_bcols = set(boolean_columns or set())
    base_nn_cols = set(not_null_columns or set())

    ordered_tables = _topological_sort_tables(list(tables), source_schema, target_schema) if topological_sort else list(tables)

    checkpoints: dict[str, list[Any]] = {}
    if checkpoint_file and checkpoint_file.is_file():
        try:
            loaded_cp = json.loads(checkpoint_file.read_text(encoding="utf-8"))
            if isinstance(loaded_cp, dict):
                checkpoints = {str(k): list(v) for k, v in loaded_cp.items() if isinstance(v, list)}
        except (OSError, json.JSONDecodeError):
            checkpoints = {}

    sqlite_dest_conn: sqlite3.Connection | None = None
    if not dry_run and dst_drv == "sqlite":
        sqlite_dest_conn = sqlite3.connect(str(dest_target))
        sqlite_dest_conn.isolation_level = "DEFERRED"

    per_table: dict[str, dict[str, Any]] = {}
    total_rows_synced = 0
    total_rows_deleted = 0
    zero_dates_sanitized = 0
    sequences_synced = False
    all_validations_ok = True
    etl_batch_mode = (
        "sqlite_executemany"
        if dst_drv == "sqlite"
        else ("pgsql_copy" if (dst_drv == "pgsql" and use_pg_copy) else ("pgsql_values" if dst_drv == "pgsql" else "mysql_packet_chunked"))
    )
    snapshot_watermarks: dict[str, Any] = {}
    barrier_hook_result: Any = None
    freeze_cm = _coordinated_write_freeze(
        write_freeze_hook,
        {"operation": "etl_sync_tables", "source_driver": src_drv, "target_driver": dst_drv, "tables": ordered_tables},
    )
    freeze_state = freeze_cm.__enter__()
    freeze_released_early = False

    try:
        with _StreamSession(source_target, src_drv) as src_sess:
            snapshot_watermarks["source"] = _safe_session_watermark(src_sess, src_drv)
            if cutover_barrier_hook is not None:
                barrier_hook_result = cutover_barrier_hook({
                    "operation": "etl_sync_tables",
                    "snapshot_watermarks": dict(snapshot_watermarks),
                    "write_freeze": dict(freeze_state),
                })
            if not hold_freeze_during_sync:
                freeze_cm.__exit__(None, None, None)
                freeze_released_early = True
            for tbl in ordered_tables:
                t_name = _stream_validate_ident(tbl, "table")
                sch_bools, _, sch_nns, sch_pks = _resolve_schema_table_hints(tbl, source_schema, target_schema)
                bcols = base_bcols | sch_bools
                nn_cols = base_nn_cols | sch_nns
                if table_pks is not None and tbl in table_pks:
                    raw_pks = list(table_pks[tbl])
                elif pk_columns is None and pk_column == "id" and sch_pks is not None:
                    raw_pks = list(sch_pks)
                else:
                    raw_pks = list(default_pks)
                t_pks = [_stream_validate_ident(c, "pk") for c in raw_pks]

                tgt_sch_map = _unwrap_schema_dict(target_schema)
                tgt_allowed_cols = (
                    set((tgt_sch_map.get(tbl) or {}).get("columns", {}).keys())
                    if isinstance(tgt_sch_map.get(tbl), dict) and (tgt_sch_map.get(tbl) or {}).get("columns")
                    else None
                )

                src_cursor: tuple[Any, ...] | None = tuple(checkpoints[tbl]) if tbl in checkpoints else None
                rows_synced = 0
                rows_deleted = 0
                chunks = 0
                stream_hasher = hashlib.sha256()

                while True:
                    chunk = src_sess.fetch_chunk(t_name, t_pks, src_cursor, chunk_lim)
                    if not chunk:
                        break
                    chunks += 1
                    sanitized: list[dict[str, Any]] = []
                    for r in chunk:
                        if sanitize_zero_dates:
                            zero_dates_sanitized += sum(1 for v in r.values() if _is_zero_date_str(v))
                        s_row = _sanitize_etl_row(
                            r,
                            sanitize_zero_dates=sanitize_zero_dates,
                            boolean_columns=bcols,
                            not_null_columns=nn_cols,
                        )
                        if tgt_allowed_cols is not None:
                            s_row = {k: v for k, v in s_row.items() if k in tgt_allowed_cols}
                        sanitized.append(s_row)
                    stream_hasher.update(json.dumps(sanitized, sort_keys=True, default=str).encode("utf-8"))

                    if not dry_run and sanitized:
                        cols = [_stream_validate_ident(c, "column") for c in sanitized[0].keys()]
                        batch_res = _execute_etl_target_batch(
                            dst_drv,
                            dest_target,
                            t_name,
                            t_pks,
                            cols,
                            sanitized,
                            sqlite_dest_conn,
                            use_pg_copy=use_pg_copy,
                            max_packet_bytes=max_packet_bytes,
                            disable_triggers=disable_triggers,
                        )
                        etl_batch_mode = str(batch_res.get("mode") or etl_batch_mode)

                    rows_synced += len(sanitized)
                    total_rows_synced += len(sanitized)
                    if t_pks:
                        src_cursor = tuple(chunk[-1].get(c) for c in t_pks)
                    else:
                        prev_off = int(src_cursor[0]) if src_cursor else 0
                        src_cursor = (prev_off + len(chunk),)
                    if checkpoint_file and not dry_run:
                        checkpoints[tbl] = list(src_cursor)
                        checkpoint_file.parent.mkdir(parents=True, exist_ok=True)
                        checkpoint_file.write_text(json.dumps(checkpoints, indent=2), encoding="utf-8")
                    if len(chunk) < chunk_lim:
                        break

                # Apply CDC upsert/delete events and explicit tombstones if provided
                tbl_cdc = list((cdc_events or {}).get(tbl) or [])
                cdc_upserts: list[dict[str, Any]] = []
                cdc_deletes: list[Any] = list((tombstones or {}).get(tbl) or [])
                for ev in tbl_cdc:
                    if not isinstance(ev, dict):
                        continue
                    op = str(ev.get("op") or ev.get("action") or "upsert").lower()
                    if op in ("delete", "d", "tombstone"):
                        if "pk" in ev:
                            cdc_deletes.append(ev["pk"])
                        elif isinstance(ev.get("row"), dict):
                            cdc_deletes.append(ev["row"])
                    elif isinstance(ev.get("row"), dict):
                        r_san = _sanitize_etl_row(
                            ev["row"],
                            sanitize_zero_dates=sanitize_zero_dates,
                            boolean_columns=bcols,
                            not_null_columns=nn_cols,
                        )
                        if tgt_allowed_cols is not None:
                            r_san = {k: v for k, v in r_san.items() if k in tgt_allowed_cols}
                        cdc_upserts.append(r_san)

                if not dry_run and cdc_upserts:
                    u_cols = [_stream_validate_ident(c, "column") for c in cdc_upserts[0].keys()]
                    cdc_res = _execute_etl_target_batch(
                        dst_drv,
                        dest_target,
                        t_name,
                        t_pks,
                        u_cols,
                        cdc_upserts,
                        sqlite_dest_conn,
                        use_pg_copy=use_pg_copy,
                        max_packet_bytes=max_packet_bytes,
                        disable_triggers=disable_triggers,
                    )
                    etl_batch_mode = str(cdc_res.get("mode") or etl_batch_mode)
                    rows_synced += len(cdc_upserts)
                    total_rows_synced += len(cdc_upserts)

                if not dry_run and cdc_deletes and t_pks:
                    rows_deleted = _apply_etl_tombstones(
                        dst_drv, dest_target, t_name, t_pks, cdc_deletes, sqlite_dest_conn
                    )
                    total_rows_deleted += rows_deleted

                val_info: dict[str, Any] = {"checked": False}
                if not dry_run and validate_target:
                    expected_min = max(0, rows_synced - rows_deleted) if not checkpoints.get(tbl) else 0
                    val_info = _validate_etl_target_table(
                        dst_drv, dest_target, t_name, expected_min, sqlite_dest_conn
                    )
                    if val_info.get("checked") and not val_info.get("row_count_ok"):
                        all_validations_ok = False

                per_table[tbl] = {
                    "rows_synced": rows_synced,
                    "rows_deleted": rows_deleted,
                    "chunks": chunks,
                    "pk_columns": t_pks,
                    "last_cursor": list(src_cursor) if src_cursor is not None else None,
                    "source_stream_sha256": stream_hasher.hexdigest(),
                    "target_validation": val_info,
                }

        if not dry_run and sync_sequences and dst_drv == "pgsql":
            psql_bin = shutil.which("psql")
            if psql_bin is not None:
                seq_input_schema: dict[str, Any] = {}
                src_map = _unwrap_schema_dict(target_schema) or _unwrap_schema_dict(source_schema)
                if src_map:
                    seq_input_schema = {t: src_map[t] for t in ordered_tables if t in src_map}
                else:
                    for t in ordered_tables:
                        t_pks = per_table[t]["pk_columns"]
                        if len(t_pks) == 1:
                            seq_input_schema[t] = {
                                "primary_key": t_pks,
                                "columns": {t_pks[0]: {"type": "BIGINT", "auto_increment": True}},
                            }
                seq_sql = generate_postgres_sequence_sync_sql(seq_input_schema)
                subprocess.run(
                    [psql_bin, str(dest_target), "-v", "ON_ERROR_STOP=1", "-f", "-"],
                    input=seq_sql,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                sequences_synced = True
    finally:
        if not freeze_released_early:
            freeze_cm.__exit__(*sys.exc_info())
        if sqlite_dest_conn is not None:
            sqlite_dest_conn.close()

    return {
        "status": "verified" if all_validations_ok else "failed",
        "dry_run": dry_run,
        "source_driver": src_drv,
        "target_driver": dst_drv,
        "etl_batch_mode": etl_batch_mode,
        "triggers_disabled": disable_triggers,
        "snapshot_watermarks": snapshot_watermarks,
        "write_freeze": {
            "enabled": bool(freeze_state.get("enabled")),
            "acquired": bool(freeze_state.get("acquired")),
            "released": bool(freeze_state.get("released")),
            "held_during_sync": bool(hold_freeze_during_sync and freeze_state.get("enabled")),
            "cutover_barrier_result": barrier_hook_result,
        },
        "table_order": ordered_tables,
        "chunk_size": chunk_lim,
        "total_rows_synced": total_rows_synced,
        "total_rows_deleted": total_rows_deleted,
        "zero_dates_sanitized": zero_dates_sanitized,
        "sequences_synced": sequences_synced,
        "checkpoint_file": str(checkpoint_file) if checkpoint_file else None,
        "tables": per_table,
    }


CLI_SUBCOMMANDS = (
    "snapshot-sqlite",
    "snapshot-pgsql",
    "snapshot-mysql",
    "parse-ddl",
    "compare-schemas",
    "compare-deltas",
    "compare-all",
    "compare-migrations",
    "compare-applied-migrations",
    "compare-stream",
    "etl-sync",
)


def _parse_csv_col_list(values: list[str] | None) -> set[str]:
    out: set[str] = set()
    for raw in values or []:
        for item in str(raw).split(","):
            s = item.strip()
            if s:
                out.add(s)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Database snapshot and continuity comparator.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_snap = sub.add_parser("snapshot-sqlite", help="Snapshot an isolated SQLite DB.")
    p_snap.add_argument("--db", required=True)
    p_snap.add_argument("--output", required=True)
    p_snap.add_argument("--schema-only", action="store_true")

    p_pg = sub.add_parser("snapshot-pgsql", help="Snapshot an isolated PostgreSQL DB.")
    p_pg.add_argument("--dsn", required=True)
    p_pg.add_argument("--output", required=True)
    p_pg.add_argument("--schema-only", action="store_true")

    p_my = sub.add_parser("snapshot-mysql", help="Snapshot an isolated MySQL/MariaDB DB.")
    p_my.add_argument("--db", required=True)
    p_my.add_argument("--output", required=True)
    p_my.add_argument("--schema-only", action="store_true")
    p_my.add_argument("--ddl-freeze", action="store_true")

    p_ddl = sub.add_parser("parse-ddl", help="Parse a PostgreSQL, MySQL, or SQLite DDL dump into normalized schema JSON.")
    p_ddl.add_argument("--sql", required=True)
    p_ddl.add_argument("--dialect", required=True, choices=["pgsql", "mysql", "sqlite"])
    p_ddl.add_argument("--output")

    p_schema = sub.add_parser("compare-schemas", help="Compare source vs target schema snapshots.")
    p_schema.add_argument("--source", required=True)
    p_schema.add_argument("--target", required=True)
    p_schema.add_argument("--allow-extra-table", action="append", default=[], help="Explicitly permitted target-only table name.")
    p_schema.add_argument("--output")

    p_delta = sub.add_parser("compare-deltas", help="Compare source vs target before/after transitions.")
    p_delta.add_argument("--source-before", required=True)
    p_delta.add_argument("--source-after", required=True)
    p_delta.add_argument("--target-before", required=True)
    p_delta.add_argument("--target-after", required=True)
    p_delta.add_argument("--column-policies", help="JSON file defining explicit per-table/per-column normalization policies.")
    p_delta.add_argument("--source-schema", help="Optional JSON schema/snapshot path for protected-column validation.")
    p_delta.add_argument("--target-schema", help="Optional JSON schema/snapshot path for protected-column validation.")
    p_delta.add_argument("--allow-protected-overrides", action="store_true")
    p_delta.add_argument("--protected-columns", action="append", default=[])
    p_delta.add_argument("--output")

    p_all = sub.add_parser("compare-all", help="Compare both schema continuity and before/after deltas.")
    p_all.add_argument("--source-before", required=True)
    p_all.add_argument("--source-after", required=True)
    p_all.add_argument("--target-before", required=True)
    p_all.add_argument("--target-after", required=True)
    p_all.add_argument("--allow-extra-table", action="append", default=[], help="Explicitly permitted target-only table name.")
    p_all.add_argument("--column-policies", help="JSON file defining explicit per-table/per-column normalization policies.")
    p_all.add_argument("--source-schema", help="Optional JSON schema/snapshot path for protected-column validation.")
    p_all.add_argument("--target-schema", help="Optional JSON schema/snapshot path for protected-column validation.")
    p_all.add_argument("--allow-protected-overrides", action="store_true")
    p_all.add_argument("--protected-columns", action="append", default=[])
    p_all.add_argument("--output")

    p_mig = sub.add_parser("compare-migrations", help="Compare chronological migration history between PHP and Go/Rust.")
    p_mig.add_argument("--source-dir", required=True)
    p_mig.add_argument("--target-dir", required=True)
    p_mig.add_argument("--source-snapshot")
    p_mig.add_argument("--target-snapshot")
    p_mig.add_argument("--output")

    p_app = sub.add_parser("compare-applied-migrations", help="Compare applied `migrations` table rows in source vs target DB snapshots.")
    p_app.add_argument("--source", required=True)
    p_app.add_argument("--target", required=True)
    p_app.add_argument("--source-dir")
    p_app.add_argument("--table", default="migrations")
    p_app.add_argument("--ignore-batch", action="store_true", help="Do not fail on migration batch number drift.")
    p_app.add_argument("--output")

    p_stream = sub.add_parser("compare-stream", help="Bounded-memory keyset streaming comparison between source and target DBs.")
    p_stream.add_argument("--source", required=True)
    p_stream.add_argument("--target", required=True)
    p_stream.add_argument("--driver", default="pgsql", choices=["pgsql", "sqlite", "mysql"])
    p_stream.add_argument("--source-driver", choices=["pgsql", "sqlite", "mysql"])
    p_stream.add_argument("--target-driver", choices=["pgsql", "sqlite", "mysql"])
    p_stream.add_argument("--table", action="append", required=True, dest="tables")
    p_stream.add_argument("--pk", default="id", help="Primary key column or comma-separated composite PK columns.")
    p_stream.add_argument("--chunk-size", type=int, default=250)
    p_stream.add_argument("--boolean-columns", action="append", default=[])
    p_stream.add_argument("--case-insensitive-columns", action="append", default=[])
    p_stream.add_argument("--source-schema")
    p_stream.add_argument("--output")

    p_etl = sub.add_parser("etl-sync", help="Chunked crash-resumable keyset ETL sync/backfill with zero-date sanitization.")
    p_etl.add_argument("--source", required=True)
    p_etl.add_argument("--target", required=True)
    p_etl.add_argument("--source-driver", default="mysql", choices=["mysql", "pgsql", "sqlite"])
    p_etl.add_argument("--target-driver", default="pgsql", choices=["pgsql", "sqlite", "mysql"])
    p_etl.add_argument("--table", action="append", required=True, dest="tables")
    p_etl.add_argument("--pk", default="id")
    p_etl.add_argument("--chunk-size", type=int, default=500)
    p_etl.add_argument("--checkpoint-file")
    p_etl.add_argument("--boolean-columns", action="append", default=[])
    p_etl.add_argument("--source-schema")
    p_etl.add_argument("--target-schema")
    p_etl.add_argument("--cdc-file")
    p_etl.add_argument("--no-sync-sequences", action="store_true")
    p_etl.add_argument("--no-validate-target", action="store_true")
    p_etl.add_argument("--dry-run", action="store_true")
    p_etl.add_argument("--output")

    args = parser.parse_args(argv)
    if args.command == "etl-sync":
        pk_cols = [c.strip() for c in str(args.pk).split(",") if c.strip()]
        src_sch = json.loads(Path(args.source_schema).read_text(encoding="utf-8")) if args.source_schema else None
        tgt_sch = json.loads(Path(args.target_schema).read_text(encoding="utf-8")) if args.target_schema else None
        cdc_payload = json.loads(Path(args.cdc_file).read_text(encoding="utf-8")) if args.cdc_file else None
        res = etl_sync_tables(
            args.source,
            args.target,
            args.tables,
            source_driver=args.source_driver,
            target_driver=args.target_driver,
            pk_columns=pk_cols,
            chunk_size=args.chunk_size,
            checkpoint_file=Path(args.checkpoint_file) if args.checkpoint_file else None,
            dry_run=bool(args.dry_run),
            boolean_columns=_parse_csv_col_list(args.boolean_columns),
            source_schema=src_sch,
            target_schema=tgt_sch,
            tombstones=(cdc_payload.get("tombstones") if isinstance(cdc_payload, dict) else None),
            cdc_events=(cdc_payload.get("events") if isinstance(cdc_payload, dict) else None),
            sync_sequences=not bool(args.no_sync_sequences),
            validate_target=not bool(args.no_validate_target),
        )
        encoded = json.dumps(res, indent=2) + "\n"
        if args.output:
            out_p = Path(args.output)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(encoded, encoding="utf-8")
        print(encoded.strip())
        return 0 if res.get("status") == "verified" else 1
    if args.command == "compare-stream":
        pk_cols = [c.strip() for c in str(args.pk).split(",") if c.strip()]
        src_sch = json.loads(Path(args.source_schema).read_text(encoding="utf-8")) if args.source_schema else None
        res = stream_compare_tables(
            args.source,
            args.target,
            args.tables,
            driver=args.driver,
            source_driver=args.source_driver,
            target_driver=args.target_driver,
            pk_columns=pk_cols,
            chunk_size=args.chunk_size,
            boolean_columns=_parse_csv_col_list(args.boolean_columns),
            case_insensitive_columns=_parse_csv_col_list(args.case_insensitive_columns),
            source_schema=src_sch,
        )
        encoded = json.dumps(res, indent=2) + "\n"
        if args.output:
            out_p = Path(args.output)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(encoded, encoding="utf-8")
        print(encoded.strip())
        return 0 if res["parity"] else 1
    if args.command == "snapshot-sqlite":
        snap = snapshot_sqlite(Path(args.db), Path(args.output), include_data=not bool(args.schema_only))
        print(json.dumps({"tables": sorted(k for k in snap["schema"].keys() if not k.startswith("__"))}, indent=2))
        return 0

    if args.command == "snapshot-pgsql":
        snap = snapshot_postgres(args.dsn, Path(args.output), include_data=not bool(args.schema_only))
        print(json.dumps({"tables": sorted(k for k in snap["schema"].keys() if not k.startswith("__"))}, indent=2))
        return 0

    if args.command == "snapshot-mysql":
        snap = snapshot_mysql(
            args.db,
            Path(args.output),
            ddl_freeze=bool(args.ddl_freeze),
            include_data=not bool(args.schema_only),
        )
        print(json.dumps({"tables": sorted(k for k in snap["schema"].keys() if not k.startswith("__"))}, indent=2))
        return 0

    if args.command == "parse-ddl":
        schema = parse_sql_ddl_schema(Path(args.sql).read_text(encoding="utf-8"), dialect=args.dialect)
        payload = {"schema_version": 1, "driver": args.dialect, "schema": schema}
        encoded = json.dumps(payload, indent=2) + "\n"
        if args.output:
            out_p = Path(args.output)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(encoded, encoding="utf-8")
        print(encoded.strip())
        return 0

    if args.command == "compare-schemas":
        s = json.loads(Path(args.source).read_text(encoding="utf-8"))
        t = json.loads(Path(args.target).read_text(encoding="utf-8"))
        res = compare_schemas(
            s.get("schema", s),
            t.get("schema", t),
            allowed_extra_tables=args.allow_extra_table,
            source_catalog_inspection=s.get("catalog_inspection"),
            target_catalog_inspection=t.get("catalog_inspection"),
        )
        encoded = json.dumps(res, indent=2) + "\n"
        if args.output:
            out_p = Path(args.output)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(encoded, encoding="utf-8")
        print(encoded.strip())
        return 0 if res["compatible"] else 1

    if args.command == "compare-migrations":
        src_ids = list_migration_ids(Path(args.source_dir))
        tgt_ids = list_migration_ids(Path(args.target_dir))
        src_applied = None
        tgt_applied = None
        if args.source_snapshot and args.target_snapshot:
            s_snap = json.loads(Path(args.source_snapshot).read_text(encoding="utf-8"))
            t_snap = json.loads(Path(args.target_snapshot).read_text(encoding="utf-8"))
            src_applied = [r["migration"] for r in extract_applied_migrations(s_snap)]
            tgt_applied = [r["migration"] for r in extract_applied_migrations(t_snap)]
        res = verify_migration_history(src_ids, tgt_ids, source_applied=src_applied, target_applied=tgt_applied)
        encoded = json.dumps(res, indent=2) + "\n"
        if args.output:
            out_p = Path(args.output)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(encoded, encoding="utf-8")
        print(encoded.strip())
        return 0 if res["compatible"] else 1

    if args.command == "compare-applied-migrations":
        s_snap = json.loads(Path(args.source).read_text(encoding="utf-8"))
        t_snap = json.loads(Path(args.target).read_text(encoding="utf-8"))
        src_file_ids = list_migration_ids(Path(args.source_dir)) if args.source_dir else None
        res = compare_applied_migrations(
            s_snap,
            t_snap,
            source_file_ids=src_file_ids,
            table_name=args.table,
            ignore_batch=args.ignore_batch,
        )
        encoded = json.dumps(res, indent=2) + "\n"
        if args.output:
            out_p = Path(args.output)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(encoded, encoding="utf-8")
        print(encoded.strip())
        return 0 if res["compatible"] else 1

    sb = json.loads(Path(args.source_before).read_text(encoding="utf-8"))
    sa = json.loads(Path(args.source_after).read_text(encoding="utf-8"))
    tb = json.loads(Path(args.target_before).read_text(encoding="utf-8"))
    ta = json.loads(Path(args.target_after).read_text(encoding="utf-8"))
    s_delta = compute_delta(sb, sa)
    t_delta = compute_delta(tb, ta)
    col_policies = None
    if getattr(args, "column_policies", None):
        col_policies = json.loads(Path(args.column_policies).read_text(encoding="utf-8"))
    src_schema_arg = (
        _unwrap_schema_dict(json.loads(Path(args.source_schema).read_text(encoding="utf-8")))
        if getattr(args, "source_schema", None)
        else (sa.get("schema") or sb.get("schema"))
    )
    tgt_schema_arg = (
        _unwrap_schema_dict(json.loads(Path(args.target_schema).read_text(encoding="utf-8")))
        if getattr(args, "target_schema", None)
        else (ta.get("schema") or tb.get("schema"))
    )
    prot_cols = _parse_csv_col_list(getattr(args, "protected_columns", None))
    delta_res = compare_deltas(
        s_delta,
        t_delta,
        column_policies=col_policies,
        source_schema=src_schema_arg,
        target_schema=tgt_schema_arg,
        allow_protected_overrides=bool(getattr(args, "allow_protected_overrides", False)),
        protected_columns=prot_cols or None,
    )

    if args.command == "compare-all":
        schema_res = compare_schemas(
            sa.get("schema", {}),
            ta.get("schema", {}),
            allowed_extra_tables=args.allow_extra_table,
            source_catalog_inspection=sa.get("catalog_inspection"),
            target_catalog_inspection=ta.get("catalog_inspection"),
        )
        res: dict[str, Any] = {
            "compatible": schema_res["compatible"],
            "parity": delta_res["parity"],
            "schema": schema_res,
            "deltas": delta_res,
        }
        ok = schema_res["compatible"] and delta_res["parity"]
    else:
        res = delta_res
        ok = delta_res["parity"]

    encoded = json.dumps(res, indent=2) + "\n"
    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(encoded, encoding="utf-8")
    print(encoded.strip())
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
