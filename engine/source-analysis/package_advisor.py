#!/usr/bin/env python3
"""Third-party package advisor: alternative discovery, live registry version lookup, and fallback strategies."""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable


PACKAGE_REGISTRY: dict[str, dict[str, Any]] = {
    "php": {
        "classification": "runtime_replaced",
        "requires_developer_decision": False,
        "summary": "Replaced by compiled Go or Rust binary.",
        "go_alternatives": [],
        "rust_alternatives": [],
        "fallback_strategies": ["Compile native Go or Rust binary without PHP runtime."],
    },
    "laravel/framework": {
        "classification": "native_builtin",
        "requires_developer_decision": False,
        "summary": "Core framework features covered by Laravel Go / Laravel Rust.",
        "go_alternatives": [{"package": "go.laravel.com", "purpose": "Core Laravel Go framework"}],
        "rust_alternatives": [{"package": "laravel-rust", "purpose": "Core Laravel Rust framework"}],
        "fallback_strategies": ["Use installed target framework skills and documentation."],
    },
    "inertiajs/inertia-laravel": {
        "classification": "native_builtin",
        "requires_developer_decision": False,
        "summary": "Handled natively via target Inertia middleware and inertia-frontend skill.",
        "go_alternatives": [{"package": "go.laravel.com", "purpose": "Built-in Inertia adapter"}],
        "rust_alternatives": [{"package": "laravel-rust", "purpose": "Built-in Inertia adapter"}],
        "fallback_strategies": ["Reuse existing React/Vue/Svelte pages under resources/js/pages/."],
    },
    "laravel/tinker": {
        "classification": "not_required",
        "requires_developer_decision": False,
        "summary": "Interactive PHP REPL is not required in compiled Go/Rust targets.",
        "go_alternatives": [],
        "rust_alternatives": [],
        "fallback_strategies": ["Use `laravel <command>` console commands or unit tests for diagnostics."],
    },
    "laravel/sanctum": {
        "classification": "native_builtin",
        "requires_developer_decision": True,
        "summary": "Session/API token auth; verify token format compatibility with existing personal_access_tokens.",
        "go_alternatives": [{"package": "go.laravel.com", "purpose": "Native auth & token guards"}],
        "rust_alternatives": [{"package": "laravel-rust", "purpose": "Native auth & token guards"}],
        "fallback_strategies": [
            "Use target auth-and-authorization skill and preserve existing token hash verification if live tokens must survive cutover.",
        ],
    },
    "laravel/breeze": {
        "classification": "native_builtin",
        "requires_developer_decision": True,
        "summary": "Auth scaffolding; port login/register/reset handlers and reuse existing frontend pages.",
        "go_alternatives": [],
        "rust_alternatives": [],
        "fallback_strategies": ["Implement auth handlers natively using target auth-and-authorization skill."],
    },
    "laravel/fortify": {
        "classification": "custom_implementation_recommended",
        "requires_developer_decision": True,
        "summary": "Headless auth, password reset, and TOTP 2FA actions.",
        "go_alternatives": [{"package": "github.com/pquerna/otp", "purpose": "TOTP 2FA code generation & verification"}],
        "rust_alternatives": [{"package": "totp-rs", "purpose": "TOTP 2FA code generation & verification"}],
        "fallback_strategies": [
            "Implement auth endpoints natively; use TOTP library only if 2FA is enabled in production.",
        ],
    },
    "laravel/cashier": {
        "classification": "native_alternative_available",
        "requires_developer_decision": True,
        "summary": "Stripe/Paddle billing, subscriptions, and signed webhooks.",
        "go_alternatives": [{"package": "github.com/stripe/stripe-go/v81", "purpose": "Official Stripe Go SDK & webhook verification"}],
        "rust_alternatives": [{"package": "async-stripe", "purpose": "Async Stripe Rust SDK & webhook verification"}],
        "fallback_strategies": [
            "Option A: Port billing flows & webhook handlers using official Stripe Go/Rust SDK while preserving subscriptions tables.",
            "Option B: Keep billing isolated behind an internal service until Phase 2 cutover.",
        ],
    },
    "laravel/socialite": {
        "classification": "native_alternative_available",
        "requires_developer_decision": True,
        "summary": "OAuth2 social login providers (Google, GitHub, etc.).",
        "go_alternatives": [{"package": "golang.org/x/oauth2", "purpose": "Standard Go OAuth2 client"}],
        "rust_alternatives": [{"package": "oauth2", "purpose": "Standard Rust OAuth2 client"}],
        "fallback_strategies": [
            "Implement OAuth2 redirect/callback handlers with state/PKCE verification using native HTTP handlers.",
        ],
    },
    "laravel/scout": {
        "classification": "native_alternative_available",
        "requires_developer_decision": True,
        "summary": "Full-text search indexing & query integration.",
        "go_alternatives": [{"package": "github.com/meilisearch/meilisearch-go", "purpose": "Meilisearch Go SDK"}],
        "rust_alternatives": [{"package": "meilisearch-sdk", "purpose": "Meilisearch Rust SDK"}],
        "fallback_strategies": [
            "Option A: Integrate Meilisearch/Algolia SDK directly in model/job hooks.",
            "Option B: Replace simple search scopes with PostgreSQL tsvector / LIKE queries.",
        ],
    },
    "spatie/laravel-permission": {
        "classification": "native_alternative_available",
        "requires_developer_decision": True,
        "summary": "Database-backed RBAC roles & permissions.",
        "go_alternatives": [{"package": "github.com/casbin/casbin/v2", "purpose": "RBAC/ABAC policy engine (optional)"}],
        "rust_alternatives": [{"package": "casbin", "purpose": "RBAC/ABAC policy engine (optional)"}],
        "fallback_strategies": [
            "Option A (Recommended): Build lightweight native policy middleware querying existing roles/permissions/model_has_roles tables.",
            "Option B: Adopt Casbin adapter if complex dynamic policy rules exist.",
        ],
    },
    "spatie/laravel-activitylog": {
        "classification": "custom_implementation_recommended",
        "requires_developer_decision": True,
        "summary": "Audit trail logging into activity_log table.",
        "go_alternatives": [],
        "rust_alternatives": [],
        "fallback_strategies": [
            "Implement a focused audit-log helper/event listener writing to the existing activity_log table.",
        ],
    },
    "spatie/laravel-webhook-server": {
        "classification": "custom_implementation_recommended",
        "requires_developer_decision": True,
        "summary": "Signed outbound webhook delivery via queued jobs.",
        "go_alternatives": [],
        "rust_alternatives": [],
        "fallback_strategies": [
            "Implement queued HTTP delivery job with HMAC-SHA256 signing and exponential backoff retries.",
        ],
    },
    "spatie/laravel-webhook-client": {
        "classification": "custom_implementation_recommended",
        "requires_developer_decision": True,
        "summary": "Inbound webhook signature verification & async processing.",
        "go_alternatives": [],
        "rust_alternatives": [],
        "fallback_strategies": [
            "Implement signature verification middleware (constant-time HMAC) + idempotency persistence + queued job dispatch.",
        ],
    },
    "laravel/horizon": {
        "classification": "custom_implementation_recommended",
        "requires_developer_decision": True,
        "summary": "Redis queue worker supervisor & metrics dashboard.",
        "go_alternatives": [],
        "rust_alternatives": [],
        "fallback_strategies": [
            "Use target framework queue workers (`queue:work`) + structured metrics/Prometheus/health endpoints.",
        ],
    },
    "league/flysystem-aws-s3-v3": {
        "classification": "native_alternative_available",
        "requires_developer_decision": True,
        "summary": "S3-compatible object storage driver.",
        "go_alternatives": [{"package": "github.com/aws/aws-sdk-go-v2/service/s3", "purpose": "AWS SDK Go v2 S3 client"}],
        "rust_alternatives": [{"package": "aws-sdk-s3", "purpose": "Official AWS SDK Rust S3 client"}],
        "fallback_strategies": ["Configure target storage driver or AWS S3 SDK with existing bucket credentials."],
    },
    "livewire/livewire": {
        "classification": "custom_implementation_recommended",
        "requires_developer_decision": True,
        "summary": "Stateful PHP Livewire server-rendered components; no 1:1 Go/Rust drop-in.",
        "go_alternatives": [],
        "rust_alternatives": [],
        "fallback_strategies": [
            "Option A (Recommended): Port Livewire components to Inertia.js + React/Vue pages using target inertia-frontend skill.",
            "Option B: Replace interactive widgets with HTMX / Alpine.js backed by plain Go/Rust HTTP endpoints.",
            "Option C: Keep Livewire admin UI temporarily behind reverse proxy while migrating API/workers first.",
        ],
    },
    "tightenco/ziggy": {
        "classification": "custom_implementation_recommended",
        "requires_developer_decision": False,
        "summary": "Exports Laravel named routes to JS; replace with Inertia Wayfinder / typed route helpers or explicit path constants.",
        "go_alternatives": [],
        "rust_alternatives": [],
        "fallback_strategies": ["Replace route('...') JS calls with target Wayfinder helpers or explicit URL constants."],
    },
}


