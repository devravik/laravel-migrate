#!/usr/bin/env python3
"""M3 Database Continuity & Delta Comparator (schema + row-level transitions)."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import subprocess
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
            indexes: list[dict[str, Any]] = []
            for idx_row in idx_raw:
                idx_name = str(idx_row["name"])
                idx_cols_raw = conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()
                idx_cols = [
                    r["name"]
                    for r in sorted(idx_cols_raw, key=lambda x: x["seqno"])
                    if r["name"] is not None
                ]
                indexes.append(
                    {
                        "name": idx_name,
                        "columns": idx_cols,
                        "unique": bool(idx_row["unique"]),
                    }
                )
            indexes.sort(key=lambda x: (x["unique"], tuple(x["columns"]), x["name"]))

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
            data[tbl] = [dict(r) for r in rows]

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


def _normalize_indexes(indexes: list[dict[str, Any]]) -> list[tuple[bool, tuple[str, ...]]]:
    sig: set[tuple[bool, tuple[str, ...]]] = set()
    for idx in indexes or []:
        cols = tuple(str(c) for c in (idx.get("columns") or []))
        sig.add((bool(idx.get("unique")), cols))
    return sorted(sig)


def _normalize_default(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if s.upper().startswith("NULL"):
        return None
    if "::" in s:
        s = s.split("::", 1)[0].strip()
    return s


def compare_schemas(
    source_schema: dict[str, Any],
    target_schema: dict[str, Any],
    allowed_extra_tables: list[str] | None = None,
) -> dict[str, Any]:
    """Compare source and target schemas strictly (tables, columns, defaults, indexes, checks, views, triggers)."""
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

        fk_mismatch = source_schema[tbl].get("foreign_keys", []) != target_schema[tbl].get(
            "foreign_keys", []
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

    unverified_objects: list[dict[str, str]] = []
    for side_label, obj_bag in (("source", src_objs), ("target", tgt_objs)):
        for proc_name in sorted((obj_bag.get("procedures") or {}).keys()):
            unverified_objects.append({"side": side_label, "kind": "procedure", "name": proc_name})
        for item in obj_bag.get("unsupported") or []:
            unverified_objects.append({"side": side_label, **dict(item)})

    has_diff = bool(missing_tables or unexpected_extra_tables or table_diffs or object_diffs)
    if has_diff:
        status = "failed"
    elif unverified_objects:
        status = "unverified"
    else:
        status = "verified"

    compatible = not has_diff and not unverified_objects
    return {
        "compatible": compatible,
        "status": status,
        "missing_tables": missing_tables,
        "extra_tables": extra_tables,
        "unexpected_extra_tables": unexpected_extra_tables,
        "allowed_extra_tables": sorted(allowed_extra & set(extra_tables)),
        "extra_tables": extra_tables,
        "table_diffs": table_diffs,
        "object_diffs": object_diffs,
        "unverified_objects": unverified_objects,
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


def _strip_ident(raw: str) -> str:
    part = raw.strip().strip("`\"")
    if "." in part:
        part = part.split(".")[-1].strip("`\"")
    return part


def _split_top_level_commas(body: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    depth = 0
    in_sq = False
    for ch in body:
        if ch == "'":
            in_sq = not in_sq
        elif not in_sq:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                items.append("".join(cur).strip())
                cur = []
                continue
        cur.append(ch)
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


def parse_sql_ddl_schema(sql_text: str, dialect: str = "pgsql") -> dict[str, Any]:
    """Parse PostgreSQL or MySQL DDL dumps into normalized schema dictionaries."""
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
        in_sq = False
        while i < len(sql_text) and depth > 0:
            ch = sql_text[i]
            if ch == "'":
                in_sq = not in_sq
            elif not in_sq:
                if ch == "(":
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
            if upper.startswith(("PRIMARY KEY", "CONSTRAINT ", "UNIQUE ", "KEY ", "INDEX ", "FULLTEXT ", "FOREIGN KEY", "CHECK ")):
                pk_m = re.search(r"PRIMARY\s+KEY\s*\(([^)]+)\)", entry, re.IGNORECASE)
                if pk_m:
                    pks.extend(_strip_ident(c) for c in pk_m.group(1).split(","))
                fk_m = re.search(
                    r"FOREIGN\s+KEY\s*\(([^)]+)\)\s+REFERENCES\s+([^\s(]+)\s*\(([^)]+)\)(.*)$",
                    entry,
                    re.IGNORECASE,
                )
                if fk_m:
                    from_col = _strip_ident(fk_m.group(1))
                    ref_tbl = _strip_ident(fk_m.group(2))
                    to_col = _strip_ident(fk_m.group(3))
                    on_update, on_delete = _extract_fk_actions(fk_m.group(4))
                    fks.append(
                        {
                            "from": from_col,
                            "table": ref_tbl,
                            "to": to_col,
                            "on_update": on_update,
                            "on_delete": on_delete,
                        }
                    )
                uq_m = re.search(r"\bUNIQUE\s+(?:KEY\s+|INDEX\s+)?(?:[`\"]?[A-Za-z0-9_]+[`\"]?\s*)?\(([^)]+)\)", entry, re.IGNORECASE)
                if uq_m:
                    indexes.append({"columns": [_strip_ident(c) for c in uq_m.group(1).split(",")], "unique": True})
                else:
                    ix_m = re.search(r"^(?:KEY|INDEX)\s+(?:[`\"]?[A-Za-z0-9_]+[`\"]?\s*)?\(([^)]+)\)", entry, re.IGNORECASE)
                    if ix_m:
                        indexes.append({"columns": [_strip_ident(c) for c in ix_m.group(1).split(",")], "unique": False})
                chk_m = re.search(r"\bCHECK\s*\((.+)\)", entry, re.IGNORECASE)
                if chk_m:
                    checks.append(re.sub(r"\s+", " ", chk_m.group(1).strip()))
                continue

            col_m = re.match(r'^([`"]?[A-Za-z0-9_]+[`"]?)\s+(.+)$', entry, re.DOTALL)
            if not col_m:
                continue
            col_name = _strip_ident(col_m.group(1))
            rest = col_m.group(2).strip()
            type_m = re.match(
                r"^([A-Za-z0-9_ ]+?(?:\([^)]+\))?)(?=\s+(?:NOT\s+NULL|NULL|DEFAULT|PRIMARY\s+KEY|UNIQUE|AUTO_INCREMENT|GENERATED|REFERENCES|CHECK|COMMENT)|$)",
                rest,
                re.IGNORECASE,
            )
            col_type = _normalize_sql_type(type_m.group(1) if type_m else rest.split()[0])
            notnull = bool(re.search(r"\bNOT\s+NULL\b", rest, re.IGNORECASE)) or bool(
                re.search(r"\bPRIMARY\s+KEY\b", rest, re.IGNORECASE)
            )
            def_m = re.search(r"\bDEFAULT\s+([^\s,]+(?:\([^)]*\))?)", rest, re.IGNORECASE)
            columns[col_name] = {
                "type": col_type,
                "notnull": notnull,
                "default": def_m.group(1) if def_m else None,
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
                fks.append(
                    {
                        "from": col_name,
                        "table": _strip_ident(inline_fk_m.group(1)),
                        "to": _strip_ident(inline_fk_m.group(2)),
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
            "foreign_keys": sorted(fks, key=lambda x: (x["from"], x["table"], x["to"])),
            "indexes": sorted(indexes, key=lambda x: (x["unique"], tuple(x["columns"]))),
            "check_constraints": sorted(checks),
            "dialect": dialect,
        }

    # Parse standalone CREATE [UNIQUE] INDEX ... ON table (cols)
    idx_stmt_re = re.compile(
        r"CREATE\s+(UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(]+)\s+ON\s+([^\s(]+)\s*\(([^)]+)\)",
        re.IGNORECASE,
    )
    for m in idx_stmt_re.finditer(sql_text):
        is_uniq = bool(m.group(1))
        idx_name = _strip_ident(m.group(2))
        tbl = _strip_ident(m.group(3))
        cols = [_strip_ident(c.split()[0]) for c in m.group(4).split(",") if c.strip()]
        if tbl in schema:
            schema[tbl]["indexes"].append({"name": idx_name, "columns": cols, "unique": is_uniq})
            schema[tbl]["indexes"].sort(key=lambda x: (x["unique"], tuple(x["columns"])))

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

    # Parse pg_dump style ALTER TABLE ... ADD CONSTRAINT ... PRIMARY KEY / FOREIGN KEY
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

    alter_fk_re = re.compile(
        r"ALTER\s+TABLE\s+(?:ONLY\s+)?([^\s;]+)\s+ADD\s+CONSTRAINT\s+[^\s]+\s+FOREIGN\s+KEY\s*\(([^)]+)\)\s+REFERENCES\s+([^\s(]+)\s*\(([^)]+)\)([^;]*)",
        re.IGNORECASE,
    )
    for m in alter_fk_re.finditer(sql_text):
        tbl = _strip_ident(m.group(1))
        if tbl in schema:
            on_update, on_delete = _extract_fk_actions(m.group(5))
            schema[tbl]["foreign_keys"].append(
                {
                    "from": _strip_ident(m.group(2)),
                    "table": _strip_ident(m.group(3)),
                    "to": _strip_ident(m.group(4)),
                    "on_update": on_update,
                    "on_delete": on_delete,
                }
            )
            schema[tbl]["foreign_keys"].sort(key=lambda x: (x["from"], x["table"], x["to"]))

    return schema


POSTGRES_CATALOG_SQL = """
SELECT json_build_object(
  'tables', (
    SELECT COALESCE(json_object_agg(t.table_name, json_build_object(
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
          'from', kcu.column_name,
          'table', ccu.table_name,
          'to', ccu.column_name,
          'on_update', rc.update_rule,
          'on_delete', rc.delete_rule
        ) ORDER BY kcu.column_name, ccu.table_name), '[]'::json)
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema
        JOIN information_schema.referential_constraints rc ON tc.constraint_name = rc.constraint_name AND tc.table_schema = rc.constraint_schema
        JOIN information_schema.constraint_column_usage ccu ON rc.unique_constraint_name = ccu.constraint_name AND rc.unique_constraint_schema = ccu.constraint_schema
        WHERE tc.constraint_type = 'FOREIGN KEY' AND tc.table_schema = t.table_schema AND tc.table_name = t.table_name
      ),
      'indexes', (
        SELECT COALESCE(json_agg(json_build_object(
          'name', idx_cls.relname,
          'unique', ix.indisunique,
          'columns', ARRAY(SELECT a.attname FROM unnest(ix.indkey) WITH ORDINALITY AS k(attnum, ord) JOIN pg_attribute a ON a.attrelid = tbl_cls.oid AND a.attnum = k.attnum ORDER BY k.ord)
        ) ORDER BY idx_cls.relname), '[]'::json)
        FROM pg_class tbl_cls
        JOIN pg_namespace ns ON ns.oid = tbl_cls.relnamespace
        JOIN pg_index ix ON ix.indrelid = tbl_cls.oid AND NOT ix.indisprimary
        JOIN pg_class idx_cls ON idx_cls.oid = ix.indexrelid
        WHERE ns.nspname = t.table_schema AND tbl_cls.relname = t.table_name
      ),
      'check_constraints', (
        SELECT COALESCE(json_agg(cc.check_clause ORDER BY cc.constraint_name), '[]'::json)
        FROM information_schema.table_constraints tc
        JOIN information_schema.check_constraints cc ON tc.constraint_name = cc.constraint_name AND tc.constraint_schema = cc.constraint_schema
        WHERE tc.constraint_type = 'CHECK' AND tc.table_schema = t.table_schema AND tc.table_name = t.table_name AND cc.check_clause NOT LIKE '%IS NOT NULL'
      )
    )), '{}'::json)
    FROM information_schema.tables t
    WHERE t.table_schema = 'public' AND t.table_type = 'BASE TABLE'
  ),
  'views', (
    SELECT COALESCE(json_object_agg(viewname, regexp_replace(trim(definition), '\\s+', ' ', 'g')), '{}'::json)
    FROM pg_views WHERE schemaname = 'public'
  ),
  'triggers', (
    SELECT COALESCE(json_object_agg(trigger_name, regexp_replace(trim(action_statement), '\\s+', ' ', 'g')), '{}'::json)
    FROM information_schema.triggers WHERE trigger_schema = 'public'
  ),
  'procedures', (
    SELECT COALESCE(json_object_agg(routine_name, routine_type), '{}'::json)
    FROM information_schema.routines WHERE routine_schema = 'public'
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
          'pk', IF(c.COLUMN_KEY = 'PRI', 1, 0),
          'generated', (c.EXTRA LIKE '%GENERATED%')
        )), JSON_OBJECT())
        FROM information_schema.COLUMNS c
        WHERE c.TABLE_SCHEMA = t.TABLE_SCHEMA AND c.TABLE_NAME = t.TABLE_NAME
      ),
      'views', (SELECT COUNT(*) FROM information_schema.VIEWS v WHERE v.TABLE_SCHEMA = t.TABLE_SCHEMA)
    )), JSON_OBJECT())
    FROM information_schema.TABLES t
    WHERE t.TABLE_SCHEMA = DATABASE() AND t.TABLE_TYPE = 'BASE TABLE'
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


