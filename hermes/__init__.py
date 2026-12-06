"""Hermes Agent native plugin wrapper exposing deterministic laravel-migrate tools."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any


PLUGIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = PLUGIN_DIR.parent


def _load_engine_fn(rel_path: str, fn_name: str):
    spec = importlib.util.spec_from_file_location(fn_name, REPO_ROOT / rel_path)
    if not spec or not spec.loader:
        raise RuntimeError(f"Unable to load {rel_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return getattr(mod, fn_name)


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
            "inventory_counts": {k: len(v) if isinstance(v, list) else v for k, v in (result.get("inventory") or {}).items() if k in ("routes", "models", "controllers", "jobs", "schedules", "views")},
            "decisions_required_packages": (result.get("package_recommendations") or {}).get("decisions_required_packages", []),
            "database_tables": (result.get("database") or {}).get("created_tables", []),
        },
        indent=2,
    )


def laravel_migrate_state(workspace: str = ".", action: str = "status", args_json: str = "{}") -> str:
    """Execute persistent state, plan approval gate, checkpoint, and probe actions."""
    state_mod = _load_engine_fn("engine/checkpoint-manager/state_manager.py", "load_state").__globals__
    ws = Path(workspace)
    params = json.loads(args_json) if args_json else {}
    if action == "status":
        return json.dumps(state_mod["load_state"](ws), indent=2)
    if action == "init":
        return json.dumps(
            state_mod["init_workspace"](
                ws,
                source_path=Path(params["source"]) if params.get("source") else None,
                go_target=Path(params["go_target"]) if params.get("go_target") else None,
                rust_target=Path(params["rust_target"]) if params.get("rust_target") else None,
                active_target=params.get("active_target"),
            ),
            indent=2,
        )
    if action == "check-plan-gate":
        return json.dumps(state_mod["check_plan_gate"](ws, target=params.get("target")), indent=2)
    if action == "approve-plan":
        return json.dumps(state_mod["approve_plan"](ws, target=params["target"], package_decisions=params.get("decisions")), indent=2)
    if action == "check-drift":
        return json.dumps(state_mod["check_source_drift"](ws), indent=2)
    if action == "resume":
        return json.dumps(state_mod["resume_from_crash"](ws, target=params.get("target")), indent=2)
    raise ValueError(f"Unsupported state action: {action}")


def laravel_migrate_framework_intel(target: str, kind: str, output: str | None = None, workspace: str | None = None) -> str:
    """Discover target Laravel Go/Rust framework version, AGENTS.md, skills, and commands."""
    fn = _load_engine_fn("engine/framework-intelligence/discover.py", "discover_framework_intelligence")
    return json.dumps(
        fn(Path(target), kind, Path(output) if output else None, workspace=Path(workspace) if workspace else None),
        indent=2,
    )


def laravel_migrate_plan(
    audit_dir: str,
    framework_intel: str,
    contracts_dir: str,
    target: str,
    output: str,
    target_path: str | None = None,
    check_versions: bool = False,
    discover_packages: bool = False,
) -> str:
    """Generate dependency-ordered migration plan and capability discovery evidence."""
    fn = _load_engine_fn("engine/migration-planner/planner.py", "generate_migration_plan")
    res = fn(
        Path(audit_dir),
        Path(framework_intel),
        Path(contracts_dir),
        target,
        Path(output),
        Path(target_path) if target_path else None,
        check_versions=check_versions,
        discover_packages=discover_packages,
    )
    return json.dumps({"features": len(res.get("features", [])), "framework_version": res.get("framework_version"), "decisions_required_packages": res.get("decisions_required_packages", [])}, indent=2)


def laravel_migrate_scaffold(audit_dir: str, target: str, kind: str, allow_overwrite: bool = False) -> str:
    """Stage or emit schema-faithful CRUD handlers, models, auth middleware, and routes from audit."""
    fn = _load_engine_fn("engine/target-adapters/scaffold_target.py", "generate_from_audit")
    return json.dumps(fn(Path(audit_dir), Path(target), kind, allow_overwrite=allow_overwrite), indent=2)


def laravel_migrate_verify_target(target: str, kind: str, workspace: str | None = None) -> str:
    """Run native quality gates, security scan, and PHP-independence check on target project."""
    run_gates = _load_engine_fn("engine/target-adapters/adapter.py", "run_native_quality_gates")
    php_ind = _load_engine_fn("engine/target-adapters/adapter.py", "check_php_independence")
    sec_scan = _load_engine_fn("engine/target-adapters/security_scan.py", "scan_target_security")
    t_path = Path(target)
    ws_path = Path(workspace) if workspace else None
    return json.dumps(
        {
            "native_gates": run_gates(t_path, kind, workspace=ws_path),
            "security_scan": sec_scan(t_path, kind),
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
                "description": "Manage persistent .laravel-migrate state, plan approvals, drift, and crash recovery.",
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
                    },
                    "required": ["audit_dir", "framework_intel", "contracts_dir", "target", "output"],
                },
            },
            laravel_migrate_plan,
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
            "laravel_migrate_verify_target",
            {
                "description": "Run native quality gates, security scan, and PHP-independence checks on target project.",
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
