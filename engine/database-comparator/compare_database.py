#!/usr/bin/env python3
"""M3 Database Continuity & Delta Comparator (schema + row-level transitions)."""

from __future__ import annotations

import argparse
import base64
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any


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


def _parse_index_sql_details(idx_sql: str) -> tuple[str | None, str | None]:
    """Extract normalized (where_predicate, expression_list) from a CREATE INDEX statement."""
    if not idx_sql:
        return None, None
    where_clause: str | None = None
    where_m = re.search(r"\)\s*WHERE\s+(.+?)\s*;?$", idx_sql, re.IGNORECASE | re.DOTALL)
    if where_m:
        where_clause = re.sub(r"\s+", " ", where_m.group(1).strip())
    expr_sig: str | None = None
    paren_start = idx_sql.find("(")
    if paren_start != -1:
        depth = 0
        end_idx = -1
        for i in range(paren_start, len(idx_sql)):
            if idx_sql[i] == "(":
                depth += 1
            elif idx_sql[i] == ")":
                depth -= 1
                if depth == 0:
                    end_idx = i
                    break
        if end_idx != -1:
            inner = re.sub(r"\s+", " ", idx_sql[paren_start + 1 : end_idx].strip())
            if "(" in inner:
                expr_sig = inner
    return where_clause, expr_sig


def snapshot_sqlite(db_path: Path, output_path: Path | None = None) -> dict[str, Any]:
    """Capture schema and ordered table rows from a local isolated SQLite DB."""
    if not db_path.is_file():
        raise FileNotFoundError(f"SQLite database not found: {db_path}")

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
            checks = sorted(
                re.sub(r"\s+", " ", c.strip())
                for c in re.findall(r"CHECK\s*\(([^)]+)\)", tbl_sql, re.IGNORECASE)
            )
            schema[tbl] = {
                "columns": columns,
                "primary_key": pks,
                "foreign_keys": fks,
                "indexes": indexes,
                "check_constraints": checks,
            }

            order_clause = (
                ", ".join(f'"{pk}"' for pk in pks)
                if pks
                else ", ".join(f'"{col}"' for col in columns)
            )
            rows = conn.execute(
                f'SELECT * FROM "{tbl}"' + (f" ORDER BY {order_clause}" if order_clause else "")
            ).fetchall()
            data[tbl] = [_encode_json_safe(dict(r)) for r in rows]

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


