"""Hermes Agent native plugin wrapper exposing deterministic laravel-migrate tools."""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any


PLUGIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = PLUGIN_DIR.parent
_MOD_CACHE: dict[str, Any] = {}


def _load_engine_mod(rel_path: str) -> Any:
    if rel_path in _MOD_CACHE:
        return _MOD_CACHE[rel_path]
    mod_name = "lm_hermes_" + rel_path.replace("/", "_").replace("-", "_").replace(".", "_")
    spec = importlib.util.spec_from_file_location(mod_name, REPO_ROOT / rel_path)
    if not spec or not spec.loader:
        raise RuntimeError(f"Unable to load {rel_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    _MOD_CACHE[rel_path] = mod
    return mod


def _load_engine_fn(rel_path: str, fn_name: str) -> Any:
    return getattr(_load_engine_mod(rel_path), fn_name)


def _write_optional_json(output: str | None, payload: Any) -> None:
    if output:
        out_p = Path(output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _parse_json_arg(args_json: str | dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(args_json, dict):
        return dict(args_json)
    if not args_json:
        return {}
    parsed = json.loads(args_json)
    if not isinstance(parsed, dict):
        raise ValueError("args_json must decode to a JSON object")
    return parsed


def laravel_migrate_discover(workspace: str = ".") -> str:
    """Detect Laravel PHP sources and verified Laravel Go/Rust targets in workspace."""
    discover_workspace = _load_engine_fn("engine/project-discovery/discover.py", "discover_workspace")
    return json.dumps(discover_workspace(Path(workspace)), indent=2)


def laravel_migrate_audit(
    source: str,
    output: str | None = None,
    *,
    run_artisan: bool = False,
    check_versions: bool = False,
    discover_packages: bool = False,
    include_full: bool = False,
) -> str:
    """Audit a Laravel PHP application read-only and optionally write .laravel-migrate/audit."""
    audit_laravel_app = _load_engine_fn("engine/source-analysis/audit_laravel.py", "audit_laravel_app")
    result = audit_laravel_app(
        Path(source),
        Path(output) if output else None,
        run_artisan=run_artisan,
        check_versions=check_versions,
        discover_packages=discover_packages,
    )
    if include_full:
        return json.dumps({**result["summary"], **result}, indent=2)
    return json.dumps(
        {
            **result["summary"],
            "inventory_counts": {
                k: len(v) if isinstance(v, list) else v
                for k, v in (result.get("inventory") or {}).items()
                if k in ("routes", "models", "controllers", "jobs", "schedules", "views")
            },
            "decisions_required_packages": (result.get("package_recommendations") or {}).get(
                "decisions_required_packages", []
            ),
            "database_tables": (result.get("database") or {}).get("created_tables", []),
        },
        indent=2,
    )


def laravel_migrate_state(workspace: str = ".", action: str = "status", args_json: str = "{}") -> str:
    """Execute persistent state, plan approval gate, drift, checkpoint, and probe actions."""
    state_mod = _load_engine_mod("engine/checkpoint-manager/state_manager.py")
    ws = Path(workspace)
    params = _parse_json_arg(args_json)

    if action == "status":
        return json.dumps(state_mod.load_state(ws), indent=2)
    if action == "init":
        return json.dumps(
            state_mod.init_workspace(
                ws,
                source_path=Path(params["source"]) if params.get("source") else None,
                go_target=Path(params["go_target"]) if params.get("go_target") else None,
                rust_target=Path(params["rust_target"]) if params.get("rust_target") else None,
                active_target=params.get("active_target"),
            ),
            indent=2,
        )
    if action == "set-target":
        return json.dumps(
            state_mod.update_target(
                ws,
                kind=params["kind"],
                target_path=Path(params["path"]),
                status=params.get("status", "configured"),
                framework_version=params.get("framework_version") or params.get("version"),
            ),
            indent=2,
        )
    if action == "update-feature":
        return json.dumps(
            state_mod.update_feature(
                ws,
                feature_id=params["feature"],
                status=params["status"],
                target=params.get("target"),
                notes=params.get("notes"),
            ),
            indent=2,
        )
    if action == "update-milestone":
        return json.dumps(
            state_mod.update_milestone(ws, milestone=params["milestone"], status=params["status"]),
            indent=2,
        )
    if action == "check-drift":
        return json.dumps(state_mod.check_source_drift(ws), indent=2)
    if action == "check-plan-gate":
        return json.dumps(state_mod.check_plan_gate(ws, target=params.get("target")), indent=2)
    if action == "approve-plan":
        decisions = params.get("decisions")
        if decisions is None and params.get("decisions_file"):
            decisions = json.loads(Path(params["decisions_file"]).read_text(encoding="utf-8"))
        return json.dumps(
            state_mod.approve_plan(ws, target=params["target"], package_decisions=decisions),
            indent=2,
        )
    if action == "propose-scope-change":
        return json.dumps(
            state_mod.propose_scope_change(
                ws,
                kind=params["kind"],
                item=params["item"],
                reason=params["reason"],
                confirm=bool(params.get("confirm", False)),
                target=params.get("target"),
            ),
            indent=2,
        )
    if action == "begin-feature":
        return json.dumps(
            state_mod.begin_feature_checkpoint(
                ws,
                params["feature"],
                params.get("step", "implement"),
                target=params.get("target"),
            ),
            indent=2,
        )
    if action == "complete-feature":
        return json.dumps(
            state_mod.complete_feature_checkpoint(
                ws,
                params["feature"],
                params.get("step", "implement"),
                status=params.get("status", "implemented"),
                notes=params.get("notes"),
                target=params.get("target"),
            ),
            indent=2,
        )
    if action == "record-target-fingerprint":
        return json.dumps(state_mod.record_target_fingerprint(ws, kind=params.get("kind")), indent=2)
    if action == "check-target-drift":
        return json.dumps(
            state_mod.check_target_drift(
                ws,
                kind=params.get("kind"),
                fail_closed=bool(params.get("fail_closed", False)),
            ),
            indent=2,
        )
    if action == "record-framework-evidence":
        return json.dumps(
            state_mod.record_framework_evidence(
                ws,
                feature_id=params["feature"],
                framework=params["framework"],
                framework_version=params["framework_version"],
                loaded_instructions=list(
                    params.get("instructions") or params.get("loaded_instructions") or []
                ),
                documentation_references=list(
                    params.get("doc_refs") or params.get("documentation_references") or []
                ),
                implementation_reviewed=bool(
                    params.get("reviewed", params.get("implementation_reviewed", False))
                ),
                target=params.get("target"),
            ),
            indent=2,
        )
    if action == "verify-state":
        return json.dumps(
            state_mod.record_state_verification(
                ws,
                boundary_id=params["boundary_id"],
                strategy_selected=params["strategy"],
                implementation_status=params.get("implementation_status", "pending"),
                verification_status=params.get("verification_status", "unverified"),
                rollback_verified=bool(params.get("rollback_verified", False)),
                approved=bool(params.get("approved", False)),
                evidence_artifact=Path(params["evidence_artifact"])
                if params.get("evidence_artifact")
                else None,
                rollback_artifact=Path(params["rollback_artifact"])
                if params.get("rollback_artifact")
                else None,
                test_suite=params.get("test_suite", ""),
                command=params.get("command", ""),
                exit_code=params.get("exit_code"),
                approved_by=params.get("approved_by", ""),
                strategy_override_approved=bool(params.get("strategy_override_approved", False)),
                override_reason=params.get("override_reason", ""),
                recovery_limitation_acknowledged=bool(
                    params.get("recovery_limitation_acknowledged", False)
                ),
                recovery_limitation_reason=params.get("recovery_limitation_reason", ""),
                target=params.get("target"),
            ),
            indent=2,
        )
    if action == "run-state-probe":
        raw_cmd = params.get("command") or params.get("cmd") or []
        cmd_list = shlex.split(raw_cmd) if isinstance(raw_cmd, str) else list(raw_cmd)
        return json.dumps(
            state_mod.execute_state_probe(
                ws,
                boundary_id=params["boundary_id"],
                command=cmd_list,
                target=params.get("target"),
                manifest_path=Path(params["manifest"]) if params.get("manifest") else None,
                test_suite=params.get("test_suite", "state-probe"),
                is_rollback=bool(params.get("rollback", params.get("is_rollback", False))),
                output_path=Path(params["output"]) if params.get("output") else None,
                timeout_seconds=int(params.get("timeout", params.get("timeout_seconds", 60))),
                allow_mutating=bool(params.get("allow_mutating", False)),
                destructive_approved=bool(params.get("destructive_approved", False)),
                extra_env=params.get("extra_env") or params.get("env"),
            ),
            indent=2,
        )
    if action == "register-probe-manifest":
        if params.get("file"):
            raw_man = json.loads(Path(params["file"]).read_text(encoding="utf-8"))
        else:
            raw_man = params.get("boundaries") or params.get("boundaries_manifest") or params
        boundaries = raw_man.get("boundaries", raw_man) if isinstance(raw_man, dict) else raw_man
        out_p = state_mod.register_probe_test_manifest(
            ws,
            boundaries,
            output_path=Path(params["output"]) if params.get("output") else None,
        )
        return json.dumps({"manifest": str(out_p)}, indent=2)
    if action == "import-evidence":
        return json.dumps(
            state_mod.import_state_evidence(
                ws,
                source_file=Path(params["source_file"]),
                boundary_id=params["boundary_id"],
                dest_name=params.get("dest_name"),
            ),
            indent=2,
        )
    if action == "resume":
        return json.dumps(state_mod.resume_from_crash(ws, target=params.get("target")), indent=2)
    if action == "lock-status":
        return json.dumps(state_mod.inspect_workspace_lock(ws), indent=2)
    raise ValueError(f"Unsupported state action: {action}")


def laravel_migrate_framework_intel(
    target: str, kind: str, output: str | None = None, workspace: str | None = None
) -> str:
    """Discover target Laravel Go/Rust framework version, AGENTS.md instructions, skills, and commands."""
    fn = _load_engine_fn("engine/framework-intelligence/discover.py", "discover_framework_intelligence")
    return json.dumps(
        fn(Path(target), kind, Path(output) if output else None, workspace=Path(workspace) if workspace else None),
        indent=2,
    )


def laravel_migrate_package_advisor(
    packages: str,
    source: str | None = None,
    framework_intel: str | None = None,
    candidates: str | None = None,
    discover: bool = False,
    check_versions: bool = False,
    emit_discovery_briefs: bool = False,
    output: str | None = None,
) -> str:
    """Analyze PHP Composer packages via capability extraction and ecosystem verification."""
    advisor_mod = _load_engine_mod("engine/source-analysis/package_advisor.py")
    pkg_data = json.loads(Path(packages).read_text(encoding="utf-8"))
    candidate_specs = json.loads(Path(candidates).read_text(encoding="utf-8")) if candidates else None
    toolchains = advisor_mod._load_target_toolchains(Path(framework_intel) if framework_intel else None)
    report = advisor_mod.assess_packages(
        pkg_data,
        source_dir=Path(source) if source else None,
        check_versions=bool(check_versions),
        discover=bool(discover),
        candidate_specs=candidate_specs,
        target_toolchains=toolchains,
    )
    payload: dict[str, Any] = report
    if emit_discovery_briefs:
        payload = {
            "discovery_timestamp": report["discovery_timestamp"],
            "briefs": [
                {
                    "package": item["package"],
                    "detected_functionality": item.get("detected_functionality", []),
                    "required_capabilities": item.get("required_capabilities", []),
                    "capability_search_queries": item.get("capability_search_queries", {}),
                    "compatibility_checks": item.get("compatibility_checks", []),
                    "source_evidence": item.get("source_evidence", {}),
                }
                for item in report["packages"]
                if item.get("classification")
                not in ("runtime_replaced", "runtime_extension", "not_required", "dev_only_review")
            ],
        }
    _write_optional_json(output, payload)
    return json.dumps(payload, indent=2)


def laravel_migrate_plan(
    audit_dir: str,
    framework_intel: str,
    contracts_dir: str,
    target: str,
    output: str,
    target_path: str | None = None,
    check_versions: bool = False,
    discover_packages: bool = False,
    workspace: str | None = None,
    candidates: str | None = None,
) -> str:
    """Generate dependency-ordered migration plan and capability discovery evidence."""
    fn = _load_engine_fn("engine/migration-planner/planner.py", "generate_migration_plan")
    cand_specs = json.loads(Path(candidates).read_text(encoding="utf-8")) if candidates else None
    res = fn(
        Path(audit_dir),
        Path(framework_intel),
        Path(contracts_dir),
        target,
        Path(output),
        Path(target_path) if target_path else None,
        check_versions=check_versions,
        discover_packages=discover_packages,
        candidate_specs=cand_specs,
        workspace=Path(workspace) if workspace else None,
    )
    return json.dumps(
        {
            "features": len(res.get("features", [])),
            "framework_version": res.get("framework_version"),
            "decisions_required_packages": res.get("decisions_required_packages", []),
        },
        indent=2,
    )


def laravel_migrate_orchestrate_features(
    workspace: str = ".",
    target: str | None = None,
    verify_command: str | None = None,
) -> str:
    """Execute feature verification in topological dependency order, blocking downstream features on failures."""
    orchestrate = _load_engine_fn(
        "engine/migration-planner/planner.py", "orchestrate_dependency_verified_features"
    )
    state_mod = _load_engine_mod("engine/checkpoint-manager/state_manager.py")
    run_gates = _load_engine_fn("engine/target-adapters/adapter.py", "run_native_quality_gates")

    ws = Path(workspace).resolve()
    st = state_mod.load_state(ws)
    tgt_kind = target or str(st.get("active_target") or "go")
    tgt_meta = (st.get("targets") or {}).get(tgt_kind) or {}
    tgt_dir = Path(tgt_meta["path"]) if isinstance(tgt_meta, dict) and tgt_meta.get("path") else ws

    def _verifier(entry: dict[str, Any]) -> dict[str, Any]:
        feat_id = str(entry.get("feature") or "")
        if verify_command:
            env = {
                **os.environ,
                "LARAVEL_MIGRATE_FEATURE": feat_id,
                "LARAVEL_MIGRATE_TARGET": tgt_kind,
            }
            proc = subprocess.run(
                shlex.split(verify_command),
                cwd=str(tgt_dir if tgt_dir.is_dir() else ws),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            ok = proc.returncode == 0
            return {
                "status": "verified" if ok else "failed",
                "passed": ok,
                "notes": (proc.stdout or proc.stderr or "").strip()[:300],
            }
        if tgt_dir.is_dir():
            gates = run_gates(tgt_dir, tgt_kind, workspace=ws)
            ok = gates.get("overall_status") == "passed"
            return {
                "status": "verified" if ok else "failed",
                "passed": ok,
                "notes": f"native_gates={gates.get('overall_status')}",
            }
        return {"status": "blocked", "passed": False, "notes": "target directory missing"}

    return json.dumps(orchestrate(ws, _verifier, target_kind=target), indent=2)


def laravel_migrate_inspect_target(target: str, kind: str, workspace: str | None = None) -> str:
    """Inventory existing target Go/Rust files and layout for reconciliation."""
    fn = _load_engine_fn("engine/target-adapters/adapter.py", "inspect_existing_target")
    return json.dumps(
        fn(Path(target), kind, workspace=Path(workspace) if workspace else None),
        indent=2,
    )


def laravel_migrate_scaffold(audit_dir: str, target: str, kind: str, allow_overwrite: bool = False) -> str:
    """Stage or emit schema-faithful CRUD handlers, models, auth middleware, and routes from audit."""
    fn = _load_engine_fn("engine/target-adapters/scaffold_target.py", "generate_from_audit")
    return json.dumps(fn(Path(audit_dir), Path(target), kind, allow_overwrite=allow_overwrite), indent=2)


def laravel_migrate_capture(
    mode: str = "from-audit",
    audit_dir: str | None = None,
    source: str | None = None,
    output: str | None = None,
    base_url: str | None = None,
    scenarios_json: str | None = None,
    command: str | None = None,
    cwd: str = ".",
    contract_id: str | None = None,
    feature: str = "console",
) -> str:
    """Capture baseline contracts from audit, live HTTP workflows, CLI commands, or 3-way parity specs."""
    cap = _load_engine_mod("engine/behaviour-capture/capture.py")
    if mode == "from-audit":
        if not audit_dir or not source or not output:
            raise ValueError("from-audit requires audit_dir, source, and output")
        res = cap.extract_contracts_from_audit(Path(audit_dir), Path(source), Path(output))
        return json.dumps(res, indent=2)
    if mode == "synth-three-way":
        if not audit_dir:
            raise ValueError("synth-three-way requires audit_dir")
        res = cap.generate_three_way_spec_from_audit(
            Path(audit_dir), Path(output) if output else None
        )
        return json.dumps(res, indent=2)
    if mode == "http":
        if not base_url or not scenarios_json or not output:
            raise ValueError("http mode requires base_url, scenarios_json, and output")
        s_path = Path(scenarios_json)
        scenarios = json.loads(
            s_path.read_text(encoding="utf-8") if s_path.is_file() else scenarios_json
        )
        if not isinstance(scenarios, list):
            scenarios = [scenarios]
        captured = []
        for sc in scenarios:
            if isinstance(sc, dict) and sc.get("steps"):
                captured.append(cap.capture_workflow_scenario(base_url, sc, Path(output)))
            else:
                captured.append(cap.capture_http_scenario(base_url, sc, Path(output)))
        return json.dumps({"captured": len(captured), "contracts": captured}, indent=2)
    if mode == "cli":
        if not command or not output:
            raise ValueError("cli mode requires command and output")
        cmd_list = json.loads(command) if command.strip().startswith("[") else shlex.split(command)
        res = cap.capture_cli_scenario(
            cmd_list, Path(cwd), Path(output), contract_id=contract_id, feature=feature
        )
        return json.dumps(res, indent=2)
    raise ValueError(f"Unsupported capture mode: {mode}")


def laravel_migrate_replay(
    mode: str = "contracts",
    contracts_dir: str | None = None,
    target_url: str | None = None,
    target_cwd: str | None = None,
    output: str | None = None,
    shadow_source_url: str | None = None,
    routes_json: str | None = None,
    php_url: str | None = None,
    go_url: str | None = None,
    rust_url: str | None = None,
    handoff_file: str | None = None,
) -> str:
    """Replay behavioural contracts, read-only shadow traffic, or 3-way PHP/Go/Rust parity checks."""
    runner = _load_engine_mod("engine/differential-runner/runner.py")
    out_p = Path(output) if output else None
    if mode == "contracts":
        if not contracts_dir:
            raise ValueError("contracts mode requires contracts_dir")
        res = runner.replay_all(
            Path(contracts_dir),
            target_url=target_url,
            output_path=out_p,
            target_cwd=Path(target_cwd) if target_cwd else None,
        )
        return json.dumps(res, indent=2)
    if mode == "shadow":
        if not shadow_source_url or not target_url or not routes_json:
            raise ValueError("shadow mode requires shadow_source_url, target_url, and routes_json")
        rp = Path(routes_json)
        raw_routes = json.loads(rp.read_text(encoding="utf-8") if rp.is_file() else routes_json)
        routes = raw_routes.get("routes", []) if isinstance(raw_routes, dict) else list(raw_routes)
        res = runner.shadow_replay(shadow_source_url, target_url, routes, output_path=out_p)
        return json.dumps(res, indent=2)
    if mode == "three-way":
        if not php_url or not go_url or not rust_url or not handoff_file:
            raise ValueError("three-way mode requires php_url, go_url, rust_url, and handoff_file")
        hp = Path(handoff_file)
        spec = json.loads(hp.read_text(encoding="utf-8") if hp.is_file() else handoff_file)
        res = runner.compare_three_way_runtimes(
            php_url,
            go_url,
            rust_url,
            list(spec.get("requests") or []),
            session_handoff_steps=list(spec.get("handoff_steps") or []),
            output_path=out_p,
        )
        return json.dumps(res, indent=2)
    raise ValueError(f"Unsupported replay mode: {mode}")


def laravel_migrate_compare_database(action: str, args_json: str = "{}") -> str:
    """Snapshot databases, compare schemas/deltas/migrations, stream-compare tables, or run ETL sync."""
    db_mod = _load_engine_mod("engine/database-comparator/compare_database.py")
    params = _parse_json_arg(args_json)
    output = params.get("output")

    if action == "snapshot-sqlite":
        res = db_mod.snapshot_sqlite(Path(params["db"]), Path(params["output"]))
        return json.dumps(res, indent=2)
    if action == "snapshot-pgsql":
        res = db_mod.snapshot_postgres(params["dsn"], Path(params["output"]))
        return json.dumps(res, indent=2)
    if action == "snapshot-mysql":
        res = db_mod.snapshot_mysql(
            params["db"], Path(params["output"]), ddl_freeze=bool(params.get("ddl_freeze", False))
        )
        return json.dumps(res, indent=2)
    if action == "parse-ddl":
        sql_arg = params["sql"]
        sql_path = Path(sql_arg)
        sql_text = sql_path.read_text(encoding="utf-8") if sql_path.is_file() else str(sql_arg)
        schema = db_mod.parse_sql_ddl_schema(sql_text, dialect=params["dialect"])
        res = {"schema_version": 1, "driver": params["dialect"], "schema": schema}
        _write_optional_json(output, res)
        return json.dumps(res, indent=2)
    if action == "compare-schemas":
        s = json.loads(Path(params["source"]).read_text(encoding="utf-8"))
        t = json.loads(Path(params["target"]).read_text(encoding="utf-8"))
        res = db_mod.compare_schemas(
            s.get("schema", s),
            t.get("schema", t),
            allowed_extra_tables=list(params.get("allowed_extra_tables") or []),
            source_catalog_inspection=s.get("catalog_inspection"),
            target_catalog_inspection=t.get("catalog_inspection"),
        )
        _write_optional_json(output, res)
        return json.dumps(res, indent=2)
    if action in ("compare-deltas", "compare-all"):
        sb = json.loads(Path(params["source_before"]).read_text(encoding="utf-8"))
        sa = json.loads(Path(params["source_after"]).read_text(encoding="utf-8"))
        tb = json.loads(Path(params["target_before"]).read_text(encoding="utf-8"))
        ta = json.loads(Path(params["target_after"]).read_text(encoding="utf-8"))
        s_delta = db_mod.compute_delta(sb, sa)
        t_delta = db_mod.compute_delta(tb, ta)
        col_pol = params.get("column_policies")
        if isinstance(col_pol, str):
            col_pol = json.loads(Path(col_pol).read_text(encoding="utf-8"))
        delta_res = db_mod.compare_deltas(s_delta, t_delta, column_policies=col_pol)
        if action == "compare-all":
            schema_res = db_mod.compare_schemas(
                sa.get("schema", {}),
                ta.get("schema", {}),
                allowed_extra_tables=list(params.get("allowed_extra_tables") or []),
                source_catalog_inspection=sa.get("catalog_inspection"),
                target_catalog_inspection=ta.get("catalog_inspection"),
            )
            res = {
                "compatible": schema_res["compatible"],
                "parity": delta_res["parity"],
                "schema": schema_res,
                "deltas": delta_res,
            }
        else:
            res = delta_res
        _write_optional_json(output, res)
        return json.dumps(res, indent=2)
    if action == "compare-migrations":
        src_ids = db_mod.list_migration_ids(Path(params["source_dir"]))
        tgt_ids = db_mod.list_migration_ids(Path(params["target_dir"]))
        src_applied = None
        tgt_applied = None
        if params.get("source_snapshot") and params.get("target_snapshot"):
            s_snap = json.loads(Path(params["source_snapshot"]).read_text(encoding="utf-8"))
            t_snap = json.loads(Path(params["target_snapshot"]).read_text(encoding="utf-8"))
            src_applied = [r["migration"] for r in db_mod.extract_applied_migrations(s_snap)]
            tgt_applied = [r["migration"] for r in db_mod.extract_applied_migrations(t_snap)]
        res = db_mod.verify_migration_history(
            src_ids, tgt_ids, source_applied=src_applied, target_applied=tgt_applied
        )
        _write_optional_json(output, res)
        return json.dumps(res, indent=2)
    if action == "compare-applied-migrations":
        s_snap = json.loads(Path(params["source"]).read_text(encoding="utf-8"))
        t_snap = json.loads(Path(params["target"]).read_text(encoding="utf-8"))
        src_ids = db_mod.list_migration_ids(Path(params["source_dir"])) if params.get("source_dir") else None
        res = db_mod.compare_applied_migrations(
            s_snap,
            t_snap,
            source_file_ids=src_ids,
            table_name=params.get("table", "migrations"),
            ignore_batch=bool(params.get("ignore_batch", False)),
        )
        _write_optional_json(output, res)
        return json.dumps(res, indent=2)
    if action == "compare-stream":
        raw_pk = params.get("pk_columns") or params.get("pk") or ["id"]
        pk_cols = [c.strip() for c in raw_pk.split(",") if c.strip()] if isinstance(raw_pk, str) else list(raw_pk)
        res = db_mod.stream_compare_tables(
            params["source"],
            params["target"],
            list(params["tables"]),
            driver=params.get("driver", "pgsql"),
            source_driver=params.get("source_driver"),
            target_driver=params.get("target_driver"),
            pk_columns=pk_cols,
            chunk_size=int(params.get("chunk_size", 250)),
        )
        _write_optional_json(output, res)
        return json.dumps(res, indent=2)
    if action == "etl-sync":
        raw_pk = params.get("pk_columns") or params.get("pk") or ["id"]
        pk_cols = [c.strip() for c in raw_pk.split(",") if c.strip()] if isinstance(raw_pk, str) else list(raw_pk)
        res = db_mod.etl_sync_tables(
            params["source"],
            params["target"],
            list(params["tables"]),
            source_driver=params.get("source_driver", "mysql"),
            target_driver=params.get("target_driver", "pgsql"),
            pk_columns=pk_cols,
            chunk_size=int(params.get("chunk_size", 500)),
            checkpoint_file=Path(params["checkpoint_file"]) if params.get("checkpoint_file") else None,
            dry_run=bool(params.get("dry_run", False)),
        )
        _write_optional_json(output, res)
        return json.dumps(res, indent=2)
    raise ValueError(f"Unsupported database comparison action: {action}")


def laravel_migrate_deployment(
    action: str = "verify",
    target: str | None = None,
    kind: str | None = None,
    app_name: str | None = None,
    args_json: str = "{}",
) -> str:
    """Generate deployment artifacts, verify static/runtime readiness, or test coexistence/rollback."""
    gen_mod = _load_engine_mod("engine/deployment-generator/generator.py")
    params = _parse_json_arg(args_json)
    output = params.get("output")

    if action == "generate":
        if not target or not kind or not app_name:
            raise ValueError("generate requires target, kind, and app_name")
        res = gen_mod.generate_deployment_artifacts(
            Path(target),
            kind,
            app_name,
            Path(params["audit_db"]) if params.get("audit_db") else None,
            force=bool(params.get("force", False)),
            audit_inventory_json=Path(params["audit_inventory"]) if params.get("audit_inventory") else None,
        )
        _write_optional_json(output, res)
        return json.dumps(res, indent=2)
    if action == "verify":
        if not target:
            raise ValueError("verify requires target")
        inv_p = Path(params["audit_inventory"]) if params.get("audit_inventory") else None
        run_rt = bool(
            params.get("verify_runtime")
            or params.get("binary")
            or params.get("health_url")
            or params.get("business_url")
            or params.get("worker_cmd")
            or params.get("scheduler_cmd")
            or params.get("db_check_cmd")
            or params.get("docker_build")
            or params.get("docker_run")
            or params.get("compose_verify")
            or params.get("compose_up")
        )
        if run_rt:
            res = gen_mod.verify_deployment_runtime(
                Path(target),
                health_url=params.get("health_url"),
                business_url=params.get("business_url"),
                business_route=params.get("business_route"),
                binary_path=Path(params["binary"]) if params.get("binary") else None,
                worker_cmd=shlex.split(params["worker_cmd"]) if params.get("worker_cmd") else None,
                scheduler_cmd=shlex.split(params["scheduler_cmd"]) if params.get("scheduler_cmd") else None,
                db_check_cmd=shlex.split(params["db_check_cmd"]) if params.get("db_check_cmd") else None,
                docker_build=bool(params.get("docker_build", False)),
                docker_run=bool(params.get("docker_run", False)),
                compose_verify=bool(params.get("compose_verify", False)),
                compose_up=bool(params.get("compose_up", False)),
                allow_remote_url=bool(params.get("allow_remote_url", False)),
                audit_inventory_json=inv_p,
            )
        else:
            res = gen_mod.verify_deployment(Path(target), audit_inventory_json=inv_p)
        _write_optional_json(output, res)
        return json.dumps(res, indent=2)
    if action == "coexist-verify":
        res = gen_mod.verify_coexistence_and_rollback(
            params["php_url"],
            params["target_url"],
            write_route=params.get("write_route", "/api/orders"),
            read_route=params.get("read_route"),
            marker_field=params.get("marker_field", "sku"),
            redis_url=params.get("redis_url"),
            allow_remote_url=bool(params.get("allow_remote_url", False)),
            target_dir=Path(target) if target else (Path(params["target"]) if params.get("target") else None),
            workspace=Path(params["workspace"]) if params.get("workspace") else None,
        )
        _write_optional_json(output, res)
        return json.dumps(res, indent=2)
    raise ValueError(f"Unsupported deployment action: {action}")


def laravel_migrate_verify_target(
    target: str,
    kind: str,
    workspace: str | None = None,
    audit_inventory_json: str | None = None,
) -> str:
    """Run native quality gates, security scan, and PHP-independence check on target project."""
    run_gates = _load_engine_fn("engine/target-adapters/adapter.py", "run_native_quality_gates")
    php_ind = _load_engine_fn("engine/target-adapters/adapter.py", "check_php_independence")
    sec_scan = _load_engine_fn("engine/target-adapters/security_scan.py", "scan_target")
    t_path = Path(target)
    ws_path = Path(workspace) if workspace else None
    inv_path = Path(audit_inventory_json) if audit_inventory_json else None
    if inv_path is None and ws_path is not None:
        candidate = ws_path / ".laravel-migrate" / "audit" / "inventory.json"
        if candidate.is_file():
            inv_path = candidate
    return json.dumps(
        {
            "native_gates": run_gates(t_path, kind, workspace=ws_path),
            "security_scan": sec_scan(t_path, kind, audit_inventory_json=inv_path, workspace=ws_path),
            "php_independence": php_ind(t_path),
        },
        indent=2,
    )


def laravel_migrate_report(workspace: str = ".", target: str | None = None, update_state: bool = False) -> str:
    """Aggregate final parity report, compatibility ledger, and switch readiness."""
    fn = _load_engine_fn("engine/reporting/parity_report.py", "build_parity_report")
    return json.dumps(fn(Path(workspace), update_state=update_state, target_kind=target), indent=2)


def laravel_migrate_safety_check(tool_name: str, tool_args_json: str = "{}", cwd: str = ".") -> str:
    """Evaluate PreToolUse safety guard policy before mutating files or running commands."""
    fn = _load_engine_fn("hooks/scripts/safety-guard.py", "evaluate_tool_call")
    allowed, reason = fn(tool_name, json.loads(tool_args_json or "{}"), Path(cwd))
    return json.dumps({"allowed": allowed, "reason": reason}, indent=2)


def register(ctx: Any) -> None:
    """Register laravel-migrate deterministic tools into a Hermes runtime context."""
    tools = [
        (
            "laravel_migrate_discover",
            {
                "description": "Detect Laravel PHP sources and verified Laravel Go/Rust sibling targets.",
                "parameters": {"type": "object", "properties": {"workspace": {"type": "string", "default": "."}}},
            },
            laravel_migrate_discover,
        ),
        (
            "laravel_migrate_audit",
            {
                "description": "Run deterministic read-only Laravel PHP audit.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "source": {"type": "string"},
                        "output": {"type": "string"},
                        "run_artisan": {"type": "boolean", "default": False},
                        "check_versions": {"type": "boolean", "default": False},
                        "discover_packages": {"type": "boolean", "default": False},
                        "include_full": {"type": "boolean", "default": False},
                    },
                    "required": ["source"],
                },
            },
            laravel_migrate_audit,
        ),
        (
            "laravel_migrate_state",
            {
                "description": "Manage persistent .laravel-migrate state, plan approvals, drift, evidence, probes, and crash recovery.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": {"type": "string", "default": "."},
                        "action": {"type": "string", "default": "status"},
                        "args_json": {"type": "string", "default": "{}"},
                    },
                },
            },
            laravel_migrate_state,
        ),
        (
            "laravel_migrate_framework_intel",
            {
                "description": "Extract target Laravel Go/Rust framework version, AGENTS.md instructions, skills, and commands.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "kind": {"type": "string"},
                        "output": {"type": "string"},
                        "workspace": {"type": "string"},
                    },
                    "required": ["target", "kind"],
                },
            },
            laravel_migrate_framework_intel,
        ),
        (
            "laravel_migrate_package_advisor",
            {
                "description": "Analyze PHP Composer packages via capability extraction and ecosystem verification.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "packages": {"type": "string"},
                        "source": {"type": "string"},
                        "framework_intel": {"type": "string"},
                        "candidates": {"type": "string"},
                        "discover": {"type": "boolean", "default": False},
                        "check_versions": {"type": "boolean", "default": False},
                        "emit_discovery_briefs": {"type": "boolean", "default": False},
                        "output": {"type": "string"},
                    },
                    "required": ["packages"],
                },
            },
            laravel_migrate_package_advisor,
        ),
        (
            "laravel_migrate_plan",
            {
                "description": "Generate dependency-ordered Go/Rust migration plan and verified package discovery evidence.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "audit_dir": {"type": "string"},
                        "framework_intel": {"type": "string"},
                        "contracts_dir": {"type": "string"},
                        "target": {"type": "string"},
                        "output": {"type": "string"},
                        "target_path": {"type": "string"},
                        "check_versions": {"type": "boolean", "default": False},
                        "discover_packages": {"type": "boolean", "default": False},
                        "workspace": {"type": "string"},
                        "candidates": {"type": "string"},
                    },
                    "required": ["audit_dir", "framework_intel", "contracts_dir", "target", "output"],
                },
            },
            laravel_migrate_plan,
        ),
        (
            "laravel_migrate_orchestrate_features",
            {
                "description": "Verify features in topological dependency waves, blocking downstream dependents on failures.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": {"type": "string", "default": "."},
                        "target": {"type": "string"},
                        "verify_command": {"type": "string"},
                    },
                },
            },
            laravel_migrate_orchestrate_features,
        ),
        (
            "laravel_migrate_inspect_target",
            {
                "description": "Inventory existing target Go/Rust files and layout for reconciliation.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "kind": {"type": "string"},
                        "workspace": {"type": "string"},
                    },
                    "required": ["target", "kind"],
                },
            },
            laravel_migrate_inspect_target,
        ),
        (
            "laravel_migrate_scaffold",
            {
                "description": "Stage/generate schema-faithful CRUD handlers, models, auth middleware, and routes from audit.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "audit_dir": {"type": "string"},
                        "target": {"type": "string"},
                        "kind": {"type": "string"},
                        "allow_overwrite": {"type": "boolean", "default": False},
                    },
                    "required": ["audit_dir", "target", "kind"],
                },
            },
            laravel_migrate_scaffold,
        ),
        (
            "laravel_migrate_capture",
            {
                "description": "Capture baseline behavioural contracts from audit, HTTP workflows, CLI commands, or 3-way parity specs.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string", "default": "from-audit"},
                        "audit_dir": {"type": "string"},
                        "source": {"type": "string"},
                        "output": {"type": "string"},
                        "base_url": {"type": "string"},
                        "scenarios_json": {"type": "string"},
                        "command": {"type": "string"},
                        "cwd": {"type": "string", "default": "."},
                        "contract_id": {"type": "string"},
                        "feature": {"type": "string", "default": "console"},
                    },
                },
            },
            laravel_migrate_capture,
        ),
        (
            "laravel_migrate_replay",
            {
                "description": "Replay behavioural contracts, read-only shadow traffic, or 3-way PHP/Go/Rust parity checks.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string", "default": "contracts"},
                        "contracts_dir": {"type": "string"},
                        "target_url": {"type": "string"},
                        "target_cwd": {"type": "string"},
                        "output": {"type": "string"},
                        "shadow_source_url": {"type": "string"},
                        "routes_json": {"type": "string"},
                        "php_url": {"type": "string"},
                        "go_url": {"type": "string"},
                        "rust_url": {"type": "string"},
                        "handoff_file": {"type": "string"},
                    },
                },
            },
            laravel_migrate_replay,
        ),
        (
            "laravel_migrate_compare_database",
            {
                "description": "Snapshot databases, compare schemas/deltas/migrations, stream-compare tables, or run ETL sync.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string"},
                        "args_json": {"type": "string", "default": "{}"},
                    },
                    "required": ["action"],
                },
            },
            laravel_migrate_compare_database,
        ),
        (
            "laravel_migrate_deployment",
            {
                "description": "Generate deployment artifacts, verify static/runtime readiness, or test coexistence/rollback.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "default": "verify"},
                        "target": {"type": "string"},
                        "kind": {"type": "string"},
                        "app_name": {"type": "string"},
                        "args_json": {"type": "string", "default": "{}"},
                    },
                },
            },
            laravel_migrate_deployment,
        ),
        (
            "laravel_migrate_verify_target",
            {
                "description": "Run native quality gates, security scan, and PHP-independence checks on target project.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "kind": {"type": "string"},
                        "workspace": {"type": "string"},
                        "audit_inventory_json": {"type": "string"},
                    },
                    "required": ["target", "kind"],
                },
            },
            laravel_migrate_verify_target,
        ),
        (
            "laravel_migrate_report",
            {
                "description": "Build compatibility ledger, switch readiness, and parity report.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": {"type": "string", "default": "."},
                        "target": {"type": "string"},
                        "update_state": {"type": "boolean", "default": False},
                    },
                },
            },
            laravel_migrate_report,
        ),
        (
            "laravel_migrate_safety_check",
            {
                "description": "PreToolUse read-only/plan-gate/DB safety guard evaluation.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "tool_name": {"type": "string"},
                        "tool_args_json": {"type": "string", "default": "{}"},
                        "cwd": {"type": "string", "default": "."},
                    },
                    "required": ["tool_name"],
                },
            },
            laravel_migrate_safety_check,
        ),
    ]
    for name, schema, handler in tools:
        if hasattr(ctx, "register_tool"):
            ctx.register_tool(name=name, schema=schema, handler=handler)
        elif hasattr(ctx, "add_tool"):
            ctx.add_tool(name, handler, schema)
