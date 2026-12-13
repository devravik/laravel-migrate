"""Orchestrate PHP capability extraction, ecosystem discovery, and deterministic verification."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from analyzer.capability_extractor import extract_capabilities
from analyzer.composer import CORE_FRAMEWORK_RULES, extract_composer_lock_metadata
from analyzer.usage_scanner import collect_source_corpus, scan_package_usage
from discovery.http_client import HttpGetFn, HttpPostFn
from discovery.providers import (
    fetch_ecosystem_metadata,
    fetch_vcs_metadata,
    list_registered_ecosystems,
    search_ecosystem_candidates,
)
from recommendation.schemas import (
    build_candidate_evaluation,
    choose_recommendation_order,
    utc_now_iso,
)
from verification.compatibility import check_toolchain_compatibility, evaluate_mandatory_criteria
from verification.license import verify_license
from verification.maintenance import verify_maintenance
from verification.security import verify_security_osv

MANDATORY_CRITERIA = (
    "feature_compatibility",
    "maintenance",
    "compatibility",
    "security",
    "license",
    "stability",
    "documentation",
    "adoption",
    "integration",
    "migration_cost",
)


def lookup_latest_version(
    registry: str,
    package: str,
    timeout: float = 4.0,
    *,
    http_get: HttpGetFn | None = None,
) -> dict[str, Any]:
    """Query registered ecosystem metadata provider for `registry` (fail-soft offline)."""
    return fetch_ecosystem_metadata(registry, package, http_get=http_get)


def _evaluate_candidate(
    *,
    registry: str,
    candidate_spec: dict[str, Any],
    required_capabilities: list[str],
    online: bool,
    fetcher: Callable[[str, str], dict[str, Any]],
    http_get: HttpGetFn | None,
    http_post: HttpPostFn | None,
    target_toolchain_version: str | None,
    query_extended_apis: bool,
) -> dict[str, Any]:
    pkg = str(candidate_spec["package"])
    purpose = str(candidate_spec.get("purpose") or f"{registry} ecosystem candidate")
    source_kind = str(candidate_spec.get("source_kind") or candidate_spec.get("discovery_source") or "candidate")
    feature_matrix = candidate_spec.get("feature_compatibility_matrix") or []
    limitations = list(candidate_spec.get("known_limitations") or [])

    if online:
        reg_meta = fetcher(registry, pkg)
        # Normalize minimal custom version_fetcher payloads (used in tests or offline mocks)
        if "lookup_status" not in reg_meta:
            reg_meta = {
                **reg_meta,
                "lookup_status": "verified_online" if reg_meta.get("latest_version") else "offline_or_unavailable",
            }
        repo_hint = candidate_spec.get("repository_url") or reg_meta.get("repository_url") or (
            pkg if pkg.startswith(("github.com/", "gitlab.com/")) else None
        )
        gh_meta = (
            fetch_vcs_metadata(repo_hint, http_get=http_get)
            if (query_extended_apis and repo_hint)
            else {"status": "unverified", "repository_url": repo_hint}
        )
        maint_info = verify_maintenance(reg_meta, gh_meta)
        lic_info = verify_license(
            registry,
            pkg,
            reg_meta,
            gh_meta,
            query_clearlydefined=query_extended_apis,
            http_get=http_get,
        )
        osv_pkg = str(reg_meta.get("module") or reg_meta.get("package") or pkg)
        sec_info = verify_security_osv(
            registry,
            osv_pkg,
            reg_meta.get("latest_version"),
            online=query_extended_apis,
            http_post=http_post,
        )
        tc_info = check_toolchain_compatibility(registry, reg_meta, target_toolchain_version)
        rubric, v_status = evaluate_mandatory_criteria(
            registry=registry,
            registry_meta=reg_meta,
            maintenance_info=maint_info,
            license_info=lic_info,
            security_info=sec_info,
            toolchain_info=tc_info,
            required_capabilities=required_capabilities,
            llm_feature_matrix=feature_matrix,
            candidate_purpose=purpose,
        )
    else:
        reg_meta = {
            "package": pkg,
            "registry": registry,
            "latest_version": candidate_spec.get("latest_version"),
            "published_at": None,
            "docs_url": candidate_spec.get("docs_url"),
            "docs_verified": False,
            "lookup_status": "not_queried",
        }
        gh_meta = {"status": "unverified", "repository_url": candidate_spec.get("repository_url")}
        maint_info = {"status": "unverified"}
        lic_info = {"status": "unverified", "license": None, "category": "unknown", "source": None}
        sec_info = {"status": "unverified", "vulnerabilities_count": None, "advisories": []}
        tc_info = {"status": "unverified", "required_toolchain": None, "target_toolchain": target_toolchain_version}
        rubric = {c: "unverified" for c in MANDATORY_CRITERIA}
        v_status = "unverified"

    return build_candidate_evaluation(
        registry=registry,
        package=pkg,
        purpose=purpose,
        source_kind=source_kind,
        registry_meta=reg_meta,
        github_meta=gh_meta,
        maintenance_info=maint_info,
        license_info=lic_info,
        security_info=sec_info,
        toolchain_info=tc_info,
        criteria_rubric=rubric,
        verification_status=v_status,
        feature_matrix=feature_matrix,
        limitations=limitations,
    )


def evaluate_single_package(
    pkg: str,
    *,
    section_name: str,
    constraint: str,
    locked: Any,
    corpus: list[tuple[str, str]],
    lock_meta: dict[str, Any] | None,
    check_versions: bool,
    discover: bool,
    fetcher: Callable[[str, str], dict[str, Any]],
    candidate_specs: dict[str, Any] | None = None,
    http_get: HttpGetFn | None = None,
    http_post: HttpPostFn | None = None,
    target_toolchains: dict[str, str | None] | None = None,
    query_extended_apis: bool = True,
    discovery_ts: str | None = None,
    source_dir: Path | None = None,
    ecosystems: tuple[str, ...] | list[str] | None = None,
    primary_ecosystem: str | None = None,
) -> dict[str, Any]:
    """Produce full capability-driven evaluation and deterministic verification for one Composer package."""
    ts = discovery_ts or utc_now_iso()
    usage = scan_package_usage(pkg, corpus, lock_meta)

    prod_syms = (
        usage.get("production_imported_symbols")
        if "production_imported_symbols" in usage
        else usage.get("imported_symbols")
    )
    prod_obs = (
        usage.get("production_observed")
        if "production_observed" in usage
        else usage.get("observed_in_source")
    )
    if section_name == "require_dev" and pkg not in CORE_FRAMEWORK_RULES and not prod_syms and not prod_obs:
        return {
            "package": pkg,
            "section": section_name,
            "constraint": constraint,
            "locked": locked,
            "classification": "dev_only_review",
            "requires_developer_decision": False,
            "summary": "PHP dev/test tooling; replaced by native Go/Rust test toolchain unless CI relies on it.",
            "detected_functionality": ["Development/testing dependency only"],
            "required_capabilities": [],
            "recommended_approach": {
                "tier": "existing_target_framework_capability",
                "summary": "Use target native `go test` / `cargo test` and framework fakes.",
            },
            "alternative_approaches": [],
            "go_alternatives": [],
            "rust_alternatives": [],
            "fallback_strategies": ["Use target native `go test` / `cargo test` and framework fakes."],
            "compatibility_checks": [],
            "developer_decisions": [],
            "verification_status": "verified",
            "confidence": "high",
            "discovery_timestamp": ts,
            "unresolved_questions": [],
        }

    if pkg.startswith(("ext-", "lib-")) or pkg == "composer-runtime-api":
        return {
            "package": pkg,
            "section": section_name,
            "constraint": constraint,
            "locked": locked,
            "classification": "runtime_extension",
            "requires_developer_decision": False,
            "summary": "PHP runtime or library constraint; verify native Go/Rust stdlib or system library coverage only if explicitly invoked.",
            "detected_functionality": [f"PHP runtime dependency `{pkg}`"],
            "required_capabilities": [pkg],
            "recommended_approach": {
                "tier": "native_stdlib_implementation",
                "summary": "Verify Go/Rust standard library coverage (JSON, crypto, TLS, SQL).",
            },
            "alternative_approaches": [],
            "go_alternatives": [],
            "rust_alternatives": [],
            "fallback_strategies": ["Check stdlib/native driver support (e.g. JSON, crypto, TLS, SQL)."],
            "compatibility_checks": [],
            "developer_decisions": [],
            "verification_status": "verified",
            "confidence": "high",
            "discovery_timestamp": ts,
            "unresolved_questions": [],
        }

    core = CORE_FRAMEWORK_RULES.get(pkg)
    if core:
        go_alts = (
            [
                {
                    **core["go_builtin"],
                    "verification_status": "verified",
                    "lookup_status": "core_framework",
                    "latest_version": None,
                }
            ]
            if core.get("go_builtin")
            else []
        )
        rust_alts = (
            [
                {
                    **core["rust_builtin"],
                    "verification_status": "verified",
                    "lookup_status": "core_framework",
                    "latest_version": None,
                }
            ]
            if core.get("rust_builtin")
            else []
        )
        return {
            "package": pkg,
            "section": section_name,
            "constraint": constraint,
            "locked": locked,
            "classification": core["classification"],
            "requires_developer_decision": bool(core["requires_developer_decision"]),
            "summary": core["summary"],
            "detected_functionality": [core["summary"]],
            "required_capabilities": list(core.get("required_capabilities") or []),
            "source_evidence": usage,
            "recommended_approach": {
                "tier": core["recommended_tier"],
                "summary": core["summary"],
            },
            "alternative_approaches": [],
            "go_alternatives": go_alts,
            "rust_alternatives": rust_alts,
            "fallback_strategies": list(core["fallback_strategies"]),
            "compatibility_checks": [],
            "developer_decisions": [core["summary"]] if core["requires_developer_decision"] else [],
            "verification_status": "partially_verified" if core["requires_developer_decision"] else "verified",
            "confidence": "medium" if core["requires_developer_decision"] else "high",
            "discovery_timestamp": ts,
            "unresolved_questions": [],
        }

    # Third-party package: source usage scan -> capability extraction -> dynamic discovery -> deterministic verification
    caps = extract_capabilities(pkg, usage, lock_meta, source_dir=source_dir)
    pkg_cand_input = (candidate_specs or {}).get(pkg) or {}

    active_ecosystems = list(ecosystems or list_registered_ecosystems())
    disc_ecos = (
        [primary_ecosystem]
        if (primary_ecosystem and primary_ecosystem in active_ecosystems)
        else active_ecosystems
    )
    raw_by_eco: dict[str, list[dict[str, Any]]] = {
        eco: list(pkg_cand_input.get(eco) or []) for eco in active_ecosystems
    }

    if discover:
        for eco in disc_ecos:
            seen_eco = {str(c.get("package")) for c in raw_by_eco[eco]}
            eco_queries = list(caps["capability_search_queries"].get(eco) or [])
            for q in eco_queries[:2]:
                for found in search_ecosystem_candidates(eco, q, limit=2, http_get=http_get):
                    if found["package"] not in seen_eco:
                        seen_eco.add(found["package"])
                        raw_by_eco[eco].append(found)

    toolchains = target_toolchains or {}
    eval_by_eco: dict[str, list[dict[str, Any]]] = {eco: [] for eco in active_ecosystems}
    for eco in disc_ecos:
        eval_by_eco[eco] = [
            _evaluate_candidate(
                registry=eco,
                candidate_spec=c,
                required_capabilities=caps["required_capabilities"],
                online=(check_versions or discover),
                fetcher=fetcher,
                http_get=http_get,
                http_post=http_post,
                target_toolchain_version=toolchains.get(eco),
                query_extended_apis=query_extended_apis,
            )
            for c in raw_by_eco[eco]
            if isinstance(c, dict) and c.get("package")
        ]

    go_evaluated = eval_by_eco.get("go", [])
    rust_evaluated = eval_by_eco.get("rust", [])

    classification, rec_approach, hierarchy, confidence = choose_recommendation_order(
        package=pkg,
        capabilities=caps,
        ecosystem_candidates=eval_by_eco,
        llm_rationale=pkg_cand_input.get("llm_evaluation"),
        primary_ecosystem=primary_ecosystem,
    )

    fallback_strategies: list[str] = [
        f"Recommended ({rec_approach.get('tier')}): {rec_approach.get('summary')}",
    ]
    if caps.get("compatibility_checks"):
        fallback_strategies.extend(caps["compatibility_checks"])
    else:
        fallback_strategies.append("Audit exact PHP calls and preserve HTTP/DB contracts before implementation.")

    check_ecos = [primary_ecosystem] if (primary_ecosystem and primary_ecosystem in eval_by_eco) else list(eval_by_eco.keys())
    has_verified_candidate = any(
        c.get("verification_status") == "verified"
        for eco in check_ecos
        for c in eval_by_eco.get(eco, [])
    )
    has_partial_candidate = any(
        c.get("verification_status") == "partially_verified"
        for eco in check_ecos
        for c in eval_by_eco.get(eco, [])
    )
    if has_verified_candidate:
        overall_verification = "verified"
    elif has_partial_candidate or classification == "custom_implementation_recommended":
        overall_verification = "partially_verified"
    else:
        overall_verification = "unverified"

    unresolved: list[str] = []
    if not has_verified_candidate and has_partial_candidate:
        unresolved.append(
            "Candidate metadata is only partially verified (missing license, security, adoption, integration, or feature verification); complete verification before approval."
        )
    elif not has_verified_candidate and any(caps["capability_search_queries"].values()):
        unresolved.append(
            "Ecosystem candidates not yet verified online; inspect capability_search_queries during planning with --discover or verified LLM candidate specs."
        )
    if not usage.get("observed_in_source"):
        unresolved.append("No direct source calls found in app/ or routes/; confirm whether dependency is actively used at runtime.")

    return {
        "package": pkg,
        "section": section_name,
        "constraint": constraint,
        "locked": locked,
        "classification": classification,
        "requires_developer_decision": True,
        "summary": rec_approach.get("summary") or f"Capability-based evaluation for {pkg}.",
        "detected_functionality": caps["detected_functionality"],
        "required_capabilities": caps["required_capabilities"],
        "capability_search_queries": caps["capability_search_queries"],
        "source_evidence": usage,
        "recommended_approach": rec_approach,
        "alternative_approaches": list(pkg_cand_input.get("alternative_approaches") or []),
        "evaluation_hierarchy": hierarchy,
        "ecosystem_candidates": eval_by_eco,
        "go_alternatives": go_evaluated,
        "rust_alternatives": rust_evaluated,
        "fallback_strategies": fallback_strategies,
        "compatibility_checks": caps["compatibility_checks"],
        "developer_decisions": caps["developer_decisions"],
        "known_limitations": list(pkg_cand_input.get("known_limitations") or []),
        "verification_status": overall_verification,
        "confidence": confidence,
        "discovery_timestamp": ts,
        "unresolved_questions": unresolved,
    }


def _inspect_npm_and_repositories(
    packages_json: dict[str, Any],
    source_dir: Path | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Inspect npm frontend/SSR dependencies and custom Composer repositories."""
    npm_entries: list[dict[str, Any]] = []
    npm_raw: dict[str, Any] = dict(packages_json.get("npm") or {})
    if not npm_raw and source_dir is not None:
        pkg_json_path = source_dir / "package.json"
        if pkg_json_path.is_file():
            try:
                pkg_data = json.loads(pkg_json_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(pkg_data, dict):
                    npm_raw = {
                        "dependencies": pkg_data.get("dependencies") or {},
                        "devDependencies": pkg_data.get("devDependencies") or {},
                    }
            except OSError:
                npm_raw = {}
            except ValueError:
                npm_raw = {}

    sec_maps: list[tuple[str, dict[str, Any]]] = []
    if isinstance(npm_raw.get("dependencies"), dict) or isinstance(npm_raw.get("devDependencies"), dict):
        if isinstance(npm_raw.get("dependencies"), dict):
            sec_maps.append(("dependencies", npm_raw["dependencies"]))
        if isinstance(npm_raw.get("devDependencies"), dict):
            sec_maps.append(("devDependencies", npm_raw["devDependencies"]))
    elif npm_raw:
        sec_maps.append(("dependencies", npm_raw))

    server_coupled_markers = ("inertia", "ziggy", "echo", "reverb", "pusher", "ssr", "vite-plugin")
    for sec_name, deps in sec_maps:
        for pkg_name, ver in sorted(deps.items()):
            low = str(pkg_name).lower()
            coupled = any(m in low for m in server_coupled_markers)
            npm_entries.append(
                {
                    "package": pkg_name,
                    "section": sec_name,
                    "constraint": str(ver or ""),
                    "migration_impact": "server_protocol_coupled" if coupled else "frontend_asset_build",
                }
            )

    custom_repos: list[dict[str, Any]] = []
    comp_data: dict[str, Any] = dict(packages_json.get("composer") or {})
    repos_raw = comp_data.get("repositories")
    autoload_info: dict[str, Any] = dict(comp_data.get("autoload") or {})
    if source_dir is not None:
        comp_path = source_dir / "composer.json"
        if comp_path.is_file():
            try:
                disk_comp = json.loads(comp_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(disk_comp, dict):
                    if repos_raw is None:
                        repos_raw = disk_comp.get("repositories")
                    if not autoload_info and isinstance(disk_comp.get("autoload"), dict):
                        autoload_info = dict(disk_comp.get("autoload") or {})
            except (OSError, ValueError):
                pass

    if isinstance(repos_raw, list):
        for r in repos_raw:
            if isinstance(r, dict):
                custom_repos.append(
                    {
                        "type": str(r.get("type") or "unknown"),
                        "url": r.get("url"),
                        "name": r.get("name"),
                        "review_note": "Custom Composer repository requires inspecting private/local package parity manually.",
                    }
                )
    elif isinstance(repos_raw, dict):
        for r_name, r in repos_raw.items():
            if isinstance(r, dict):
                custom_repos.append(
                    {
                        "type": str(r.get("type") or "unknown"),
                        "url": r.get("url"),
                        "name": r_name,
                        "review_note": "Custom Composer repository requires inspecting private/local package parity manually.",
                    }
                )

    return npm_entries, custom_repos


def assess_packages(
    packages_json: dict[str, Any],
    source_dir: Path | None = None,
    check_versions: bool = False,
    version_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
    *,
    discover: bool = False,
    candidate_specs: dict[str, Any] | None = None,
    http_get: HttpGetFn | None = None,
    http_post: HttpPostFn | None = None,
    target_toolchains: dict[str, str | None] | None = None,
    query_extended_apis: bool | None = None,
    ecosystems: tuple[str, ...] | list[str] | None = None,
    primary_ecosystem: str | None = None,
) -> dict[str, Any]:
    """Orchestrate capability extraction, ecosystem discovery, and deterministic verification."""
    ext_apis = (version_fetcher is None) if query_extended_apis is None else query_extended_apis
    fetcher = version_fetcher or (lambda reg, pkg: lookup_latest_version(reg, pkg, http_get=http_get))
    composer = packages_json.get("composer") or {}
    require = composer.get("require") or {}
    require_dev = composer.get("require_dev") or {}

    corpus = collect_source_corpus(source_dir)
    lock_meta_map = extract_composer_lock_metadata(source_dir)
    ts = utc_now_iso()

    assessments: list[dict[str, Any]] = []
    for section_name, deps in (("require", require), ("require_dev", require_dev)):
        for pkg, meta in sorted(deps.items()):
            constraint = str(meta.get("constraint", "")) if isinstance(meta, dict) else str(meta or "")
            locked = meta.get("locked") if isinstance(meta, dict) else None
            entry = evaluate_single_package(
                pkg,
                section_name=section_name,
                constraint=constraint,
                locked=locked,
                corpus=corpus,
                lock_meta=lock_meta_map.get(pkg),
                check_versions=check_versions,
                discover=discover,
                fetcher=fetcher,
                candidate_specs=candidate_specs,
                http_get=http_get,
                http_post=http_post,
                target_toolchains=target_toolchains,
                query_extended_apis=ext_apis,
                discovery_ts=ts,
                source_dir=source_dir,
                ecosystems=ecosystems,
                primary_ecosystem=primary_ecosystem,
            )
            assessments.append(entry)

    npm_entries, custom_repos = _inspect_npm_and_repositories(packages_json, source_dir)
    decisions_needed = [a["package"] for a in assessments if a["requires_developer_decision"]]
    return {
        "schema_version": 2,
        "advisor_mode": "dynamic_capability_verified",
        "discovery_timestamp": ts,
        "versions_checked_online": bool(check_versions or discover),
        "ecosystem_discovery_executed": bool(discover),
        "total_packages": len(assessments),
        "decisions_required_count": len(decisions_needed),
        "decisions_required_packages": decisions_needed,
        "packages": assessments,
        "npm_packages": npm_entries,
        "custom_repositories": custom_repos,
    }