def parse_postgres_catalog(catalog: dict[str, Any]) -> dict[str, Any]:
    """Normalize JSON catalog introspection output from PostgreSQL into canonical schema."""
    schema: dict[str, Any] = {}
    for tbl, meta in sorted((catalog.get("tables") or {}).items()):
        if not isinstance(meta, dict):
            continue
        columns, pks = _normalize_catalog_columns(meta.get("columns") or {})
        fks = sorted(
            [
                {
                    "from": str(f["from"]),
                    "table": _strip_ident(str(f["table"])),
                    "to": str(f["to"]),
                    "on_update": str(f.get("on_update") or "NO ACTION").upper(),
                    "on_delete": str(f.get("on_delete") or "NO ACTION").upper(),
                }
                for f in (meta.get("foreign_keys") or [])
                if isinstance(f, dict)
            ],
            key=lambda x: (x["from"], x["table"], x["to"]),
        )
        indexes = sorted(
            [
                {
                    "name": str(ix.get("name") or ""),
                    "columns": [str(c) for c in (ix.get("columns") or [])],
                    "unique": bool(ix.get("unique")),
                }
                for ix in (meta.get("indexes") or [])
                if isinstance(ix, dict)
            ],
            key=lambda x: (x["unique"], tuple(x["columns"]), x["name"]),
        )
        checks = sorted(re.sub(r"\s+", " ", str(c).strip()) for c in (meta.get("check_constraints") or []))
        schema[tbl] = {
            "columns": columns,
            "primary_key": pks,
            "foreign_keys": fks,
            "indexes": indexes,
            "check_constraints": checks,
            "dialect": "pgsql",
        }

    db_objects = {
        "views": {str(k): re.sub(r"\s+", " ", str(v).strip()) for k, v in (catalog.get("views") or {}).items()},
        "triggers": {str(k): re.sub(r"\s+", " ", str(v).strip()) for k, v in (catalog.get("triggers") or {}).items()},
        "procedures": dict(catalog.get("procedures") or {}),
        "unsupported": [{"kind": "extension", "name": str(ext)} for ext in (catalog.get("extensions") or [])],
    }
    if any(db_objects.values()):
        schema["__objects__"] = db_objects
    return schema


