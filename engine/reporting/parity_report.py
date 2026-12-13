#!/usr/bin/env python3
"""M6 Final Parity Report Aggregator & State Reconciler."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

ENGINE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE_DIR / "checkpoint-manager"))

from state_manager import ROLLBACK_CONTRACTS, _validate_evidence_artifact, check_source_drift, check_target_drift, update_feature  # noqa: E402


def _load_optional(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _resolve_ver_json(mig: Path, filename: str, target_kind: str | None = None) -> dict[str, Any] | None:
    if target_kind:
        scoped = _load_optional(mig / "verification" / str(target_kind) / filename)
        if scoped is not None:
            return scoped
        other_kind = "rust" if str(target_kind) == "go" else "go"
        unscoped = _load_optional(mig / "verification" / filename)
        if unscoped is not None:
            fw = str(unscoped.get("framework") or "").lower()
            tgt = str(unscoped.get("target") or "").lower()
            if (fw and other_kind in fw) or (tgt and tgt == other_kind):
                return None
        return unscoped
    return _load_optional(mig / "verification" / filename)


_STATIC_ROUTE_SEGMENT_RESERVES = frozenset(
    {"create", "edit", "export", "import", "search", "restore", "health", "version", "login", "logout", "user", "stats", "summary"}
)


def _match_route_contracts(
    by_route: dict[tuple[str, str], list[dict[str, Any]]],
    method: str,
    template_uri: str,
) -> list[dict[str, Any]]:
    exact = by_route.get((method, template_uri), [])
    if exact:
        return exact
    any_matches = by_route.get(("ANY", template_uri), []) + by_route.get(("MATCH", template_uri), [])
    if any_matches:
        return any_matches
    # Match concrete runtime URIs (e.g. /api/users/42) against route templates (/api/users/{user})
    norm_tpl = "/" + template_uri.strip("/").split("?", 1)[0]
    if "{" not in norm_tpl and ":" not in norm_tpl:
        return []
    parts = [p for p in norm_tpl.split("/") if p]
    static_sibling_uris = {
        "/" + str(u).strip("/").split("?", 1)[0]
        for (m, u) in by_route.keys()
        if m in (method, "ANY", "MATCH") and "{" not in str(u) and ":" not in str(u)
    }
    regex_parts: list[str] = []
    param_indices: list[int] = []
    for idx, p in enumerate(parts):
        if p.startswith("{") and p.endswith("?}"):
            regex_parts.append(r"(?:/[^/]+)?")
            param_indices.append(idx)
        elif (p.startswith("{") and p.endswith("}")) or p.startswith(":"):
            regex_parts.append(r"/[^/]+")
            param_indices.append(idx)
        else:
            regex_parts.append("/" + re.escape(p))
    pat = re.compile("^" + "".join(regex_parts) + "$") if regex_parts else re.compile("^/$")
    matched: list[dict[str, Any]] = []
    for (m, u), items in by_route.items():
        clean_u = "/" + str(u).strip("/").split("?", 1)[0]
        if m in (method, "ANY", "MATCH") and pat.match(clean_u):
            if clean_u in static_sibling_uris and clean_u != norm_tpl:
                # Never let a static sibling route (e.g. /api/orders/export) satisfy {order}
                u_parts = [up for up in clean_u.split("/") if up]
                if any(
                    pi < len(u_parts) and u_parts[pi].lower() in _STATIC_ROUTE_SEGMENT_RESERVES
                    for pi in param_indices
                ):
                    continue
            matched.extend(items)
    return matched


def _compute_test_translation_coverage(
    audit_inv: dict[str, Any] | None,
    state: dict[str, Any],
    target_kind: str | None = None,
) -> dict[str, Any] | None:
    if not audit_inv:
        return None
    src_cases = list((audit_inv.get("tests") or {}).get("cases") or [])
    if not src_cases:
        return None

    active = target_kind or state.get("active_target")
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
                            re.findall(
                                r"#\[(?:laravel::|sqlx::|actix_web::|tokio::)?test\](?:\s*#\[[^\]]+\])*\s*(?:async\s+)?fn\s+([A-Za-z0-9_]+)\s*\(",
                                txt,
                            )
                        )

    norm_targets = {re.sub(r"[^a-z0-9]+", "", n.lower()) for n in target_tests}
    matched: list[str] = []
    unmatched: list[str] = []
    for tc in src_cases:
        raw_name = str(tc.get("name") or "")
        norm_src = re.sub(r"[^a-z0-9]+", "", raw_name.lower())
        norm_core = norm_src[4:] if norm_src.startswith("test") else norm_src
        if any(
            norm_core and (nt == norm_core or nt == f"test{norm_core}" or nt.endswith(f"_{norm_core}"))
            for nt in norm_targets
        ):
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


def build_compatibility_ledger(
    workspace: Path,
    state_boundaries: list[dict[str, Any]] | None = None,
    *,
    target_kind: str | None = None,
) -> dict[str, Any]:
    """Build deterministic Migration Compatibility Ledger enforcing dependency graphs, DB objects, state boundaries, and capabilities."""
    ws = workspace.resolve()
    mig = ws / ".laravel-migrate"
    state = _load_optional(mig / "state.json") or {}
    active_target = target_kind or state.get("active_target")
    active_target_str = str(active_target or "go")
    plan = _load_optional(mig / "plans" / active_target_str / "plan.json") or {}
    audit_inv = _load_optional(mig / "audit" / "inventory.json") or {}
    audit_db = _load_optional(mig / "audit" / "database.json") or {}
    diff = _resolve_ver_json(mig, "differential-results.json", active_target) or {}
    db_cmp = _resolve_ver_json(mig, "database-parity.json", active_target) or {}
    dep = _resolve_ver_json(mig, "deployment-check.json", active_target) or {}
    mig_hist = _resolve_ver_json(mig, "migration-history.json", active_target) or {}
    three_way = _resolve_ver_json(mig, "three-way-parity.json", active_target) or {}
    nat_gates = _resolve_ver_json(mig, "native-gates.json", active_target) or {}

    diff_results = list(diff.get("results") or [])
    by_route: dict[tuple[str, str], list[dict[str, Any]]] = {}
    by_feature: dict[str, list[dict[str, Any]]] = {}
    for res in diff_results:
        m = str(res.get("method") or "GET").upper()
        u = str(res.get("uri") or "/")
        by_route.setdefault((m, u), []).append(res)
        by_feature.setdefault(str(res.get("feature") or "core"), []).append(res)
    for tw_item in list(three_way.get("request_results") or []) + list(three_way.get("handoff_results") or []):
        if not isinstance(tw_item, dict) or not tw_item.get("uri"):
            continue
        m = str(tw_item.get("method") or "GET").upper()
        u = str(tw_item.get("uri") or "/")
        tw_passed = bool(tw_item.get("passed"))
        by_route.setdefault((m, u), []).append(
            {
                "contract_id": f"three_way:{tw_item.get('name') or tw_item.get('backend') or u}",
                "method": m,
                "uri": u,
                "status": "verified" if tw_passed else "failed",
                "evidence_tier": "three_way_parity",
                "required": True,
                "mismatches": list(tw_item.get("mismatches") or []),
            }
        )

    entries: list[dict[str, Any]] = []

    for r in audit_inv.get("routes") or []:
        method = str(r.get("method") or "GET").upper()
        uri = str(r.get("uri") or "/")
        matched = _match_route_contracts(by_route, method, uri)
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

    eff_raw = audit_db.get("effective_schema") or {}
    eff_table_map = (
        eff_raw.get("tables")
        if isinstance(eff_raw.get("tables"), dict)
        else {k: v for k, v in eff_raw.items() if isinstance(v, dict) and not str(k).startswith("__")}
    )
    src_tables = sorted(
        {
            *(audit_db.get("created_tables") or []),
            *(eff_table_map or {}).keys(),
        }
    )
    missing_tables = set(db_cmp.get("missing_tables") or [])
    table_diffs = db_cmp.get("table_diffs") or {}
    table_status_by_name: dict[str, str] = {}
    for tbl in src_tables:
        if tbl in missing_tables:
            st = "failed"
            blocker: str | None = "missing table in target schema"
        elif tbl in table_diffs:
            st = "failed"
            blocker = f"schema diff: {sorted(k for k, v in table_diffs[tbl].items() if v)}"
        elif (
            db_cmp.get("status") in ("verified", "passed")
            and db_cmp.get("parity") is True
            and db_cmp.get("compatible", True) is True
            and not db_cmp.get("unverified_objects")
            and ((db_cmp.get("catalog_inspection") or {}).get("status") not in ("partial", "fallback", "failed"))
        ):
            st = "verified"
            blocker = None
        elif db_cmp:
            st = str(db_cmp.get("status") or "partially_verified")
            blocker = "schema or row-delta not fully verified"
        else:
            st = "unverified"
            blocker = "no database-parity.json recorded"
        table_status_by_name[tbl] = st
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
    state_status_by_id: dict[str, str] = {
        str(b.get("boundary_id")): str(b.get("gate_status") or b.get("verification_status") or "unverified")
        for b in (state_boundaries or [])
        if isinstance(b, dict) and b.get("boundary_id")
    }
    queue_state_ok = state_status_by_id.get("state.queues_and_events") == "verified"
    queue_diff = by_feature.get("queues", []) + by_feature.get("queue", [])
    queue_diff_ok = bool(queue_diff) and _aggregate_contract_entries(queue_diff)[0] == "verified"

    job_items = list(audit_inv.get("job_details") or [])
    known_job_files = {str(j.get("file")) for j in job_items if isinstance(j, dict) and j.get("file")}
    for j_rel in audit_inv.get("jobs") or []:
        if j_rel and str(j_rel) not in known_job_files:
            job_items.append({"file": str(j_rel), "name": Path(str(j_rel)).stem})
    for j in job_items:
        j_id = str(j.get("file") or j.get("name") or "job")
        q_ok = bool(obs.get("queue_work_subcommand_detected"))
        j_st = "verified" if (q_ok and (queue_diff_ok or queue_state_ok)) else ("partially_verified" if q_ok else "unverified")
        entries.append(
            {
                "kind": "queue_job",
                "id": j_id,
                "source_ref": j.get("file"),
                "contract_ids": [],
                "verification_status": j_st,
                "evidence_tiers": ["target_deployment_scan", "state_verification"] if (dep and queue_state_ok) else (["target_deployment_scan"] if dep else []),
                "blocker_reason": None if j_st == "verified" else ("queue contract parity not yet verified" if q_ok else "queue:work entrypoint not detected in target"),
            }
        )

    sched_diff = by_feature.get("scheduler", []) + by_feature.get("schedule", [])
    sched_diff_ok = bool(sched_diff) and _aggregate_contract_entries(sched_diff)[0] == "verified"
    for s in audit_inv.get("schedules") or []:
        s_id = str(s.get("target") or "schedule")
        s_ok = bool(obs.get("schedule_run_subcommand_detected"))
        s_st = "verified" if (s_ok and (sched_diff_ok or queue_state_ok)) else ("partially_verified" if s_ok else "unverified")
        entries.append(
            {
                "kind": "schedule",
                "id": s_id,
                "source_ref": s.get("file") or "routes/console.php",
                "contract_ids": [],
                "verification_status": s_st,
                "evidence_tiers": ["target_deployment_scan", "state_verification"] if (dep and queue_state_ok) else (["target_deployment_scan"] if dep else []),
                "blocker_reason": None if s_st == "verified" else ("schedule contract parity not yet verified" if s_ok else "schedule:run entrypoint not detected in target"),
            }
        )

    feats_by_t = (state.get("features_by_target") or {}).get(active_target_str)
    if isinstance(feats_by_t, dict) and feats_by_t:
        state_feats = feats_by_t
    else:
        raw_state_feats = state.get("features") or {}
        state_feats = {
            k: v
            for k, v in raw_state_feats.items()
            if not active_target or not isinstance(v, dict) or v.get("target") in (None, active_target)
        }
    feat_entries: list[dict[str, Any]] = []
    feat_status_by_name: dict[str, str] = {}
    for feat in plan.get("features") or []:
        fname = str(feat.get("feature") or "")
        st_meta = state_feats.get(fname) or {}
        matched = by_feature.get(fname, [])
        if fname == "state_compatibility" and state_status_by_id:
            s_vals = set(state_status_by_id.values())
            if "failed" in s_vals:
                feat_st = "failed"
            elif "blocked" in s_vals:
                feat_st = "blocked"
            elif s_vals == {"verified"}:
                feat_st = "verified"
            elif "verified" in s_vals or "partially_verified" in s_vals:
                feat_st = "partially_verified"
            else:
                feat_st = "unverified"
            tiers = ["state_verification"] if feat_st == "verified" else []
            f_blockers = [] if feat_st == "verified" else ["state compatibility boundaries not all verified"]
        elif matched:
            feat_st, tiers, f_blockers = _aggregate_contract_entries(matched)
        elif fname in ("database_migrations", "data_compatibility") and db_cmp and db_cmp.get("parity") is True and db_cmp.get("compatible", True) and db_cmp.get("status") in ("verified", "passed"):
            feat_st = "verified"
            tiers = ["database_delta"]
            f_blockers = []
        elif fname == "storage" and state_status_by_id.get("state.files_and_object_storage") == "verified":
            feat_st = "verified"
            tiers = ["state_verification"]
            f_blockers = []
        elif fname in ("queues", "scheduler", "console") and queue_state_ok and (
            obs.get("queue_work_subcommand_detected") or obs.get("schedule_run_subcommand_detected")
        ):
            feat_st = "verified"
            tiers = ["state_verification", "target_deployment_scan"]
            f_blockers = []
        elif fname in ("login", "logout", "user") and state_status_by_id.get("state.sessions_and_auth") == "verified":
            feat_st = "verified"
            tiers = ["state_verification"]
            f_blockers = []
        elif fname == "exceptions_and_validation_rules" and (
            (three_way.get("passed") is True) or nat_gates.get("overall_status") == "passed"
        ):
            feat_st = "verified"
            tiers = ["three_way_parity"] if three_way.get("passed") is True else ["native_gates"]
            f_blockers = []
        elif fname == "blade_views" and not any(
            not str(r.get("uri") or "").startswith("/api") and str(r.get("uri") or "") not in ("/health", "/up")
            for r in (audit_inv.get("routes") or [])
        ) and nat_gates.get("overall_status") == "passed":
            feat_st = "verified"
            tiers = ["native_gates"]
            f_blockers = []
        else:
            feat_st = str(st_meta.get("status") or "unverified")
            tiers = ["database_delta"] if (fname == "database_migrations" and db_cmp and db_cmp.get("parity") is True) else []
            f_blockers = []
            if feat_st == "verified" and not tiers:
                feat_st = "partially_verified"
                f_blockers = ["no explicit contract or database_delta evidence recorded for feature"]
        f_entry = {
            "kind": "feature",
            "id": fname,
            "source_ref": "plan.json",
            "depends_on": list(feat.get("depends_on") or []),
            "required_database_objects": list(feat.get("required_database_objects") or []),
            "required_state_boundaries": list(feat.get("required_state_boundaries") or []),
            "required_framework_capabilities": list(feat.get("required_framework_capabilities") or []),
            "target_artifacts": feat.get("target_artifacts") or [],
            "contract_ids": [c.get("contract_id") for c in matched if c.get("contract_id")],
            "verification_status": feat_st,
            "evidence_tiers": tiers,
            "framework_evidence": st_meta.get("framework_evidence"),
            "blocker_reason": "; ".join(f_blockers) if f_blockers else None,
        }
        feat_entries.append(f_entry)
        feat_status_by_name[fname] = feat_st

    # M37.7: Detect dependency cycles, missing dependencies, required DB objects, required state boundaries, and capabilities
    adj = {fe["id"]: list(fe.get("depends_on") or []) for fe in feat_entries if fe.get("id")}
    visit_st: dict[str, int] = {}
    cycle_nodes: set[str] = set()

    def _find_cycles(node: str, stk: list[str]) -> None:
        visit_st[node] = 1
        stk.append(node)
        for nxt in adj.get(node, []):
            if nxt not in adj:
                continue
            st = visit_st.get(nxt, 0)
            if st == 1:
                idx = stk.index(nxt)
                cycle_nodes.update(stk[idx:])
            elif st == 0:
                _find_cycles(nxt, stk)
        stk.pop()
        visit_st[node] = 2

    for fn in sorted(adj):
        if visit_st.get(fn, 0) == 0:
            _find_cycles(fn, [])

    def _append_blocker(entry: dict[str, Any], msg: str) -> None:
        cur = entry.get("blocker_reason")
        if cur and msg in cur:
            return
        entry["blocker_reason"] = f"{cur}; {msg}" if cur else msg

    for f_entry in feat_entries:
        fn = f_entry["id"]
        if fn in cycle_nodes:
            f_entry["verification_status"] = "blocked"
            _append_blocker(f_entry, "dependency cycle detected in feature graph")
        for dep_name in f_entry.get("depends_on") or []:
            if dep_name not in feat_status_by_name:
                f_entry["verification_status"] = "blocked"
                _append_blocker(f_entry, f"missing dependency '{dep_name}' in plan.features")
        for tbl in f_entry.get("required_database_objects") or []:
            t_st = table_status_by_name.get(tbl)
            if t_st is None:
                f_entry["verification_status"] = "blocked"
                _append_blocker(f_entry, f"missing required database object '{tbl}'")
            elif t_st != "verified" and f_entry["verification_status"] == "verified":
                f_entry["verification_status"] = "partially_verified"
                _append_blocker(f_entry, f"required database object '{tbl}' is {t_st}")
        for bid in f_entry.get("required_state_boundaries") or []:
            b_st = state_status_by_id.get(bid)
            if b_st is None:
                if state_boundaries is not None:
                    f_entry["verification_status"] = "blocked"
                    _append_blocker(f_entry, f"missing required state boundary '{bid}'")
            elif b_st != "verified" and f_entry["verification_status"] == "verified":
                f_entry["verification_status"] = "partially_verified"
                _append_blocker(f_entry, f"required state boundary '{bid}' is {b_st}")
        for cap in f_entry.get("required_framework_capabilities") or []:
            if cap == "queue_work" and not obs.get("queue_work_subcommand_detected"):
                f_entry["verification_status"] = "blocked"
                _append_blocker(f_entry, "missing required framework capability 'queue_work'")
            elif cap == "schedule_run" and not obs.get("schedule_run_subcommand_detected"):
                f_entry["verification_status"] = "blocked"
                _append_blocker(f_entry, "missing required framework capability 'schedule_run'")
            elif cap == "migrations" and mig_hist and mig_hist.get("compatible") is False:
                f_entry["verification_status"] = "blocked"
                _append_blocker(f_entry, "migration history compatibility check failed")
            elif cap == "state_boundaries" and state_boundaries is not None and any(st in ("failed", "blocked") for st in state_status_by_id.values()):
                f_entry["verification_status"] = "blocked"
                _append_blocker(f_entry, "state compatibility boundary blocked or failed")
        feat_status_by_name[fn] = f_entry["verification_status"]

    # Transitive fixed-point propagation along depends_on
    changed = True
    while changed:
        changed = False
        for f_entry in feat_entries:
            fn = f_entry["id"]
            for dep_name in f_entry.get("depends_on") or []:
                d_st = feat_status_by_name.get(dep_name)
                if d_st in ("failed", "blocked") and f_entry["verification_status"] not in ("failed", "blocked"):
                    f_entry["verification_status"] = "blocked"
                    _append_blocker(f_entry, f"dependency '{dep_name}' is {d_st}")
                    feat_status_by_name[fn] = f_entry["verification_status"]
                    changed = True
                elif d_st and d_st != "verified" and f_entry["verification_status"] == "verified":
                    f_entry["verification_status"] = "partially_verified"
                    _append_blocker(f_entry, f"dependency '{dep_name}' is {d_st}")
                    feat_status_by_name[fn] = f_entry["verification_status"]
                    changed = True

    entries.extend(feat_entries)

    all_statuses = {e["verification_status"] for e in entries}
    if not entries:
        ledger_gate = "unverified"
    elif "failed" in all_statuses:
        ledger_gate = "failed"
    elif "blocked" in all_statuses:
        ledger_gate = "blocked"
    elif all_statuses == {"verified"}:
        ledger_gate = "verified"
    elif "verified" in all_statuses or "partially_verified" in all_statuses:
        ledger_gate = "partially_verified"
    else:
        ledger_gate = "unverified"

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
            "ledger_gate_status": ledger_gate,
            "has_dependency_cycles": bool(cycle_nodes),
            "verified_count": counts_by_status.get("verified", 0),
            "partially_verified_count": counts_by_status.get("partially_verified", 0),
            "unverified_count": counts_by_status.get("unverified", 0),
            "failed_count": counts_by_status.get("failed", 0),
            "blocked_count": counts_by_status.get("blocked", 0),
        },
        "entries": entries,
    }


def _evaluate_target_drift_gate(
    ws: Path,
    mig: Path,
    target_kind: str | None,
    *,
    allow_unscoped_fallback: bool = True,
) -> str:
    """Evaluate check_target_drift fail-closed for a specific target when fingerprinted."""
    tk = str(target_kind or "").strip()
    fp_file = (mig / f"target-fingerprint.{tk}.json") if tk else (mig / "target-fingerprint.json")
    if not fp_file.is_file() and allow_unscoped_fallback:
        fp_file = mig / "target-fingerprint.json"
    if not fp_file.is_file():
        return "unverified"
    try:
        drift_res = check_target_drift(ws, kind=tk or None, fail_closed=True)
        return "failed" if drift_res.get("has_drift") else "verified"
    except (OSError, json.JSONDecodeError, FileNotFoundError, ValueError):
        return "failed"


def _evaluate_database_parity_gate(mig: Path, target_kind: str | None) -> str:
    db_cmp = _resolve_ver_json(mig, "database-parity.json", target_kind)
    cat_info = (db_cmp or {}).get("catalog_inspection") or {}
    cat_incomplete = bool(db_cmp) and cat_info.get("status") in ("partial", "fallback", "failed")
    if cat_info.get("status") == "failed":
        return "failed"
    if cat_incomplete:
        return "unverified"
    if db_cmp and db_cmp.get("parity") is True and db_cmp.get("compatible", True):
        return "verified"
    if db_cmp and db_cmp.get("status") == "unverified":
        return "unverified"
    if db_cmp:
        return "failed"
    return "unverified"


def _evaluate_rollback_rehearsal_gate(mig: Path, target_kind: str | None) -> str:
    doc = (
        _resolve_ver_json(mig, "rollback-rehearsal.json", target_kind)
        or _resolve_ver_json(mig, "production-rollback.json", target_kind)
        or _resolve_ver_json(mig, "coexist-rollback.json", target_kind)
    )
    if doc is None:
        return "unverified"
    st = str(doc.get("status") or "").lower()
    if st in ("failed", "blocked") or doc.get("missing_callbacks") or doc.get("rollback_tested") is False:
        return "failed"
    if "coexistence_verified" in doc and doc.get("coexistence_verified") is False:
        return "failed"
    if st == "verified" and doc.get("rollback_tested", True):
        return "verified"
    if doc.get("coexistence_verified") is True:
        return "verified"
    if st == "unverified":
        return "unverified"
    return "unverified"


def _evaluate_cutover_rehearsal_gate(mig: Path, target_kind: str | None) -> str:
    doc = _resolve_ver_json(mig, "cutover-rehearsal.json", target_kind)
    if doc is None:
        return "unverified"
    st = str(doc.get("status") or "").lower()
    if st == "verified" and doc.get("cutover_ready") is not False:
        return "verified"
    if st in ("failed", "blocked") or doc.get("cutover_ready") is False:
        return "failed"
    return "unverified"


def _evaluate_latency_budget_gate(mig: Path, target_kind: str | None) -> str:
    doc = (
        _resolve_ver_json(mig, "latency-query-gates.json", target_kind)
        or _resolve_ver_json(mig, "performance-gates.json", target_kind)
    )
    if doc is None:
        return "unverified"
    st = str(doc.get("status") or "").lower()
    if doc.get("passed") is True or st in ("verified", "passed"):
        return "verified"
    if doc.get("passed") is False or st in ("failed", "blocked"):
        return "failed"
    return "unverified"


def _evaluate_route_mapping_gate(
    mig: Path,
    t_root: Path | None,
    target_kind: str | None,
    audit_inv: dict[str, Any] | None,
) -> tuple[str, list[str], dict[str, Any]]:
    """Evaluate route-mapping coverage, audited route completeness, and intentionally_removed_with_approval justification."""
    blockers: list[str] = []
    cands: list[Path] = []
    if target_kind:
        cands.append(mig / "generated" / str(target_kind) / "route-mapping.json")
    if t_root is not None:
        if target_kind:
            cands.append(t_root.parent / ".laravel-migrate-generated" / str(target_kind) / "route-mapping.json")
        cands.append(t_root / ".laravel-migrate-generated" / "route-mapping.json")
    cands.extend([mig / "contracts" / "route-mapping.json", mig / "contracts" / "route-mappings.json"])

    rm_doc: dict[str, Any] | None = None
    for cand in cands:
        rm_doc = _load_optional(cand)
        if rm_doc is not None:
            break

    meta: dict[str, Any] = {
        "route_mapping_present": rm_doc is not None,
        "routes_implemented": 0,
        "routes_total": 0,
        "removed_with_approval_count": 0,
        "unapproved_removals": [],
        "missing_audited_routes": [],
    }
    if not rm_doc or not isinstance(rm_doc.get("routes"), list):
        blockers.append(f"missing target route-mapping.json ({target_kind or 'default'})")
        return "unverified", blockers, meta

    rm_list = [r for r in rm_doc["routes"] if isinstance(r, dict)]
    meta["routes_total"] = len(rm_list)
    non_impl: list[str] = []
    unapproved_rem: list[str] = []
    impl_cnt = 0
    rem_ok_cnt = 0
    for r in rm_list:
        rst = str(r.get("status") or "").lower()
        lbl = f"{r.get('method')} {r.get('uri')} ({r.get('status')})"
        if rst in ("implemented", "verified"):
            impl_cnt += 1
        elif rst == "intentionally_removed_with_approval":
            has_just = bool(str(r.get("approved_by") or r.get("approver") or "").strip()) and bool(str(r.get("reason") or r.get("rationale") or "").strip())
            if has_just:
                rem_ok_cnt += 1
            else:
                unapproved_rem.append(lbl)
                non_impl.append(lbl)
        else:
            non_impl.append(lbl)
    meta["routes_implemented"] = impl_cnt + rem_ok_cnt
    meta["removed_with_approval_count"] = rem_ok_cnt
    meta["unapproved_removals"] = unapproved_rem

    mapped_keys = {
        (str(r.get("method") or "GET").upper(), "/" + str(r.get("uri") or "/").strip("/"))
        for r in rm_list
    }
    audited_missing = [
        f"{str(ar.get('method') or 'GET').upper()} /{str(ar.get('uri') or '/').strip('/')}"
        for ar in ((audit_inv or {}).get("routes") or [])
        if isinstance(ar, dict)
        and (str(ar.get("method") or "GET").upper(), "/" + str(ar.get("uri") or "/").strip("/")) not in mapped_keys
    ]
    meta["missing_audited_routes"] = audited_missing

    if unapproved_rem:
        blockers.append(f"intentionally_removed_with_approval missing approved_by/reason: {unapproved_rem[:5]}")
        return "partially_verified", blockers, meta
    if non_impl:
        blockers.append(f"unimplemented routes in target mapping: {non_impl[:5]}")
        return "partially_verified", blockers, meta
    if audited_missing:
        blockers.append(f"audited routes missing from route-mapping.json: {audited_missing[:5]}")
        return "partially_verified", blockers, meta
    if rm_list:
        return "verified", blockers, meta
    return "unverified", blockers, meta


def _compute_switch_readiness(
    ws: Path,
    mig: Path,
    state: dict[str, Any],
    audit_inv: dict[str, Any] | None,
    dep: dict[str, Any] | None,
    three_way: dict[str, Any] | None,
    component_statuses: dict[str, str],
    merged_boundaries: list[dict[str, Any]],
    dual_target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate fail-closed customer-identical PHP <-> Go <-> Rust switch readiness across all mandatory single/dual-target gates."""
    blockers: list[str] = []
    checks: dict[str, str] = {}

    active = state.get("active_target")
    t_meta = (state.get("targets") or {}).get(active) if active else None
    t_root = Path(t_meta["path"]) if isinstance(t_meta, dict) and t_meta.get("path") else None

    route_st, route_blockers, _ = _evaluate_route_mapping_gate(mig, t_root, str(active) if active else None, audit_inv)
    checks["route_crud_coverage"] = route_st
    blockers.extend(route_blockers)

    hidden_models: list[dict[str, Any]] = []
    for hm in (audit_inv or {}).get("models") or []:
        if isinstance(hm, dict) and hm.get("hidden"):
            hidden_models.append(hm)
    md_map = (audit_inv or {}).get("model_details") or {}
    if isinstance(md_map, dict):
        for m_rel, md in md_map.items():
            if isinstance(md, dict) and md.get("hidden"):
                hidden_models.append({"name": Path(str(m_rel)).stem, **md})

    if hidden_models and t_root is not None and t_root.is_dir():
        unprotected: list[str] = []
        all_model_files = sorted({*t_root.rglob("*.go"), *t_root.rglob("*.rs")})
        scoped_model_files = [
            p
            for p in all_model_files
            if not any(part in ("vendor", "target", "node_modules", ".git") for part in p.parts)
            and ("models" in p.parts or "entities" in p.parts or "domain" in p.parts)
        ] or [
            p
            for p in all_model_files
            if not any(part in ("vendor", "target", "node_modules", ".git") for part in p.parts)
        ]
        for hm in hidden_models:
            tbl_guess = re.sub(r"[^a-z0-9]+", "", str(hm.get("table") or "").lower())
            name_guess = re.sub(r"[^a-z0-9]+", "", str(hm.get("name") or "").lower())
            if not (tbl_guess or name_guess):
                continue
            cand_files = [
                mf
                for mf in scoped_model_files
                if (name_guess and name_guess in re.sub(r"[^a-z0-9]+", "", mf.stem.lower()))
                or (tbl_guess and tbl_guess.rstrip("s") in re.sub(r"[^a-z0-9]+", "", mf.stem.lower()))
            ] or scoped_model_files
            found_guard = False
            for mf in cand_files:
                txt = mf.read_text(encoding="utf-8", errors="replace")
                txt_alnum = re.sub(r"[^a-z0-9]+", "", txt.lower())
                hidden_cols = [c for c in (hm.get("hidden") or []) if str(c).strip()]
                if hidden_cols and all(
                    re.sub(r"[^a-z0-9]+", "", col.lower()) in txt_alnum
                    and ('json:"-"' in txt or "#[serde(skip_serializing" in txt or "#[serde(skip)]" in txt or "#[serde(skip," in txt)
                    for col in hidden_cols
                ):
                    found_guard = True
                    break
            if not found_guard:
                unprotected.append(str(hm.get("name") or tbl_guess))
        if unprotected:
            checks["model_hidden_redaction"] = "failed"
            blockers.append(f"$hidden fields missing json redaction in generated models: {unprotected}")
        else:
            checks["model_hidden_redaction"] = "verified"
    elif hidden_models:
        checks["model_hidden_redaction"] = "unverified"
    elif audit_inv is None:
        checks["model_hidden_redaction"] = "unverified"
    else:
        checks["model_hidden_redaction"] = "verified"

    gw = (dep or {}).get("gateway_switcher") if isinstance(dep, dict) else None
    if isinstance(gw, dict) and gw.get("configured") is True:
        checks["gateway_switcher"] = "verified"
    elif isinstance(gw, dict):
        checks["gateway_switcher"] = "failed"
        blockers.append("gateway switcher (nginx.conf / switch-backend.sh / coexistence compose) incomplete")
    else:
        checks["gateway_switcher"] = "unverified"

    if three_way is not None:
        tw_st = str(three_way.get("overall_status") or ("verified" if three_way.get("passed") else "failed"))
        handoff_ok = bool(three_way.get("handoff_verified", True)) if three_way.get("handoff_results") else True
        has_evidence = bool(three_way.get("request_results") or three_way.get("handoff_results"))
        if tw_st == "failed":
            checks["three_way_runtime_parity"] = "failed"
            blockers.extend(list(three_way.get("mismatches") or ["three-way runtime parity check failed"])[:5])
        elif tw_st == "verified" and handoff_ok and has_evidence:
            checks["three_way_runtime_parity"] = "verified"
        elif not has_evidence:
            checks["three_way_runtime_parity"] = "unverified"
            blockers.append("three-way parity artifact has zero executed requests or handoffs")
        else:
            checks["three_way_runtime_parity"] = "failed"
            blockers.extend(list(three_way.get("mismatches") or ["three-way runtime parity check failed"])[:5])
    else:
        checks["three_way_runtime_parity"] = component_statuses.get("differential_contracts", "unverified")
        if checks["three_way_runtime_parity"] != "verified":
            blockers.append("three-way or differential contract parity not yet verified")

    if audit_inv is None:
        checks["state_compatibility"] = "unverified"
        blockers.append("audit/inventory.json missing; state_compatibility cannot be verified")
    elif not audit_inv.get("state_compatibility"):
        checks["state_compatibility"] = "verified"
    else:
        checks["state_compatibility"] = component_statuses.get("state_compatibility", "unverified")
        if checks["state_compatibility"] != "verified":
            blockers.append(f"state_compatibility gate is {checks['state_compatibility']}")

    checks["database_parity"] = component_statuses.get("database_parity", "unverified")
    if checks["database_parity"] != "verified":
        blockers.append(f"database_parity gate is {checks['database_parity']}")

    for extra_gate in (
        "native_gates",
        "security_scan",
        "migration_history",
        "applied_migrations",
        "source_drift",
        "target_drift",
        "rollback_rehearsal",
        "cutover_rehearsal",
        "latency_query_gates",
        "deployment_readiness",
        "compatibility_ledger",
    ):
        val = component_statuses.get(extra_gate, "unverified")
        checks[extra_gate] = val
        if val not in ("verified", "passed"):
            blockers.append(f"{extra_gate} gate is {val}")

    cors_creds_req = bool(((audit_inv or {}).get("config_policies") or {}).get("cors_supports_credentials"))
    if cors_creds_req:
        sec_doc = _resolve_ver_json(mig, "security-scan.json", active) or {}
        has_cors_err = any(
            isinstance(f, dict) and f.get("rule") == "wildcard_cors_with_credentials"
            for f in (sec_doc.get("blocking_findings") or [])
        )
        if has_cors_err:
            checks["cors_credential_safety"] = "failed"
            blockers.append("wildcard Access-Control-Allow-Origin '*' detected alongside supports_credentials=true")
        elif sec_doc:
            checks["cors_credential_safety"] = "verified"
        else:
            checks["cors_credential_safety"] = "unverified"

    if dual_target and dual_target.get("both_targets_configured"):
        checks["dual_target_parity"] = str(dual_target.get("dual_target_status") or "unverified")
        if checks["dual_target_parity"] != "verified":
            blockers.append(f"dual_target_parity gate is {checks['dual_target_parity']}")
            for dk, d_info in (dual_target.get("targets") or {}).items():
                for gk in ("native_gates", "security_scan", "database_parity", "state_compatibility", "target_drift", "rollback_rehearsal", "cutover_rehearsal", "latency_query_gates"):
                    gst = str(d_info.get(gk) or "unverified")
                    if gst not in ("verified", "passed"):
                        blockers.append(f"{dk} target {gk} gate is {gst}")
                if d_info.get("features_count", 0) > 0 and d_info.get("verified_features_count", 0) < d_info["features_count"]:
                    blockers.append(f"{dk} target features verified {d_info['verified_features_count']}/{d_info['features_count']}")
                if d_info.get("missing_audited_routes"):
                    blockers.append(f"{dk} target missing audited routes: {d_info['missing_audited_routes'][:3]}")

    vals = set(checks.values())
    if "failed" in vals:
        status = "failed"
    elif "blocked" in vals:
        status = "blocked"
    elif all(v in ("verified", "passed") for v in vals):
        status = "verified"
    elif any(v in ("verified", "passed", "partially_verified") for v in vals):
        status = "partially_verified"
    else:
        status = "unverified"

    return {
        "status": status,
        "ready_to_switch": status == "verified" and len(blockers) == 0,
        "checks": checks,
        "blockers": blockers,
    }


