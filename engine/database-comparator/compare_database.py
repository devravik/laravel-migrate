#!/usr/bin/env python3
"""M3 Database Continuity & Delta Comparator (schema + row-level transitions)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any


DEFAULT_VOLATILE_COLS = ("created_at", "updated_at")
IGNORED_SQLITE_TABLES = {"sqlite_sequence"}


def snapshot_sqlite(db_path: Path, output_path: Path | None = None) -> dict[str, Any]:
    """Capture schema and ordered table rows from a local isolated SQLite DB."""
    if not db_path.is_file():
        raise FileNotFoundError(f"SQLite database not found: {db_path}")

    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables_rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        table_names = [
            r["name"] for r in tables_rows if r["name"] not in IGNORED_SQLITE_TABLES
        ]

        schema: dict[str, Any] = {}
        data: dict[str, list[dict[str, Any]]] = {}
        for tbl in table_names:
            cols_raw = conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()
            fks_raw = conn.execute(f'PRAGMA foreign_key_list("{tbl}")').fetchall()
            idx_raw = conn.execute(f'PRAGMA index_list("{tbl}")').fetchall()

            columns = {
                c["name"]: {
                    "type": str(c["type"] or "").upper(),
                    "notnull": bool(c["notnull"]),
                    "default": c["dflt_value"],
                    "pk": int(c["pk"]),
                }
                for c in cols_raw
            }
            pks = [
                c["name"]
                for c in sorted((c for c in cols_raw if c["pk"] > 0), key=lambda x: x["pk"])
            ]
            fks = sorted(
                [
                    {
                        "from": f["from"],
                        "table": f["table"],
                        "to": f["to"],
                        "on_update": f["on_update"],
                        "on_delete": f["on_delete"],
                    }
                    for f in fks_raw
                ],
                key=lambda x: (x["from"], x["table"], x["to"]),
            )
            indexes = sorted(
                [{"name": i["name"], "unique": bool(i["unique"])} for i in idx_raw],
                key=lambda x: x["name"],
            )
            schema[tbl] = {
                "columns": columns,
                "primary_key": pks,
                "foreign_keys": fks,
                "indexes": indexes,
            }

            order_clause = (
                ", ".join(f'"{pk}"' for pk in pks)
                if pks
                else ", ".join(f'"{col}"' for col in columns)
            )
            rows = conn.execute(
                f'SELECT * FROM "{tbl}"' + (f" ORDER BY {order_clause}" if order_clause else "")
            ).fetchall()
            data[tbl] = [dict(r) for r in rows]
    finally:
        conn.close()

    snapshot = {
        "schema_version": 1,
        "driver": "sqlite",
        "database": str(db_path.resolve()),
        "schema": schema,
        "data": data,
    }
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    return snapshot


def compare_schemas(
    source_schema: dict[str, Any],
    target_schema: dict[str, Any],
) -> dict[str, Any]:
    """Compare source and target schemas for database continuity violations."""
    src_tables = set(source_schema.keys())
    tgt_tables = set(target_schema.keys())

    missing_tables = sorted(src_tables - tgt_tables)
    extra_tables = sorted(tgt_tables - src_tables)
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
            if diffs:
                col_mismatches[col] = diffs

        fk_mismatch = source_schema[tbl].get("foreign_keys", []) != target_schema[tbl].get(
            "foreign_keys", []
        )
        if missing_cols or extra_cols or col_mismatches or fk_mismatch:
            table_diffs[tbl] = {
                "missing_columns": missing_cols,
                "extra_columns": extra_cols,
                "column_mismatches": col_mismatches,
                "foreign_key_mismatch": fk_mismatch,
            }

    compatible = not missing_tables and not table_diffs
    return {
        "compatible": compatible,
        "missing_tables": missing_tables,
        "extra_tables": extra_tables,
        "table_diffs": table_diffs,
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

        if inserted or updated or deleted:
            deltas[tbl] = {
                "inserted": inserted,
                "updated": updated,
                "deleted": deleted,
            }

    return deltas


def compare_deltas(
    source_delta: dict[str, Any],
    target_delta: dict[str, Any],
) -> dict[str, Any]:
    """Verify whether target DB transitions match source PHP DB transitions."""
    all_tables = sorted(set(source_delta.keys()) | set(target_delta.keys()))
    discrepancies: dict[str, Any] = {}

    for tbl in all_tables:
        s_tbl = source_delta.get(tbl, {"inserted": [], "updated": [], "deleted": []})
        t_tbl = target_delta.get(tbl, {"inserted": [], "updated": [], "deleted": []})
        if s_tbl != t_tbl:
            discrepancies[tbl] = {"source": s_tbl, "target": t_tbl}

    return {
        "parity": len(discrepancies) == 0,
        "tables_compared": all_tables,
        "discrepancies": discrepancies,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Database snapshot and continuity comparator.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_snap = sub.add_parser("snapshot-sqlite", help="Snapshot an isolated SQLite DB.")
    p_snap.add_argument("--db", required=True)
    p_snap.add_argument("--output", required=True)

    p_schema = sub.add_parser("compare-schemas", help="Compare source vs target schema snapshots.")
    p_schema.add_argument("--source", required=True)
    p_schema.add_argument("--target", required=True)

    p_delta = sub.add_parser("compare-deltas", help="Compare source vs target before/after transitions.")
    p_delta.add_argument("--source-before", required=True)
    p_delta.add_argument("--source-after", required=True)
    p_delta.add_argument("--target-before", required=True)
    p_delta.add_argument("--target-after", required=True)

    args = parser.parse_args(argv)
    if args.command == "snapshot-sqlite":
        snap = snapshot_sqlite(Path(args.db), Path(args.output))
        print(json.dumps({"tables": sorted(snap["schema"].keys())}, indent=2))
        return 0

    if args.command == "compare-schemas":
        s = json.loads(Path(args.source).read_text(encoding="utf-8"))
        t = json.loads(Path(args.target).read_text(encoding="utf-8"))
        res = compare_schemas(s.get("schema", s), t.get("schema", t))
        print(json.dumps(res, indent=2))
        return 0 if res["compatible"] else 1

    sb = json.loads(Path(args.source_before).read_text(encoding="utf-8"))
    sa = json.loads(Path(args.source_after).read_text(encoding="utf-8"))
    tb = json.loads(Path(args.target_before).read_text(encoding="utf-8"))
    ta = json.loads(Path(args.target_after).read_text(encoding="utf-8"))
    s_delta = compute_delta(sb, sa)
    t_delta = compute_delta(tb, ta)
    res = compare_deltas(s_delta, t_delta)
    print(json.dumps(res, indent=2))
    return 0 if res["parity"] else 1


if __name__ == "__main__":
    sys.exit(main())
