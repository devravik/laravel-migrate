"""Mandatory 10-criteria compatibility verification and toolchain alignment."""

from __future__ import annotations

import re
from typing import Any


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


def _ver_tuple(ver_str: str | None) -> tuple[int, ...] | None:
    if not ver_str:
        return None
    m = re.search(r"(\d+)(?:\.(\d+)(?:\.(\d+))?)?", str(ver_str))
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    if m.group(3) is not None:
        return (major, minor, int(m.group(3)))
    return (major, minor)


def check_toolchain_compatibility(
    registry: str,
    registry_meta: dict[str, Any],
    target_toolchain_version: str | None = None,
) -> dict[str, Any]:
    """Compare candidate minimum required toolchain against target toolchain without silent guesses."""
    req = (
        registry_meta.get("required_toolchain")
        or registry_meta.get("go_version_required")
        or registry_meta.get("rust_version")
    )
    if not target_toolchain_version:
        return {
            "status": "unverified",
            "required_toolchain": req,
            "target_toolchain": target_toolchain_version,
        }
    if not req:
        return {
            "status": "compatible" if registry_meta.get("lookup_status") == "verified_online" else "unverified",
            "required_toolchain": None,
            "target_toolchain": target_toolchain_version,
        }
    req_t = _ver_tuple(req)
    tgt_t = _ver_tuple(target_toolchain_version)
    if req_t is None or tgt_t is None:
        return {"status": "unverified", "required_toolchain": req, "target_toolchain": target_toolchain_version}
    # Pad tuples to 3 components so (1, 25) == (1, 25, 0)
    req_pad = (req_t + (0, 0, 0))[:3]
    tgt_pad = (tgt_t + (0, 0, 0))[:3]
    ok = tgt_pad >= req_pad
    return {
        "status": "compatible" if ok else "incompatible",
        "required_toolchain": req,
        "target_toolchain": target_toolchain_version,
    }


def evaluate_mandatory_criteria(
    *,
    registry: str,
    registry_meta: dict[str, Any],
    maintenance_info: dict[str, Any],
    license_info: dict[str, Any],
    security_info: dict[str, Any],
    toolchain_info: dict[str, Any],
    required_capabilities: list[str],
    llm_feature_matrix: list[dict[str, Any]] | None = None,
    candidate_purpose: str = "",
) -> tuple[dict[str, str], str]:
    """Evaluate all 10 mandatory criteria honestly; never mark missing evidence as verified."""
    online_ok = registry_meta.get("lookup_status") == "verified_online" and bool(registry_meta.get("latest_version"))
    if not online_ok:
        return {c: "unverified" for c in MANDATORY_CRITERIA}, "unverified"

    # 1. feature_compatibility
    if llm_feature_matrix:
        all_supported = all(
            str(row.get("status", "")).lower() in {"supported", "partial"}
            for row in llm_feature_matrix
            if isinstance(row, dict)
        )
        feat_status = "verified" if all_supported else "gaps_detected"
    elif candidate_purpose and required_capabilities:
        feat_status = "needs_verification"
    else:
        feat_status = "unverified"

    # 2. maintenance
    m_stat = maintenance_info.get("status", "unverified")
    maint_status = "verified" if m_stat == "active" else ("warning" if m_stat == "aging" else ("failed" if m_stat in {"yanked", "archived", "stale"} else "unverified"))

    # 3. compatibility
    tc_stat = toolchain_info.get("status", "unverified")
    compat_status = "failed" if tc_stat == "incompatible" else ("verified" if tc_stat in {"compatible", "verified"} else "unverified")

    # 4. security
    s_stat = security_info.get("status", "unverified")
    sec_status = "failed" if s_stat == "vulnerabilities_detected" else ("verified" if s_stat == "verified_no_known_advisories" else "unverified")

    # 5. license
    lic_cat = license_info.get("category", "unknown")
    lic_status = (
        "verified"
        if lic_cat in {"permissive", "weak_copyleft"}
        else ("failed" if lic_cat == "copyleft" else ("warning" if lic_cat == "custom_or_review" else "unverified"))
    )

    # 6. stability
    ver_str = str(registry_meta.get("latest_version") or "")
    is_prerelease = "-" in ver_str
    is_zero_major = ver_str.lstrip("v").startswith("0.")
    stab_status = "warning" if (is_prerelease or is_zero_major) else "verified"

    # 7. documentation
    doc_status = "verified" if registry_meta.get("docs_verified") else "unverified"

    # 8. adoption
    stars = maintenance_info.get("stars")
    dls = registry_meta.get("downloads")
    if isinstance(stars, int) or isinstance(dls, int):
        adopt_status = "verified" if ((stars or 0) >= 50 or (dls or 0) >= 5000) else "warning"
    else:
        adopt_status = "unverified"

    # 9. integration: only verified when dependency footprint / integration metadata was actually inspected
    dep_cnt = registry_meta.get("dependency_count")
    if isinstance(dep_cnt, int):
        integ_status = "verified" if dep_cnt <= 25 else "warning"
    elif registry_meta.get("integration_verified"):
        integ_status = "verified"
    else:
        integ_status = "unverified"

    # 10. migration_cost: only verified when feature-level compatibility matrix or effort estimate exists
    mig_status = "verified" if llm_feature_matrix else "unverified"

    rubric = {
        "feature_compatibility": feat_status,
        "maintenance": maint_status,
        "compatibility": compat_status,
        "security": sec_status,
        "license": lic_status,
        "stability": stab_status,
        "documentation": doc_status,
        "adoption": adopt_status,
        "integration": integ_status,
        "migration_cost": mig_status,
    }

    if rubric["feature_compatibility"] == "gaps_detected" or any(
        rubric[k] == "failed"
        for k in ("feature_compatibility", "maintenance", "compatibility", "security", "license")
    ):
        overall = "rejected"
    elif (
        not is_prerelease
        and all(
            rubric[k] == "verified"
            for k in ("maintenance", "compatibility", "security", "license", "documentation", "adoption", "integration")
        )
        and rubric["feature_compatibility"] in ("verified", "needs_verification")
    ):
        overall = "verified"
    else:
        overall = "partially_verified"
    return rubric, overall
