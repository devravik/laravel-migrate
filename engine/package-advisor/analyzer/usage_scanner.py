"""Scan Laravel PHP source, configs, routes, and migrations for actual dependency usage."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from analyzer.composer import infer_php_namespaces


_SCAN_DIRS = ("app", "bootstrap", "routes", "config", "database/migrations", "database/seeders", "database/factories", "resources/views", "tests")
_SKIP_PARTS = ("vendor", "node_modules", "storage", ".git")

# Recognised trait/config/table tokens that tie directly to PHP source constructs.
_PACKAGE_SIGNAL_HINTS: dict[str, dict[str, Any]] = {
    "laravel/cashier": {
        "traits": ("Billable",),
        "configs": ("cashier", "services"),
        "tables": ("subscriptions", "subscription_items"),
        "methods": ("checkout", "newSubscription", "subscribed", "handleWebhook", "stripe"),
    },
    "laravel/socialite": {
        "traits": ("Socialite",),
        "configs": ("services",),
        "tables": (),
        "methods": ("driver", "redirect", "user", "stateless"),
    },
    "laravel/scout": {
        "traits": ("Searchable",),
        "configs": ("scout",),
        "tables": (),
        "methods": ("search", "searchable", "unsearchable"),
    },
    "spatie/laravel-permission": {
        "traits": ("HasRoles", "HasPermissions"),
        "configs": ("permission",),
        "tables": ("roles", "permissions", "model_has_roles", "model_has_permissions", "role_has_permissions"),
        "methods": ("assignRole", "hasRole", "hasPermissionTo", "givePermissionTo", "can"),
    },
    "laravel/passport": {
        "traits": ("HasApiTokens",),
        "configs": ("passport", "auth"),
        "tables": ("oauth_clients", "oauth_access_tokens", "oauth_refresh_tokens", "oauth_auth_codes"),
        "methods": ("createToken", "tokenCan", "scopesCan"),
    },
    "spatie/laravel-medialibrary": {
        "traits": ("InteractsWithMedia", "HasMedia"),
        "configs": ("media-library", "filesystems"),
        "tables": ("media",),
        "methods": ("addMedia", "getFirstMediaUrl", "registerMediaConversions", "toMediaCollection"),
    },
    "spatie/laravel-activitylog": {
        "traits": ("LogsActivity",),
        "configs": ("activitylog",),
        "tables": ("activity_log",),
        "methods": ("activity", "causedBy", "performedOn", "log"),
    },
    "spatie/laravel-webhook-server": {
        "traits": ("WebhookCall",),
        "configs": ("webhook-server",),
        "tables": (),
        "methods": ("payload", "useSecret", "dispatch"),
    },
    "spatie/laravel-webhook-client": {
        "traits": ("ProcessWebhookJob",),
        "configs": ("webhook-client",),
        "tables": ("webhook_calls",),
        "methods": ("webhooks",),
    },
    "barryvdh/laravel-dompdf": {
        "traits": ("Pdf", "PDF"),
        "configs": ("dompdf",),
        "tables": (),
        "methods": ("loadView", "loadHTML", "download", "stream"),
    },
    "maatwebsite/excel": {
        "traits": ("Excel", "FromCollection", "FromQuery", "ToModel", "WithHeadings"),
        "configs": ("excel",),
        "tables": (),
        "methods": ("download", "store", "import"),
    },
    "spatie/laravel-data": {
        "traits": ("Data",),
        "configs": ("data",),
        "tables": (),
        "methods": ("from", "validateAndCreate"),
    },
    "spatie/laravel-query-builder": {
        "traits": ("QueryBuilder", "AllowedFilter", "AllowedSort", "AllowedInclude"),
        "configs": ("query-builder",),
        "tables": (),
        "methods": ("allowedFilters", "allowedSorts", "allowedIncludes"),
    },
    "livewire/livewire": {
        "traits": ("Component",),
        "configs": ("livewire",),
        "tables": (),
        "methods": ("livewire",),
    },
    "filament/filament": {
        "traits": ("Panel", "Resource"),
        "configs": (),
        "tables": (),
        "methods": ("form", "table"),
    },
    "league/flysystem-aws-s3-v3": {
        "traits": ("S3",),
        "configs": ("filesystems",),
        "tables": (),
        "methods": ("disk", "temporaryUrl"),
    },
    "predis/predis": {
        "traits": ("Redis",),
        "configs": ("database",),
        "tables": (),
        "methods": (),
    },
    "sentry/sentry-laravel": {
        "traits": ("Sentry",),
        "configs": ("sentry",),
        "tables": (),
        "methods": ("captureException", "captureMessage"),
    },
}


def collect_source_corpus(source_dir: Path | None) -> list[tuple[str, str]]:
    """Read Laravel PHP source dirs plus dynamic `autoload.psr-4` directories from composer.json."""
    if source_dir is None or not source_dir.is_dir():
        return []
    scan_dirs: list[str] = list(_SCAN_DIRS)
    composer_path = source_dir / "composer.json"
    if composer_path.is_file():
        try:
            comp = json.loads(composer_path.read_text(encoding="utf-8"))
            psr4 = (comp.get("autoload") or {}).get("psr-4") or {}
            for raw_dirs in psr4.values():
                dirs = [raw_dirs] if isinstance(raw_dirs, str) else list(raw_dirs or [])
                for d in dirs:
                    norm_d = str(d).strip().strip("/")
                    if norm_d and norm_d not in scan_dirs and norm_d not in _SKIP_PARTS:
                        scan_dirs.append(norm_d)
        except (OSError, json.JSONDecodeError):
            pass

    files: list[tuple[str, str]] = []
    seen_rels: set[str] = set()
    for rel_dir in scan_dirs:
        base = source_dir / rel_dir
        if not base.is_dir():
            continue
        for fp in sorted(base.rglob("*.php")):
            rel = fp.relative_to(source_dir).as_posix()
            if rel in seen_rels or any(part in _SKIP_PARTS for part in fp.parts):
                continue
            seen_rels.add(rel)
            try:
                files.append((rel, fp.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                continue
    return files


def scan_package_usage(
    package: str,
    corpus: list[tuple[str, str]],
    lock_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Scan PHP source files for imports, traits, config keys, method calls, and tables."""
    namespaces = infer_php_namespaces(package, lock_meta)
    hints = _PACKAGE_SIGNAL_HINTS.get(package) or {}
    pkg_short = package.split("/")[-1].replace("laravel-", "").replace("-", "_")
    hint_traits = tuple(hints.get("traits") or ())
    hint_configs = tuple(hints.get("configs") or (pkg_short,))
    hint_tables = tuple(hints.get("tables") or ())
    hint_methods = tuple(hints.get("methods") or ())

    matched_files: list[str] = []
    imported_symbols: list[str] = []
    used_traits: list[str] = []
    method_calls: list[str] = []
    config_files: list[str] = []
    config_drivers: list[str] = []
    related_tables: list[str] = []
    middleware_refs: list[str] = []

    ns_patterns = [
        re.compile(rf"^\s*use\s+({re.escape(ns)}(?:\\(?:\{{[^;}}]+\}}|[^;\s]*)|\s+as\b[^;]*)?);", re.MULTILINE)
        for ns in namespaces
        if ns
    ]
    inline_fqcn_pats = [
        re.compile(rf"\\({re.escape(ns)}\\[A-Za-z0-9_\\]+)\s*(?:::|\()")
        for ns in namespaces
        if ns
    ]
    for rel, content in corpus:
        file_matched = False
        stripped_code = re.sub(r"/\*.*?\*/", " ", content, flags=re.DOTALL)
        stripped_code = re.sub(r"^\s*(?://|#).*$", "", stripped_code, flags=re.MULTILINE)

        # 1. Explicit `use Namespace\Class;` or grouped `use Namespace\{A, B};` & inline `\Namespace\Class::`
        for pat in ns_patterns:
            for m in pat.finditer(stripped_code):
                sym = m.group(1).strip()
                if sym not in imported_symbols:
                    imported_symbols.append(sym)
                file_matched = True
        for fpat in inline_fqcn_pats:
            for m in fpat.finditer(stripped_code):
                sym = m.group(1).strip()
                if sym not in imported_symbols:
                    imported_symbols.append(sym)
                file_matched = True

        # 2. Config files matching package name or hinted config keys
        if rel.startswith("config/"):
            cfg_stem = Path(rel).stem.lower()
            if cfg_stem in hint_configs:
                if rel not in config_files:
                    config_files.append(rel)
                for dm in re.finditer(r"['\"](?:driver|default|connection)['\"]\s*=>\s*(?:env\([^,]+,\s*)?['\"]([a-z0-9_-]+)['\"]", stripped_code, re.IGNORECASE):
                    drv = dm.group(1).lower()
                    if drv not in config_drivers:
                        config_drivers.append(drv)
                file_matched = True

        # 3. Trait/class/facade mentions
        for tr in hint_traits:
            if re.search(rf"\b{re.escape(tr)}\b", stripped_code):
                if tr not in used_traits:
                    used_traits.append(tr)
                file_matched = True

        # 4. Related migration/model table names
        for tbl in hint_tables:
            if re.search(rf"['\"]{re.escape(tbl)}['\"]", content):
                if tbl not in related_tables:
                    related_tables.append(tbl)
                file_matched = True

        # 5. Extract method calls inside files that matched this package
        if file_matched:
            if rel not in matched_files:
                matched_files.append(rel)
            for mm in re.finditer(r"(?:->|::)([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", content):
                fn = mm.group(1)
                if (not hint_methods or fn in hint_methods) and fn not in method_calls and len(method_calls) < 25:
                    method_calls.append(fn)
            if not hint_methods and not method_calls:
                for mm in re.finditer(r"(?:->|::)([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", content):
                    fn = mm.group(1)
                    if fn not in method_calls and len(method_calls) < 12:
                        method_calls.append(fn)
            for mw in re.finditer(r"middleware\(([^)]+)\)", content):
                txt = mw.group(1).strip()
                if txt and txt not in middleware_refs:
                    middleware_refs.append(txt[:80])

        # 6. Check if unknown package token appears directly in non-vendor source
        if not file_matched and len(pkg_short) >= 4 and not rel.startswith("database/migrations/"):
            for tr in namespaces:
                short_cls = tr.split("\\")[-1]
                if len(short_cls) >= 4 and re.search(rf"\b{re.escape(short_cls)}\b", content):
                    matched_files.append(rel)
                    used_traits.append(short_cls)
                    break

    return {
        "observed_in_source": bool(matched_files or imported_symbols or used_traits or related_tables or config_files),
        "matched_files": sorted(set(matched_files)),
        "imported_symbols": imported_symbols,
        "used_traits_and_classes": used_traits,
        "method_calls_sample": method_calls,
        "config_files": config_files,
        "config_drivers": config_drivers,
        "related_tables": related_tables,
        "middleware_refs": middleware_refs,
    }