def parse_mysql_catalog(catalog: dict[str, Any]) -> dict[str, Any]:
    """Normalize JSON catalog introspection output from MySQL/MariaDB into canonical schema."""
    schema: dict[str, Any] = {}
    for tbl, meta in sorted((catalog.get("tables") or {}).items()):
        if not isinstance(meta, dict):
            continue
        columns, pks = _normalize_catalog_columns(meta.get("columns") or {})
        fks = sorted(
            [
                {
                    "from": str(f["from"]),
                    "table": _strip_ident(str(f["table"])),
                    "to": str(f["to"]),
                    "on_update": str(f.get("on_update") or "NO ACTION").upper(),
                    "on_delete": str(f.get("on_delete") or "NO ACTION").upper(),
                }
                for f in (meta.get("foreign_keys") or [])
                if isinstance(f, dict)
            ],
            key=lambda x: (x["from"], x["table"], x["to"]),
        )
        indexes = sorted(
            [
                {
                    "name": str(ix.get("name") or ""),
                    "columns": [str(c) for c in (ix.get("columns") or [])],
                    "unique": bool(ix.get("unique")),
                }
                for ix in (meta.get("indexes") or [])
                if isinstance(ix, dict)
            ],
            key=lambda x: (x["unique"], tuple(x["columns"]), x["name"]),
        )
        checks = sorted(re.sub(r"\s+", " ", str(c).strip()) for c in (meta.get("check_constraints") or []))
        schema[tbl] = {
            "columns": columns,
            "primary_key": pks,
            "foreign_keys": fks,
            "indexes": indexes,
            "check_constraints": checks,
            "dialect": "mysql",
        }
    db_objects = {
        "views": {str(k): re.sub(r"\s+", " ", str(v).strip()) for k, v in (catalog.get("views") or {}).items()},
        "triggers": {str(k): re.sub(r"\s+", " ", str(v).strip()) for k, v in (catalog.get("triggers") or {}).items()},
        "procedures": dict(catalog.get("procedures") or {}),
        "unsupported": list(catalog.get("unsupported") or []),
    }
    if any(db_objects.values()):
        schema["__objects__"] = db_objects
    return schema


