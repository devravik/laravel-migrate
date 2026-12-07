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
        "configs": ("passport",),
        "shared_configs": {
            "auth": (r"['\"]driver['\"]\s*=>\s*['\"]passport['\"]", ("passport",)),
        },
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
        "traits": (),
        "qualified_traits": (
            ("Data", r"\buse\s+Spatie\\LaravelData\\|\bextends\s+Data\b"),
        ),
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
        "traits": (),
        "qualified_traits": (
            ("Component", r"\buse\s+Livewire\\|\bLivewire\\Component\b"),
        ),
        "path_traits": (
            ("Component", ("app/Livewire/", "app/Http/Livewire/"), r"\bextends\s+Component\b"),
        ),
        "configs": ("livewire",),
        "tables": (),
        "methods": ("livewire",),
    },
    "filament/filament": {
        "traits": (),
        "qualified_traits": (
            ("Panel", r"\buse\s+Filament\\|\bFilament\\Panel\b"),
            ("Resource", r"\buse\s+Filament\\Resources\\|\bFilament\\Resources\\Resource\b"),
        ),
        "path_traits": (
            ("Resource", ("app/Filament/",), r"\bextends\s+Resource\b"),
        ),
        "configs": (),
        "tables": (),
        "methods": ("form", "table"),
    },
    "league/flysystem-aws-s3-v3": {
        "traits": (),
        "configs": (),
        "shared_configs": {
            "filesystems": (r"['\"]driver['\"]\s*=>\s*['\"]s3['\"]", ("s3",)),
        },
        "tables": (),
        "methods": ("disk", "temporaryUrl"),
    },
    "predis/predis": {
        "traits": (),
        "qualified_traits": (
            ("Predis", r"\buse\s+Predis\\|\bPredis\\Client\b"),
        ),
        "configs": (),
        "shared_configs": {
            "database": (r"['\"]client['\"]\s*=>\s*(?:env\([^,]+,\s*)?['\"]predis['\"]", ("predis",)),
        },
        "tables": (),
        "methods": (),
    },
    "sentry/sentry-laravel": {
        "traits": ("Sentry",),
        "configs": ("sentry",),
        "tables": (),
        "methods": ("captureException", "captureMessage"),
    },
    "tymon/jwt-auth": {
        "traits": ("JWTAuth", "JWTSubject"),
        "configs": ("jwt",),
        "shared_configs": {
            "auth": (r"['\"]driver['\"]\s*=>\s*['\"]jwt['\"]", ("jwt",)),
        },
        "tables": (),
        "methods": ("attempt", "fromUser", "invalidate", "refresh"),
    },
    "php-open-source-saver/jwt-auth": {
        "traits": ("JWTAuth", "JWTSubject"),
        "configs": ("jwt",),
        "shared_configs": {
            "auth": (r"['\"]driver['\"]\s*=>\s*['\"]jwt['\"]", ("jwt",)),
        },
        "tables": (),
        "methods": ("attempt", "fromUser", "invalidate", "refresh"),
    },
    "yajra/laravel-datatables": {
        "traits": ("DataTables",),
        "configs": ("datatables",),
        "tables": (),
        "methods": ("eloquent", "of", "make", "toJson"),
    },
    "nesbot/carbon": {
        "traits": ("Carbon", "CarbonImmutable"),
        "configs": (),
        "tables": (),
        "methods": ("parse", "now", "toIso8601String", "format"),
    },
    "guzzlehttp/guzzle": {
        "traits": (),
        "qualified_traits": (
            ("GuzzleHttp", r"\buse\s+GuzzleHttp\\|\bGuzzleHttp\\Client\b"),
        ),
        "configs": (),
        "tables": (),
        "methods": ("request", "get", "post", "send"),
    },
}


_AMBIGUOUS_SHORT_CLASSES = {"Component", "Resource", "Panel", "Data", "Redis", "Client", "Manager", "Service", "Helper"}


def _is_non_production_path(rel: str) -> bool:
    norm = rel.lstrip("/")
    return norm.startswith(("tests/", "database/factories/")) or "/tests/" in f"/{norm}"


