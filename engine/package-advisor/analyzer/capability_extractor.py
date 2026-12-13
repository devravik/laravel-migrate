"""Translate Composer metadata and PHP usage evidence into migration capabilities and search queries."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


# Capability profiles keyed by observed behavioural domain and package signals, not Go/Rust library mappings.
_DOMAIN_RULES: list[dict[str, Any]] = [
    {
        "match_tokens": ("cashier", "stripe", "paddle", "billable", "subscription"),
        "capabilities": ["subscriptions", "checkout_sessions", "webhook_signature_verification", "billing_customer_ids"],
        "detected_labels": {
            "Billable": "Customer/Billable model integration",
            "newSubscription": "Recurring subscriptions lifecycle",
            "checkout": "Hosted checkout sessions",
            "handleWebhook": "Signed inbound billing webhooks",
            "subscriptions": "Existing `subscriptions` / `subscription_items` schema continuity",
        },
        "search_queries": {
            "go": ["stripe sdk subscription webhook"],
            "rust": ["stripe async webhook subscription"],
        },
        "compatibility_checks": [
            "Existing subscription & customer identifier table compatibility",
            "Webhook signature verification and idempotent event handling",
            "Retry, grace-period, and failure synchronization",
        ],
        "developer_decisions": [
            "Whether active subscriptions must continue without interruption across cutover",
            "Whether billing stays in an isolated service initially or ports natively",
            "Whether inbound billing webhook URLs and secrets must remain unchanged",
        ],
        "preferred_tier": "maintained_ecosystem_library",
        "supports_sidecar": True,
    },
    {
        "match_tokens": ("permission", "hasroles", "haspermissions", "model_has_roles", "rbac"),
        "capabilities": ["role_permission_checks", "database_backed_rbac", "policy_and_middleware_enforcement"],
        "detected_labels": {
            "HasRoles": "Model roles & permissions trait (`HasRoles`)",
            "assignRole": "Dynamic role assignment",
            "hasRole": "Runtime role checks",
            "hasPermissionTo": "Runtime permission checks",
            "roles": "Existing `roles`/`permissions`/`model_has_roles` DB tables",
        },
        "search_queries": {
            "go": ["rbac authorization middleware"],
            "rust": ["rbac authorization permissions"],
        },
        "compatibility_checks": [
            "Existing `roles`, `permissions`, `model_has_roles`, and `model_has_permissions` table continuity (including `model_type` FQCNs)",
            "Team-scoped or wildcard permission semantics if enabled in `config/permission.php`",
            "Middleware and policy/gate authorization parity",
        ],
        "developer_decisions": [
            "Prefer a small native authorization service querying existing RBAC tables vs. introducing an external policy engine",
            "Whether wildcard permissions or team/tenant scoping are active",
        ],
        "preferred_tier": "native_stdlib_implementation",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("socialite", "oauth2", "oidc"),
        "capabilities": ["oauth2_authorization_code", "pkce_state_verification", "provider_profile_fetch"],
        "detected_labels": {
            "redirect": "OAuth2 provider redirect flow",
            "user": "Provider profile lookup & callback handling",
            "stateless": "Stateless OAuth callback mode",
        },
        "search_queries": {
            "go": ["oauth2 client authorization code pkce"],
            "rust": ["oauth2 client pkce async"],
        },
        "compatibility_checks": [
            "Exact OAuth callback URL and CSRF `state` / PKCE session parity",
            "Existing provider user ID mapping",
        ],
        "developer_decisions": [
            "Which OAuth providers are enabled in production (`config/services.php`)",
            "Whether stateless JWT vs. session state validation is required",
        ],
        "preferred_tier": "maintained_ecosystem_library",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("passport", "oauth_clients", "oauth_access_tokens"),
        "capabilities": ["oauth2_server", "rsa_jwt_issuance_and_verification", "oauth_client_and_token_tables"],
        "detected_labels": {
            "HasApiTokens": "OAuth2 API token issuance on user model",
            "oauth_clients": "Existing `oauth_clients` / `oauth_access_tokens` schema",
            "tokenCan": "Token scope enforcement",
        },
        "search_queries": {
            "go": ["jwt rs256 oauth2 server"],
            "rust": ["jwt rs256 oauth2 server"],
        },
        "compatibility_checks": [
            "Preserve `oauth_clients`, `oauth_access_tokens`, `oauth_refresh_tokens`, `oauth_auth_codes` tables",
            "Reuse existing RSA `oauth-private.key` / `oauth-public.key` so active JWTs survive cutover",
        ],
        "developer_decisions": [
            "Whether active issued Passport bearer JWTs must remain valid across cutover",
            "Which OAuth2 grant types (client_credentials, auth_code, password, personal) are in use",
        ],
        "preferred_tier": "maintained_ecosystem_library",
        "supports_sidecar": True,
    },
    {
        "match_tokens": ("scout", "searchable", "meilisearch", "algolia", "typesense"),
        "capabilities": ["full_text_search", "index_synchronization", "search_query_pagination"],
        "detected_labels": {
            "Searchable": "Model search indexing trait (`Searchable`)",
            "search": "Full-text search query dispatch",
            "meilisearch": "Meilisearch driver configuration",
            "algolia": "Algolia driver configuration",
        },
        "search_queries": {
            "go": ["meilisearch client full text search"],
            "rust": ["meilisearch search sdk"],
        },
        "compatibility_checks": [
            "Preserve index names, filterable attributes, and ranking semantics",
            "Verify async index sync job parity (`searchable` / `unsearchable` model lifecycle hooks)",
        ],
        "developer_decisions": [
            "Confirmed active Scout backend engine (`meilisearch`, `algolia`, `typesense`, or SQL full-text)",
            "Whether simple DB queries (`tsvector`/LIKE) suffice vs. dedicated search SDK",
        ],
        "preferred_tier": "maintained_ecosystem_library",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("flysystem", "s3", "temporaryurl", "aws-sdk", "awss3v3", "bucket"),
        "capabilities": ["s3_object_storage", "presigned_urls", "multipart_object_upload"],
        "detected_labels": {
            "filesystems.php": "S3 / Flysystem disk configuration",
            "temporaryUrl": "Pre-signed download URL generation",
        },
        "search_queries": {
            "go": ["aws s3 sdk presigned url"],
            "rust": ["aws s3 object storage sdk"],
        },
        "compatibility_checks": [
            "Existing S3 object key prefixes, bucket regions, endpoint overrides (MinIO/R2), and ACL compatibility",
            "Presigned URL expiry and HTTP header parity",
        ],
        "developer_decisions": [
            "Target object storage endpoint & credential compatibility (AWS S3 vs. S3-compatible MinIO/R2)",
        ],
        "preferred_tier": "maintained_ecosystem_library",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("dompdf", "snappy", "tcpdf", "mpdf", "pdf"),
        "capabilities": ["pdf_rendering", "html_template_to_pdf_or_layout", "binary_download_streaming"],
        "detected_labels": {
            "loadView": "Blade/HTML template rendering to PDF",
            "download": "Attachment response with PDF Content-Type/Disposition",
        },
        "search_queries": {
            "go": ["pdf generator html pdf"],
            "rust": ["pdf generator printpdf"],
        },
        "compatibility_checks": [
            "Invoice/report layout fidelity, UTF-8 fonts, and CSS rendering parity",
            "HTTP Content-Type (`application/pdf`) and Content-Disposition filename parity",
        ],
        "developer_decisions": [
            "Pixel-identical HTML/CSS via headless Chromium / Gotenberg sidecar vs. native programmatic PDF layout",
        ],
        "preferred_tier": "external_service_or_sidecar",
        "supports_sidecar": True,
    },
    {
        "match_tokens": ("excel", "spreadsheet", "xlsx", "csv", "calamine"),
        "capabilities": ["spreadsheet_xlsx_import_export", "streaming_csv_xlsx_writer", "column_header_parity"],
        "detected_labels": {
            "FromCollection": "Spreadsheet export class",
            "WithHeadings": "Explicit spreadsheet column headers",
            "ToModel": "Spreadsheet row import into models",
        },
        "search_queries": {
            "go": ["excel xlsx spreadsheet reader writer"],
            "rust": ["xlsx spreadsheet reader writer"],
        },
        "compatibility_checks": [
            "Exact worksheet names, header ordering, numeric/date formatting, and UTF-8 CSV BOM handling",
        ],
        "developer_decisions": [
            "Which import/export formats are used in production (XLSX, CSV, ODS) and max row count memory bounds",
        ],
        "preferred_tier": "maintained_ecosystem_library",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("medialibrary", "interactswithmedia", "hasmedia", "intervention", "registermediaconversions"),
        "capabilities": ["polymorphic_media_storage", "image_thumbnail_conversions", "signed_or_disk_delivery"],
        "detected_labels": {
            "InteractsWithMedia": "Model media attachment trait",
            "media": "Existing polymorphic `media` table",
            "registerMediaConversions": "Queued image resizing/conversion definitions",
        },
        "search_queries": {
            "go": ["image resize thumbnail processing"],
            "rust": ["image resize conversion"],
        },
        "compatibility_checks": [
            "Preserve `media` table rows, `model_type` literal FQCNs, UUIDs, and conversion file paths on disk/S3",
        ],
        "developer_decisions": [
            "Whether image conversions are re-rendered synchronously or asynchronously on existing `media` records",
        ],
        "preferred_tier": "native_stdlib_implementation",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("webhook-server", "webhook-client", "webhookcall", "processwebhookjob"),
        "capabilities": ["hmac_sha256_signature_verification", "idempotent_webhook_persistence", "queued_retry_delivery"],
        "detected_labels": {
            "WebhookCall": "Outbound signed webhook delivery",
            "webhook_calls": "Webhook deduplication/idempotency table",
        },
        "search_queries": {
            "go": ["hmac webhook verification backoff"],
            "rust": ["hmac webhook signature retry"],
        },
        "compatibility_checks": [
            "Constant-time HMAC comparison matching exact signature header name and encoding",
            "Retry backoff schedule and idempotency storage schema parity",
        ],
        "developer_decisions": [
            "Exact HMAC header format (`sha256=...` vs raw hex) and retry limits",
        ],
        "preferred_tier": "native_stdlib_implementation",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("activitylog", "logsactivity", "activity_log"),
        "capabilities": ["audit_trail_logging", "polymorphic_subject_causer_persistence"],
        "detected_labels": {
            "LogsActivity": "Model lifecycle audit trail trait",
            "activity_log": "Existing `activity_log` schema continuity",
        },
        "search_queries": {},
        "compatibility_checks": [
            "Preserve `activity_log` columns (`subject_type`, `causer_type`, JSON `properties`) and existing rows",
        ],
        "developer_decisions": [
            "Adopt a focused native event listener writing directly to `activity_log` vs. deferring non-critical logs",
        ],
        "preferred_tier": "native_stdlib_implementation",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("fortify", "otp", "totp", "2fa", "twofactor"),
        "capabilities": ["auth_endpoints", "totp_two_factor_auth", "password_reset_tokens"],
        "detected_labels": {
            "fortify": "Headless authentication & TOTP 2FA flows",
        },
        "search_queries": {
            "go": ["totp one time password otp"],
            "rust": ["totp two factor otp"],
        },
        "compatibility_checks": [
            "Existing encrypted `two_factor_secret` / recovery codes decryptability (`APP_KEY` compatibility)",
        ],
        "developer_decisions": [
            "Whether 2FA / TOTP and Fortify registration flows are enabled in production",
        ],
        "preferred_tier": "native_stdlib_implementation",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("predis", "redis"),
        "capabilities": ["redis_client", "prefixed_cache_and_queue_keys"],
        "detected_labels": {
            "database.php": "Redis cluster/standalone driver config",
        },
        "search_queries": {
            "go": ["redis client cluster"],
            "rust": ["async redis client"],
        },
        "compatibility_checks": [
            "Exact `REDIS_PREFIX`, cache serialization format, and queue key naming alignment with PHP",
        ],
        "developer_decisions": [
            "Confirm Redis cluster/TLS settings and shared-Redis cutover compatibility",
        ],
        "preferred_tier": "maintained_ecosystem_library",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("sentry", "bugsnag", "rollbar", "flare"),
        "capabilities": ["error_tracking", "panic_and_request_tracing"],
        "detected_labels": {
            "captureException": "Application error capture hook",
        },
        "search_queries": {
            "go": ["sentry error tracking sdk"],
            "rust": ["sentry error tracking sdk"],
        },
        "compatibility_checks": [
            "Environment variables (`SENTRY_LARAVEL_DSN` / `SENTRY_DSN`), trace sampling rate, and PII scrubbing parity",
        ],
        "developer_decisions": [
            "Confirm whether error reporting SDK is required before initial cutover",
        ],
        "preferred_tier": "maintained_ecosystem_library",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("doctrine/dbal", "dbal", "doctrine"),
        "capabilities": ["schema_column_modification", "sql_ddl_introspection"],
        "detected_labels": {
            "Schema": "Legacy Laravel column ->change() / renameColumn() schema migrations",
        },
        "search_queries": {},
        "compatibility_checks": [
            "Ensure all `->change()` and `renameColumn()` migrations are reflected cleanly in target SQL DDL migrations",
        ],
        "developer_decisions": [
            "Confirm historical `doctrine/dbal` column alteration migrations are already folded into target baseline DDL",
        ],
        "preferred_tier": "native_stdlib_implementation",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("fruitcake/laravel-cors", "stack-cors", "handlecors"),
        "capabilities": ["http_cors_headers", "preflight_options_handling", "credentialed_origin_allowlist"],
        "detected_labels": {
            "cors.php": "Legacy fruitcake/laravel-cors middleware configuration",
        },
        "search_queries": {},
        "compatibility_checks": [
            "Preserve exact `allowed_origins`, `allowed_methods`, `allowed_headers`, `exposed_headers`, and `supports_credentials` parity without wildcard `*` credentials",
        ],
        "developer_decisions": [
            "Confirm production `allowed_origins` list migrated from `config/cors.php`",
        ],
        "preferred_tier": "existing_target_framework_capability",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("livewire", "filament"),
        "capabilities": ["server_driven_ui_or_admin", "stateful_component_actions", "auth_guarded_admin_routes"],
        "detected_labels": {
            "Component": "Livewire stateful UI components",
            "filament": "Filament admin panel resources & tables",
        },
        "search_queries": {},
        "compatibility_checks": [
            "No 1:1 PHP Livewire stateful wire-protocol equivalent exists in Go/Rust",
            "Admin authorization policies and route prefixes (`/admin/*`)",
        ],
        "developer_decisions": [
            "Port UI to Inertia.js + React/Vue, HTMX + stdlib endpoints, or isolate `/admin` behind reverse proxy temporarily",
        ],
        "preferred_tier": "native_stdlib_implementation",
        "supports_sidecar": True,
    },
    {
        "match_tokens": ("laravel-data", "query-builder", "ziggy", "backup"),
        "capabilities": ["typed_dtos_or_allowlisted_queries"],
        "detected_labels": {},
        "search_queries": {},
        "compatibility_checks": [
            "Preserve exact HTTP query filter/sort/include parameter names and DTO validation rules",
        ],
        "developer_decisions": [
            "Implement natively with target framework typed input structs and explicit allowlisted query helpers",
        ],
        "preferred_tier": "existing_target_framework_capability",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("jwt-auth", "jwtauth", "tymon", "php-open-source-saver"),
        "capabilities": ["jwt_signing_and_verification", "token_refresh_and_blacklist", "auth_guard_integration"],
        "detected_labels": {
            "JWTAuth": "JWT token issuing, refresh, and guard validation",
            "JWTSubject": "User/entity JWT subject & custom claims interface",
        },
        "search_queries": {
            "go": ["jwt authentication"],
            "rust": ["jwt token validation"],
        },
        "compatibility_checks": [
            "Match exact signing algorithm (HS256/RS256/EdDSA), `JWT_SECRET` / key paths, claim names (`sub`, `exp`, custom claims), and TTL",
            "Preserve token invalidation/blacklist behavior across cutover",
        ],
        "developer_decisions": [
            "Whether active PHP-issued JWT tokens must validate seamlessly in the Go/Rust service after cutover",
        ],
        "preferred_tier": "maintained_ecosystem_library",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("laravel-datatables", "datatables", "yajra"),
        "capabilities": ["server_side_table_pagination", "column_sorting_and_filtering", "json_table_response_contract"],
        "detected_labels": {
            "DataTables": "Server-side DataTables JSON endpoint formatting",
        },
        "search_queries": {},
        "compatibility_checks": [
            "Preserve DataTables request/response schema (`draw`, `recordsTotal`, `recordsFiltered`, `data`, column ordering)",
            "Allowlist sortable/searchable SQL columns explicitly instead of dynamic raw column interpolation",
        ],
        "developer_decisions": [
            "Confirm which endpoints must retain the exact DataTables JSON wire schema for existing frontend widgets",
        ],
        "preferred_tier": "native_stdlib_implementation",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("carbon", "nesbot"),
        "capabilities": ["timezone_aware_datetime", "date_formatting_and_arithmetic"],
        "detected_labels": {
            "Carbon": "Timezone-aware date/time formatting and arithmetic",
        },
        "search_queries": {},
        "compatibility_checks": [
            "Match PHP Carbon serialization formats (ISO-8601, Y-m-d H:i:s, timezone offsets) using Go `time` or Rust `chrono`/`jiff`",
        ],
        "developer_decisions": [
            "Verify serialized timestamp precision and timezone normalization against existing API contracts",
        ],
        "preferred_tier": "native_stdlib_implementation",
        "supports_sidecar": False,
    },
    {
        "match_tokens": ("guzzlehttp", "guzzle"),
        "capabilities": ["http_client_requests", "retries_timeouts_and_middleware"],
        "detected_labels": {
            "GuzzleHttp": "Outbound HTTP client requests, timeouts, and middleware",
        },
        "search_queries": {},
        "compatibility_checks": [
            "Port timeouts, retry backoff, base URIs, and auth headers using Go `net/http` client or Rust `reqwest`",
        ],
        "developer_decisions": [
            "Audit external HTTP client timeouts, TLS settings, and retry idempotency",
        ],
        "preferred_tier": "native_stdlib_implementation",
        "supports_sidecar": False,
    },
]


_CUSTOM_DOMAIN_RULES: list[dict[str, Any]] = []


def register_capability_rule(rule: dict[str, Any]) -> None:
    """Register an extensible capability extraction rule without modifying core _DOMAIN_RULES."""
    if not isinstance(rule, dict) or not rule.get("match_tokens"):
        raise ValueError("Capability rule must contain non-empty 'match_tokens'.")
    _CUSTOM_DOMAIN_RULES.append(dict(rule))


def _load_workspace_capability_rules(source_dir: Path | None) -> list[dict[str, Any]]:
    if source_dir is None:
        return []
    for candidate_root in (source_dir, source_dir.parent):
        cfg = candidate_root / ".laravel-migrate" / "capability-rules.json"
        if cfg.is_file():
            try:
                data = json.loads(cfg.read_text(encoding="utf-8"))
                rules = data if isinstance(data, list) else data.get("rules", [])
                return [r for r in rules if isinstance(r, dict) and r.get("match_tokens")]
            except (OSError, json.JSONDecodeError):
                return []
    return []


def _derive_search_terms(package: str, usage: dict[str, Any], lock_meta: dict[str, Any] | None) -> dict[str, list[str]]:
    raw_tokens: list[str] = []
    if "/" in package:
        raw_tokens.extend(re.split(r"[-_/]+", package.split("/", 1)[1]))
    else:
        raw_tokens.extend(re.split(r"[-_/]+", package))
    if lock_meta and lock_meta.get("keywords"):
        raw_tokens.extend(str(k).lower() for k in lock_meta["keywords"][:4])
    if lock_meta and lock_meta.get("description"):
        desc_words = [
            w.lower()
            for w in re.findall(r"[a-zA-Z]{4,}", str(lock_meta["description"]))
            if w.lower() not in {"laravel", "package", "simple", "easy", "this", "with", "that", "from", "for"}
        ]
        raw_tokens.extend(desc_words[:4])
    raw_tokens.extend(c.lower() for c in (usage.get("config_drivers") or []))
    stop = {"php", "laravel", "spatie", "vendor", "acme", "sdk", "client", "library", "pkg", "bespoke", "mystery"}
    cleaned = [t for t in dict.fromkeys(raw_tokens) if len(t) >= 3 and t not in stop]
    query = " ".join(cleaned[:3]).strip()
    if not query:
        return {"go": [], "rust": []}
    return {"go": [query], "rust": [query]}


def extract_capabilities(
    package: str,
    usage: dict[str, Any],
    lock_meta: dict[str, Any] | None = None,
    *,
    source_dir: Path | None = None,
) -> dict[str, Any]:
    """Derive concrete capabilities, compatibility checks, and ecosystem search queries from source usage."""
    signal_blob = " ".join(
        [
            package.lower(),
            " ".join(str(s).lower() for s in (usage.get("imported_symbols") or [])),
            " ".join(str(s).lower() for s in (usage.get("used_traits_and_classes") or [])),
            " ".join(str(s).lower() for s in (usage.get("method_calls_sample") or [])),
            " ".join(str(s).lower() for s in (usage.get("config_drivers") or [])),
            " ".join(str(s).lower() for s in (usage.get("related_tables") or [])),
            str((lock_meta or {}).get("description") or "").lower(),
        ]
    )

    all_rules = [*_CUSTOM_DOMAIN_RULES, *_load_workspace_capability_rules(source_dir), *_DOMAIN_RULES]
    matched_scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, rule in enumerate(all_rules):
        hits = sum(
            1
            for tok in rule["match_tokens"]
            if re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", signal_blob)
        )
        if hits > 0:
            matched_scored.append((hits, -idx, rule))
    matched_scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    matched_rules = [item[2] for item in matched_scored]
    matched_rule = matched_rules[0] if matched_rules else None

    detected_functionality: list[str] = []
    for rule in matched_rules:
        for sym_key, label in (rule.get("detected_labels") or {}).items():
            if (
                sym_key in (usage.get("used_traits_and_classes") or [])
                or sym_key in (usage.get("method_calls_sample") or [])
                or sym_key in (usage.get("related_tables") or [])
                or sym_key in (usage.get("config_drivers") or [])
                or any(sym_key in cfg for cfg in (usage.get("config_files") or []))
            ) and label not in detected_functionality:
                detected_functionality.append(label)

    # Fallback directly to observed imports/methods/tables so we never fabricate usage
    if not detected_functionality and usage.get("observed_in_source"):
        for tr in usage.get("used_traits_and_classes") or []:
            detected_functionality.append(f"Uses trait/class `{tr}`")
        for tbl in usage.get("related_tables") or []:
            detected_functionality.append(f"Reads/writes `{tbl}` table")
        if usage.get("method_calls_sample"):
            detected_functionality.append(
                "Invokes methods: " + ", ".join(f"`{m}()`" for m in usage["method_calls_sample"][:5])
            )
    if not detected_functionality:
        if usage.get("observed_in_source"):
            detected_functionality.append(
                f"Referenced in {', '.join(usage['matched_files'][:3])}"
            )
        else:
            desc = str((lock_meta or {}).get("description") or "").strip()
            detected_functionality.append(
                f"Declared in composer.json (no direct references found in scanned PHP source{': ' + desc if desc else ''})"
            )

    if matched_rule:
        req_caps: list[str] = []
        compat_checks: list[str] = []
        dev_decisions: list[str] = []
        queries: dict[str, list[str]] = {}
        for rule in matched_rules:
            for cap in rule.get("capabilities") or []:
                if cap not in req_caps:
                    req_caps.append(cap)
            for chk in rule.get("compatibility_checks") or []:
                if chk not in compat_checks:
                    compat_checks.append(chk)
            for dec in rule.get("developer_decisions") or []:
                if dec not in dev_decisions:
                    dev_decisions.append(dec)
            for lang, q_list in (rule.get("search_queries") or {}).items():
                bucket = queries.setdefault(lang, [])
                for q in q_list or []:
                    if q not in bucket:
                        bucket.append(q)
        if usage.get("config_drivers"):
            for drv in usage["config_drivers"]:
                cap = f"{drv}_driver"
                if cap not in req_caps:
                    req_caps.append(cap)
        # Enrich search query dynamically with active config driver when discovered in PHP config
        for lang in ("go", "rust"):
            if usage.get("config_drivers") and queries.get(lang):
                drv = usage["config_drivers"][0]
                if drv not in queries[lang][0]:
                    queries[lang] = [f"{drv} {queries[lang][0]}", *queries[lang][1:]]
        preferred_tier = str(matched_rule["preferred_tier"])
        supports_sidecar = any(bool(r.get("supports_sidecar")) for r in matched_rules)
    else:
        req_caps = []
        if usage.get("method_calls_sample"):
            req_caps.extend(f"method:{m}" for m in usage["method_calls_sample"][:5])
        if usage.get("related_tables"):
            req_caps.extend(f"table:{t}" for t in usage["related_tables"])
        if not req_caps:
            req_caps.append(f"capability:{package.split('/')[-1]}")
        queries = _derive_search_terms(package, usage, lock_meta)
        compat_checks = [
            f"Audit exact calls in {', '.join(usage['matched_files'][:3]) or 'app/'} and preserve public HTTP/DB contracts",
        ]
        dev_decisions = [
            f"Choose target implementation approach for `{package}`: native stdlib, verified ecosystem library, sidecar service, or defer",
        ]
        preferred_tier = "defer_or_unsupported"
        supports_sidecar = True

    return {
        "detected_functionality": detected_functionality,
        "required_capabilities": req_caps,
        "capability_search_queries": queries,
        "compatibility_checks": compat_checks,
        "developer_decisions": dev_decisions,
        "preferred_tier": preferred_tier,
        "supports_sidecar": supports_sidecar,
        "source_evidence": usage,
    }