def _compute_dual_target_summary(
    ws: Path,
    mig: Path,
    state: dict[str, Any],
    three_way: dict[str, Any] | None,
) -> dict[str, Any]:
    """Summarize parallel PHP <-> Go <-> Rust readiness enforcing full feature, route, DB, drift, and rehearsal parity."""
    targets_cfg = state.get("targets") or {}
    approvals = state.get("plan_approvals") or {}
    legacy_approval = state.get("plan_approval") or {}
    features = state.get("features") or {}
    features_by_target = state.get("features_by_target") or {}
    audit_inv = _load_optional(mig / "audit" / "inventory.json")
    per_target: dict[str, dict[str, Any]] = {}

    for kind in ("go", "rust"):
        t_meta = targets_cfg.get(kind)
        t_path = Path(t_meta["path"]) if isinstance(t_meta, dict) and t_meta.get("path") else None
        configured = bool(t_path and t_path.is_dir())
        plan_ok = (mig / "plans" / kind / "plan.json").is_file()
        raw_app = approvals.get(kind) if isinstance(approvals, dict) else None
        if isinstance(raw_app, dict):
            app_rec = raw_app
        elif isinstance(legacy_approval, dict) and legacy_approval.get("target") == kind:
            app_rec = legacy_approval
        else:
            app_rec = {}
        approved = bool(app_rec.get("approved") or app_rec.get("status") == "approved")

        rm_gate_st, _, rm_meta = _evaluate_route_mapping_gate(mig, t_path, kind, audit_inv)

        t_feats_map = features_by_target.get(kind) if isinstance(features_by_target.get(kind), dict) else None
        if t_feats_map:
            t_feats = list(t_feats_map.values())
        else:
            t_feats = [v for v in features.values() if isinstance(v, dict) and v.get("target") == kind]
        ver_feats = sum(1 for v in t_feats if v.get("status") == "verified")
        gates_doc = _resolve_ver_json(mig, "native-gates.json", kind) or {}
        sec_doc = _resolve_ver_json(mig, "security-scan.json", kind) or {}
        sec_st = sec_doc.get("status") or ("verified" if sec_doc.get("passed") else ("failed" if sec_doc else "unverified"))
        db_st = _evaluate_database_parity_gate(mig, kind)
        state_ver_t = _resolve_ver_json(mig, "state-compatibility.json", kind)
        if audit_inv is None:
            state_st = "unverified"
        elif not audit_inv.get("state_compatibility"):
            state_st = "verified"
        elif state_ver_t and isinstance(state_ver_t.get("boundaries"), dict):
            b_vals = [str(v.get("verification_status") or "unverified") for v in state_ver_t["boundaries"].values() if isinstance(v, dict)]
            state_st = "failed" if "failed" in b_vals else ("verified" if b_vals and all(b == "verified" for b in b_vals) else "unverified")
        else:
            state_st = "unverified"
        drift_st = (
            _evaluate_target_drift_gate(ws, mig, kind, allow_unscoped_fallback=(str(state.get("active_target") or "") == kind))
            if configured
            else "unverified"
        )
        rb_st = _evaluate_rollback_rehearsal_gate(mig, kind)
        cut_st = _evaluate_cutover_rehearsal_gate(mig, kind)
        lat_st = _evaluate_latency_budget_gate(mig, kind)

        per_target[kind] = {
            "configured": configured,
            "path": str(t_path) if t_path else None,
            "plan_present": plan_ok,
            "plan_approved": approved,
            "native_gates": gates_doc.get("overall_status") or "unverified",
            "security_scan": sec_st,
            "database_parity": db_st,
            "state_compatibility": state_st,
            "target_drift": drift_st,
            "rollback_rehearsal": rb_st,
            "cutover_rehearsal": cut_st,
            "latency_query_gates": lat_st,
            "route_mapping_present": rm_meta["route_mapping_present"],
            "route_mapping_status": rm_gate_st,
            "routes_implemented": rm_meta["routes_implemented"],
            "routes_total": rm_meta["routes_total"],
            "missing_audited_routes": rm_meta["missing_audited_routes"],
            "unapproved_removals": rm_meta["unapproved_removals"],
            "features_count": len(t_feats),
            "verified_features_count": ver_feats,
        }

    both_configured = per_target["go"]["configured"] and per_target["rust"]["configured"]
    tw_ok = bool(
        three_way
        and three_way.get("overall_status") == "verified"
        and (bool(three_way.get("handoff_verified", True)) if three_way.get("handoff_results") else True)
    )
    gate_keys = ("native_gates", "security_scan", "database_parity", "state_compatibility", "target_drift", "rollback_rehearsal", "cutover_rehearsal", "latency_query_gates")
    any_target_failed = any(
        per_target[k][gk] == "failed"
        for k in ("go", "rust")
        for gk in gate_keys
    )
    if not both_configured:
        dual_status = "single_target_only"
    elif any_target_failed or (three_way is not None and three_way.get("overall_status") == "failed"):
        dual_status = "failed"
    elif (
        tw_ok
        and all(per_target[k]["plan_approved"] for k in ("go", "rust"))
        and all(per_target[k][gk] in ("verified", "passed") for k in ("go", "rust") for gk in gate_keys)
        and all(per_target[k]["features_count"] == 0 or per_target[k]["verified_features_count"] == per_target[k]["features_count"] for k in ("go", "rust"))
        and all(per_target[k]["route_mapping_present"] and per_target[k]["route_mapping_status"] == "verified" for k in ("go", "rust"))
    ):
        dual_status = "verified"
    elif tw_ok or per_target["go"]["route_mapping_present"] or per_target["rust"]["route_mapping_present"]:
        dual_status = "partially_verified"
    else:
        dual_status = "unverified"

    return {
        "both_targets_configured": both_configured,
        "three_way_verified": tw_ok,
        "dual_target_status": dual_status,
        "targets": per_target,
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


def _audit_package_decisions(mig: Path, state: dict[str, Any], active_target: str | None) -> dict[str, Any]:
    """Audit approved package decisions against current planning discovery evidence without silent passes."""
    approvals = state.get("plan_approvals") or {}
    legacy_approval = state.get("plan_approval") or {}
    t_key = active_target or legacy_approval.get("target")
    approval = (approvals.get(str(t_key)) if (t_key and isinstance(approvals.get(str(t_key)), dict)) else legacy_approval) or {}
    records = approval.get("decision_records") or {}
    if not t_key:
        return {"status": "unverified", "stale_evidence": False, "unverified_or_rejected": []}
    ev_file = mig / "plans" / str(t_key) / "package-discovery-evidence.json"
    if not ev_file.is_file():
        return {"status": "unverified", "stale_evidence": False, "unverified_or_rejected": []}
    cur_sha = hashlib.sha256(ev_file.read_bytes()).hexdigest()
    recorded_sha = approval.get("discovery_evidence_sha256")
    stale = bool(recorded_sha and recorded_sha != cur_sha)
    bad = [
        {"package": pkg, "verification_status": rec.get("verification_status"), "chosen_strategy": rec.get("chosen_strategy")}
        for pkg, rec in sorted(records.items())
        if isinstance(rec, dict) and rec.get("verification_status") in ("unverified", "rejected")
    ]
    status = "unverified" if stale else ("warning" if bad else ("verified" if records or approval.get("status") == "approved" else "unverified"))
    return {
        "status": status,
        "discovery_evidence_present": True,
        "stale_evidence": stale,
        "unverified_or_rejected": bad,
        "recorded_decisions_count": len(records),
    }


def build_parity_report(
    workspace: Path,
    output_dir: Path | None = None,
    update_state: bool = False,
    *,
    target_kind: str | None = None,
) -> dict[str, Any]:
    """Aggregate audit, framework intelligence, gates, contracts, and deployment into a parity report."""
    ws = workspace.resolve()
    mig = ws / ".laravel-migrate"
    state = _load_optional(mig / "state.json") or {}
    active_target = target_kind or state.get("active_target")
    active_target_str = str(active_target) if active_target else None
    diff = _resolve_ver_json(mig, "differential-results.json", active_target_str)
    gates = _resolve_ver_json(mig, "native-gates.json", active_target_str)
    dep = _resolve_ver_json(mig, "deployment-check.json", active_target_str)
    db_cmp = _resolve_ver_json(mig, "database-parity.json", active_target_str)
    mig_hist = _resolve_ver_json(mig, "migration-history.json", active_target_str)
    applied_mig = _resolve_ver_json(mig, "applied-migrations.json", active_target_str)
    sec_scan = _resolve_ver_json(mig, "security-scan.json", active_target_str)
    state_ver = _resolve_ver_json(mig, "state-compatibility.json", active_target_str)
    three_way = _load_optional(mig / "verification" / "three-way-parity.json") or _load_optional(
        mig / "reports" / "three-way-parity.json"
    )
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
    raw_boundaries = (state_ver or {}).get("boundaries")
    rec_boundaries: dict[str, Any] = raw_boundaries if isinstance(raw_boundaries, dict) else {}
    merged_boundaries: list[dict[str, Any]] = []
    boundary_eval_statuses: list[str] = []

    inv_file = mig / "audit" / "inventory.json"
    cur_audit_sha = hashlib.sha256(inv_file.read_bytes()).hexdigest() if inv_file.is_file() else ""
    fp_file = mig / "source-fingerprint.json"
    cur_fp_sha = (
        str((_load_optional(fp_file) or {}).get("aggregate_sha256") or "")
        if fp_file.is_file()
        else ""
    )
    planned_strat_by_id: dict[str, str] = {}
    cur_plan_sha = ""
    if active_target_str:
        plan_file = mig / "plans" / active_target_str / "plan.json"
        if plan_file.is_file():
            cur_plan_sha = hashlib.sha256(plan_file.read_bytes()).hexdigest()
        plan_obj = _load_optional(plan_file) or {}
        for pb in plan_obj.get("state_boundaries") or []:
            if isinstance(pb, dict) and pb.get("boundary_id"):
                planned_strat_by_id[str(pb["boundary_id"])] = str(
                    pb.get("strategy_selected") or pb.get("strategy") or ""
                )

    def _artifact_ok(
        rec_sub: Any,
        *,
        expected_boundary_id: str,
        is_rollback: bool = False,
    ) -> tuple[bool, str | None]:
        if not isinstance(rec_sub, dict):
            return False, "missing structured evidence artifact reference"
        art = str(rec_sub.get("artifact") or "").strip()
        exp_sha = str(rec_sub.get("sha256") or "").strip()
        if not art or not exp_sha:
            return False, "evidence object missing artifact path or sha256"
        try:
            _, actual_sha = _validate_evidence_artifact(
                ws,
                Path(art),
                expected_boundary_id=expected_boundary_id,
                expected_target=active_target_str,
                expected_audit_sha=cur_audit_sha,
                expected_source_fp_sha=cur_fp_sha,
                expected_plan_sha=cur_plan_sha,
                is_rollback=is_rollback,
            )
        except ValueError as err:
            return False, str(err)
        if actual_sha != exp_sha:
            return False, f"evidence artifact digest mismatch ({art})"
        if isinstance(rec_sub.get("exit_code"), int) and rec_sub["exit_code"] != 0:
            return False, f"non-zero evidence exit_code={rec_sub['exit_code']}"
        return True, None

    # Never mark state compatibility verified when audit inventory is absent!
    if detected_boundaries and inv_file.is_file():
        for b in detected_boundaries:
            bid = str(b.get("boundary_id") or "")
            rec = rec_boundaries.get(bid) if bid else None
            if not isinstance(rec, dict):
                merged_boundaries.append({**b, "approved": False, "gate_status": "unverified", "blocker_reason": "no state verification recorded"})
                boundary_eval_statuses.append("unverified")
                continue

            impl_st = str(rec.get("implementation_status") or "pending")
            ver_st = str(rec.get("verification_status") or "unverified")
            strat_sel = str(rec.get("strategy_selected") or b.get("strategy_selected") or b.get("strategy") or "preserve")
            app_ok = bool(rec.get("approved", False))
            app_by = str(rec.get("approved_by") or "").strip()
            ev_obj = rec.get("evidence")
            rb_obj = rec.get("rollback") if isinstance(rec.get("rollback"), dict) else {}
            rb_ok = bool(rb_obj.get("verified", rec.get("rollback_verified", False)))

            ev_ok, ev_err = _artifact_ok(ev_obj, expected_boundary_id=bid, is_rollback=False)
            rb_art_ok, rb_err = (
                _artifact_ok(rb_obj, expected_boundary_id=bid, is_rollback=True)
                if rb_ok
                else (False, "rollback artifact not verified")
            )
            contract_tpl = ROLLBACK_CONTRACTS.get(strat_sel, ROLLBACK_CONTRACTS["preserve"])
            lim_ack = bool(rb_obj.get("limitation_acknowledged", False))
            lim_reason = str(rb_obj.get("limitation_reason") or "").strip()
            irreversible_ok = bool(
                not contract_tpl["requires_rollback_artifact"]
                and lim_ack
                and app_ok
                and app_by
                and lim_reason
            )

            rec_audit_sha = str(rec.get("audit_sha256") or "")
            rec_fp_sha = str(rec.get("source_fingerprint_sha256") or "")
            rec_plan_sha = str(rec.get("plan_sha256") or "")
            stale_audit = bool(cur_audit_sha and rec_audit_sha != cur_audit_sha)
            stale_fp = bool(cur_fp_sha and rec_fp_sha and rec_fp_sha != cur_fp_sha)
            stale_plan = bool(cur_plan_sha and rec_plan_sha and rec_plan_sha != cur_plan_sha)

            planned_strat = planned_strat_by_id.get(bid)
            strategy_conflict = bool(
                planned_strat
                and strat_sel != planned_strat
                and not (rec.get("strategy_override_approved") and app_by)
            )

            blocker: str | None = None
            if impl_st == "failed" or ver_st == "failed":
                b_gate = "failed"
                blocker = "state boundary verification failed"
            elif strategy_conflict:
                b_gate = "blocked"
                blocker = f"recorded strategy '{strat_sel}' deviates from planned strategy '{planned_strat}' without re-approval"
            elif b.get("approval_required") and not app_ok:
                b_gate = "blocked"
                blocker = "developer approval missing for state boundary"
            elif stale_audit or stale_fp or stale_plan:
                b_gate = "unverified"
                blocker = "stale state verification record (audit, plan, or source changed since verification)"
            elif impl_st != "implemented" or ver_st == "unverified":
                b_gate = "unverified"
                blocker = "boundary not implemented or verified"
            elif not ev_ok:
                b_gate = "failed" if ev_obj else "unverified"
                blocker = ev_err or "missing verified evidence artifact"
            elif contract_tpl["requires_rollback_artifact"] and (not rb_ok or not rb_art_ok):
                b_gate = "partially_verified"
                blocker = rb_err or f"rollback verification artifact missing for strategy '{strat_sel}'"
            elif (not contract_tpl["requires_rollback_artifact"]) and not ((rb_ok and rb_art_ok) or irreversible_ok):
                b_gate = "blocked"
                blocker = (
                    f"strategy '{strat_sel}' requires either rollback verification artifact or explicit "
                    "approved recovery_limitation_acknowledged + recovery_limitation_reason + approved_by"
                )
            elif ver_st == "partially_verified":
                b_gate = "partially_verified"
                blocker = "partial verification recorded"
            else:
                b_gate = "verified"

            merged_boundaries.append(
                {
                    **b,
                    "strategy_selected": strat_sel,
                    "planned_strategy": planned_strat,
                    "implementation_status": impl_st,
                    "verification_status": ver_st,
                    "rollback_verified": bool(rb_ok and rb_art_ok),
                    "rollback_contract_status": (
                        "verified"
                        if (rb_ok and rb_art_ok)
                        else ("irreversible_acknowledged" if irreversible_ok else "missing")
                    ),
                    "approved": app_ok,
                    "evidence": ev_obj,
                    "rollback": rb_obj,
                    "gate_status": b_gate,
                    "blocker_reason": blocker,
                }
            )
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
        "target_drift": _evaluate_target_drift_gate(ws, mig, active_target_str),
        "rollback_rehearsal": _evaluate_rollback_rehearsal_gate(mig, active_target_str),
        "cutover_rehearsal": _evaluate_cutover_rehearsal_gate(mig, active_target_str),
        "latency_query_gates": _evaluate_latency_budget_gate(mig, active_target_str),
    }
    cutover_checks: dict[str, Any] = {
        "migration_history": component_statuses["migration_history"],
        "applied_migrations": component_statuses["applied_migrations"],
        "state_compatibility": component_statuses["state_compatibility"],
        "security_scan": component_statuses["security_scan"],
        "source_drift": component_statuses["source_drift"],
        "target_drift": component_statuses["target_drift"],
        "rollback_rehearsal": component_statuses["rollback_rehearsal"],
        "cutover_rehearsal": component_statuses["cutover_rehearsal"],
        "latency_query_gates": component_statuses["latency_query_gates"],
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
                target=active_target_str,
                notes="Reconciled by parity_report.py",
            )

    ledger = build_compatibility_ledger(ws, state_boundaries=merged_boundaries, target_kind=active_target_str)
    component_statuses["compatibility_ledger"] = ledger["summary"]["ledger_gate_status"]
    cutover_checks["compatibility_ledger"] = component_statuses["compatibility_ledger"]

    dual_target = _compute_dual_target_summary(ws, mig, state, three_way)
    ledger["summary"]["dual_target_status"] = dual_target["dual_target_status"]

    switch_readiness = _compute_switch_readiness(
        ws=ws,
        mig=mig,
        state=state,
        audit_inv=audit_inv,
        dep=dep,
        three_way=three_way,
        component_statuses=component_statuses,
        merged_boundaries=merged_boundaries,
        dual_target=dual_target,
    )
    cutover_checks["switch_readiness"] = switch_readiness["status"]
    ledger["summary"]["switch_readiness"] = switch_readiness["status"]
    ledger["summary"]["ready_to_switch"] = switch_readiness["ready_to_switch"]
    pkg_decision_audit = _audit_package_decisions(mig, state, active_target_str)
    if pkg_decision_audit.get("discovery_evidence_present"):
        cutover_checks["package_decisions"] = pkg_decision_audit["status"]

    vals = set(component_statuses.values())
    if "failed" in vals or switch_readiness["status"] == "failed" or dual_target["dual_target_status"] == "failed":
        overall = "failed"
    elif "blocked" in vals or switch_readiness["status"] == "blocked":
        overall = "blocked"
    elif (
        all(v in ("verified", "passed") for v in vals)
        and switch_readiness["status"] == "verified"
        and (not dual_target["both_targets_configured"] or dual_target["dual_target_status"] == "verified")
    ):
        overall = "verified"
    elif any(v in ("verified", "passed", "partially_verified") for v in vals):
        overall = "partially_verified"
    else:
        overall = "unverified"

    test_cov = _compute_test_translation_coverage(audit_inv, state, target_kind=active_target_str)
    state_boundaries = merged_boundaries

    report = {
        "schema_version": 1,
        "workspace_root": str(ws),
        "active_target": state.get("active_target"),
        "overall_status": overall,
        "gates": component_statuses,
        "cutover_checks": cutover_checks,
        "switch_readiness": switch_readiness,
        "dual_target_summary": dual_target,
        "package_decision_audit": pkg_decision_audit,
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

    md_lines.extend(
        [
            "",
            "## Production Switch Readiness (PHP <-> Go <-> Rust)",
            "",
            f"- **Status**: `{switch_readiness['status']}` (`ready_to_switch={switch_readiness['ready_to_switch']}`)",
        ]
    )
    for sck, scv in sorted(switch_readiness["checks"].items()):
        md_lines.append(f"- `{sck}`: `{scv}`")
    if switch_readiness["blockers"]:
        md_lines.append(f"- **Blockers**: {switch_readiness['blockers']}")

    md_lines.extend(
        [
            "",
            "## Dual-Target Summary (Go & Rust)",
            "",
            f"- **Dual-Target Status**: `{dual_target['dual_target_status']}` (`both_targets_configured={dual_target['both_targets_configured']}`, `three_way_verified={dual_target['three_way_verified']}`)",
        ]
    )
    for dk in ("go", "rust"):
        dm = dual_target["targets"][dk]
        md_lines.append(
            f"- `{dk}`: configured=`{dm['configured']}`, plan_approved=`{dm['plan_approved']}`, routes=`{dm['routes_implemented']}/{dm['routes_total']}`, verified_features=`{dm['verified_features_count']}/{dm['features_count']}`"
        )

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
                f"| `{sb.get('strategy_selected', sb.get('strategy', ''))}` | `{sb.get('verification_status', 'unverified')}` (rollback=`{sb.get('rollback_verified', False)}`): {sb.get('cutover_requirement', '')} |"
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
    parser.add_argument("--target", help="Optional target kind (go, rust, ...) for scoped reports.")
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
        target_kind=args.target,
    )
    print(json.dumps({"overall_status": rep["overall_status"], "gates": rep["gates"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
