"""Structured recommendation builder following the 6-level migration decision hierarchy."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from recommendation import DECISION_HIERARCHY


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_candidate_evaluation(
    *,
    registry: str,
    package: str,
    purpose: str,
    source_kind: str,
    registry_meta: dict[str, Any],
    github_meta: dict[str, Any],
    maintenance_info: dict[str, Any],
    license_info: dict[str, Any],
    security_info: dict[str, Any],
    toolchain_info: dict[str, Any],
    criteria_rubric: dict[str, str],
    verification_status: str,
    feature_matrix: list[dict[str, Any]] | None = None,
    limitations: list[str] | None = None,
) -> dict[str, Any]:
    """Assemble a complete, evidence-backed target package candidate record."""
    return {
        "package": package,
        "registry": registry,
        "purpose": purpose,
        "source_kind": source_kind,
        "latest_version": registry_meta.get("latest_version"),
        "published_at": registry_meta.get("published_at"),
        "license": license_info.get("license"),
        "license_category": license_info.get("category"),
        "license_source": license_info.get("source"),
        "yanked": bool(registry_meta.get("yanked", False)),
        "repository_url": github_meta.get("repository_url") or registry_meta.get("repository_url"),
        "docs_url": registry_meta.get("docs_url"),
        "docs_verified": bool(registry_meta.get("docs_verified", False)),
        "registry_url": registry_meta.get("registry_url"),
        "lookup_status": registry_meta.get("lookup_status", "unverified"),
        "verification_status": verification_status,
        "maintenance": maintenance_info,
        "security": security_info,
        "toolchain_compatibility": toolchain_info,
        "criteria_rubric": criteria_rubric,
        "feature_compatibility_matrix": feature_matrix or [],
        "known_limitations": limitations or [],
    }


def _score_candidate(cand: dict[str, Any]) -> tuple[int, int, int]:
    st_rank = 2 if cand.get("verification_status") == "verified" else (1 if cand.get("verification_status") == "partially_verified" else 0)
    rubric = cand.get("criteria_rubric") or {}
    v_cnt = sum(1 for v in rubric.values() if v == "verified")
    stars_or_dls = int(((cand.get("maintenance") or {}).get("stars") or 0) or 0)
    return (st_rank, v_cnt, stars_or_dls)


def choose_recommendation_order(
    *,
    package: str,
    capabilities: dict[str, Any],
    go_candidates: list[dict[str, Any]] | None = None,
    rust_candidates: list[dict[str, Any]] | None = None,
    ecosystem_candidates: dict[str, list[dict[str, Any]]] | None = None,
    llm_rationale: dict[str, Any] | None = None,
    primary_ecosystem: str | None = None,
) -> tuple[str, dict[str, Any], list[dict[str, Any]], str]:
    """Evaluate options in strict order: framework -> verified library -> stdlib -> sidecar -> boundary -> defer."""
    pref = capabilities.get("preferred_tier", "defer_or_unsupported")
    all_by_eco: dict[str, list[dict[str, Any]]] = dict(ecosystem_candidates or {})
    if go_candidates is not None:
        all_by_eco.setdefault("go", go_candidates)
    if rust_candidates is not None:
        all_by_eco.setdefault("rust", rust_candidates)

    eval_ecos = [primary_ecosystem] if (primary_ecosystem and primary_ecosystem in all_by_eco) else list(all_by_eco.keys())
    verified_all: list[dict[str, Any]] = []
    partial_all: list[dict[str, Any]] = []
    top_names: list[str] = []
    for eco in eval_ecos:
        eco_verified = sorted(
            [c for c in all_by_eco[eco] if c.get("verification_status") == "verified"],
            key=_score_candidate,
            reverse=True,
        )
        eco_partial = [c for c in all_by_eco[eco] if c.get("verification_status") == "partially_verified"]
        verified_all.extend(eco_verified)
        partial_all.extend(eco_partial)
        if eco_verified:
            top_names.append(str(eco_verified[0]["package"]))
    any_verified = bool(verified_all)
    any_partial = bool(partial_all)

    # Compute candidate confidence + unresolved questions
    unresolved: list[str] = list(capabilities.get("developer_decisions") or [])
    if not any_verified and pref == "maintained_ecosystem_library":
        unresolved.insert(
            0,
            f"No live-verified Go/Rust library has been confirmed yet for `{package}`; run discovery online or provide evaluated candidates.",
        )

    evaluated_hierarchy: list[dict[str, Any]] = []
    for tier in DECISION_HIERARCHY:
        if tier == "existing_target_framework_capability":
            fit = "suitable" if pref == tier else "insufficient_alone"
        elif tier == "maintained_ecosystem_library":
            fit = (
                "verified_available"
                if any_verified
                else (
                    "partially_verified_needs_completion"
                    if any_partial
                    else ("unverified_online_discovery_needed" if capabilities.get("capability_search_queries") else "not_applicable")
                )
            )
        elif tier == "native_stdlib_implementation":
            fit = "recommended" if pref == tier else "viable_alternative"
        elif tier == "external_service_or_sidecar":
            fit = "recommended" if pref == tier else ("viable_alternative" if capabilities.get("supports_sidecar") else "not_needed")
        elif tier == "isolated_legacy_boundary":
            fit = "temporary_cutover_option"
        else:
            fit = "fallback_if_deferred"
        evaluated_hierarchy.append({"option": tier, "assessment": fit})

    # Determine primary recommendation without ever recommending an unverified candidate silently
    if llm_rationale and llm_rationale.get("recommended_approach"):
        rec_approach = dict(llm_rationale["recommended_approach"])
        tier = str(rec_approach.get("tier") or pref)
        classification = "native_alternative_available" if any_verified else (
            "custom_implementation_recommended" if tier in {"native_stdlib_implementation", "external_service_or_sidecar"} else "unsupported_or_needs_decision"
        )
        confidence = str(llm_rationale.get("confidence") or ("high" if any_verified else "low"))
        return classification, rec_approach, evaluated_hierarchy, confidence

    if any_verified:
        classification = "native_alternative_available"
        rec_approach = {
            "tier": "maintained_ecosystem_library",
            "summary": f"Adopt verified target library ({', '.join(top_names)}) while preserving existing database/HTTP contracts.",
        }
        confidence = "medium"
    elif pref in {"native_stdlib_implementation", "existing_target_framework_capability"}:
        classification = "custom_implementation_recommended"
        rec_approach = {
            "tier": pref,
            "summary": f"Implement `{package}` capabilities natively in Go/Rust standard library & target framework without unnecessary third-party dependencies.",
        }
        confidence = "medium"
    elif pref == "external_service_or_sidecar":
        classification = "custom_implementation_recommended"
        rec_approach = {
            "tier": "external_service_or_sidecar",
            "summary": f"Prefer a dedicated rendering/service sidecar or native programmatic helper for `{package}`.",
        }
        confidence = "medium"
    else:
        classification = "unsupported_or_needs_decision"
        rec_approach = {
            "tier": "defer_or_unsupported",
            "summary": f"Unverified dependency `{package}` requires capability discovery, verified target library evaluation, or custom stdlib/sidecar choice before approval.",
        }
        confidence = "low"

    return classification, rec_approach, evaluated_hierarchy, confidence
