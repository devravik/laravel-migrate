#!/usr/bin/env python3
"""Deterministic read-only static auditor for Laravel PHP applications."""

from __future__ import annotations

import argparse
import json
import re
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


def inspect_routes(source_dir: Path) -> list[dict[str, str]]:
    routes_dir = source_dir / "routes"
    if not routes_dir.is_dir():
        return []

    discovered: list[dict[str, str]] = []
    for route_file in sorted(routes_dir.glob("*.php")):
        text = _read_text(route_file)
        rel = route_file.relative_to(source_dir).as_posix()
        for match in ROUTE_CALL_RE.finditer(text):
            method, uri = match.groups()
            discovered.append(
                {
                    "file": rel,
                    "method": method.lower(),
                    "uri": uri,
                }
            )
    return discovered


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


def audit_laravel_app(source_dir: Path, output_dir: Path | None = None) -> dict[str, Any]:
    """Perform complete static read-only audit of a Laravel PHP project."""
    src = source_dir.resolve()
    if not (src / "composer.json").is_file():
        raise FileNotFoundError(f"composer.json not found in {src}")

    packages = inspect_packages(src)
    routes = inspect_routes(src)
    database = inspect_database(src)

    inventory = {
        "source_path": str(src),
        "app_name": src.name,
        "routes": routes,
        "controllers": _list_php_files(src, "app/Http/Controllers"),
        "requests": _list_php_files(src, "app/Http/Requests"),
        "middleware": _list_php_files(src, "app/Http/Middleware"),
        "models": _list_php_files(src, "app/Models"),
        "policies": _list_php_files(src, "app/Policies"),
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
    args = parser.parse_args(argv)

    result = audit_laravel_app(
        Path(args.source),
        Path(args.output) if args.output else None,
    )
    print(json.dumps(result["summary"], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
