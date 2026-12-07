"""Render structured package compatibility, evidence, and audit->plan diffs in Markdown."""

from __future__ import annotations

from typing import Any


def _cand_summary_tuples(entry: dict[str, Any]) -> list[tuple[str, Any, Any, Any]]:
    eco_map = entry.get("ecosystem_candidates") or {}
    cands: list[dict[str, Any]] = []
    if isinstance(eco_map, dict) and eco_map:
        for eco in sorted(eco_map):
            cands.extend(eco_map.get(eco) or [])
    else:
        cands.extend(entry.get("go_alternatives") or [])
        cands.extend(entry.get("rust_alternatives") or [])
    return [
        (str(a.get("registry") or ""), a.get("package"), a.get("latest_version"), a.get("verification_status"))
        for a in cands
        if isinstance(a, dict)
    ]


def compute_discovery_diff(
    previous_packages: dict[str, Any] | list[dict[str, Any]] | None,
    current_packages: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare planning-time package recommendations against earlier audit snapshot."""
    prev_list = (
        previous_packages.get("packages", [])
        if isinstance(previous_packages, dict)
        else (previous_packages or [])
    )
    prev_by_pkg = {str(p.get("package")): p for p in prev_list if isinstance(p, dict) and p.get("package")}
    curr_by_pkg = {str(p.get("package")): p for p in current_packages if isinstance(p, dict) and p.get("package")}

    added = sorted(set(curr_by_pkg) - set(prev_by_pkg))
    removed = sorted(set(prev_by_pkg) - set(curr_by_pkg))
    changed: list[dict[str, Any]] = []
    for pkg in sorted(set(curr_by_pkg) & set(prev_by_pkg)):
        p_old = prev_by_pkg[pkg]
        p_new = curr_by_pkg[pkg]
        old_alts = _cand_summary_tuples(p_old)
        new_alts = _cand_summary_tuples(p_new)
        if (
            p_old.get("classification") != p_new.get("classification")
            or p_old.get("verification_status") != p_new.get("verification_status")
            or old_alts != new_alts
        ):
            changed.append(
                {
                    "package": pkg,
                    "previous_classification": p_old.get("classification"),
                    "current_classification": p_new.get("classification"),
                    "previous_verification_status": p_old.get("verification_status"),
                    "current_verification_status": p_new.get("verification_status"),
                    "previous_candidates": old_alts,
                    "current_candidates": new_alts,
                }
            )
    return {
        "has_changes": bool(added or removed or changed),
        "added_packages": added,
        "removed_packages": removed,
        "changed_recommendations": changed,
    }


def _target_candidates(entry: dict[str, Any], target_kind: str) -> list[dict[str, Any]]:
    eco_map = entry.get("ecosystem_candidates") or {}
    if isinstance(eco_map, dict) and target_kind in eco_map:
        return list(eco_map.get(target_kind) or [])
    if target_kind == "go":
        return list(entry.get("go_alternatives") or [])
    if target_kind == "rust":
        return list(entry.get("rust_alternatives") or [])
    return []


def render_package_report_markdown(
    package_entries: list[dict[str, Any]],
    target_kind: str,
    *,
    discovery_timestamp: str | None = None,
    diff_vs_audit: dict[str, Any] | None = None,
) -> list[str]:
    """Render structured evidence-backed package recommendations for migration-plan.md."""
    lines: list[str] = [
        "## Package Compatibility & Capability Evidence (Developer Sign-Off Required)",
        "",
    ]
    if discovery_timestamp:
        lines.append(f"- **Discovery Timestamp**: `{discovery_timestamp}`")
    if diff_vs_audit and diff_vs_audit.get("has_changes"):
        lines.append(
            f"- **Changes Since Initial Audit**: added={diff_vs_audit.get('added_packages', [])}, "
            f"removed={diff_vs_audit.get('removed_packages', [])}, "
            f"updated={len(diff_vs_audit.get('changed_recommendations', []))}"
        )
    lines.append("")

    lines.extend(
        [
            "| Package | Classification | Verification | Confidence | Candidate / Approach | Decision Needed |",
            "| :--- | :--- | :--- | :--- | :--- | :---: |",
        ]
    )
    for p in package_entries:
        cands = _target_candidates(p, target_kind)
        alts = ", ".join(
            f"`{a['package']}`" + (f" ({a['latest_version']})" if a.get("latest_version") else "")
            for a in cands
        ) or (p.get("recommended_approach") or {}).get("summary") or "Custom / Native implementation"
        dec_req = "YES" if p.get("requires_developer_decision") else "no"
        v_stat = p.get("verification_status", "unverified")
        conf = p.get("confidence", "low")
        lines.append(
            f"| `{p['package']}` | `{p['classification']}` | `{v_stat}` | `{conf}` | {alts} | {dec_req} |"
        )

    # Detailed structured breakdown for dependencies requiring developer decisions or verification evidence
    detailed = [p for p in package_entries if p.get("requires_developer_decision") or _target_candidates(p, target_kind)]
    if detailed:
        lines.extend(["", "### Detailed Dependency Evaluation & Verification Evidence", ""])
        for p in detailed:
            lines.append(f"#### Dependency: `{p['package']}` (`{p.get('verification_status', 'unverified')}`)")
            lines.append("")
            det_fn = p.get("detected_functionality") or []
            if det_fn:
                lines.append("**Detected functionality**")
                lines.extend(f"- {item}" for item in det_fn)
                lines.append("")
            rec = p.get("recommended_approach") or {}
            if rec:
                lines.append(f"**Recommended approach** (`{rec.get('tier', 'unknown')}`)")
                lines.append(f"- {rec.get('summary', '')}")
                lines.append("")
            alts = _target_candidates(p, target_kind)
            if alts:
                lines.append(f"**{target_kind.capitalize()} Candidate Evidence**")
                for a in alts:
                    lines.append(
                        f"- `{a.get('package')}` | version=`{a.get('latest_version') or 'unverified'}` | "
                        f"license=`{a.get('license') or 'unverified'}` | "
                        f"maintenance=`{(a.get('maintenance') or {}).get('status', 'unverified')}` | "
                        f"security=`{(a.get('security') or {}).get('status', 'unverified')}` | "
                        f"status=`{a.get('verification_status', 'unverified')}` | "
                        f"repo={a.get('repository_url') or 'n/a'}"
                    )
                lines.append("")
            cc = p.get("compatibility_checks") or []
            if cc:
                lines.append("**Compatibility checks**")
                lines.extend(f"- {c}" for c in cc)
                lines.append("")
            dd = p.get("developer_decisions") or []
            if dd:
                lines.append("**Developer decisions**")
                lines.extend(f"- {d}" for d in dd)
                lines.append("")
            uq = p.get("unresolved_questions") or []
            if uq:
                lines.append("**Unresolved questions**")
                lines.extend(f"- {q}" for q in uq)
                lines.append("")

    return lines