def snapshot_postgres(dsn: str, output_path: Path | None = None) -> dict[str, Any]:
    """Capture consistent repeatable-read catalog schema and row JSON snapshot from PostgreSQL."""
    for tool in ("pg_dump", "psql"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"Required PostgreSQL CLI '{tool}' not installed")

    cat_raw = subprocess.run(
        ["psql", dsn, "-X", "-t", "-A", "-c", POSTGRES_CATALOG_SQL],
        capture_output=True,
        text=True,
        check=False,
    )
    schema: dict[str, Any] = {}
    if cat_raw.returncode == 0 and cat_raw.stdout.strip():
        try:
            schema = parse_postgres_catalog(json.loads(cat_raw.stdout.strip()))
        except json.JSONDecodeError:
            schema = {}

    if not schema:
        ddl = subprocess.run(
            ["pg_dump", "--schema-only", "--no-owner", "--no-privileges", dsn],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        schema = parse_sql_ddl_schema(ddl, dialect="pgsql")

    tables_sorted = sorted(k for k in schema.keys() if not k.startswith("__"))
    data: dict[str, list[dict[str, Any]]] = {tbl: [] for tbl in tables_sorted}
    if tables_sorted:
        sql_lines = ["BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;"]
        for tbl in tables_sorted:
            meta = schema[tbl]
            pks = meta.get("primary_key") or []
            order_by = f" ORDER BY {', '.join(pks)}" if pks else ""
            sql_lines.append(f"SELECT '__LARAVEL_MIGRATE_TBL__:{tbl}';")
            sql_lines.append(f"SELECT row_to_json(t) FROM (SELECT * FROM \"{tbl}\"{order_by}) t;")
        sql_lines.append("COMMIT;")
        out = subprocess.run(
            ["psql", dsn, "-X", "-t", "-A", "-c", "\n".join(sql_lines)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        cur_tbl: str | None = None
        for line in out.splitlines():
            line_s = line.strip()
            if not line_s:
                continue
            if line_s.startswith("__LARAVEL_MIGRATE_TBL__:"):
                cur_tbl = line_s.split(":", 1)[1]
            elif cur_tbl is not None and line_s.startswith("{"):
                data.setdefault(cur_tbl, []).append(json.loads(line_s))

    snap = {"schema_version": 1, "driver": "pgsql", "schema": schema, "data": data}
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")
    return snap


def snapshot_mysql(dsn_or_db: str, output_path: Path | None = None) -> dict[str, Any]:
    """Capture consistent snapshot schema and JSON-encoded row data from MySQL/MariaDB."""
    for tool in ("mysqldump", "mysql"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"Required MySQL CLI '{tool}' not installed")

    ddl = subprocess.run(
        ["mysqldump", "--single-transaction", "--no-data", "--skip-comments", dsn_or_db],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    schema = parse_sql_ddl_schema(ddl, dialect="mysql")

    # Enrich/override columns & generated flags from live information_schema when available
    cat_raw = subprocess.run(
        ["mysql", "--batch", "--raw", "-N", dsn_or_db, "-e", MYSQL_CATALOG_SQL],
        capture_output=True,
        text=True,
        check=False,
    )
    if cat_raw.returncode == 0 and cat_raw.stdout.strip():
        try:
            live_schema = parse_mysql_catalog(json.loads(cat_raw.stdout.strip()))
            for tbl, live_meta in live_schema.items():
                if tbl in schema:
                    schema[tbl]["columns"] = live_meta["columns"] or schema[tbl]["columns"]
                else:
                    schema[tbl] = live_meta
        except json.JSONDecodeError:
            pass

    tables_sorted = sorted(k for k in schema.keys() if not k.startswith("__"))
    data: dict[str, list[dict[str, Any]]] = {tbl: [] for tbl in tables_sorted}
    if tables_sorted:
        sql_parts = [
            "SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ;",
            "START TRANSACTION;",
        ]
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
        out = subprocess.run(
            ["mysql", "--batch", "--raw", "-N", dsn_or_db, "-e", " ".join(sql_parts)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        cur_tbl = None
        for line in out.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith("__LARAVEL_MIGRATE_TBL__:"):
                cur_tbl = s.split(":", 1)[1]
            elif cur_tbl is not None and s.startswith("{"):
                data.setdefault(cur_tbl, []).append(json.loads(s))

    snap = {"schema_version": 1, "driver": "mysql", "schema": schema, "data": data}
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")
    return snap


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
    p_delta.add_argument("--output")

    p_all = sub.add_parser("compare-all", help="Compare both schema continuity and before/after deltas.")
    p_all.add_argument("--source-before", required=True)
    p_all.add_argument("--source-after", required=True)
    p_all.add_argument("--target-before", required=True)
    p_all.add_argument("--target-after", required=True)
    p_all.add_argument("--allow-extra-table", action="append", default=[], help="Explicitly permitted target-only table name.")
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

    args = parser.parse_args(argv)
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
    delta_res = compare_deltas(s_delta, t_delta)

    if args.command == "compare-all":
        schema_res = compare_schemas(
            sa.get("schema", {}),
            ta.get("schema", {}),
            allowed_extra_tables=args.allow_extra_table,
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
