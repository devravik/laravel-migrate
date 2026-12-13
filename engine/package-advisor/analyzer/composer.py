"""Composer manifest parsing, PSR-4 namespace mapping, and core framework rules."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


# Only first-party Laravel core / runtime rules belong here.
# Third-party PHP packages MUST NEVER map statically to hardcoded Go/Rust packages.
CORE_FRAMEWORK_RULES: dict[str, dict[str, Any]] = {
    "php": {
        "classification": "runtime_replaced",
        "requires_developer_decision": False,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "Replaced by compiled Go or Rust binary.",
        "fallback_strategies": ["Compile native Go or Rust binary without PHP runtime."],
    },
    "laravel/framework": {
        "classification": "native_builtin",
        "requires_developer_decision": False,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "Core framework features covered by Laravel Go / Laravel Rust.",
        "go_builtin": {"package": "go.laravel.com", "purpose": "Core Laravel Go framework"},
        "rust_builtin": {"package": "laravel-rust", "purpose": "Core Laravel Rust framework"},
        "fallback_strategies": ["Use installed target framework skills and documentation."],
    },
    "inertiajs/inertia-laravel": {
        "classification": "native_builtin",
        "requires_developer_decision": False,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "Handled natively via target Inertia middleware and inertia-frontend skill.",
        "go_builtin": {"package": "go.laravel.com", "purpose": "Built-in Inertia adapter"},
        "rust_builtin": {"package": "laravel-rust", "purpose": "Built-in Inertia adapter"},
        "fallback_strategies": ["Reuse existing React/Vue/Svelte pages under resources/js/pages/."],
    },
    "laravel/tinker": {
        "classification": "not_required",
        "requires_developer_decision": False,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "Interactive PHP REPL is not required in compiled Go/Rust targets.",
        "fallback_strategies": ["Use `laravel <command>` console commands or unit tests for diagnostics."],
    },
    "laravel/sanctum": {
        "classification": "native_builtin",
        "requires_developer_decision": True,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "Session/API token auth; verify token hash compatibility with existing personal_access_tokens.",
        "go_builtin": {"package": "go.laravel.com", "purpose": "Native auth & token guards"},
        "rust_builtin": {"package": "laravel-rust", "purpose": "Native auth & token guards"},
        "fallback_strategies": [
            "Use target auth-and-authorization skill and preserve existing token hash verification if live tokens must survive cutover.",
        ],
    },
    "laravel/breeze": {
        "classification": "native_builtin",
        "requires_developer_decision": True,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "Auth scaffolding; port login/register/reset handlers using target auth skills.",
        "fallback_strategies": ["Implement auth handlers natively using target auth-and-authorization skill."],
    },
    "laravel/horizon": {
        "classification": "custom_implementation_recommended",
        "requires_developer_decision": True,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "Redis queue worker supervisor & metrics dashboard; replace with target queue workers and metrics.",
        "fallback_strategies": [
            "Use target framework queue workers (`queue:work`) + structured metrics/Prometheus/health endpoints.",
        ],
    },
    "laravel/telescope": {
        "classification": "not_required",
        "requires_developer_decision": False,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "PHP debugging assistant; replace with structured JSON logs, Prometheus metrics, and OpenTelemetry.",
        "fallback_strategies": ["Use structured request/query logging and /metrics observability endpoints."],
    },
    "laravel/pulse": {
        "classification": "not_required",
        "requires_developer_decision": False,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "PHP performance dashboard; replace with native runtime metrics and OpenTelemetry.",
        "fallback_strategies": ["Export Prometheus/OpenTelemetry metrics from Go/Rust runtime."],
    },
    "laravel/pint": {
        "classification": "dev_only_review",
        "requires_developer_decision": False,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "PHP code style fixer; replaced by `gofmt`/`golangci-lint` in Go and `cargo fmt`/`clippy` in Rust.",
        "fallback_strategies": ["Use target native formatting and lint gates (`gofmt -l`, `cargo fmt --check`)."],
    },
    "laravel/sail": {
        "classification": "dev_only_review",
        "requires_developer_decision": False,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "Local PHP Docker dev environment; replaced by generated deployment Dockerfile & docker-compose.yml.",
        "fallback_strategies": ["Use generated target Dockerfile and docker-compose.yml."],
    },
    "laravel/pennant": {
        "classification": "custom_implementation_recommended",
        "requires_developer_decision": True,
        "recommended_tier": "native_stdlib_implementation",
        "summary": "Feature flags; preserve feature-flag DB table schema (`features`) and evaluation parity natively.",
        "fallback_strategies": ["Implement native feature flag service backed by existing `features` table."],
    },
    "laravel/reverb": {
        "classification": "native_builtin",
        "requires_developer_decision": True,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "WebSocket broadcasting server; port Pusher/Reverb channels cleanly using Go/Rust WS broadcaster.",
        "fallback_strategies": ["Port WebSocket channel auth & Pusher protocol framing in native Go/Rust target."],
    },
    "laravel/octane": {
        "classification": "runtime_replaced",
        "requires_developer_decision": False,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "PHP long-running worker server (Swoole/RoadRunner/FrankenPHP); compiled Go/Rust binary is natively persistent.",
        "fallback_strategies": ["Ensure stateless request isolation and connection pooling in compiled binary."],
    },
    "laravel/jetstream": {
        "classification": "native_builtin",
        "requires_developer_decision": True,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "Laravel Jetstream auth scaffolding, team/API token flows, and Livewire/Inertia UI; implement natively with target auth/session/token guards preserving teams and personal_access_tokens schemas.",
        "go_builtin": {"package": "go.laravel.com", "purpose": "Native auth, session, and token scaffolding"},
        "rust_builtin": {"package": "laravel-rust", "purpose": "Native auth, session, and token scaffolding"},
        "fallback_strategies": [
            "Implement login, 2FA, team membership, and API token guards natively using target auth-and-authorization skill.",
        ],
    },
    "laravel/folio": {
        "classification": "native_builtin",
        "requires_developer_decision": True,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "Laravel Folio file-based page routing; convert page paths and route model bindings into explicit Go/Rust controller/template routes.",
        "fallback_strategies": ["Register explicit target routes mirroring resources/views/pages/* directory hierarchy."],
    },
    "doctrine/dbal": {
        "classification": "not_required",
        "requires_developer_decision": False,
        "recommended_tier": "existing_target_framework_capability",
        "summary": "Legacy PHP schema-alteration dependency (`->change()` / `renameColumn()`); superseded by target SQL migrations.",
        "fallback_strategies": ["Ensure all schema modifications from PHP migrations are preserved in generated target DDL migrations."],
    },
    "fruitcake/laravel-cors": {
        "classification": "native_builtin",
        "requires_developer_decision": False,
        "recommended_tier": "existing_target_framework_capability",
        "required_capabilities": ["http_cors_headers", "preflight_options_handling"],
        "summary": "Legacy CORS middleware; handled natively by generated target CORS middleware matching `config/cors.php`.",
        "go_builtin": {"package": "go.laravel.com", "purpose": "Native CORS middleware"},
        "rust_builtin": {"package": "laravel-rust", "purpose": "Native CORS middleware"},
        "fallback_strategies": ["Preserve `allowed_origins`, `supports_credentials`, and exposed headers in target CORS configuration."],
    },
}

# Conventional PHP root namespaces derived from Composer package names when composer.lock
# is absent (e.g. minimal fixture or un-installed repository).
_COMMON_VENDOR_NAMESPACES: dict[str, list[str]] = {
    "laravel/cashier": ["Laravel\\Cashier"],
    "laravel/socialite": ["Laravel\\Socialite"],
    "laravel/scout": ["Laravel\\Scout"],
    "laravel/passport": ["Laravel\\Passport"],
    "laravel/fortify": ["Laravel\\Fortify"],
    "laravel/jetstream": ["Laravel\\Jetstream"],
    "laravel/pennant": ["Laravel\\Pennant"],
    "laravel/reverb": ["Laravel\\Reverb"],
    "laravel/folio": ["Laravel\\Folio"],
    "guzzlehttp/guzzle": ["GuzzleHttp"],
    "nesbot/carbon": ["Carbon"],
    "stripe/stripe-php": ["Stripe"],
    "aws/aws-sdk-php": ["Aws"],
    "spatie/laravel-permission": ["Spatie\\Permission"],
    "spatie/laravel-activitylog": ["Spatie\\Activitylog"],
    "spatie/laravel-webhook-server": ["Spatie\\WebhookServer"],
    "spatie/laravel-webhook-client": ["Spatie\\WebhookClient"],
    "spatie/laravel-medialibrary": ["Spatie\\MediaLibrary"],
    "spatie/laravel-data": ["Spatie\\LaravelData"],
    "spatie/laravel-query-builder": ["Spatie\\QueryBuilder"],
    "league/flysystem-aws-s3-v3": ["League\\Flysystem\\AwsS3V3"],
    "livewire/livewire": ["Livewire"],
    "filament/filament": ["Filament"],
    "barryvdh/laravel-dompdf": ["Barryvdh\\DomPDF"],
    "maatwebsite/excel": ["Maatwebsite\\Excel"],
    "predis/predis": ["Predis"],
    "sentry/sentry-laravel": ["Sentry\\Laravel", "Sentry"],
    "tymon/jwt-auth": ["Tymon\\JWTAuth"],
    "php-open-source-saver/jwt-auth": ["PHPOpenSourceSaver\\JWTAuth"],
    "yajra/laravel-datatables": ["Yajra\\DataTables"],
    "yajra/laravel-datatables-oracle": ["Yajra\\DataTables"],
}


_GENERIC_APP_NAMESPACES = {"app", "tests", "database", "database\\factories", "database\\seeders"}


def extract_composer_lock_metadata(source_dir: Path | None) -> dict[str, dict[str, Any]]:
    """Read autoload namespaces, descriptions, and resolved versions from composer.lock."""
    if source_dir is None:
        return {}
    lock_path = source_dir / "composer.lock"
    if not lock_path.is_file():
        return {}
    try:
        raw = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}

    meta: dict[str, dict[str, Any]] = {}
    for bucket in ("packages", "packages-dev"):
        for entry in raw.get(bucket) or []:
            if not isinstance(entry, dict) or not entry.get("name"):
                continue
            autoload = entry.get("autoload") or {}
            psr4 = autoload.get("psr-4") or {}
            psr0 = autoload.get("psr-0") or {}
            classmap = autoload.get("classmap") or []
            files_list = autoload.get("files") or []
            namespaces: list[str] = []
            for ns_map in (psr4, psr0):
                if isinstance(ns_map, dict):
                    for ns in ns_map.keys():
                        cleaned_ns = str(ns).strip("\\")
                        if cleaned_ns and cleaned_ns.lower() not in _GENERIC_APP_NAMESPACES and cleaned_ns not in namespaces:
                            namespaces.append(cleaned_ns)
            meta[str(entry["name"])] = {
                "version": entry.get("version"),
                "description": str(entry.get("description") or ""),
                "keywords": [str(k) for k in (entry.get("keywords") or [])],
                "homepage": entry.get("homepage") or ((entry.get("source") or {}).get("url")),
                "namespaces": namespaces,
                "autoload_classmap": [str(c) for c in classmap] if isinstance(classmap, list) else [],
                "autoload_files": [str(f) for f in files_list] if isinstance(files_list, list) else [],
                "dev": bucket == "packages-dev",
            }
    return meta


def infer_php_namespaces(package: str, lock_meta: dict[str, Any] | None = None) -> list[str]:
    """Return candidate PHP namespaces for usage scanning without guessing third-party targets."""
    if lock_meta and lock_meta.get("namespaces"):
        filtered = [ns for ns in lock_meta["namespaces"] if ns.lower() not in _GENERIC_APP_NAMESPACES]
        if filtered:
            return filtered
    if package in _COMMON_VENDOR_NAMESPACES:
        return list(_COMMON_VENDOR_NAMESPACES[package])
    parts = [p for p in re.split(r"[/\-_]+", package) if p]
    if "/" in package:
        vendor, pkg_name = package.split("/", 1)
        clean_pkg = re.sub(r"^laravel-", "", pkg_name)
        v_cap = "".join(w.capitalize() for w in re.split(r"[-_]+", vendor) if w)
        p_cap = "".join(w.capitalize() for w in re.split(r"[-_]+", clean_pkg) if w)
        p_full = "".join(w.capitalize() for w in re.split(r"[-_]+", pkg_name) if w)
        candidates = [f"{v_cap}\\{p_cap}", f"{v_cap}\\{p_full}", p_full]
        return list(dict.fromkeys(c for c in candidates if c))
    return ["".join(w.capitalize() for w in parts)]