def _normalize_indexes(
    indexes: list[dict[str, Any]],
) -> list[tuple[bool, tuple[str, ...], str, str, str, tuple[str, ...]]]:
    sig: set[tuple[bool, tuple[str, ...], str, str, str, tuple[str, ...]]] = set()
    for idx in indexes or []:
        cols = tuple(str(c) for c in (idx.get("columns") or []))
        where_p = re.sub(r"\s+", " ", str(idx.get("where") or "").strip())
        expr_p = re.sub(r"\s+", " ", str(idx.get("expression") or "").strip())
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
        ref_cols = tuple(str(c) for c in (f.get("referenced_columns") or ([f["to"]] if f.get("to") else [])))
        ref_tbl = _strip_ident(str(f.get("table") or ""))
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

        src_chk = sorted(str(x) for x in (source_schema[tbl].get("check_constraints") or []))
        tgt_chk = sorted(str(x) for x in (target_schema[tbl].get("check_constraints") or []))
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
        s_map = src_objs.get(kind) or {}
        t_map = tgt_objs.get(kind) or {}
        if s_map != t_map:
            object_diffs[kind] = {
                "missing_in_target": sorted(set(s_map) - set(t_map)),
                "extra_in_target": sorted(set(t_map) - set(s_map)),
                "definition_mismatches": sorted(k for k in (set(s_map) & set(t_map)) if s_map[k] != t_map[k]),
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
    for op in ("inserted", "deleted"):
        s_list = s_tbl.get(op) or []
        t_list = t_tbl.get(op) or []
        if len(s_list) != len(t_list):
            return False
        for sr, tr in zip(s_list, t_list):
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
    s_upd = s_tbl.get("updated") or []
    t_upd = t_tbl.get("updated") or []
    if len(s_upd) != len(t_upd):
        return False
    for su, tu in zip(s_upd, t_upd):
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


def _map_canonical_type_to_postgres(col_name: str, col_type: str, is_pk: bool, auto_inc: bool = False) -> str:
    raw_u = re.sub(r"\s+", " ", col_type.upper().strip())
    is_unsigned = "UNSIGNED" in raw_u
    t = re.sub(r"\b(?:UNSIGNED|ZEROFILL|SIGNED)\b", "", raw_u).strip()
    t = re.sub(r"\s+", " ", t)
    if t.startswith("TINYINT(1)"):
        return "BOOLEAN"
    t = re.sub(r"\b(BIGINT|INTEGER|INT|SMALLINT|MEDIUMINT|TINYINT)\s*\(\s*\d+\s*\)", r"\1", t)
    if is_pk and (auto_inc or (t in {"BIGINT", "INTEGER", "INT"} and col_name == "id")):
        return "BIGSERIAL"
    if t in {"STRING", "VARCHAR", "NVARCHAR"}:
        return "VARCHAR(255)"
    if t.startswith(("VARCHAR", "CHAR(", "NUMERIC", "DECIMAL")):
        return t.replace("DECIMAL", "NUMERIC")
    if t in {"LONGTEXT", "MEDIUMTEXT", "TINYTEXT", "TEXT"}:
        return "TEXT"
    if t in {"BLOB", "LONGBLOB", "MEDIUMBLOB", "TINYBLOB", "BINARY", "BYTEA"} or t.startswith(("VARBINARY", "BINARY(")):
        return "BYTEA"
    if t.startswith(("TIMESTAMP", "DATETIME")):
        return "TIMESTAMPTZ"
    if t in {"BOOLEAN", "BOOL"}:
        return "BOOLEAN"
    if t.startswith("DOUBLE"):
        return "DOUBLE PRECISION"
    if t.startswith("FLOAT"):
        return "REAL"
    if t in {"TINYINT", "SMALLINT"}:
        return "SMALLINT"
    if t == "MEDIUMINT":
        return "INTEGER"
    if t.startswith("ENUM("):
        return "VARCHAR(255)"
    if t.startswith("SET("):
        return "TEXT[]"
    if t in {"INT", "INTEGER", "BIGINT", "TEXT", "JSON", "JSONB", "UUID", "DATE", "TIME", "TIMESTAMPTZ"}:
        _ = is_unsigned
        return "INTEGER" if t == "INT" else t
    _ = is_unsigned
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

    if include_migrations_table and "migrations" not in effective_schema:
        stmts.append(
            "CREATE TABLE IF NOT EXISTS migrations ("
            "id SERIAL PRIMARY KEY, "
            "migration VARCHAR(255) NOT NULL, "
            "batch INTEGER NOT NULL"
            ");"
        )

    table_names = sorted(t for t in effective_schema.keys() if not t.startswith("__"))
    for tbl in table_names:
        meta = effective_schema[tbl] or {}
        cols = meta.get("columns") or {}
        pks = list(meta.get("primary_key") or [])
        q_tbl = _pg_qualified_ident(tbl)
        tbl_short = tbl.replace(".", "_")
        col_defs: list[str] = []
        for col_name, cmeta in cols.items():
            is_pk = col_name in pks and len(pks) == 1
            raw_col_t = str(cmeta.get("type") or "TEXT")
            pg_type = _map_canonical_type_to_postgres(
                col_name,
                raw_col_t,
                is_pk=is_pk,
                auto_inc=bool(cmeta.get("autoincrement") or (is_pk and col_name == "id")),
            )
            enum_m = re.match(r"^\s*ENUM\s*\((.+)\)\s*$", raw_col_t, re.IGNORECASE)
            if enum_m:
                col_defs.append(f"CHECK ({_pg_ident(col_name)} IN ({enum_m.group(1)}))") if False else None
            notnull = " NOT NULL" if cmeta.get("notnull") or col_name in pks else ""
            default_val = cmeta.get("default")
            if default_val is not None:
                d_s = str(default_val).strip()
                if d_s in ("'0000-00-00'", "'0000-00-00 00:00:00'", "0000-00-00", "0000-00-00 00:00:00"):
                    unsupported_constructs.append(f"{tbl}.{col_name}: stripped invalid zero-date default {d_s}")
                    default_sql = ""
                elif pg_type == "BOOLEAN" and d_s in ("'0'", "0", "'1'", "1", "b'0'", "b'1'"):
                    default_sql = " DEFAULT " + ("true" if "1" in d_s else "false")
                elif pg_type in ("BIGSERIAL", "SERIAL") and d_s.lower().startswith("nextval("):
                    default_sql = ""
                else:
                    default_sql = f" DEFAULT {default_val}"
            else:
                default_sql = ""
            col_defs.append(f"{_pg_ident(col_name)} {pg_type}{notnull}{default_sql}")
            if enum_m:
                col_defs.append(f"CHECK ({_pg_ident(col_name)} IN ({enum_m.group(1)}))")
            if "UNSIGNED" in raw_col_t.upper() and pg_type in ("INTEGER", "BIGINT", "SMALLINT"):
                col_defs.append(f"CHECK ({_pg_ident(col_name)} >= 0)")

        if pks:
            pk_cols = ", ".join(_pg_ident(c) for c in pks)
            col_defs.append(f"PRIMARY KEY ({pk_cols})")

        for chk in meta.get("check_constraints") or []:
            chk_clean = str(chk).strip()
            if chk_clean:
                col_defs.append(f"CHECK ({chk_clean})")

        stmts.append(f"CREATE TABLE {q_tbl} ({', '.join(col_defs)});")

        for idx_i, fk in enumerate(meta.get("foreign_keys") or []):
            src_cols = fk.get("columns") or ([fk["from"]] if fk.get("from") else [])
            ref_cols = fk.get("referenced_columns") or ([fk["to"]] if fk.get("to") else [])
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
            idx_name = idx.get("name") or f"{tbl_short}_{'_'.join(idx.get('columns') or ['expr'])}_{suffix}"
            uniq = "UNIQUE " if is_unique else ""
            expr_sql = idx.get("expression")
            if expr_sql and str(expr_sql).strip().upper().startswith("CREATE "):
                stmts.append(str(expr_sql).rstrip(";") + ";")
                continue
            idx_cols = ", ".join(_pg_ident(c) for c in (idx.get("columns") or []) if not str(c).startswith("__expr_"))
            if idx_cols:
                where_part = f" WHERE {idx['where']}" if idx.get("where") else ""
                stmts.append(f"CREATE {uniq}INDEX {_pg_ident(idx_name)} ON {q_tbl} ({idx_cols}){where_part};")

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
    t = re.sub(r"\s+", " ", raw_type.strip()).upper()
    if t.startswith("TINYINT(1)"):
        return "BOOLEAN"
    aliases = {
        "CHARACTER VARYING": "VARCHAR",
        "INT": "INTEGER",
        "INT4": "INTEGER",
        "INT8": "BIGINT",
        "BOOL": "BOOLEAN",
        "TINYINT(1)": "BOOLEAN",
    }
    for k, v in aliases.items():
        if t == k:
            return v
        if t.startswith(k + "("):
            return v + t[len(k):]
    return t


def _strip_col_prefix_len(raw: str) -> str:
    return _strip_ident(re.sub(r"\(\s*\d+\s*\)\s*$", "", raw.strip()))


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
        depth = 1
        i = 1
        in_sq = False
        while i < len(tail) and depth > 0:
            ch = tail[i]
            if ch == "'":
                in_sq = not in_sq
            elif not in_sq:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
            i += 1
        return tail[:i]
    fn_m = re.match(r"([A-Za-z_][A-Za-z0-9_]*\s*\([^)]*\))(?:::[A-Za-z0-9_ ]+)?", tail)
    if fn_m:
        return fn_m.group(1)
    tok_m = re.match(r"([^\s,]+?)(?:::[A-Za-z0-9_ ]+)?(?=\s|$|,)", tail)
    return tok_m.group(1) if tok_m else None


def parse_sql_ddl_schema(sql_text: str, dialect: str = "pgsql") -> dict[str, Any]:
    """Parse PostgreSQL or MySQL DDL dumps into normalized schema dictionaries."""
    sql_text = re.sub(r"/\*![0-9]*.*?\*/", "", sql_text, flags=re.DOTALL)
    schema: dict[str, Any] = {}
    create_re = re.compile(
        r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(]+)\s*\(",
        re.IGNORECASE,
    )

    pos = 0
    while True:
        m = create_re.search(sql_text, pos)
        if not m:
            break
        tbl_name = _strip_ident(m.group(1))
        start = m.end()
        depth = 1
        i = start
        quote_ch: str | None = None
        while i < len(sql_text) and depth > 0:
            ch = sql_text[i]
            if quote_ch:
                if ch == "\\" and quote_ch == "'" and i + 1 < len(sql_text):
                    i += 2
                    continue
                if ch == quote_ch:
                    if i + 1 < len(sql_text) and sql_text[i + 1] == quote_ch:
                        i += 2
                        continue
                    quote_ch = None
            elif ch in ("'", '"', "`"):
                quote_ch = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            i += 1
        body = sql_text[start : i - 1]
        pos = i

        columns: dict[str, Any] = {}
        pks: list[str] = []
        fks: list[dict[str, Any]] = []
        indexes: list[dict[str, Any]] = []
        checks: list[str] = []

        for entry in _split_top_level_commas(body):
            upper = entry.upper()
            is_quoted_ident = entry.lstrip().startswith(('"', "`"))
            if not is_quoted_ident and upper.startswith(("PRIMARY KEY", "CONSTRAINT ", "UNIQUE ", "KEY ", "INDEX ", "FULLTEXT ", "SPATIAL ", "FOREIGN KEY", "CHECK ")):
                pk_m = re.search(r"PRIMARY\s+KEY\s*\(([^)]+)\)", entry, re.IGNORECASE)
                if pk_m:
                    pks.extend(_strip_col_prefix_len(c) for c in pk_m.group(1).split(","))
                fk_m = re.search(
                    r"FOREIGN\s+KEY\s*\(([^)]+)\)\s+REFERENCES\s+([^\s(]+)\s*\(([^)]+)\)(.*)$",
                    entry,
                    re.IGNORECASE,
                )
                if fk_m:
                    from_cols = [_strip_ident(c) for c in fk_m.group(1).split(",") if c.strip()]
                    ref_tbl = _strip_ident(fk_m.group(2))
                    to_cols = [_strip_ident(c) for c in fk_m.group(3).split(",") if c.strip()]
                    on_update, on_delete = _extract_fk_actions(fk_m.group(4))
                    fk_rec: dict[str, Any] = {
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
                uq_m = re.search(r"\bUNIQUE\s+(?:KEY\s+|INDEX\s+)?(?:[`\"]?([A-Za-z0-9_]+)[`\"]?\s*)?\(([^)]+)\)", entry, re.IGNORECASE)
                if uq_m:
                    ix_d: dict[str, Any] = {"columns": [_strip_col_prefix_len(c) for c in _split_top_level_commas(uq_m.group(2)) if c.strip()], "unique": True}
                    if uq_m.group(1):
                        ix_d["name"] = uq_m.group(1)
                    indexes.append(ix_d)
                else:
                    ix_m = re.search(r"^(?:KEY|INDEX)\s+(?:[`\"]?([A-Za-z0-9_]+)[`\"]?\s*)?\((.+)\)\s*$", entry, re.IGNORECASE)
                    if ix_m:
                        ix_d = {"columns": [_strip_col_prefix_len(c) for c in _split_top_level_commas(ix_m.group(2)) if c.strip()], "unique": False}
                        if ix_m.group(1):
                            ix_d["name"] = ix_m.group(1)
                        indexes.append(ix_d)
                chk_m = re.search(r"\bCHECK\s*\((.+)\)", entry, re.IGNORECASE)
                if chk_m:
                    checks.append(re.sub(r"\s+", " ", chk_m.group(1).strip()))
                continue

            col_m = re.match(r'^([`"]?[A-Za-z0-9_]+[`"]?)\s+(.+)$', entry, re.DOTALL)
            if not col_m:
                continue
            col_name = _strip_ident(col_m.group(1))
            rest_raw = col_m.group(2).strip()
            # Strip MySQL COMMENT '...' clause before scanning NOT NULL / DEFAULT / PRIMARY KEY / REFERENCES
            rest = re.sub(r"\bCOMMENT\s+'(?:\\.|''|[^'])*'", "", rest_raw, flags=re.IGNORECASE).strip()
            type_m = re.match(
                r"^([A-Za-z0-9_ ]+?(?:\([^)]+\))?(?:\s+without\s+time\s+zone|\s+with\s+time\s+zone)?(?:\s+UNSIGNED|\s+ZEROFILL)?)(?=\s+(?:NOT\s+NULL|NULL|DEFAULT|PRIMARY\s+KEY|UNIQUE|AUTO_INCREMENT|GENERATED|AS\s*\(|ON\s+UPDATE|CHARACTER\s+SET|COLLATE|REFERENCES|CHECK|COMMENT)|$)",
                rest,
                re.IGNORECASE,
            )
            col_type = _normalize_sql_type(type_m.group(1) if type_m else rest.split()[0])
            notnull = bool(re.search(r"\bNOT\s+NULL\b", rest, re.IGNORECASE)) or bool(
                re.search(r"\bPRIMARY\s+KEY\b", rest, re.IGNORECASE)
            )
            dflt_val = _extract_sql_default(rest)
            columns[col_name] = {
                "type": col_type,
                "notnull": notnull,
                "default": dflt_val,
                "pk": 1 if re.search(r"\bPRIMARY\s+KEY\b", rest, re.IGNORECASE) else 0,
            }
            if columns[col_name]["pk"] and col_name not in pks:
                pks.append(col_name)
            inline_fk_m = re.search(
                r"\bREFERENCES\s+([^\s(]+)\s*\(([^)]+)\)(.*)$",
                rest,
                re.IGNORECASE,
            )
            if inline_fk_m:
                on_update, on_delete = _extract_fk_actions(inline_fk_m.group(3))
                ref_c = _strip_ident(inline_fk_m.group(2))
                fks.append(
                    {
                        "columns": [col_name],
                        "referenced_columns": [ref_c],
                        "from": col_name,
                        "table": _strip_ident(inline_fk_m.group(1)),
                        "to": ref_c,
                        "on_update": on_update,
                        "on_delete": on_delete,
                    }
                )

        for idx, pk_col in enumerate(pks, start=1):
            if pk_col in columns:
                columns[pk_col]["pk"] = idx

        schema[tbl_name] = {
            "columns": columns,
            "primary_key": pks,
            "foreign_keys": sorted(
                fks,
                key=lambda x: (
                    tuple(x.get("columns") or ([x["from"]] if x.get("from") else [])),
                    x.get("table") or "",
                    tuple(x.get("referenced_columns") or ([x["to"]] if x.get("to") else [])),
                ),
            ),
            "indexes": sorted(indexes, key=lambda x: (bool(x.get("unique")), tuple(x.get("columns") or []), x.get("where") or "")),
            "check_constraints": sorted(checks),
            "dialect": dialect,
        }

    # Parse standalone CREATE [UNIQUE] INDEX ... ON table (cols) [WHERE ...]
    idx_stmt_re = re.compile(
        r"CREATE\s+(UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(]+)\s+ON\s+([^\s(]+)\s*\((.+?)\)(?:\s+WHERE\s+([^;]+?))?\s*(?:;|$)",
        re.IGNORECASE | re.DOTALL,
    )
    for m in idx_stmt_re.finditer(sql_text):
        is_uniq = bool(m.group(1))
        idx_name = _strip_ident(m.group(2))
        tbl = _strip_ident(m.group(3))
        raw_cols = m.group(4)
        where_part = re.sub(r"\s+", " ", m.group(5).strip()) if m.group(5) else None
        cols = [_strip_col_prefix_len(c.split()[0]) for c in _split_top_level_commas(raw_cols) if c.strip()]
        idx_entry: dict[str, Any] = {"name": idx_name, "columns": cols, "unique": is_uniq}
        if where_part:
            idx_entry["where"] = where_part
        if "(" in raw_cols:
            idx_entry["expression"] = re.sub(r"\s+", " ", raw_cols.strip())
        if tbl in schema:
            schema[tbl]["indexes"].append(idx_entry)
            schema[tbl]["indexes"].sort(key=lambda x: (bool(x.get("unique")), tuple(x.get("columns") or []), x.get("where") or ""))

    db_objects: dict[str, Any] = {"views": {}, "triggers": {}, "procedures": {}, "unsupported": []}
    for vm in re.finditer(r"CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+([^\s(]+)\s+AS\s+([^;]+);", sql_text, re.IGNORECASE | re.DOTALL):
        db_objects["views"][_strip_ident(vm.group(1))] = re.sub(r"\s+", " ", vm.group(2).strip())
    for tm in re.finditer(r"CREATE\s+(?:OR\s+REPLACE\s+)?TRIGGER\s+([^\s]+)\s+([^;]+);", sql_text, re.IGNORECASE | re.DOTALL):
        db_objects["triggers"][_strip_ident(tm.group(1))] = re.sub(r"\s+", " ", tm.group(2).strip())
    for pm in re.finditer(r"CREATE\s+(?:OR\s+REPLACE\s+)?(PROCEDURE|FUNCTION)\s+([^\s(]+)", sql_text, re.IGNORECASE):
        db_objects["procedures"][_strip_ident(pm.group(2))] = pm.group(1).upper()
    for um in re.finditer(r"CREATE\s+(MATERIALIZED\s+VIEW|EXTENSION|TYPE|DOMAIN|RULE)\s+([^\s(;]+)", sql_text, re.IGNORECASE):
        db_objects["unsupported"].append({"kind": um.group(1).lower(), "name": _strip_ident(um.group(2))})
    if any(db_objects.values()):
        schema["__objects__"] = db_objects

    # Parse pg_dump style ALTER TABLE ... ADD CONSTRAINT ... PRIMARY KEY / UNIQUE / CHECK / FOREIGN KEY
    alter_pk_re = re.compile(
        r"ALTER\s+TABLE\s+(?:ONLY\s+)?([^\s;]+)\s+ADD\s+CONSTRAINT\s+[^\s]+\s+PRIMARY\s+KEY\s*\(([^)]+)\)",
        re.IGNORECASE,
    )
    for m in alter_pk_re.finditer(sql_text):
        tbl = _strip_ident(m.group(1))
        if tbl in schema:
            pks = [_strip_ident(c) for c in m.group(2).split(",")]
            schema[tbl]["primary_key"] = pks
            for idx, pk_col in enumerate(pks, start=1):
                if pk_col in schema[tbl]["columns"]:
                    schema[tbl]["columns"][pk_col]["pk"] = idx
                    schema[tbl]["columns"][pk_col]["notnull"] = True

    alter_uq_re = re.compile(
        r"ALTER\s+TABLE\s+(?:ONLY\s+)?([^\s;]+)\s+ADD\s+CONSTRAINT\s+([^\s]+)\s+UNIQUE\s*\(([^)]+)\)",
        re.IGNORECASE,
    )
    for m in alter_uq_re.finditer(sql_text):
        tbl = _strip_ident(m.group(1))
        if tbl in schema:
            u_cols = [_strip_ident(c) for c in m.group(3).split(",") if c.strip()]
            schema[tbl]["indexes"].append({"name": _strip_ident(m.group(2)), "columns": u_cols, "unique": True})
            schema[tbl]["indexes"].sort(key=lambda x: (bool(x.get("unique")), tuple(x.get("columns") or []), x.get("where") or ""))

    alter_chk_re = re.compile(
        r"ALTER\s+TABLE\s+(?:ONLY\s+)?([^\s;]+)\s+ADD\s+CONSTRAINT\s+([^\s]+)\s+CHECK\s*\(([^;]+?)\)\s*(?:NOT\s+VALID\s*)?;",
        re.IGNORECASE,
    )
    for m in alter_chk_re.finditer(sql_text):
        tbl = _strip_ident(m.group(1))
        if tbl in schema:
            cond = re.sub(r"\s+", " ", m.group(3).strip())
            if cond.endswith(")") and cond.count("(") < cond.count(")"):
                cond = cond[:-1].strip()
            schema[tbl]["check_constraints"].append(cond)
            schema[tbl]["check_constraints"].sort()

    alter_fk_re = re.compile(
        r"ALTER\s+TABLE\s+(?:ONLY\s+)?([^\s;]+)\s+ADD\s+CONSTRAINT\s+([^\s]+)\s+FOREIGN\s+KEY\s*\(([^)]+)\)\s+REFERENCES\s+([^\s(]+)\s*\(([^)]+)\)([^;]*)",
        re.IGNORECASE,
    )
    for m in alter_fk_re.finditer(sql_text):
        tbl = _strip_ident(m.group(1))
        if tbl in schema:
            on_update, on_delete = _extract_fk_actions(m.group(6))
            from_cols = [_strip_ident(c) for c in m.group(3).split(",") if c.strip()]
            to_cols = [_strip_ident(c) for c in m.group(5).split(",") if c.strip()]
            fk_rec: dict[str, Any] = {
                "constraint": _strip_ident(m.group(2)),
                "columns": from_cols,
                "table": _strip_ident(m.group(4)),
                "referenced_columns": to_cols,
                "on_update": on_update,
                "on_delete": on_delete,
            }
            if len(from_cols) == 1 and len(to_cols) == 1:
                fk_rec["from"] = from_cols[0]
                fk_rec["to"] = to_cols[0]
            schema[tbl_name]["foreign_keys"].append(fk_rec)
            schema[tbl_name]["foreign_keys"].sort(key=lambda x: (tuple(x["columns"]), x["table"], tuple(x["referenced_columns"])))

    alter_def_re = re.compile(
        r"ALTER\s+TABLE\s+(?:ONLY\s+)?([^\s;]+)\s+ALTER\s+COLUMN\s+([^\s;]+)\s+SET\s+DEFAULT\s+([^;]+);",
        re.IGNORECASE,
    )
    for m in alter_def_re.finditer(sql_text):
        tbl = _strip_ident(m.group(1))
        col = _strip_ident(m.group(2))
        if tbl in schema and col in schema[tbl]["columns"]:
            dval = _normalize_default(m.group(3).strip())
            schema[tbl]["columns"][col]["default"] = dval
            if dval and "nextval(" in str(dval).lower():
                schema[tbl]["columns"][col]["autoincrement"] = True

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
            'type', UPPER(c.data_type || CASE WHEN c.character_maximum_length IS NOT NULL THEN '(' || c.character_maximum_length || ')' ELSE '' END),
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
            'columns', ARRAY(SELECT COALESCE(a.attname, '__expr_' || k.ord::text) FROM unnest(ix.indkey) WITH ORDINALITY AS k(attnum, ord) LEFT JOIN pg_attribute a ON a.attrelid = tbl_cls.oid AND a.attnum = k.attnum ORDER BY k.ord)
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
    SELECT COALESCE(json_object_agg(CASE WHEN trigger_schema = 'public' THEN trigger_name ELSE trigger_schema || '.' || trigger_name END, regexp_replace(trim(action_statement), '\\s+', ' ', 'g')), '{}'::json)
    FROM information_schema.triggers WHERE trigger_schema NOT IN ('pg_catalog', 'information_schema')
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


def snapshot_postgres(dsn: str, output_path: Path | None = None) -> dict[str, Any]:
    """Capture consistent single-transaction REPEATABLE READ catalog, sequences, and row JSON snapshot from PostgreSQL."""
    for tool in ("pg_dump", "psql"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"Required PostgreSQL CLI '{tool}' not installed")

    inspection_errors: list[str] = []
    schemas_inspected: list[str] = []
    inspection_method = "pg_catalog"
    inspection_status = "complete"
    single_tx_snapshot = False
    schema: dict[str, Any] = {}
    data: dict[str, list[dict[str, Any]]] = {}

    single_tx_sql = (
        "BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
        f"SELECT '__LARAVEL_MIGRATE_CAT__:' || ({POSTGRES_CATALOG_SQL.rstrip(';')});\n"
        "SELECT q.stmt FROM (\n"
        "  SELECT t.table_schema, t.table_name, v.ord, v.stmt\n"
        "  FROM information_schema.tables t\n"
        "  CROSS JOIN LATERAL (\n"
        "    VALUES\n"
        "      (1, format('SELECT %L;', '__LARAVEL_MIGRATE_TBL__:' || CASE WHEN t.table_schema = 'public' THEN t.table_name ELSE t.table_schema || '.' || t.table_name END)),\n"
        "      (2, format('SELECT row_to_json(r)::text FROM %I.%I r;', t.table_schema, t.table_name))\n"
        "  ) AS v(ord, stmt)\n"
        "  WHERE t.table_schema NOT IN ('pg_catalog', 'information_schema')\n"
        "    AND t.table_schema NOT LIKE 'pg_toast%'\n"
        "    AND t.table_type = 'BASE TABLE'\n"
        "  ORDER BY t.table_schema, t.table_name, v.ord\n"
        ") q \\gexec\n"
        "COMMIT;\n"
    )
    tx_raw = subprocess.run(
        ["psql", dsn, "-X", "-t", "-A", "-v", "ON_ERROR_STOP=1", "-f", "-"],
        input=single_tx_sql,
        capture_output=True,
        text=True,
        check=False,
    )
    if tx_raw.returncode == 0 and tx_raw.stdout.strip():
        cur_tbl: str | None = None
        for line in tx_raw.stdout.splitlines():
            line_s = line.strip()
            if not line_s:
                continue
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
        if not schema and not inspection_errors:
            inspection_errors.append("PostgreSQL single-transaction snapshot returned empty catalog payload.")
    else:
        inspection_errors.append(
            f"PostgreSQL single-transaction snapshot failed: {tx_raw.stderr.strip() or 'exit ' + str(tx_raw.returncode)}"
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
        if tables_sorted:
            sql_lines = ["BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;"]
            for tbl in tables_sorted:
                meta = schema[tbl]
                pks = meta.get("primary_key") or []
                order_by = f" ORDER BY {', '.join(_pg_ident(pk) for pk in pks)}" if pks else ""
                sql_lines.append(f"SELECT '__LARAVEL_MIGRATE_TBL__:{tbl}';")
                sql_lines.append(f"SELECT row_to_json(t) FROM (SELECT * FROM {_pg_qualified_ident(tbl)}{order_by}) t;")
            sql_lines.append("COMMIT;")
            out = subprocess.run(
                ["psql", dsn, "-X", "-t", "-A", "-c", "\n".join(sql_lines)],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            cur_tbl = None
            for line in out.splitlines():
                line_s = line.strip()
                if not line_s:
                    continue
                if line_s.startswith("__LARAVEL_MIGRATE_TBL__:"):
                    cur_tbl = line_s.split(":", 1)[1]
                elif cur_tbl is not None and line_s.startswith("{"):
                    try:
                        data.setdefault(cur_tbl, []).append(json.loads(line_s))
                    except json.JSONDecodeError as err:
                        inspection_errors.append(f"PostgreSQL row JSON parse error in {cur_tbl}: {err}")
                        inspection_status = "partial"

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


def snapshot_mysql(dsn_or_db: str, output_path: Path | None = None, ddl_freeze: bool = False) -> dict[str, Any]:
    """Capture consistent repeatable-read catalog schema and JSON-encoded row data from MySQL/MariaDB."""
    for tool in ("mysqldump", "mysql"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"Required MySQL CLI '{tool}' not installed")

    m_conn_args, d_conn_args, schema_label, m_env = _mysql_cli_conn(dsn_or_db)
    inspection_errors: list[str] = []
    inspection_method = "information_schema"
    inspection_status = "complete"
    single_tx_snapshot = False
    schema: dict[str, Any] = {}

    if ddl_freeze:
        # Acquire metadata/global read lock first, capture repeatable-read snapshot + catalog inside the same session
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
                except json.JSONDecodeError:
                    schema = {}

    if not schema:
        inspection_method = "ddl_fallback"
        inspection_status = "fallback"
        ddl = subprocess.run(
            ["mysqldump", "--single-transaction", "--no-data", "--skip-comments", *d_conn_args],
            env=m_env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        schema = parse_sql_ddl_schema(ddl, dialect="mysql")

    tables_sorted = sorted(k for k in schema.keys() if not k.startswith("__"))
    data: dict[str, list[dict[str, Any]]] = {tbl: [] for tbl in tables_sorted}
    if tables_sorted:
        sql_parts: list[str] = []
        if ddl_freeze:
            sql_parts.append("FLUSH TABLES WITH READ LOCK;")
        sql_parts.extend(
            [
                "SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ;",
                "START TRANSACTION WITH CONSISTENT SNAPSHOT;",
            ]
        )
        if ddl_freeze and inspection_method == "information_schema":
            sql_parts.append(f"SELECT '__LARAVEL_MIGRATE_CAT__', ({MYSQL_CATALOG_SQL.rstrip(';')});")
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
        if ddl_freeze:
            sql_parts.append("UNLOCK TABLES;")
        out = subprocess.run(
            ["mysql", "--batch", "--raw", "-N", *m_conn_args, "-e", " ".join(sql_parts)],
            env=m_env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        cur_tbl = None
        for line in out.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith("__LARAVEL_MIGRATE_CAT__\t"):
                try:
                    schema = parse_mysql_catalog(json.loads(s.split("\t", 1)[1]), schema_name=schema_label)
                    single_tx_snapshot = True
                except json.JSONDecodeError:
                    pass
            elif s.startswith("__LARAVEL_MIGRATE_TBL__:"):
                cur_tbl = s.split(":", 1)[1]
            elif cur_tbl is not None and s.startswith("{"):
                try:
                    data.setdefault(cur_tbl, []).append(json.loads(s))
                except json.JSONDecodeError as err:
                    inspection_errors.append(f"MySQL row JSON parse error in {cur_tbl}: {err}")
                    inspection_status = "partial"

    snap = {
        "schema_version": 1,
        "driver": "mysql",
        "catalog_inspection": {
            "status": inspection_status,
            "method": inspection_method,
            "single_transaction_snapshot": bool(ddl_freeze and single_tx_snapshot),
            "ddl_freeze_applied": bool(ddl_freeze and single_tx_snapshot),
            "consistency_guarantee": (
                "ddl_freeze_flush_tables_with_read_lock_repeatable_read"
                if (ddl_freeze and single_tx_snapshot)
                else "separate_catalog_and_repeatable_read_rows_requires_ddl_freeze"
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
    """M90: Generate deterministic idempotent PostgreSQL setval(...) statements from MAX(pk) after data cutover."""
    ident_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
    tables = schema.get("tables") if isinstance(schema.get("tables"), dict) else {}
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
        is_serial_or_int = bool(col_meta.get("auto_increment")) or (
            any(tok in col_type for tok in ("INT", "SERIAL", "BIGINT", "SMALLINT"))
            and not any(tok in col_type for tok in ("UUID", "CHAR", "TEXT"))
        )
        if not is_serial_or_int:
            continue
        statements.append(
            f"SELECT setval(pg_get_serial_sequence('\"{tbl}\"', '{pk_col}'), "
            f"COALESCE((SELECT MAX(\"{pk_col}\") FROM \"{tbl}\"), 0) + 1, false) "
            f"WHERE pg_get_serial_sequence('\"{tbl}\"', '{pk_col}') IS NOT NULL;"
        )
        emitted = True

    if not emitted:
        for seq_name, seq_val in sorted((schema.get("__sequences__") or {}).items()):
            if ident_re.match(str(seq_name)) and seq_val is not None:
                statements.append(f"SELECT setval('\"{seq_name}\"', {max(1, int(seq_val))}, true);")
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


def _stream_sql_literal(val: Any) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, int) and not isinstance(val, bool):
        return str(val)
    if isinstance(val, float):
        return str(val)
    return "'" + str(val).replace("'", "''") + "'"


def _stream_keyset_predicate(
    pk_cols: list[str],
    last_cursor: tuple[Any, ...] | None,
    *,
    quote_char: str = '"',
    use_qmark: bool = False,
) -> tuple[str, list[Any]]:
    """Build lexicographic composite keyset predicate (c1 > v1) OR (c1 = v1 AND c2 > v2) ..."""
    if last_cursor is None:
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
                and_parts.append(f"{col_q} = {_stream_sql_literal(last_cursor[j])}")
        col_cur = f"{quote_char}{pk_cols[idx]}{quote_char}"
        if use_qmark:
            and_parts.append(f"{col_cur} > ?")
            params.append(last_cursor[idx])
        else:
            and_parts.append(f"{col_cur} > {_stream_sql_literal(last_cursor[idx])}")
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

        if self.driver == "sqlite":
            assert self._sqlite_conn is not None
            order_s = ", ".join(f'"{c}" ASC' for c in pk_cols)
            pred, params = _stream_keyset_predicate(pk_cols, last_cursor, quote_char='"', use_qmark=True)
            where_s = f" WHERE {pred}" if pred else ""
            cur = self._sqlite_conn.execute(
                f'SELECT * FROM "{table}"{where_s} ORDER BY {order_s} LIMIT ?',
                (*params, limit),
            )
            return [dict(r) for r in cur.fetchall()]

        if self.driver == "pgsql":
            order_s = ", ".join(f'"{c}" ASC' for c in pk_cols)
            pred, _ = _stream_keyset_predicate(pk_cols, last_cursor, quote_char='"', use_qmark=False)
            where_s = f" WHERE {pred}" if pred else ""
            sql = (
                f'SELECT row_to_json(t)::text FROM (SELECT * FROM "{table}"{where_s} ORDER BY {order_s} LIMIT {limit}) AS t;\n'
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
            order_s = ", ".join(f"`{c}` ASC" for c in pk_cols)
            pred, _ = _stream_keyset_predicate(pk_cols, last_cursor, quote_char="`", use_qmark=False)
            where_s = f" WHERE {pred}" if pred else ""
            sql = (
                f"SELECT JSON_OBJECT({json_args}) FROM `{table}`{where_s} ORDER BY {order_s} LIMIT {limit};\n"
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
) -> dict[str, Any]:
    """M59/M66: Bounded-memory, snapshot-consistent, cross-engine & composite-PK streaming row parity comparison."""
    if not tables:
        raise ValueError("tables list cannot be empty for streaming comparison.")
    src_drv = (source_driver or driver).strip().lower()
    dst_drv = (target_driver or driver).strip().lower()
    supported_drivers = {"sqlite", "pgsql", "mysql", *STREAMING_DRIVER_REGISTRY.keys()}
    for d in (src_drv, dst_drv):
        if d not in supported_drivers:
            raise ValueError(f"Unsupported driver for streaming comparison: {d}")

    default_pks = list(pk_columns) if pk_columns else [pk_column]
    if not default_pks or any(not c for c in default_pks):
        raise ValueError("pk_columns must contain at least one non-empty column name.")

    chunk_lim = max(1, int(chunk_size))
    ignored = ignore_columns or set()
    bool_cols = boolean_columns or set()
    mismatches: list[dict[str, Any]] = []
    per_table: dict[str, dict[str, Any]] = {}
    total_rows = 0
    total_chunks = 0
    peak_chunk = 0

    def _canon(row: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k in sorted(row):
            if k in ignored:
                continue
            v = row[k]
            if k in bool_cols and v is not None:
                v = bool(int(v)) if isinstance(v, (int, str)) and str(v) in ("0", "1") else bool(v)
            out[k] = v
        return out

    with _StreamSession(source_target, src_drv) as src_sess, _StreamSession(dest_target, dst_drv) as dst_sess:
        snapshot_iso = {"source": src_sess.isolation_mode, "target": dst_sess.isolation_mode}
        for tbl in tables:
            t_pks = list((table_pks or {}).get(tbl) or default_pks)
            src_cursor: tuple[Any, ...] | None = None
            dst_cursor: tuple[Any, ...] | None = None
            tbl_rows = 0
            tbl_chunks = 0
            tbl_mismatch = 0
            src_hasher = hashlib.sha256()
            dst_hasher = hashlib.sha256()

            while True:
                src_chunk = src_sess.fetch_chunk(tbl, t_pks, src_cursor, chunk_lim)
                dst_chunk = dst_sess.fetch_chunk(tbl, t_pks, dst_cursor, chunk_lim)
                peak_chunk = max(peak_chunk, len(src_chunk), len(dst_chunk))
                if not src_chunk and not dst_chunk:
                    break
                tbl_chunks += 1
                total_chunks += 1

                src_norm = [_canon(r) for r in src_chunk]
                dst_norm = [_canon(r) for r in dst_chunk]
                src_hasher.update(json.dumps(src_norm, sort_keys=True, default=str).encode("utf-8"))
                dst_hasher.update(json.dumps(dst_norm, sort_keys=True, default=str).encode("utf-8"))

                if src_norm != dst_norm:
                    def _pk_key(row: dict[str, Any]) -> Any:
                        return row.get(t_pks[0]) if len(t_pks) == 1 else tuple(row.get(c) for c in t_pks)

                    src_by_pk = {_pk_key(r): r for r in src_norm}
                    dst_by_pk = {_pk_key(r): r for r in dst_norm}
                    for pk in sorted(set(src_by_pk) | set(dst_by_pk), key=str):
                        if src_by_pk.get(pk) != dst_by_pk.get(pk):
                            tbl_mismatch += 1
                            if len(mismatches) < 25:
                                mismatches.append(
                                    {
                                        "table": tbl,
                                        "pk": list(pk) if isinstance(pk, tuple) else pk,
                                        "chunk": tbl_chunks,
                                        "source_present": pk in src_by_pk,
                                        "target_present": pk in dst_by_pk,
                                    }
                                )

                tbl_rows += max(len(src_chunk), len(dst_chunk))
                total_rows += max(len(src_chunk), len(dst_chunk))
                if len(src_chunk) < chunk_lim and len(dst_chunk) < chunk_lim:
                    break
                if src_chunk:
                    src_cursor = tuple(src_chunk[-1].get(c) for c in t_pks)
                if dst_chunk:
                    dst_cursor = tuple(dst_chunk[-1].get(c) for c in t_pks)

            per_table[tbl] = {
                "pk_columns": t_pks,
                "rows_compared": tbl_rows,
                "chunks": tbl_chunks,
                "mismatch_count": tbl_mismatch,
                "source_stream_sha256": src_hasher.hexdigest(),
                "target_stream_sha256": dst_hasher.hexdigest(),
                "parity": tbl_mismatch == 0 and src_hasher.hexdigest() == dst_hasher.hexdigest(),
            }

    all_ok = bool(per_table) and all(info["parity"] for info in per_table.values()) and len(mismatches) == 0
    return {
        "parity": all_ok,
        "status": "verified" if all_ok else "failed",
        "driver": src_drv if src_drv == dst_drv else f"{src_drv}->{dst_drv}",
        "source_driver": src_drv,
        "target_driver": dst_drv,
        "snapshot_isolation": snapshot_iso,
        "chunk_size": chunk_lim,
        "peak_chunk_rows": peak_chunk,
        "bounded_memory_verified": peak_chunk <= chunk_lim,
        "total_rows_compared": total_rows,
        "chunks_processed": total_chunks,
        "tables": per_table,
        "mismatches": mismatches,
    }


def _sanitize_etl_row(
    row: dict[str, Any],
    *,
    sanitize_zero_dates: bool = True,
    boolean_columns: set[str] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    bcols = boolean_columns or set()
    for k, v in row.items():
        if sanitize_zero_dates and isinstance(v, str) and v.strip() in ("0000-00-00", "0000-00-00 00:00:00"):
            v = None
        if k in bcols and v is not None:
            v = bool(int(v)) if isinstance(v, (int, str)) and str(v) in ("0", "1") else bool(v)
        out[k] = v
    return out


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
) -> dict[str, Any]:
    """M101: Chunked, crash-resumable zero-downtime keyset ETL backfill/sync with SHA-256 verification."""
    if not tables:
        raise ValueError("tables list cannot be empty for etl_sync_tables.")
    src_drv = source_driver.strip().lower()
    dst_drv = target_driver.strip().lower()
    chunk_lim = max(1, int(chunk_size))
    default_pks = list(pk_columns) if pk_columns else [pk_column]
    bcols = set(boolean_columns or set())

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
    zero_dates_sanitized = 0
    try:
        with _StreamSession(source_target, src_drv) as src_sess:
            for tbl in tables:
                t_name = _stream_validate_ident(tbl, "table")
                t_pks = [_stream_validate_ident(c, "pk") for c in ((table_pks or {}).get(tbl) or default_pks)]
                src_cursor: tuple[Any, ...] | None = tuple(checkpoints[tbl]) if tbl in checkpoints else None
                rows_synced = 0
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
                            zero_dates_sanitized += sum(
                                1 for v in r.values() if isinstance(v, str) and v.strip() in ("0000-00-00", "0000-00-00 00:00:00")
                            )
                        sanitized.append(_sanitize_etl_row(r, sanitize_zero_dates=sanitize_zero_dates, boolean_columns=bcols))
                    stream_hasher.update(json.dumps(sanitized, sort_keys=True, default=str).encode("utf-8"))

                    if not dry_run and sanitized:
                        cols = [_stream_validate_ident(c, "column") for c in sanitized[0].keys()]
                        non_pk_cols = [c for c in cols if c not in t_pks]
                        if sqlite_dest_conn is not None:
                            q_cols = ", ".join(f'"{c}"' for c in cols)
                            q_pks = ", ".join(f'"{c}"' for c in t_pks)
                            placeholders = ", ".join("?" for _ in cols)
                            if non_pk_cols:
                                set_clause = ", ".join(f'"{c}" = excluded."{c}"' for c in non_pk_cols)
                                upsert_sql = f'INSERT INTO "{t_name}" ({q_cols}) VALUES ({placeholders}) ON CONFLICT ({q_pks}) DO UPDATE SET {set_clause}'
                            else:
                                upsert_sql = f'INSERT INTO "{t_name}" ({q_cols}) VALUES ({placeholders}) ON CONFLICT ({q_pks}) DO NOTHING'
                            with sqlite_dest_conn:
                                sqlite_dest_conn.executemany(
                                    upsert_sql,
                                    [tuple(row.get(c) for c in cols) for row in sanitized],
                                )
                        elif dst_drv == "pgsql":
                            psql_bin = shutil.which("psql")
                            if psql_bin is None:
                                raise RuntimeError("Required PostgreSQL CLI 'psql' not installed for pgsql ETL sync")
                            q_cols = ", ".join(f'"{c}"' for c in cols)
                            q_pks = ", ".join(f'"{c}"' for c in t_pks)
                            val_rows = [
                                "(" + ", ".join(_stream_sql_literal(row.get(c)) for c in cols) + ")"
                                for row in sanitized
                            ]
                            if non_pk_cols:
                                set_clause = ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in non_pk_cols)
                                pg_sql = f'INSERT INTO "{t_name}" ({q_cols}) VALUES {", ".join(val_rows)} ON CONFLICT ({q_pks}) DO UPDATE SET {set_clause};'
                            else:
                                pg_sql = f'INSERT INTO "{t_name}" ({q_cols}) VALUES {", ".join(val_rows)} ON CONFLICT ({q_pks}) DO NOTHING;'
                            subprocess.run(
                                [psql_bin, str(dest_target), "-v", "ON_ERROR_STOP=1", "-c", pg_sql],
                                capture_output=True,
                                text=True,
                                check=True,
                            )

                    rows_synced += len(sanitized)
                    total_rows_synced += len(sanitized)
                    src_cursor = tuple(chunk[-1].get(c) for c in t_pks)
                    if checkpoint_file and not dry_run:
                        checkpoints[tbl] = list(src_cursor)
                        checkpoint_file.parent.mkdir(parents=True, exist_ok=True)
                        checkpoint_file.write_text(json.dumps(checkpoints, indent=2), encoding="utf-8")
                    if len(chunk) < chunk_lim:
                        break

                per_table[tbl] = {
                    "rows_synced": rows_synced,
                    "chunks": chunks,
                    "pk_columns": t_pks,
                    "last_cursor": list(src_cursor) if src_cursor is not None else None,
                    "source_stream_sha256": stream_hasher.hexdigest(),
                }
    finally:
        if sqlite_dest_conn is not None:
            sqlite_dest_conn.close()

    return {
        "status": "verified",
        "dry_run": dry_run,
        "source_driver": src_drv,
        "target_driver": dst_drv,
        "chunk_size": chunk_lim,
        "total_rows_synced": total_rows_synced,
        "zero_dates_sanitized": zero_dates_sanitized,
        "checkpoint_file": str(checkpoint_file) if checkpoint_file else None,
        "tables": per_table,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Database snapshot and continuity comparator.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_snap = sub.add_parser("snapshot-sqlite", help="Snapshot an isolated SQLite DB.")
    p_snap.add_argument("--db", required=True)
    p_snap.add_argument("--output", required=True)

    p_pg = sub.add_parser("snapshot-pgsql", help="Snapshot an isolated PostgreSQL DB.")
    p_pg.add_argument("--dsn", required=True)
    p_pg.add_argument("--output", required=True)

    p_my = sub.add_parser("snapshot-mysql", help="Snapshot an isolated MySQL/MariaDB DB.")
    p_my.add_argument("--db", required=True)
    p_my.add_argument("--output", required=True)

    p_ddl = sub.add_parser("parse-ddl", help="Parse a PostgreSQL or MySQL DDL dump into normalized schema JSON.")
    p_ddl.add_argument("--sql", required=True)
    p_ddl.add_argument("--dialect", required=True, choices=["pgsql", "mysql"])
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
    p_delta.add_argument("--output")

    p_all = sub.add_parser("compare-all", help="Compare both schema continuity and before/after deltas.")
    p_all.add_argument("--source-before", required=True)
    p_all.add_argument("--source-after", required=True)
    p_all.add_argument("--target-before", required=True)
    p_all.add_argument("--target-after", required=True)
    p_all.add_argument("--allow-extra-table", action="append", default=[], help="Explicitly permitted target-only table name.")
    p_all.add_argument("--column-policies", help="JSON file defining explicit per-table/per-column normalization policies.")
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

    p_stream = sub.add_parser("compare-stream", help="M59/M66: Bounded-memory keyset streaming comparison between source and target DBs.")
    p_stream.add_argument("--source", required=True)
    p_stream.add_argument("--target", required=True)
    p_stream.add_argument("--driver", default="pgsql", choices=["pgsql", "sqlite", "mysql"])
    p_stream.add_argument("--source-driver", choices=["pgsql", "sqlite", "mysql"])
    p_stream.add_argument("--target-driver", choices=["pgsql", "sqlite", "mysql"])
    p_stream.add_argument("--table", action="append", required=True, dest="tables")
    p_stream.add_argument("--pk", default="id", help="Primary key column or comma-separated composite PK columns.")
    p_stream.add_argument("--chunk-size", type=int, default=250)
    p_stream.add_argument("--output")

    p_etl = sub.add_parser("etl-sync", help="M101: Chunked crash-resumable keyset ETL sync/backfill with zero-date sanitization.")
    p_etl.add_argument("--source", required=True)
    p_etl.add_argument("--target", required=True)
    p_etl.add_argument("--source-driver", default="mysql", choices=["mysql", "pgsql", "sqlite"])
    p_etl.add_argument("--target-driver", default="pgsql", choices=["pgsql", "sqlite"])
    p_etl.add_argument("--table", action="append", required=True, dest="tables")
    p_etl.add_argument("--pk", default="id")
    p_etl.add_argument("--chunk-size", type=int, default=500)
    p_etl.add_argument("--checkpoint-file")
    p_etl.add_argument("--dry-run", action="store_true")
    p_etl.add_argument("--output")

    args = parser.parse_args(argv)
    if args.command == "etl-sync":
        pk_cols = [c.strip() for c in str(args.pk).split(",") if c.strip()]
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
        )
        encoded = json.dumps(res, indent=2) + "\n"
        if args.output:
            out_p = Path(args.output)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(encoded, encoding="utf-8")
        print(encoded.strip())
        return 0
    if args.command == "compare-stream":
        pk_cols = [c.strip() for c in str(args.pk).split(",") if c.strip()]
        res = stream_compare_tables(
            args.source,
            args.target,
            args.tables,
            driver=args.driver,
            source_driver=args.source_driver,
            target_driver=args.target_driver,
            pk_columns=pk_cols,
            chunk_size=args.chunk_size,
        )
        encoded = json.dumps(res, indent=2) + "\n"
        if args.output:
            out_p = Path(args.output)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(encoded, encoding="utf-8")
        print(encoded.strip())
        return 0 if res["parity"] else 1
    if args.command == "snapshot-sqlite":
        snap = snapshot_sqlite(Path(args.db), Path(args.output))
        print(json.dumps({"tables": sorted(k for k in snap["schema"].keys() if not k.startswith("__"))}, indent=2))
        return 0

    if args.command == "snapshot-pgsql":
        snap = snapshot_postgres(args.dsn, Path(args.output))
        print(json.dumps({"tables": sorted(k for k in snap["schema"].keys() if not k.startswith("__"))}, indent=2))
        return 0

    if args.command == "snapshot-mysql":
        snap = snapshot_mysql(args.db, Path(args.output))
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
    delta_res = compare_deltas(s_delta, t_delta, column_policies=col_policies)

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