def collect_source_corpus(source_dir: Path | None) -> list[tuple[str, str]]:
    """Read Laravel PHP source dirs plus composer.json autoload (`psr-4`, `psr-0`, `classmap`, `files`)."""
    if source_dir is None or not source_dir.is_dir():
        return []
    scan_dirs: list[str] = list(_SCAN_DIRS)
    extra_files: list[str] = []
    composer_path = source_dir / "composer.json"
    if composer_path.is_file():
        try:
            comp = json.loads(composer_path.read_text(encoding="utf-8"))
            autoload = comp.get("autoload") or {}
            for ns_key in ("psr-4", "psr-0"):
                ns_map = autoload.get(ns_key) or {}
                if isinstance(ns_map, dict):
                    for raw_dirs in ns_map.values():
                        dirs = [raw_dirs] if isinstance(raw_dirs, str) else list(raw_dirs or [])
                        for d in dirs:
                            norm_d = str(d).strip().strip("/")
                            if norm_d and norm_d not in scan_dirs and norm_d not in _SKIP_PARTS:
                                scan_dirs.append(norm_d)
            for list_key in ("classmap", "files"):
                entries = autoload.get(list_key) or []
                if isinstance(entries, list):
                    for raw_item in entries:
                        norm_p = str(raw_item).strip().lstrip("./").rstrip("/")
                        if not norm_p or any(part in _SKIP_PARTS for part in Path(norm_p).parts):
                            continue
                        if norm_p.endswith(".php"):
                            if norm_p not in extra_files:
                                extra_files.append(norm_p)
                        elif norm_p not in scan_dirs:
                            scan_dirs.append(norm_p)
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
    for rel_file in extra_files:
        if rel_file in seen_rels:
            continue
        fp = source_dir / rel_file
        if fp.is_file():
            seen_rels.add(rel_file)
            try:
                files.append((rel_file, fp.read_text(encoding="utf-8", errors="replace")))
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
    qualified_traits = tuple(hints.get("qualified_traits") or ())
    path_traits = tuple(hints.get("path_traits") or ())
    hint_configs = tuple(hints.get("configs") if "configs" in hints else (pkg_short,))
    shared_configs: dict[str, tuple[str, tuple[str, ...]]] = dict(hints.get("shared_configs") or {})
    hint_tables = tuple(hints.get("tables") or ())
    hint_methods = tuple(hints.get("methods") or ())

    matched_files: list[str] = []
    production_matched_files: list[str] = []
    test_matched_files: list[str] = []
    imported_symbols: list[str] = []
    production_imported_symbols: list[str] = []
    test_imported_symbols: list[str] = []
    used_traits: list[str] = []
    method_calls: list[str] = []
    config_files: list[str] = []
    config_drivers: list[str] = []
    related_tables: list[str] = []
    middleware_refs: list[str] = []
    prod_non_test_signal = False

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
        is_test_only = _is_non_production_path(rel)
        stripped_code = re.sub(r"/\*.*?\*/", " ", content, flags=re.DOTALL)
        stripped_code = re.sub(r"^\s*(?://|#(?!\[)).*$", "", stripped_code, flags=re.MULTILINE)

        # 1. Explicit `use Namespace\Class;` or grouped `use Namespace\{A, B};` & inline `\Namespace\Class::`
        for pat in ns_patterns:
            for m in pat.finditer(stripped_code):
                sym = m.group(1).strip()
                if sym not in imported_symbols:
                    imported_symbols.append(sym)
                if is_test_only:
                    if sym not in test_imported_symbols:
                        test_imported_symbols.append(sym)
                else:
                    if sym not in production_imported_symbols:
                        production_imported_symbols.append(sym)
                file_matched = True
        for fpat in inline_fqcn_pats:
            for m in fpat.finditer(stripped_code):
                sym = m.group(1).strip()
                if sym not in imported_symbols:
                    imported_symbols.append(sym)
                if is_test_only:
                    if sym not in test_imported_symbols:
                        test_imported_symbols.append(sym)
                else:
                    if sym not in production_imported_symbols:
                        production_imported_symbols.append(sym)
                file_matched = True

        # 2. Config files matching package name or scoped shared config keys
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
            elif cfg_stem in shared_configs:
                guard_pat, expected_drvs = shared_configs[cfg_stem]
                if re.search(guard_pat, stripped_code, re.IGNORECASE):
                    if rel not in config_files:
                        config_files.append(rel)
                    for drv in expected_drvs:
                        if drv not in config_drivers:
                            config_drivers.append(drv)
                    file_matched = True

        # 3. Trait/class/facade mentions (exact + qualified context hints)
        for tr in hint_traits:
            if re.search(rf"\b{re.escape(tr)}\b", stripped_code):
                if tr not in used_traits:
                    used_traits.append(tr)
                file_matched = True
        for tr, q_pat in qualified_traits:
            if re.search(q_pat, stripped_code):
                if tr not in used_traits:
                    used_traits.append(tr)
                file_matched = True
        for tr, prefixes, p_pat in path_traits:
            if any(rel.startswith(p) for p in prefixes) and re.search(p_pat, stripped_code):
                if tr not in used_traits:
                    used_traits.append(tr)
                file_matched = True

        # 4. Related migration/model table names
        for tbl in hint_tables:
            if re.search(rf"['\"]{re.escape(tbl)}['\"]", stripped_code):
                if tbl not in related_tables:
                    related_tables.append(tbl)
                file_matched = True

        # 5. Extract method calls inside files that matched this package
        if file_matched:
            if rel not in matched_files:
                matched_files.append(rel)
            if is_test_only:
                if rel not in test_matched_files:
                    test_matched_files.append(rel)
            else:
                prod_non_test_signal = True
                if rel not in production_matched_files:
                    production_matched_files.append(rel)
            for mm in re.finditer(r"(?:->|::)([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", stripped_code):
                fn = mm.group(1)
                if (not hint_methods or fn in hint_methods) and fn not in method_calls and len(method_calls) < 25:
                    method_calls.append(fn)
            if not hint_methods and not method_calls:
                for mm in re.finditer(r"(?:->|::)([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", stripped_code):
                    fn = mm.group(1)
                    if fn not in method_calls and len(method_calls) < 12:
                        method_calls.append(fn)
            for mw in re.finditer(r"middleware\(([^)]+)\)", stripped_code):
                txt = mw.group(1).strip()
                if txt and txt not in middleware_refs:
                    middleware_refs.append(txt[:80])

        # 6. Check if non-ambiguous namespace short class appears in non-vendor source
        if not file_matched and len(pkg_short) >= 4 and not rel.startswith("database/migrations/"):
            for tr in namespaces:
                short_cls = tr.split("\\")[-1]
                if len(short_cls) >= 4 and short_cls not in _AMBIGUOUS_SHORT_CLASSES and re.search(rf"\b{re.escape(short_cls)}\b", stripped_code):
                    matched_files.append(rel)
                    if is_test_only:
                        test_matched_files.append(rel)
                    else:
                        prod_non_test_signal = True
                        production_matched_files.append(rel)
                    if short_cls not in used_traits:
                        used_traits.append(short_cls)
                    break

    return {
        "observed_in_source": bool(matched_files or imported_symbols or used_traits or related_tables or config_files),
        "production_observed": bool(prod_non_test_signal or production_matched_files or production_imported_symbols),
        "matched_files": sorted(set(matched_files)),
        "production_matched_files": sorted(set(production_matched_files)),
        "test_matched_files": sorted(set(test_matched_files)),
        "imported_symbols": imported_symbols,
        "production_imported_symbols": production_imported_symbols,
        "test_imported_symbols": test_imported_symbols,
        "used_traits_and_classes": used_traits,
        "method_calls_sample": method_calls,
        "config_files": config_files,
        "config_drivers": config_drivers,
        "related_tables": related_tables,
        "middleware_refs": middleware_refs,
    }
