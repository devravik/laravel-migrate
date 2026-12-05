#!/usr/bin/env python3
"""Deterministic read-only static auditor for Laravel PHP applications."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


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
MODEL_FILLABLE_RE = re.compile(r"\$fillable\s*=\s*\[([^\]]*)\]", re.DOTALL)
MODEL_CASTS_RE = re.compile(r"(?:\$casts\s*=\s*\[|function\s+casts\s*\([^)]*\)\s*(?::\s*array)?\s*\{\s*return\s*\[)([^\]]*)\]", re.DOTALL)
RULE_ENTRY_RE = re.compile(r"['\"]([a-zA-Z0-9_.*-]+)['\"]\s*=>\s*([^,\n\]]+)")
POLICY_METHOD_RE = re.compile(r"public\s+function\s+([a-zA-Z0-9_]+)\s*\(")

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


def _extract_group_blocks(text: str) -> list[tuple[int, int, str, list[str]]]:
    """Locate Route::prefix(...)->...->group(function () { ... }) blocks with brace ranges."""
    blocks: list[tuple[int, int, str, list[str]]] = []
    group_re = re.compile(r"Route::([^\n;]*?)->group\s*\(\s*function\s*\([^)]*\)\s*\{", re.DOTALL)
    for m in group_re.finditer(text):
        chain = m.group(1)
        prefix_m = re.search(r"prefix\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", chain)
        prefix = prefix_m.group(1) if prefix_m else ""
        mw_m = re.search(r"middleware\s*\(\s*(\[[^\]]+\]|['\"][^'\"]+['\"])\s*\)", chain)
        middleware: list[str] = []
        if mw_m:
            middleware = re.findall(r"['\"]([^'\"]+)['\"]", mw_m.group(1))
        start = m.end()
        depth = 1
        i = start
        while i < len(text) and depth > 0:
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
            i += 1
        blocks.append((start, i - 1, prefix, middleware))
    return blocks


def inspect_routes_static(source_dir: Path) -> list[dict[str, Any]]:
    routes_dir = source_dir / "routes"
    if not routes_dir.is_dir():
        return []

    discovered: list[dict[str, Any]] = []
    for route_file in sorted(routes_dir.glob("*.php")):
        text = _read_text(route_file)
        rel = route_file.relative_to(source_dir).as_posix()
        base_prefix = "/api" if route_file.name == "api.php" else ""
        groups = _extract_group_blocks(text)

        for match in ROUTE_CALL_RE.finditer(text):
            pos = match.start()
            method, raw_uri = match.groups()
            active_prefixes = [base_prefix] if base_prefix else []
            active_mw: list[str] = ["api"] if route_file.name == "api.php" else ["web"]
            for g_start, g_end, g_prefix, g_mw in groups:
                if g_start <= pos <= g_end:
                    if g_prefix:
                        active_prefixes.append(g_prefix)
                    active_mw.extend(g_mw)

            full_prefix = "/".join(p.strip("/") for p in active_prefixes if p.strip("/"))
            method_l = method.lower()
            if method_l in ("resource", "apiresource"):
                actions = API_RESOURCE_ACTIONS if method_l == "apiresource" else RESOURCE_ACTIONS
                base_uri = _join_uri(full_prefix, raw_uri)
                for http_m, suffix, action_name in actions:
                    discovered.append(
                        {
                            "file": rel,
                            "method": http_m,
                            "uri": f"{base_uri}{suffix}",
                            "action": action_name,
                            "middleware": sorted(set(active_mw)),
                        }
                    )
            else:
                discovered.append(
                    {
                        "file": rel,
                        "method": method_l,
                        "uri": _join_uri(full_prefix, raw_uri),
                        "middleware": sorted(set(active_mw)),
                    }
                )
    return discovered


def _inspect_routes_artisan(source_dir: Path) -> list[dict[str, Any]] | None:
    if not (source_dir / "artisan").is_file() or not (source_dir / "vendor").is_dir():
        return None
    php_exe = shutil.which("php")
    if not php_exe:
        return None
    proc = subprocess.run(
        [php_exe, "artisan", "route:list", "--json"],
        cwd=str(source_dir),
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


def inspect_routes(source_dir: Path, run_artisan: bool = False) -> tuple[list[dict[str, Any]], str]:
    if run_artisan:
        artisan_routes = _inspect_routes_artisan(source_dir)
        if artisan_routes is not None:
            return artisan_routes, "artisan"
    return inspect_routes_static(source_dir), "static"


def inspect_requests_and_policies(source_dir: Path) -> tuple[dict[str, Any], dict[str, list[str]], dict[str, Any]]:
    request_rules: dict[str, Any] = {}
    for rel in _list_php_files(source_dir, "app/Http/Requests"):
        text = _read_text(source_dir / rel)
        rules = {k: v.strip() for k, v in RULE_ENTRY_RE.findall(text)}
        if rules:
            request_rules[rel] = rules

    policy_abilities: dict[str, list[str]] = {}
    for rel in _list_php_files(source_dir, "app/Policies"):
        text = _read_text(source_dir / rel)
        methods = [m for m in POLICY_METHOD_RE.findall(text) if not m.startswith("__")]
        if methods:
            policy_abilities[rel] = methods

    model_details: dict[str, Any] = {}
    for rel in _list_php_files(source_dir, "app/Models"):
        text = _read_text(source_dir / rel)
        tbl_m = MODEL_TABLE_RE.search(text)
        fill_m = MODEL_FILLABLE_RE.search(text)
        casts_m = MODEL_CASTS_RE.search(text)
        fillable = re.findall(r"['\"]([^'\"]+)['\"]", fill_m.group(1)) if fill_m else []
        casts = {k: v.strip().strip("'\"") for k, v in RULE_ENTRY_RE.findall(casts_m.group(1))} if casts_m else {}
        model_details[rel] = {
            "table": tbl_m.group(1) if tbl_m else None,
            "fillable": fillable,
            "casts": casts,
            "soft_deletes": "SoftDeletes" in text,
        }

    return request_rules, policy_abilities, model_details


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
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip("\"'")
            env_keys.append(key)
            if key in ("DB_CONNECTION", "DB_PORT", "CACHE_STORE", "CACHE_DRIVER", "QUEUE_CONNECTION", "SESSION_DRIVER"):
                db_meta[key] = val
            elif key == "DB_DATABASE" and not SECRET_ENV_PATTERNS.search(key):
                db_meta[key] = val

    migrations = _list_php_files(source_dir, "database/migrations")
    created_tables: list[str] = []
    altered_tables: list[str] = []
    for mig in migrations:
        text = _read_text(source_dir / mig)
        created_tables.extend(SCHEMA_CREATE_RE.findall(text))
        altered_tables.extend(SCHEMA_TABLE_RE.findall(text))

    models = _list_php_files(source_dir, "app/Models")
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
        "created_tables": sorted(set(created_tables)),
        "altered_tables": sorted(set(altered_tables)),
        "explicit_model_tables": model_tables,
        "seeders": _list_php_files(source_dir, "database/seeders"),
        "factories": _list_php_files(source_dir, "database/factories"),
    }


def audit_laravel_app(
    source_dir: Path,
    output_dir: Path | None = None,
    run_artisan: bool = False,
) -> dict[str, Any]:
    """Perform complete read-only audit of a Laravel PHP project."""
    src = source_dir.resolve()
    if not (src / "composer.json").is_file():
        raise FileNotFoundError(f"composer.json not found in {src}")

    packages = inspect_packages(src)
    routes, route_source = inspect_routes(src, run_artisan=run_artisan)
    database = inspect_database(src)
    request_rules, policy_abilities, model_details = inspect_requests_and_policies(src)

    inventory = {
        "source_path": str(src),
        "app_name": src.name,
        "route_discovery_mode": route_source,
        "routes": routes,
        "controllers": _list_php_files(src, "app/Http/Controllers"),
        "requests": _list_php_files(src, "app/Http/Requests"),
        "request_rules": request_rules,
        "middleware": _list_php_files(src, "app/Http/Middleware"),
        "models": _list_php_files(src, "app/Models"),
        "model_details": model_details,
        "policies": _list_php_files(src, "app/Policies"),
        "policy_abilities": policy_abilities,
        "services": _list_php_files(src, "app/Services"),
        "actions": _list_php_files(src, "app/Actions"),
        "jobs": _list_php_files(src, "app/Jobs"),
        "events": _list_php_files(src, "app/Events"),
        "listeners": _list_php_files(src, "app/Listeners"),
        "mail": _list_php_files(src, "app/Mail"),
        "notifications": _list_php_files(src, "app/Notifications"),
        "commands": _list_php_files(src, "app/Console/Commands"),
        "tests": {
            "feature": _list_php_files(src, "tests/Feature"),
            "unit": _list_php_files(src, "tests/Unit"),
        },
        "config_files": _list_php_files(src, "config"),
    }

    summary = {
        "routes_discovered": len(routes),
        "controllers": len(inventory["controllers"]),
        "models": len(inventory["models"]),
        "policies": len(inventory["policies"]),
        "jobs": len(inventory["jobs"]),
        "events": len(inventory["events"]),
        "migrations": database["migration_count"],
        "tables": len(database["created_tables"]),
        "feature_tests": len(inventory["tests"]["feature"]),
        "unit_tests": len(inventory["tests"]["unit"]),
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
        f"| Routes (static scan) | {summary['routes_discovered']} |",
        f"| Controllers | {summary['controllers']} |",
        f"| Models | {summary['models']} |",
        f"| Policies | {summary['policies']} |",
        f"| Jobs | {summary['jobs']} |",
        f"| Events | {summary['events']} |",
        f"| Migrations | {summary['migrations']} |",
        f"| Tables (`Schema::create`) | {summary['tables']} |",
        f"| Feature Tests | {summary['feature_tests']} |",
        f"| Unit Tests | {summary['unit_tests']} |",
        f"| Composer Dependencies | {summary['composer_packages']} |",
        f"| NPM Dependencies | {summary['npm_packages']} |",
        "",
        "## Discovered Tables",
        "",
    ]
    if database["created_tables"]:
        report_lines.extend(f"- `{tbl}`" for tbl in database["created_tables"])
    else:
        report_lines.append("- None detected via static `Schema::create` scan.")

    report_lines.extend(["", "## Key Composer Dependencies", ""])
    for pkg_name, meta in packages["composer"]["require"].items():
        report_lines.append(f"- `{pkg_name}`: `{meta['constraint']}` (locked: `{meta['locked'] or 'n/a'}`)")

    report_text = "\n".join(report_lines) + "\n"

    if output_dir:
        out = output_dir.resolve()
        out.mkdir(parents=True, exist_ok=True)
        (out / "inventory.json").write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
        (out / "packages.json").write_text(json.dumps(packages, indent=2) + "\n", encoding="utf-8")
        (out / "database.json").write_text(json.dumps(database, indent=2) + "\n", encoding="utf-8")
        (out / "audit-report.md").write_text(report_text, encoding="utf-8")

    return {
        "summary": summary,
        "inventory": inventory,
        "packages": packages,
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
    args = parser.parse_args(argv)

    result = audit_laravel_app(
        Path(args.source),
        Path(args.output) if args.output else None,
        run_artisan=args.run_artisan,
    )
    print(json.dumps(result["summary"], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
