#!/usr/bin/env python3
"""M6 Final Parity Report Aggregator & State Reconciler."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

ENGINE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE_DIR / "checkpoint-manager"))

from state_manager import check_source_drift, update_feature  # noqa: E402


def _load_optional(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _compute_test_translation_coverage(
    audit_inv: dict[str, Any] | None,
    state: dict[str, Any],
) -> dict[str, Any] | None:
    if not audit_inv:
        return None
    src_cases = list((audit_inv.get("tests") or {}).get("cases") or [])
    if not src_cases:
        return None

    active = state.get("active_target")
    t_meta = (state.get("targets") or {}).get(active) if active else None
    target_tests: list[str] = []
    if isinstance(t_meta, dict) and t_meta.get("path"):
        t_root = Path(t_meta["path"])
        if t_root.is_dir():
            for dirpath, dirnames, filenames in os.walk(t_root):
                dirnames[:] = sorted(d for d in dirnames if d not in ("vendor", "target", "node_modules", ".git"))
                for fname in sorted(filenames):
                    p = Path(dirpath) / fname
                    if fname.endswith("_test.go") and active == "go":
                        txt = p.read_text(encoding="utf-8", errors="replace")
                        target_tests.extend(re.findall(r"func\s+(Test[A-Za-z0-9_]+)\s*\(", txt))
                    elif fname.endswith(".rs") and active == "rust":
                        txt = p.read_text(encoding="utf-8", errors="replace")
                        target_tests.extend(
                            re.findall(r"#\[(?:tokio::)?test\]\s+(?:async\s+)?fn\s+([A-Za-z0-9_]+)\s*\(", txt)
                        )

    norm_targets = {re.sub(r"[^a-z0-9]+", "", n.lower()) for n in target_tests}
    matched: list[str] = []
    unmatched: list[str] = []
    for tc in src_cases:
        raw_name = str(tc.get("name") or "")
        norm_src = re.sub(r"[^a-z0-9]+", "", raw_name.lower())
        norm_core = norm_src[4:] if norm_src.startswith("test") else norm_src
        if any(norm_core and norm_core in nt for nt in norm_targets):
            matched.append(raw_name)
        else:
            unmatched.append(raw_name)

    ratio = round(len(matched) / len(src_cases), 2) if src_cases else 1.0
    return {
        "source_cases_count": len(src_cases),
        "target_tests_count": len(target_tests),
        "matched_count": len(matched),
        "coverage_ratio": ratio,
        "unmatched_source_cases": unmatched,
    }


def _aggregate_contract_entries(
    matched: list[dict[str, Any]],
) -> tuple[str, list[str], list[str]]:
    """Aggregate status strictly across matched contracts without promoting missing evidence."""
    required = [c for c in matched if c.get("required", True)]
    if not required:
        return "unverified", [], []

    statuses = {str(c.get("status") or "unverified") for c in required}
    tiers_list: list[str] = []
    for c in required:
        t = str(c.get("evidence_tier") or "unverified")
        tiers_list.append(t)
        src_t = c.get("source_evidence_tier")
        if src_t:
            tiers_list.append(str(src_t))
    tiers = sorted(set(tiers_list))
    req_tiers = {str(c.get("evidence_tier") or "unverified") for c in required}
    blockers = [m_msg for c in matched for m_msg in (c.get("mismatches") or [])]

    if "failed" in statuses:
        return "failed", tiers, blockers
    if "blocked" in statuses:
        return "blocked", tiers, blockers
    has_concrete = any(t not in ("unverified", "static_discovery", "") for t in req_tiers)
    if "unverified" in req_tiers or "unverified" in statuses:
        if has_concrete and ("verified" in statuses or "partially_verified" in statuses):
            blockers.append("one or more required contracts or evidence tiers are unverified")
            return "partially_verified", tiers, blockers
        if "unverified" in req_tiers:
            blockers.append("missing explicit evidence_tier on required contract")
        return "unverified", tiers, blockers
    if any(t in ("static_discovery", "") for t in req_tiers):
        if "verified" in statuses or "partially_verified" in statuses:
            blockers.append("verified only via static_discovery without live target replay")
            return "partially_verified", tiers, blockers
        return "unverified", tiers, blockers
    if statuses == {"verified"}:
        return "verified", tiers, blockers
    if "verified" in statuses or "partially_verified" in statuses:
        return "partially_verified", tiers, blockers
    return "unverified", tiers, blockers


def build_compatibility_ledger(workspace: Path) -> dict[str, Any]:
    """Build deterministic Migration Compatibility Ledger linking audit, plan, DB, contracts, and evidence."""
    ws = workspace.resolve()
    mig = ws / ".laravel-migrate"
    state = _load_optional(mig / "state.json") or {}
    active_target = state.get("active_target")
    plan = _load_optional(mig / "plans" / str(active_target or "go") / "plan.json") or {}
    audit_inv = _load_optional(mig / "audit" / "inventory.json") or {}
    audit_db = _load_optional(mig / "audit" / "database.json") or {}
    diff = _load_optional(mig / "verification" / "differential-results.json") or {}
    db_cmp = _load_optional(mig / "verification" / "database-parity.json") or {}
    dep = _load_optional(mig / "verification" / "deployment-check.json") or {}

    diff_results = list(diff.get("results") or [])
    by_route: dict[tuple[str, str], list[dict[str, Any]]] = {}
    by_feature: dict[str, list[dict[str, Any]]] = {}
    for res in diff_results:
        m = str(res.get("method") or "GET").upper()
        u = str(res.get("uri") or "/")
        by_route.setdefault((m, u), []).append(res)
        by_feature.setdefault(str(res.get("feature") or "core"), []).append(res)

    entries: list[dict[str, Any]] = []

    for r in audit_inv.get("routes") or []:
        method = str(r.get("method") or "GET").upper()
        uri = str(r.get("uri") or "/")
        matched = by_route.get((method, uri), [])
        st, tiers, blockers = _aggregate_contract_entries(matched)
        entries.append(
            {
                "kind": "route",
                "id": f"{method} {uri}",
                "source_ref": r.get("file"),
                "contract_ids": [c.get("contract_id") for c in matched if c.get("contract_id")],
                "optional_contract_ids": [c.get("contract_id") for c in matched if c.get("contract_id") and not c.get("required", True)],
                "verification_status": st,
                "evidence_tiers": tiers,
                "blocker_reason": "; ".join(blockers) if blockers else None,
            }
        )

    src_tables = sorted(
        {
            *(audit_db.get("created_tables") or []),
            *(((audit_db.get("effective_schema") or {}).get("tables") or {}).keys()),
        }
    )
    missing_tables = set(db_cmp.get("missing_tables") or [])
    table_diffs = db_cmp.get("table_diffs") or {}
    for tbl in src_tables:
        if tbl in missing_tables:
            st = "failed"
            blocker: str | None = "missing table in target schema"
        elif tbl in table_diffs:
            st = "failed"
            blocker = f"schema diff: {sorted(k for k, v in table_diffs[tbl].items() if v)}"
        elif db_cmp.get("status") == "verified" and db_cmp.get("parity") is True:
            st = "verified"
            blocker = None
        elif db_cmp:
            st = str(db_cmp.get("status") or "partially_verified")
            blocker = "schema or row-delta not fully verified"
        else:
            st = "unverified"
            blocker = "no database-parity.json recorded"
        entries.append(
            {
                "kind": "table",
                "id": tbl,
                "source_ref": "database/migrations",
                "contract_ids": [],
                "verification_status": st,
                "evidence_tiers": ["database_delta"] if db_cmp else [],
                "blocker_reason": blocker,
            }
        )

    obs = (dep.get("observability") or {}) if isinstance(dep, dict) else {}
    for j in audit_inv.get("job_details") or []:
        j_id = str(j.get("file") or j.get("name") or "job")
        q_ok = bool(obs.get("queue_work_subcommand_detected"))
        entries.append(
            {
                "kind": "queue_job",
                "id": j_id,
                "source_ref": j.get("file"),
                "contract_ids": [],
                "verification_status": "partially_verified" if q_ok else "unverified",
                "evidence_tiers": ["target_deployment_scan"] if dep else [],
                "blocker_reason": None if q_ok else "queue:work entrypoint not detected in target",
            }
        )

    for s in audit_inv.get("schedules") or []:
        s_id = str(s.get("target") or "schedule")
        s_ok = bool(obs.get("schedule_run_subcommand_detected"))
        entries.append(
            {
                "kind": "schedule",
                "id": s_id,
                "source_ref": s.get("file") or "routes/console.php",
                "contract_ids": [],
                "verification_status": "partially_verified" if s_ok else "unverified",
                "evidence_tiers": ["target_deployment_scan"] if dep else [],
                "blocker_reason": None if s_ok else "schedule:run entrypoint not detected in target",
            }
        )

    state_feats = state.get("features") or {}
    for feat in plan.get("features") or []:
        fname = str(feat.get("feature") or "")
        st_meta = state_feats.get(fname) or {}
        matched = by_feature.get(fname, [])
        if matched:
            feat_st, tiers, f_blockers = _aggregate_contract_entries(matched)
        else:
            feat_st = str(st_meta.get("status") or "unverified")
            tiers = ["database_delta"] if (fname == "database_migrations" and db_cmp and db_cmp.get("parity") is True) else []
            f_blockers = []
            if feat_st == "verified" and not tiers:
                feat_st = "partially_verified"
                f_blockers = ["no explicit contract or database_delta evidence recorded for feature"]
        entries.append(
            {
                "kind": "feature",
                "id": fname,
                "source_ref": "plan.json",
                "target_artifacts": feat.get("target_artifacts") or [],
                "contract_ids": [c.get("contract_id") for c in matched if c.get("contract_id")],
                "verification_status": feat_st,
                "evidence_tiers": tiers,
                "framework_evidence": st_meta.get("framework_evidence"),
                "blocker_reason": "; ".join(f_blockers) if f_blockers else None,
            }
        )

    counts_by_status: dict[str, int] = {}
    counts_by_kind: dict[str, int] = {}
    for e in entries:
        counts_by_status[e["verification_status"]] = counts_by_status.get(e["verification_status"], 0) + 1
        counts_by_kind[e["kind"]] = counts_by_kind.get(e["kind"], 0) + 1

    return {
        "schema_version": 1,
        "workspace_root": str(ws),
        "active_target": active_target,
        "summary": {
            "total_entries": len(entries),
            "by_status": counts_by_status,
            "by_kind": counts_by_kind,
            "verified_count": counts_by_status.get("verified", 0),
            "partially_verified_count": counts_by_status.get("partially_verified", 0),
            "unverified_count": counts_by_status.get("unverified", 0),
            "failed_count": counts_by_status.get("failed", 0),
            "blocked_count": counts_by_status.get("blocked", 0),
        },
        "entries": entries,
    }


def _reconcile_feature_statuses(
    diff: dict[str, Any] | None,
    component_statuses: dict[str, str],
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Derive honest per-feature verification statuses requiring explicit evidence_tier."""
    if not diff or not diff.get("results"):
        return {}, {}

    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in diff.get("results", []):
        feat = str(item.get("feature") or "core")
        grouped.setdefault(feat, []).append(item)

    global_failed = (
        component_statuses["native_gates"] == "failed"
        or component_statuses["database_parity"] == "failed"
        or component_statuses.get("security_scan") == "failed"
    )
    global_blocked = component_statuses["native_gates"] == "blocked"

    reconciled: dict[str, str] = {}
    tiers_by_feature: dict[str, list[str]] = {}
    for feat, items in sorted(grouped.items()):
        agg_st, tiers, _ = _aggregate_contract_entries(items)
        tiers_by_feature[feat] = tiers
        if agg_st == "failed" or global_failed:
            reconciled[feat] = "failed"
        elif agg_st == "blocked" or global_blocked:
            reconciled[feat] = "blocked"
        elif agg_st == "verified" and component_statuses["native_gates"] in ("passed", "verified"):
            reconciled[feat] = "verified"
        elif agg_st in ("verified", "partially_verified"):
            reconciled[feat] = "partially_verified"
        else:
            reconciled[feat] = "unverified"
    return reconciled, tiers_by_feature


