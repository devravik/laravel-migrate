#!/usr/bin/env python3
"""M38 Native Laravel Go / Laravel Rust Code & Migration Generator driven by Audit Artifacts."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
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


def _extract_unique_cols(meta: dict[str, Any]) -> set[str]:
    return {
        str(c)
        for idx_m in (meta.get("indexes") or [])
        if (idx_m.get("unique") or str(idx_m.get("kind") or "").lower() == "unique")
        and len(idx_m.get("columns") or []) == 1
        for c in (idx_m.get("columns") or [])
    }


def _col_go_type(col_name: str, col_meta: dict[str, Any], is_pk: bool) -> tuple[str, bool]:
    """Return (go_type, needs_numeric_import)."""
    t = str(col_meta.get("type") or "VARCHAR").upper()
    nullable = not bool(col_meta.get("notnull", True)) and not is_pk
    base = "string"
    uses_numeric = False
    if is_pk or t in ("BIGSERIAL", "BIGINT", "INT8", "SERIAL", "INTEGER", "INT", "INT4", "SMALLINT", "TINYINT"):
        base = "int64"
    elif "DECIMAL" in t or "NUMERIC" in t:
        base = "numeric.Decimal"
        uses_numeric = True
    elif "BOOL" in t:
        base = "bool"
    elif "TIMESTAMP" in t or "DATETIME" in t or col_name in ("created_at", "updated_at", "deleted_at"):
        base = "time.Time"
    return (f"*{base}" if nullable else base), uses_numeric


def _col_rust_type(col_name: str, col_meta: dict[str, Any], is_pk: bool) -> tuple[str, bool]:
    """Return (rust_type, needs_decimal_import)."""
    t = str(col_meta.get("type") or "VARCHAR").upper()
    nullable = not bool(col_meta.get("notnull", True)) and not is_pk
    base = "String"
    uses_decimal = False
    if is_pk or t in ("BIGSERIAL", "BIGINT", "INT8", "SERIAL", "INTEGER", "INT", "INT4", "SMALLINT", "TINYINT"):
        base = "i64"
    elif "DECIMAL" in t or "NUMERIC" in t:
        base = "Decimal"
        uses_decimal = True
    elif "BOOL" in t:
        base = "bool"
    elif "TIMESTAMP" in t or "DATETIME" in t or col_name in ("created_at", "updated_at", "deleted_at"):
        base = "Timestamp"
    return (f"Option<{base}>" if nullable else base), uses_decimal


def _render_go_schema_column(col_name: str, col_meta: dict[str, Any], is_pk: bool, fk_map: dict[str, dict[str, Any]], unique_cols: set[str]) -> str:
    t = str(col_meta.get("type") or "VARCHAR").upper()
    nullable = not bool(col_meta.get("notnull", True)) and not is_pk
    if col_name == "id" and is_pk:
        return "\t\ttable.ID()"
    if col_name in fk_map:
        fk = fk_map[col_name]
        ref_tbl = fk.get("table") or "users"
        line = f'\t\ttable.ForeignID("{col_name}").References("{ref_tbl}")'
        if nullable:
            line += ".Nullable()"
        on_del = str(fk.get("on_delete") or "").upper()
        if on_del == "CASCADE":
            line += ".CascadeOnDelete()"
        elif on_del == "SET NULL":
            line += ".NullOnDelete()"
        return line
    if t in ("BIGSERIAL", "BIGINT", "INT8"):
        line = f'\t\ttable.BigInteger("{col_name}")'
    elif t in ("INTEGER", "INT", "INT4", "SMALLINT", "TINYINT"):
        line = f'\t\ttable.Integer("{col_name}")'
    elif "DECIMAL" in t or "NUMERIC" in t:
        p, s = _parse_decimal_params(t)
        line = f'\t\ttable.Decimal("{col_name}", {p}, {s})'
    elif "BOOL" in t:
        line = f'\t\ttable.Boolean("{col_name}")'
    elif "TEXT" in t:
        line = f'\t\ttable.Text("{col_name}")'
    elif "TIMESTAMP" in t or "DATETIME" in t:
        line = f'\t\ttable.Timestamp("{col_name}")'
    elif "JSON" in t:
        line = f'\t\ttable.JSON("{col_name}")'
    else:
        line = f'\t\ttable.String("{col_name}")'
        str_len = _parse_varchar_length(t)
        if str_len is not None:
            line += f".Length({str_len})"
    if nullable:
        line += ".Nullable()"
    if col_name in unique_cols:
        line += ".Unique()"
    dflt = col_meta.get("default")
    if dflt is not None and str(dflt).strip() != "":
        d_raw = str(dflt).strip().strip("'\"")
        if t in ("INTEGER", "INT", "INT4", "BIGINT") and re.fullmatch(r"-?\d+", d_raw):
            line += f".Default({d_raw})"
        elif "BOOL" in t and d_raw.lower() in ("true", "false", "0", "1"):
            line += f".Default({'true' if d_raw.lower() in ('true', '1') else 'false'})"
        else:
            line += f'.Default("{d_raw}")'
    return line


def _render_rust_schema_column(col_name: str, col_meta: dict[str, Any], is_pk: bool, fk_map: dict[str, dict[str, Any]], unique_cols: set[str]) -> str:
    t = str(col_meta.get("type") or "VARCHAR").upper()
    nullable = not bool(col_meta.get("notnull", True)) and not is_pk
    if col_name == "id" and is_pk:
        return "            table.id();"
    if col_name in fk_map:
        fk = fk_map[col_name]
        ref_tbl = fk.get("table") or "users"
        line = f'            table.foreign_id("{col_name}")'
        if nullable:
            line += ".nullable()"
        line += f'.references("{ref_tbl}")'
        on_del = str(fk.get("on_delete") or "").upper()
        if on_del == "CASCADE":
            line += ".cascade_on_delete()"
        elif on_del == "SET NULL":
            line += ".null_on_delete()"
        return line + ";"
    if t in ("BIGSERIAL", "BIGINT", "INT8"):
        line = f'            table.big_integer("{col_name}")'
    elif t in ("INTEGER", "INT", "INT4", "SMALLINT", "TINYINT"):
        line = f'            table.integer("{col_name}")'
    elif "DECIMAL" in t or "NUMERIC" in t:
        p, s = _parse_decimal_params(t)
        line = f'            table.decimal("{col_name}", {p}, {s})'
    elif "BOOL" in t:
        line = f'            table.boolean("{col_name}")'
    elif "TEXT" in t:
        line = f'            table.text("{col_name}")'
    elif "TIMESTAMP" in t or "DATETIME" in t:
        line = f'            table.timestamp("{col_name}")'
    elif "JSON" in t:
        line = f'            table.json("{col_name}")'
    else:
        line = f'            table.string("{col_name}")'
        str_len = _parse_varchar_length(t)
        if str_len is not None:
            line += f".length({str_len})"
    if nullable:
        line += ".nullable()"
    if col_name in unique_cols:
        line += ".unique()"
    dflt = col_meta.get("default")
    if dflt is not None and str(dflt).strip() != "":
        d_raw = str(dflt).strip().strip("'\"")
        if t in ("INTEGER", "INT", "INT4", "BIGINT") and re.fullmatch(r"-?\d+", d_raw):
            line += f".default({d_raw})"
        elif "BOOL" in t and d_raw.lower() in ("true", "false", "0", "1"):
            line += f".default({'true' if d_raw.lower() in ('true', '1') else 'false'})"
        else:
            line += f'.default("{d_raw}")'
    return line + ";"


def _collect_rules_for_table(inventory: dict[str, Any], singular_name: str, tbl: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    rr_raw = inventory.get("request_rules") or {}
    if isinstance(rr_raw, dict):
        items = [{"file": k, "rules": v} for k, v in rr_raw.items() if isinstance(v, dict)]
    else:
        items = [r for r in rr_raw if isinstance(r, dict)]
    for rr in items:
        f_low = str(rr.get("file") or "").lower()
        if singular_name in f_low or tbl.lower() in f_low:
            for field, r_str in (rr.get("rules") or {}).items():
                parts = []
                for p in str(r_str).split("|"):
                    cleaned = p.strip().strip("'\"").strip()
                    if cleaned:
                        parts.append(cleaned)
                out[str(field)] = parts
    return out


def _detect_api_resources(inventory: dict[str, Any], app_tables: dict[str, Any]) -> list[str]:
    """Identify resource table names exposed over API routes cleanly."""
    matched: list[str] = []
    routes = inventory.get("routes") or []
    route_uris = [str(r.get("uri") or "").strip("/") for r in routes]
    for tbl in app_tables:
        if any(tbl == u.split("/")[-1] or f"/{tbl}" in f"/{u}" for u in route_uris):
            matched.append(tbl)
    return matched


def generate_from_audit(
    audit_dir: Path | str,
    target_dir: Path | str,
    kind: str,
) -> dict[str, Any]:
    """Generate native Go (`go.laravel.com`) or Rust (`laravel-rust`) migrations, models, handlers, routes, and feature tests from audit JSON."""
    if kind not in ("go", "rust"):
        raise ValueError(f"Unsupported target kind: {kind}")

    a_root = Path(audit_dir).resolve()
    t_root = Path(target_dir).resolve()
    inventory = json.loads((a_root / "inventory.json").read_text(encoding="utf-8"))
    database = json.loads((a_root / "database.json").read_text(encoding="utf-8"))

    eff_raw: dict[str, Any] = database.get("effective_schema") or {}
    eff_tables: dict[str, Any] = eff_raw.get("tables") if isinstance(eff_raw.get("tables"), dict) else eff_raw
    app_tables = {
        tbl: meta
        for tbl, meta in eff_tables.items()
        if tbl not in FRAMEWORK_MANAGED_TABLES
    }
    mig_files = list(database.get("migrations") or [])
    generated_files: list[str] = []

    if kind == "go":
        mod_name = _read_go_module_name(t_root)
        mig_dir = t_root / "database" / "migrations"
        mig_dir.mkdir(parents=True, exist_ok=True)
        reg_entries: list[tuple[str, str]] = []
        existing_migs = mig_dir / "migrations.go"
        if existing_migs.is_file():
            for m in re.finditer(r'\{\s*Name:\s*"([^"]+)",\s*Run:\s*([A-Za-z0-9_]+)\s*\}', existing_migs.read_text(encoding="utf-8")):
                reg_entries.append((m.group(1), m.group(2)))

        # Emit one forward-only Go migration per app table cleanly preserving timeline prefixes where available
        for idx, (tbl, meta) in enumerate(app_tables.items(), start=1):
            ts_stem = f"2026_12_05_{idx:06d}_create_{tbl}_table"
            for mf in mig_files:
                stem = Path(mf).stem
                if f"create_{tbl}_table" in stem or f"_{tbl}" in stem:
                    ts_stem = stem
                    break
            fn_name = f"create{_pascal_case(tbl)}Table"
            pk_set = set(meta.get("primary_key") or [])
            fk_map: dict[str, dict[str, Any]] = {}
            for fk in meta.get("foreign_keys") or []:
                for fc in fk.get("columns") or ([fk["from"]] if fk.get("from") else []):
                    fk_map[str(fc)] = fk
            unique_cols = _extract_unique_cols(meta)
            cols = meta.get("columns") or {}
            has_timestamps = "created_at" in cols and "updated_at" in cols
            lines: list[str] = [
                "package migrations",
                "",
                "import (",
                '\t"context"',
                "",
                '\t"go.laravel.com/schema"',
                ")",
                "",
                f"func {fn_name}(ctx context.Context) error {{",
                f'\treturn schema.Create(ctx, "{tbl}", func(table *schema.Blueprint) {{',
            ]
            for col_name, col_meta in cols.items():
                if has_timestamps and col_name in ("created_at", "updated_at"):
                    continue
                lines.append(_render_go_schema_column(col_name, col_meta, col_name in pk_set, fk_map, unique_cols))
            if has_timestamps:
                lines.append("\t\ttable.Timestamps()")
            lines.extend(["\t})", "}"])
            out_mig = mig_dir / f"{ts_stem}.go"
            out_mig.write_text("\n".join(lines) + "\n", encoding="utf-8")
            generated_files.append(out_mig.relative_to(t_root).as_posix())
            if all(existing_name != ts_stem for existing_name, _ in reg_entries):
                reg_entries.append((ts_stem, fn_name))

        reg_lines = [
            "package migrations",
            "",
            'import "go.laravel.com/db"',
            "",
            "var All = []db.Migration{",
            *[f'\t{{Name: "{n}", Run: {f}}},' for n, f in reg_entries],
            "}",
        ]
        existing_migs.write_text("\n".join(reg_lines) + "\n", encoding="utf-8")
        generated_files.append(existing_migs.relative_to(t_root).as_posix())

        # Emit Go models for every app table
        models_dir = t_root / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        for tbl, meta in app_tables.items():
            sing = _singular(tbl)
            m_name = _pascal_case(sing)
            pk_set = set(meta.get("primary_key") or [])
            cols = meta.get("columns") or {}
            uses_time = any(
                "TIMESTAMP" in str(cm.get("type") or "").upper()
                or "DATETIME" in str(cm.get("type") or "").upper()
                or cn in ("created_at", "updated_at", "deleted_at")
                for cn, cm in cols.items()
            )
            uses_numeric = any(
                "DECIMAL" in str(cm.get("type") or "").upper() or "NUMERIC" in str(cm.get("type") or "").upper()
                for cm in cols.values()
            )
            m_lines = ["package models", ""]
            imps: list[str] = []
            if uses_time:
                imps.append('\t"time"')
            if uses_numeric:
                if imps:
                    imps.append("")
                imps.append('\t"go.laravel.com/numeric"')
            if imps:
                m_lines.extend(["import (", *imps, ")", ""])
            m_lines.append(f"type {m_name} struct {{")
            for cn, cm in cols.items():
                go_t, _ = _col_go_type(cn, cm, cn in pk_set)
                f_pascal = _pascal_case(cn)
                dflt_tag = ' db:",default"' if cm.get("default") is not None else ""
                m_lines.append(f'\t{f_pascal} {go_t} `json:"{cn}"{dflt_tag}`')
            m_lines.append("}")
            out_m = models_dir / f"{sing}.go"
            out_m.write_text("\n".join(m_lines) + "\n", encoding="utf-8")
            generated_files.append(out_m.relative_to(t_root).as_posix())

        # Emit native Go API handlers, validation structs, transaction writes, routes & tests
        res_tables = _detect_api_resources(inventory, app_tables)
        route_imports: list[str] = []
        route_regs: list[str] = []
        for tbl in res_tables:
            meta = app_tables[tbl]
            sing = _singular(tbl)
            m_name = _pascal_case(sing)
            pkg = re.sub(r"[^a-z0-9]+", "", tbl.lower()) or "items"
            cols = meta.get("columns") or {}
            pk_set = set(meta.get("primary_key") or [])
            unique_cols = _extract_unique_cols(meta)
            col_rules = _collect_rules_for_table(inventory, sing, tbl)

            writable_cols = [
                (cn, cm)
                for cn, cm in cols.items()
                if cn not in pk_set and cn not in ("created_at", "updated_at", "deleted_at")
            ]
            has_numeric = any("DECIMAL" in str(cm.get("type") or "").upper() or "NUMERIC" in str(cm.get("type") or "").upper() for _, cm in writable_cols)
            h_dir = t_root / "handlers" / pkg
            h_dir.mkdir(parents=True, exist_ok=True)
            h_imps = [
                '\t"context"',
                "",
                '\t"go.laravel.com/db"',
                '\t"go.laravel.com/model"',
            ]
            if has_numeric:
                h_imps.append('\t"go.laravel.com/numeric"')
            if writable_cols:
                h_imps.extend(['\t"go.laravel.com/validation"', '\t"go.laravel.com/validation/rule"'])
            h_imps.extend([
                '\t"go.laravel.com/web"',
                "",
                f'\t"{mod_name}/models"',
            ])

            form_fields: list[str] = []
            rule_lines: list[str] = []
            assign_lines: list[str] = []
            sample_valid_map: list[str] = []
            sample_invalid_field = writable_cols[0][0] if writable_cols else "name"
            for cn, cm in writable_cols:
                go_t, is_num = _col_go_type(cn, cm, False)
                fp = _pascal_case(cn)
                form_fields.append(f'\t{fp} {go_t} `json:"{cn}"`')
                f_rules: list[str] = []
                raw_rs = col_rules.get(cn, [])
                if bool(cm.get("notnull", True)) or "required" in raw_rs:
                    f_rules.append("rule.Required")
                if any(r.startswith("min:") for r in raw_rs):
                    min_raw = next(r.split(":", 1)[1] for r in raw_rs if r.startswith("min:"))
                    min_m = re.match(r"-?\d+", min_raw)
                    if min_m:
                        f_rules.append(f"rule.Min({min_m.group(0)})")
                elif "INT" in str(cm.get("type") or "").upper():
                    f_rules.append("rule.Min(1)")
                if cn in unique_cols or any(r.startswith("unique:") for r in raw_rs):
                    f_rules.append(f"model.Unique[models.{m_name}]()")
                if not f_rules:
                    f_rules.append("rule.Required")
                rule_lines.append(f"\t\trule.Field(&f.{fp}, {', '.join(f_rules)}),")
                assign_lines.append(f"{fp}: form.{fp}")
                if is_num:
                    sample_valid_map.append(f'"{cn}": "19.90"')
                elif go_t in ("int64", "int"):
                    sample_valid_map.append(f'"{cn}": 2')
                elif go_t == "bool":
                    sample_valid_map.append(f'"{cn}": true')
                else:
                    sample_valid_map.append(f'"{cn}": "GEN-101"')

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
                        f"func (f *Store{m_name}) Rules() validation.Rules {{",
                        "\treturn validation.For(f,",
                        *rule_lines,
                        "\t)",
                        "}",
                        "",
                    ]
                )
            h_lines.extend(
                [
                    "func Index(r *web.Request) *web.Response {",
                    f'\titems, err := model.Query[models.{m_name}]().OrderBy("id").Get(r)',
                    "\tif err != nil {",
                    "\t\treturn web.Fail(err)",
                    "\t}",
                    "\tif items == nil {",
                    f"\t\titems = make([]models.{m_name}, 0)",
                    "\t}",
                    f'\treturn web.JSON(map[string]any{{"{tbl}": items}})',
                    "}",
                    "",
                    "func Store(r *web.Request) *web.Response {",
                ]
            )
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
            h_lines.extend(
                [
                    f"\tcreated, err := db.TransactionValue(r, func(ctx context.Context) (models.{m_name}, error) {{",
                    f"\t\titem := models.{m_name}{{{', '.join(assign_lines)}}}",
                    "\t\tif err := model.Create(ctx, &item); err != nil {",
                    f"\t\t\treturn models.{m_name}{{}}, err",
                    "\t\t}",
                    "\t\treturn item, nil",
                    "\t})",
                    "\tif err != nil {",
                    "\t\treturn web.Fail(err)",
                    "\t}",
                    "\treturn web.Created(created)",
                    "}",
                ]
            )
            out_h = h_dir / f"{pkg}.go"
            out_h.write_text("\n".join(h_lines) + "\n", encoding="utf-8")
            generated_files.append(out_h.relative_to(t_root).as_posix())
            route_imports.append(f'\t"{mod_name}/handlers/{pkg}"')
            route_regs.append(f'\tapi.Get("/{tbl}", {pkg}.Index)')
            route_regs.append(f'\tapi.Post("/{tbl}", {pkg}.Store)')

            # Native feature test (Go)
            feat_test_dir = t_root / "tests" / "feature"
            feat_test_dir.mkdir(parents=True, exist_ok=True)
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
                f'\tclient.GetJSON("/api/{tbl}").AssertOK()',
                f'\tclient.PostJSON("/api/{tbl}", map[string]any{{{", ".join(sample_valid_map)}}}).AssertCreated()',
                f'\tclient.PostJSON("/api/{tbl}", map[string]any{{"{sample_invalid_field}": ""}}).AssertStatus(422)',
                "}",
            ]
            out_t = feat_test_dir / f"{pkg}_test.go"
            out_t.write_text("\n".join(t_lines) + "\n", encoding="utf-8")
            generated_files.append(out_t.relative_to(t_root).as_posix())

        if route_regs:
            api_go = t_root / "routes" / "api.go"
            api_go.parent.mkdir(parents=True, exist_ok=True)
            api_lines = [
                "package routes",
                "",
                "import (",
                '\tlaravel "go.laravel.com"',
                '\t"go.laravel.com/config"',
                '\t"go.laravel.com/routing"',
                '\t"go.laravel.com/web"',
                "",
                *route_imports,
                ")",
                "",
                "func API(route *routing.Router, cfg *config.Config) {",
                '\troute.Get("/version", version)',
                "\tapi := route.Middleware(web.MiddlewareFunc(func(r *web.Request, next web.Next) *web.Response {",
                '\t\treturn next(r).WithHeader("Cache-Control", "no-cache, private").WithHeader("Access-Control-Allow-Origin", "*")',
                "\t}))",
                *route_regs,
                "}",
                "",
                "func version(*web.Request) *web.Response {",
                '\treturn web.JSON(map[string]string{"laravel": laravel.Version})',
                "}",
            ]
            api_go.write_text("\n".join(api_lines) + "\n", encoding="utf-8")
            generated_files.append(api_go.relative_to(t_root).as_posix())

        gofmt = shutil.which("gofmt")
        if gofmt and generated_files:
            subprocess.run(
                [gofmt, "-w", *[str(t_root / rel) for rel in generated_files if rel.endswith(".go")]],
                check=False,
                capture_output=True,
                text=True,
            )

    else:
        # Rust native generator (`laravel-rust`)
        mig_dir = t_root / "database" / "migrations"
        mig_dir.mkdir(parents=True, exist_ok=True)
        for idx, (tbl, meta) in enumerate(app_tables.items(), start=1):
            ts_stem = f"2026_12_05_{idx:06d}_create_{tbl}_table"
            for mf in mig_files:
                stem = Path(mf).stem
                if f"create_{tbl}_table" in stem or f"_{tbl}" in stem:
                    ts_stem = stem
                    break
            pk_set = set(meta.get("primary_key") or [])
            fk_map: dict[str, dict[str, Any]] = {}
            for fk in meta.get("foreign_keys") or []:
                for fc in fk.get("columns") or ([fk["from"]] if fk.get("from") else []):
                    fk_map[str(fc)] = fk
            unique_cols = _extract_unique_cols(meta)
            cols = meta.get("columns") or {}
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
                r_lines.append(_render_rust_schema_column(col_name, col_meta, col_name in pk_set, fk_map, unique_cols))
            if has_timestamps:
                r_lines.append("            table.timestamps();")
            r_lines.extend(["        })", "        .await", "}"])
            out_mig = mig_dir / f"{ts_stem}.rs"
            out_mig.write_text("\n".join(r_lines) + "\n", encoding="utf-8")
            generated_files.append(out_mig.relative_to(t_root).as_posix())

        # Emit Rust models under src/models/ and update src/models/mod.rs
        models_dir = t_root / "src" / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        mod_rs = models_dir / "mod.rs"
        mod_exports = mod_rs.read_text(encoding="utf-8") if mod_rs.is_file() else ""
        for tbl, meta in app_tables.items():
            sing = _singular(tbl)
            m_name = _pascal_case(sing)
            pk_set = set(meta.get("primary_key") or [])
            cols = meta.get("columns") or {}
            uses_ts = any(
                "TIMESTAMP" in str(cm.get("type") or "").upper()
                or "DATETIME" in str(cm.get("type") or "").upper()
                or cn in ("created_at", "updated_at", "deleted_at")
                for cn, cm in cols.items()
            )
            uses_dec = any(
                "DECIMAL" in str(cm.get("type") or "").upper() or "NUMERIC" in str(cm.get("type") or "").upper()
                for cm in cols.values()
            )
            rm_lines = ["use laravel::model::model;"]
            if uses_dec:
                rm_lines.append("use laravel::numeric::Decimal;")
            if uses_ts:
                rm_lines.append("use laravel::time::Timestamp;")
            rm_lines.extend(["", "#[model]", f"pub struct {m_name} {{"])
            for cn, cm in cols.items():
                rust_t, _ = _col_rust_type(cn, cm, cn in pk_set)
                if cm.get("default") is not None:
                    rm_lines.append("    #[default]")
                rm_lines.append(f"    pub {cn}: {rust_t},")
            rm_lines.append("}")
            out_rm = models_dir / f"{sing}.rs"
            out_rm.write_text("\n".join(rm_lines) + "\n", encoding="utf-8")
            generated_files.append(out_rm.relative_to(t_root).as_posix())
            if f"pub mod {sing};" not in mod_exports:
                mod_exports += f"\npub mod {sing};\npub use {sing}::{m_name};\n"
        mod_rs.write_text(mod_exports.lstrip("\n"), encoding="utf-8")
        generated_files.append(mod_rs.relative_to(t_root).as_posix())

        # Emit Rust API handlers, Valid<T>, transactions, routes & integration tests
        res_tables = _detect_api_resources(inventory, app_tables)
        handlers_dir = t_root / "src" / "http" / "handlers"
        handlers_dir.mkdir(parents=True, exist_ok=True)
        h_mod_rs = handlers_dir / "mod.rs"
        h_mod_txt = h_mod_rs.read_text(encoding="utf-8") if h_mod_rs.is_file() else ""
        r_route_imports: list[str] = []
        r_route_regs: list[str] = []

        for tbl in res_tables:
            meta = app_tables[tbl]
            sing = _singular(tbl)
            m_name = _pascal_case(sing)
            mod_slug = re.sub(r"[^a-z0-9_]+", "_", tbl.lower()) or "items"
            cols = meta.get("columns") or {}
            pk_set = set(meta.get("primary_key") or [])
            unique_cols = _extract_unique_cols(meta)
            col_rules = _collect_rules_for_table(inventory, sing, tbl)
            writable_cols = [
                (cn, cm)
                for cn, cm in cols.items()
                if cn not in pk_set and cn not in ("created_at", "updated_at", "deleted_at")
            ]
            has_dec = any("DECIMAL" in str(cm.get("type") or "").upper() or "NUMERIC" in str(cm.get("type") or "").upper() for _, cm in writable_cols)
            input_fields: list[str] = []
            sample_json_fields: list[str] = []
            first_field = writable_cols[0][0] if writable_cols else "name"
            for cn, cm in writable_cols:
                rt, is_dec = _col_rust_type(cn, cm, False)
                v_attrs: list[str] = []
                raw_rs = col_rules.get(cn, [])
                if bool(cm.get("notnull", True)) or "required" in raw_rs:
                    v_attrs.append("required")
                if any(r.startswith("min:") for r in raw_rs):
                    min_raw = next(r.split(":", 1)[1] for r in raw_rs if r.startswith("min:"))
                    min_m = re.match(r"-?\d+", min_raw)
                    if min_m:
                        v_attrs.append(f"min_value({min_m.group(0)})")
                elif "INT" in str(cm.get("type") or "").upper():
                    v_attrs.append("min_value(1)")
                if cn in unique_cols or any(r.startswith("unique:") for r in raw_rs):
                    v_attrs.append(f"unique({m_name}::{cn})")
                if not v_attrs:
                    v_attrs.append("required")
                input_fields.append(f"    #[validate({', '.join(v_attrs)})]")
                input_fields.append(f"    pub {cn}: {rt},")
                if is_dec:
                    sample_json_fields.append(f'"{cn}": "19.90"')
                elif rt == "i64":
                    sample_json_fields.append(f'"{cn}": 2')
                elif rt == "bool":
                    sample_json_fields.append(f'"{cn}": true')
                else:
                    sample_json_fields.append(f'"{cn}": "GEN-101"')

            rh_lines = [
                "use laravel::db;",
                "use laravel::http::Created;",
                "use laravel::model::create;",
            ]
            if has_dec:
                rh_lines.append("use laravel::numeric::Decimal;")
            rh_lines.extend([
                "use laravel::prelude::*;",
                "use serde_json::json;",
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
                ])
            rh_lines.extend([
                "pub async fn index() -> laravel::Result<Response> {",
                f'    let items: Vec<{m_name}> = {m_name}::query().order_by("id").get().await?;',
                f'    Ok(Json(json!({{ "{tbl}": items }})).into_response())',
                "}",
                "",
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
            out_rh = handlers_dir / f"{mod_slug}.rs"
            out_rh.write_text("\n".join(rh_lines) + "\n", encoding="utf-8")
            generated_files.append(out_rh.relative_to(t_root).as_posix())
            if f"pub mod {mod_slug};" not in h_mod_txt:
                h_mod_txt += f"\npub mod {mod_slug};\n"

            r_route_imports.append(f"use crate::http::handlers::{mod_slug};")
            r_route_regs.append(f'        route.get("/{tbl}", {mod_slug}::index);')
            r_route_regs.append(f'        route.post("/{tbl}", {mod_slug}::store);')

            # Native Rust feature test
            rust_test_dir = t_root / "tests"
            rust_test_dir.mkdir(parents=True, exist_ok=True)
            rt_lines = [
                "use laravel::testing::prelude::*;",
                "",
                "#[laravel::test]",
                f"async fn {mod_slug}_workflow_parity(app: Application) {{",
                f'    app.get("/api/{tbl}").await.assert_ok();',
                f'    app.post("/api/{tbl}").json(json!({{ {", ".join(sample_json_fields)} }})).await.assert_created();',
                f'    app.post("/api/{tbl}").json(json!({{ "{first_field}": "" }})).await.assert_unprocessable();',
                "}",
            ]
            out_rt = rust_test_dir / f"{mod_slug}.rs"
            out_rt.write_text("\n".join(rt_lines) + "\n", encoding="utf-8")
            generated_files.append(out_rt.relative_to(t_root).as_posix())

        h_mod_rs.write_text(h_mod_txt.lstrip("\n"), encoding="utf-8")
        generated_files.append(h_mod_rs.relative_to(t_root).as_posix())

        if r_route_regs:
            api_rs = t_root / "src" / "routes" / "api.rs"
            api_rs.parent.mkdir(parents=True, exist_ok=True)
            api_lines = [
                "use laravel::http::{Next, Request, Response, middleware};",
                "use laravel::prelude::*;",
                "use serde_json::json;",
                "",
                *r_route_imports,
                "",
                "#[middleware]",
                "async fn laravel_api_headers(request: Request, next: Next) -> Response {",
                "    next.run(request)",
                "        .await",
                '        .with_header("cache-control", "no-cache, private")',
                '        .with_header("access-control-allow-origin", "*")',
                "}",
                "",
                "pub fn routes(route: &mut Router) {",
                '    route.get("/version", async || Json(json!({ "laravel": laravel::VERSION })));',
                "    route.middleware(laravel_api_headers).group(|route| {",
                *r_route_regs,
                "    });",
                "    route.fallback(async || laravel::abort(404));",
                "}",
            ]
            api_rs.write_text("\n".join(api_lines) + "\n", encoding="utf-8")
            generated_files.append(api_rs.relative_to(t_root).as_posix())

        rustfmt = shutil.which("rustfmt")
        if rustfmt and generated_files:
            subprocess.run(
                [rustfmt, *[str(t_root / rel) for rel in generated_files if rel.endswith(".rs")]],
                check=False,
                capture_output=True,
                text=True,
            )

    return {
        "kind": kind,
        "target_dir": str(t_root),
        "generated_files": sorted(generated_files),
        "tables_migrated": sorted(app_tables.keys()),
    }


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
        out.write_text(
            "\n".join(
                [
                    "package middleware",
                    "",
                    "import (",
                    '\t"crypto/sha256"',
                    '\t"crypto/subtle"',
                    '\t"encoding/hex"',
                    '\t"strconv"',
                    '\t"strings"',
                    "",
                    '\t"go.laravel.com/db"',
                    '\t"go.laravel.com/web"',
                    ")",
                    "",
                    "type sanctumTokenRow struct {",
                    '\tTokenableID int64  `db:"tokenable_id"`',
                    '\tToken       string `db:"token"`',
                    "}",
                    "",
                    "// RequireSanctumBearer authenticates Laravel Sanctum `{id}|{plainText}` tokens against personal_access_tokens.",
                    "func RequireSanctumBearer() web.Middleware {",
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
                    '\t\t\t"SELECT tokenable_id, token FROM personal_access_tokens WHERE id = ? AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)",',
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
                    '\t\t_, _ = db.Exec(r, "UPDATE personal_access_tokens SET last_used_at = CURRENT_TIMESTAMP WHERE id = ?", tokenID)',
                    "\t\treturn next(r)",
                    "\t})",
                    "}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        written.append(out.relative_to(t_root).as_posix())
        gofmt = shutil.which("gofmt")
        if gofmt:
            subprocess.run([gofmt, "-w", str(out)], check=False, capture_output=True, text=True)
    else:
        mw_dir = t_root / "src" / "http" / "middleware"
        mw_dir.mkdir(parents=True, exist_ok=True)
        out = mw_dir / "sanctum.rs"
        out.write_text(
            "\n".join(
                [
                    "use laravel::db;",
                    "use laravel::http::{Next, Request, Response, middleware};",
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
                    "    for chunk in data.chunks_exact(64) {",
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
                    "#[middleware]",
                    "pub async fn require_sanctum_bearer(request: Request, next: Next) -> laravel::Result<Response> {",
                    '    let raw = request.header("authorization").unwrap_or("").trim();',
                    '    let Some(token) = raw.strip_prefix("Bearer ").map(str::trim) else { laravel::abort!(401); };',
                    "    let Some((id_str, secret)) = token.split_once('|') else { laravel::abort!(401); };",
                    "    let Ok(token_id) = id_str.parse::<i64>() else { laravel::abort!(401); };",
                    "    if token_id <= 0 || secret.is_empty() { laravel::abort!(401); }",
                    "    let stored: Option<String> = db::query!(",
                    '        "SELECT token FROM personal_access_tokens WHERE id = {token_id} AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)"',
                    "    ).scalar::<String>().await?;",
                    "    let Some(stored_hex) = stored else { laravel::abort!(401); };",
                    "    let expected_hex = sha256_hex(secret.as_bytes());",
                    "    if !constant_time_eq(expected_hex.as_bytes(), stored_hex.to_ascii_lowercase().as_bytes()) {",
                    "        laravel::abort!(401);",
                    "    }",
                    '    let _ = db::query!("UPDATE personal_access_tokens SET last_used_at = CURRENT_TIMESTAMP WHERE id = {token_id}").update().await;',
                    "    Ok(next.run(request).await)",
                    "}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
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

    args = parser.parse_args(argv)
    res = generate_from_audit(Path(args.audit_dir), Path(args.target), args.kind)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