def _escape_go_module(module: str) -> str:
    return re.sub(r"([A-Z])", lambda m: "!" + m.group(1).lower(), module)


def lookup_latest_version(
    registry: str,
    package: str,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Query proxy.golang.org or crates.io for latest stable version (fail-soft offline)."""
    if registry == "go":
        escaped = _escape_go_module(package)
        url = f"https://proxy.golang.org/{escaped}/@latest"
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return {
                    "latest_version": data.get("Version"),
                    "published_at": data.get("Time"),
                    "lookup_status": "verified_online",
                }
        except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError):
            return {"latest_version": None, "lookup_status": "offline_or_unavailable"}

    if registry == "rust":
        url = f"https://crates.io/api/v1/crates/{package}"
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "laravel-migrate/0.1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                crate = data.get("crate") or {}
                versions = data.get("versions") or []
                ver = crate.get("max_stable_version") or crate.get("newest_version")
                matched_ver = next((v for v in versions if v.get("num") == ver), versions[0] if versions else {})
                return {
                    "latest_version": ver,
                    "published_at": crate.get("updated_at"),
                    "license": matched_ver.get("license") or crate.get("license"),
                    "yanked": bool(matched_ver.get("yanked", False)),
                    "lookup_status": "verified_online",
                }
        except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError):
            return {"latest_version": None, "lookup_status": "offline_or_unavailable"}

    return {"latest_version": None, "lookup_status": "unsupported_registry"}


def _enrich_alternatives(
    alts: list[dict[str, str]],
    registry: str,
    check_versions: bool,
    fetcher: Callable[[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for item in alts:
        entry: dict[str, Any] = dict(item)
        if check_versions:
            entry.update(fetcher(registry, item["package"]))
        else:
            entry.update({"latest_version": None, "lookup_status": "not_queried"})
        enriched.append(entry)
    return enriched


def assess_packages(
    packages_json: dict[str, Any],
    source_dir: Path | None = None,
    check_versions: bool = False,
    version_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Produce structured package compatibility, live alternatives, and fallback recommendations."""
    fetcher = version_fetcher or (lambda reg, pkg: lookup_latest_version(reg, pkg))
    composer = packages_json.get("composer") or {}
    require = composer.get("require") or {}
    require_dev = composer.get("require_dev") or {}

    assessments: list[dict[str, Any]] = []
    for section_name, deps in (("require", require), ("require_dev", require_dev)):
        for pkg, meta in sorted(deps.items()):
            constraint = str((meta or {}).get("constraint", ""))
            locked = (meta or {}).get("locked")

            if section_name == "require_dev" and pkg not in PACKAGE_REGISTRY:
                assessments.append(
                    {
                        "package": pkg,
                        "section": section_name,
                        "constraint": constraint,
                        "locked": locked,
                        "classification": "dev_only_review",
                        "requires_developer_decision": False,
                        "summary": "PHP dev/test tooling; replaced by native Go/Rust test toolchain unless CI relies on it.",
                        "go_alternatives": [],
                        "rust_alternatives": [],
                        "fallback_strategies": ["Use target native `go test` / `cargo test` and framework fakes."],
                    }
                )
                continue

            if pkg.startswith("ext-"):
                assessments.append(
                    {
                        "package": pkg,
                        "section": section_name,
                        "constraint": constraint,
                        "locked": locked,
                        "classification": "runtime_extension",
                        "requires_developer_decision": False,
                        "summary": "PHP C extension; verify native Go/Rust stdlib or crate coverage only if explicitly invoked.",
                        "go_alternatives": [],
                        "rust_alternatives": [],
                        "fallback_strategies": ["Check stdlib/native driver support (e.g. JSON, crypto, TLS, SQL)."],
                    }
                )
                continue

            reg = PACKAGE_REGISTRY.get(pkg)
            if reg:
                assessments.append(
                    {
                        "package": pkg,
                        "section": section_name,
                        "constraint": constraint,
                        "locked": locked,
                        "classification": reg["classification"],
                        "requires_developer_decision": bool(reg["requires_developer_decision"]),
                        "summary": reg["summary"],
                        "go_alternatives": _enrich_alternatives(
                            reg["go_alternatives"], "go", check_versions, fetcher
                        ),
                        "rust_alternatives": _enrich_alternatives(
                            reg["rust_alternatives"], "rust", check_versions, fetcher
                        ),
                        "fallback_strategies": list(reg["fallback_strategies"]),
                    }
                )
                continue

            assessments.append(
                {
                    "package": pkg,
                    "section": section_name,
                    "constraint": constraint,
                    "locked": locked,
                    "classification": "unsupported_or_needs_decision",
                    "requires_developer_decision": True,
                    "summary": "No verified 1:1 replacement in registry; must be planned with explicit developer choice before implementation.",
                    "go_alternatives": [],
                    "rust_alternatives": [],
                    "fallback_strategies": [
                        "Option A (Custom Native Build): Audit exact calls in app/ and re-implement required functionality natively.",
                        "Option B (Evaluate Ecosystem Library): Identify and verify a Go module or Rust crate and confirm version/license.",
                        "Option C (Sidecar / External Service): Keep behind an isolated HTTP/queue service boundary.",
                        "Option D (Defer): Explicitly exclude or postpone from initial migration scope.",
                    ],
                }
            )

    decisions_needed = [a["package"] for a in assessments if a["requires_developer_decision"]]
    return {
        "schema_version": 1,
        "versions_checked_online": check_versions,
        "total_packages": len(assessments),
        "decisions_required_count": len(decisions_needed),
        "decisions_required_packages": decisions_needed,
        "packages": assessments,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Analyze PHP third-party packages and recommend Go/Rust alternatives.")
    parser.add_argument("--packages", required=True, help="Path to .laravel-migrate/audit/packages.json.")
    parser.add_argument("--check-versions", action="store_true", help="Query proxy.golang.org & crates.io for latest versions.")
    parser.add_argument("--output", help="Optional JSON output path.")
    args = parser.parse_args(argv)

    pkg_data = json.loads(Path(args.packages).read_text(encoding="utf-8"))
    report = assess_packages(pkg_data, check_versions=args.check_versions)
    encoded = json.dumps(report, indent=2) + "\n"
    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(encoded, encoding="utf-8")
    print(encoded.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