def build_parity_report(
    workspace: Path,
    output_dir: Path | None = None,
    update_state: bool = False,
) -> dict[str, Any]:
    """Aggregate audit, framework intelligence, gates, contracts, and deployment into a parity report."""
    ws = workspace.resolve()
    mig = ws / ".laravel-migrate"
    state = _load_optional(mig / "state.json") or {}
    diff = _load_optional(mig / "verification" / "differential-results.json")
    gates = _load_optional(mig / "verification" / "native-gates.json")
    dep = _load_optional(mig / "verification" / "deployment-check.json")
    db_cmp = _load_optional(mig / "verification" / "database-parity.json")
    mig_hist = _load_optional(mig / "verification" / "migration-history.json")
    applied_mig = _load_optional(mig / "verification" / "applied-migrations.json")
    sec_scan = _load_optional(mig / "verification" / "security-scan.json")
    state_ver = _load_optional(mig / "verification" / "state-compatibility.json")
    audit_inv = _load_optional(mig / "audit" / "inventory.json")

    cat_info = (db_cmp or {}).get("catalog_inspection") or {}
    cat_incomplete = bool(db_cmp) and cat_info.get("status") in ("partial", "fallback", "failed")
    if cat_info.get("status") == "failed":
        db_status = "failed"
    elif cat_incomplete:
        db_status = "unverified"
    elif db_cmp and db_cmp.get("parity") is True and db_cmp.get("compatible", True):
        db_status = "verified"
    elif db_cmp and db_cmp.get("status") == "unverified":
        db_status = "unverified"
    elif db_cmp:
        db_status = "failed"
    else:
        db_status = "unverified"

    source_drift_status = "unverified"
    if (mig / "source-fingerprint.json").is_file() and (state.get("source") or {}).get("path"):
        try:
            drift_res = check_source_drift(ws)
            source_drift_status = "failed" if drift_res.get("has_drift") else "verified"
        except (OSError, json.JSONDecodeError, FileNotFoundError):
            source_drift_status = "failed"

    detected_boundaries = list((audit_inv or {}).get("state_compatibility") or [])
    rec_boundaries = (state_ver or {}).get("boundaries") if isinstance((state_ver or {}).get("boundaries"), dict) else {}
    merged_boundaries: list[dict[str, Any]] = []
    boundary_eval_statuses: list[str] = []

    if detected_boundaries:
        for b in detected_boundaries:
            bid = str(b.get("boundary_id") or "")
            rec = rec_boundaries.get(bid) if bid else None
            if not isinstance(rec, dict):
                merged_boundaries.append({**b, "approved": False})
                boundary_eval_statuses.append("unverified")
                continue
            impl_st = str(rec.get("implementation_status") or b.get("implementation_status") or "pending")
            ver_st = str(rec.get("verification_status") or b.get("verification_status") or "unverified")
            strat_sel = str(rec.get("strategy_selected") or b.get("strategy_selected") or b.get("strategy") or "preserve")
            rb_ok = bool(rec.get("rollback_verified", False))
            app_ok = bool(rec.get("approved", False))
            merged = {
                **b,
                "strategy_selected": strat_sel,
                "implementation_status": impl_st,
                "verification_status": ver_st,
                "rollback_verified": rb_ok,
                "approved": app_ok,
                "evidence": rec.get("evidence") or "",
            }
            if impl_st == "failed" or ver_st == "failed":
                b_gate = "failed"
            elif b.get("approval_required") and not app_ok:
                b_gate = "blocked"
            elif impl_st != "implemented" or ver_st == "unverified":
                b_gate = "unverified"
            elif ver_st == "partially_verified" or (strat_sel in ("preserve", "bridge", "transform") and not rb_ok):
                b_gate = "partially_verified"
            else:
                b_gate = "verified"
            merged["gate_status"] = b_gate
            merged_boundaries.append(merged)
            boundary_eval_statuses.append(b_gate)

        bs_set = set(boundary_eval_statuses)
        if "failed" in bs_set:
            state_comp_status = "failed"
        elif "blocked" in bs_set:
            state_comp_status = "blocked"
        elif bs_set == {"verified"}:
            state_comp_status = "verified"
        elif "verified" in bs_set or "partially_verified" in bs_set:
            state_comp_status = "partially_verified"
        else:
            state_comp_status = "unverified"
    elif rec_boundaries:
        for bid, rec in sorted(rec_boundaries.items()):
            impl_st = str(rec.get("implementation_status") or "pending")
            ver_st = str(rec.get("verification_status") or "unverified")
            merged_boundaries.append({**rec, "boundary_id": bid})
            boundary_eval_statuses.append("failed" if (impl_st == "failed" or ver_st == "failed") else ver_st)
        bs_set = set(boundary_eval_statuses)
        if "failed" in bs_set:
            state_comp_status = "failed"
        elif bs_set == {"verified"}:
            state_comp_status = "verified"
        elif "verified" in bs_set or "partially_verified" in bs_set:
            state_comp_status = "partially_verified"
        else:
            state_comp_status = "unverified"
    else:
        state_comp_status = "unverified"

    component_statuses = {
        "native_gates": (gates or {}).get("overall_status", "unverified"),
        "security_scan": (
            str(sec_scan.get("status") or ("verified" if sec_scan.get("passed") else "failed"))
            if sec_scan is not None
            else "unverified"
        ),
        "differential_contracts": (diff or {}).get("overall_status", "unverified"),
        "database_parity": db_status,
        "migration_history": (
            ("verified" if mig_hist.get("compatible") else "failed")
            if mig_hist is not None
            else "unverified"
        ),
        "applied_migrations": (
            ("verified" if applied_mig.get("compatible") else "failed")
            if applied_mig is not None
            else "unverified"
        ),
        "state_compatibility": state_comp_status,
        "deployment_readiness": (dep or {}).get("status", "unverified"),
        "source_drift": source_drift_status,
    }
    cutover_checks: dict[str, Any] = {
        "migration_history": component_statuses["migration_history"],
        "applied_migrations": component_statuses["applied_migrations"],
        "state_compatibility": component_statuses["state_compatibility"],
        "security_scan": component_statuses["security_scan"],
        "source_drift": component_statuses["source_drift"],
    }
    if dep and isinstance(dep.get("observability"), dict):
        cutover_checks["observability"] = dep["observability"]

    reconciled, evidence_tiers = _reconcile_feature_statuses(diff, component_statuses)
    if db_cmp and db_cmp.get("parity") is True and not cat_incomplete:
        evidence_tiers.setdefault("_global", []).append("database_delta")
    if diff and diff.get("mode") == "shadow_replay":
        evidence_tiers.setdefault("_global", []).append("shadow_replay")
    if update_state and (mig / "state.json").is_file():
        for feat_id, st in reconciled.items():
            state = update_feature(
                ws,
                feat_id,
                st,
                notes="Reconciled by parity_report.py",
            )

    vals = set(component_statuses.values())
    if "failed" in vals:
        overall = "failed"
    elif "blocked" in vals:
        overall = "blocked"
    elif all(v in ("verified", "passed") for v in vals):
        overall = "verified"
    elif any(v in ("verified", "passed", "partially_verified") for v in vals):
        overall = "partially_verified"
    else:
        overall = "unverified"

    test_cov = _compute_test_translation_coverage(audit_inv, state)
    ledger = build_compatibility_ledger(ws)
    state_boundaries = merged_boundaries

    report = {
        "schema_version": 1,
        "workspace_root": str(ws),
        "active_target": state.get("active_target"),
        "overall_status": overall,
        "gates": component_statuses,
        "cutover_checks": cutover_checks,
        "evidence_tiers": evidence_tiers,
        **({"test_translation_coverage": test_cov} if test_cov is not None else {}),
        "compatibility_ledger_summary": ledger["summary"],
        "state_compatibility": state_boundaries,
        "features": state.get("features", {}),
        "reconciled_from_contracts": reconciled,
    }

    md_lines = [
        "# Laravel Migrate - Parity & Readiness Report",
        "",
        f"- **Workspace**: `{ws}`",
        f"- **Active Target**: `{state.get('active_target') or 'unspecified'}`",
        f"- **Overall Status**: `{overall}`",
        "",
        "## Verification Gates",
        "",
        "| Gate | Status |",
        "| :--- | :--- |",
    ]
    for gate, st in component_statuses.items():
        md_lines.append(f"| `{gate}` | `{st}` |")

    if cutover_checks:
        md_lines.extend(["", "## Cutover & Observability Checks", ""])
        for chk, val in sorted(cutover_checks.items()):
            md_lines.append(f"- `{chk}`: `{val}`")

    if test_cov is not None:
        md_lines.extend(
            [
                "",
                "## Test Translation Coverage",
                "",
                f"- Source cases: `{test_cov['source_cases_count']}` | Matched target tests: `{test_cov['matched_count']}` (`{test_cov['coverage_ratio']}`)",
                f"- Unmatched source cases: {test_cov['unmatched_source_cases']}",
            ]
        )

    md_lines.extend(
        [
            "",
            "## Migration Compatibility Ledger",
            "",
            f"- Total entries: `{ledger['summary']['total_entries']}` | Verified: `{ledger['summary']['verified_count']}` | Partially Verified: `{ledger['summary']['partially_verified_count']}` | Unverified: `{ledger['summary']['unverified_count']}` | Failed: `{ledger['summary']['failed_count']}` | Blocked: `{ledger['summary']['blocked_count']}`",
            "- Detailed traceability artifact: `compatibility-ledger.json`",
        ]
    )

    if state_boundaries:
        md_lines.extend(
            [
                "",
                "## State Compatibility Boundaries",
                "",
                "| Boundary | Source -> Target | Target Reads Old | Old Reads New | Strategy | Cutover Requirement |",
                "| :--- | :--- | :---: | :---: | :--- | :--- |",
            ]
        )
        for sb in state_boundaries:
            md_lines.append(
                f"| `{sb.get('boundary_id', '')}` | `{sb.get('source_format', '')}` -> `{sb.get('target_format', '')}` "
                f"| `{sb.get('target_reads_old', False)}` | `{sb.get('old_reads_new', False)}` "
                f"| `{sb.get('strategy_selected', sb.get('strategy', ''))}` | `{sb.get('verification_status', 'unverified')}` (rollback=`{sb.get('rollback_verified', False)}`) — {sb.get('cutover_requirement', '')} |"
            )

    md_lines.extend(["", "## Feature Statuses", ""])
    features = state.get("features") or {}
    if features:
        md_lines.extend(["| Feature | Target | Status | Notes |", "| :--- | :--- | :--- | :--- |"])
        for feat_id, meta in sorted(features.items()):
            md_lines.append(
                f"| `{feat_id}` | `{meta.get('target', '')}` | `{meta.get('status', 'unverified')}` | {meta.get('notes') or ''} |"
            )
    else:
        md_lines.append("- No features recorded in `state.json` yet.")

    md_text = "\n".join(md_lines) + "\n"
    target_out = output_dir.resolve() if output_dir else (mig / "reports")
    target_out.mkdir(parents=True, exist_ok=True)
    (target_out / "compatibility-ledger.json").write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")
    (target_out / "parity-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (target_out / "parity-report.md").write_text(md_text, encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build final parity and readiness report.")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--output")
    parser.add_argument(
        "--update-state",
        action="store_true",
        help="Reconcile per-feature verification statuses back into .laravel-migrate/state.json.",
    )
    args = parser.parse_args(argv)

    rep = build_parity_report(
        Path(args.workspace),
        Path(args.output) if args.output else None,
        update_state=args.update_state,
    )
    print(json.dumps({"overall_status": rep["overall_status"], "gates": rep["gates"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
