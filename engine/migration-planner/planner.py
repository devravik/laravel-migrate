#!/usr/bin/env python3
"""M4/M5 Framework-Native Migration Planner & Package Compatibility Analyzer."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

ENGINE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE_DIR / "source-analysis"))
from package_advisor import (  # noqa: E402
    _load_target_toolchains,
    assess_packages,
    compute_discovery_diff,
    render_package_report_markdown,
)


def analyze_package_compatibility(
    packages_json: dict[str, Any],
    precomputed: dict[str, Any] | None = None,
    *,
    source_dir: Path | None = None,
    check_versions: bool = False,
    discover: bool = False,
    candidate_specs: dict[str, Any] | None = None,
    target_toolchains: dict[str, str | None] | None = None,
) -> list[dict[str, Any]]:
    """Classify PHP Composer packages via capability extraction and deterministic verification."""
    report = (
        precomputed
        if precomputed is not None
        else assess_packages(
            packages_json,
            source_dir=source_dir,
            check_versions=check_versions,
            discover=discover,
            candidate_specs=candidate_specs,
            target_toolchains=target_toolchains,
        )
    )
    assessments: list[dict[str, Any]] = []
    for item in report.get("packages", []):
        if item.get("section") == "require_dev" and not item.get("requires_developer_decision"):
            continue
        assessments.append(
            {
                "package": item["package"],
                "constraint": item.get("constraint", ""),
                "classification": item["classification"],
                "requires_developer_decision": bool(item.get("requires_developer_decision", False)),
                "note": item.get("summary", ""),
                "detected_functionality": item.get("detected_functionality", []),
                "required_capabilities": item.get("required_capabilities", []),
                "capability_search_queries": item.get("capability_search_queries", {}),
                "recommended_approach": item.get("recommended_approach", {}),
                "alternative_approaches": item.get("alternative_approaches", []),
                "evaluation_hierarchy": item.get("evaluation_hierarchy", []),
                "go_alternatives": item.get("go_alternatives", []),
                "rust_alternatives": item.get("rust_alternatives", []),
                "fallback_strategies": item.get("fallback_strategies", []),
                "compatibility_checks": item.get("compatibility_checks", []),
                "developer_decisions": item.get("developer_decisions", []),
                "known_limitations": item.get("known_limitations", []),
                "verification_status": item.get("verification_status", "unverified"),
                "confidence": item.get("confidence", "low"),
                "discovery_timestamp": item.get("discovery_timestamp"),
                "unresolved_questions": item.get("unresolved_questions", []),
            }
        )
    return assessments


def _slug_from_uri(uri: str) -> str:
    clean = uri.strip("/").split("?")[0]
    if not clean:
        return "root"
    parts = [p for p in clean.split("/") if p and not p.startswith("{")]
    while len(parts) > 1 and parts[0].lower() in ("api", "v1", "v2", "v3", "admin", "internal"):
        parts = parts[1:]
    return re.sub(r"[^a-z0-9_]+", "_", (parts[0] if parts else "root").lower()).strip("_") or "root"


def _match_files(files: list[str], token: str) -> list[str]:
    singular = token.rstrip("s")
    if len(token) < 3:
        return []
    pats = [re.compile(rf"(?:^|[/_\-.]){re.escape(token)}(?:s)?(?:[/_\-.]|$)", re.IGNORECASE)]
    if singular and singular != token and len(singular) >= 3:
        pats.append(re.compile(rf"(?:^|[/_\-.]){re.escape(singular)}(?:s)?(?:[/_\-.]|$)", re.IGNORECASE))
    matched: list[str] = []
    for f in files:
        fl = f.lower()
        if any(p.search(fl) for p in pats):
            matched.append(f)
    return matched


def build_feature_plan_entry(
    feature: str,
    target_kind: str,
    framework_version: str,
    source_files: list[str],
    native_skills: list[str],
    contract_ids: list[str],
    target_files: list[str],
    priority: int,
    *,
    depends_on: list[str] | None = None,
    required_database_objects: list[str] | None = None,
    required_state_boundaries: list[str] | None = None,
    required_framework_capabilities: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "feature": feature,
        "priority": priority,
        "depends_on": sorted(set(depends_on or [])),
        "required_contracts": sorted(set(contract_ids)),
        "required_database_objects": sorted(set(required_database_objects or [])),
        "required_state_boundaries": sorted(set(required_state_boundaries or [])),
        "required_framework_capabilities": sorted(set(required_framework_capabilities or [])),
        "source": {"files": sorted(set(source_files))},
        "target_layout_hints": target_files,
        "behaviour_contracts": contract_ids,
        "required_checks": [
            "response_parity",
            "validation_parity",
            "authorization_parity",
            "database_delta_parity",
            "transaction_parity",
            "event_parity",
        ],
        "target": {
            "framework": f"laravel-{target_kind}",
            "framework_version": framework_version,
        },
        "native_guidance": {"skills": native_skills},
        "implementation": {
            "status": "planned",
            "design_review": "pending",
            "tests": "pending",
        },
        "implementation_status": "planned",
        "verification_status": "unverified",
    }


def validate_feature_dependency_graph(features: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate depends_on references for missing targets and transitive cycles."""
    names = {str(f.get("feature") or "") for f in features if f.get("feature")}
    adj: dict[str, list[str]] = {}
    missing_refs: list[dict[str, str]] = []
    for f in features:
        fn = str(f.get("feature") or "")
        if not fn:
            continue
        deps = [str(d) for d in (f.get("depends_on") or []) if str(d)]
        adj[fn] = deps
        for d in deps:
            if d not in names:
                missing_refs.append({"feature": fn, "missing_dependency": d})

    cycles: list[list[str]] = []
    state_map: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done

    def _dfs_dep(node: str, stack: list[str]) -> None:
        state_map[node] = 1
        stack.append(node)
        for nxt in adj.get(node, []):
            if nxt not in adj:
                continue
            st = state_map.get(nxt, 0)
            if st == 1:
                idx = stack.index(nxt)
                cycles.append([*stack[idx:], nxt])
            elif st == 0:
                _dfs_dep(nxt, stack)
        stack.pop()
        state_map[node] = 2

    for fn in sorted(adj):
        if state_map.get(fn, 0) == 0:
            _dfs_dep(fn, [])

    return {
        "valid": len(missing_refs) == 0 and len(cycles) == 0,
        "missing_dependencies": missing_refs,
        "cycles": cycles,
    }


def _skills_for_feature_areas(skills_index: dict[str, Any], areas: list[str], fallback: list[str]) -> list[str]:
    area_map = skills_index.get("area_mapping") or {}
    chosen: list[str] = []
    for area in areas:
        for s in area_map.get(area) or []:
            if s not in chosen:
                chosen.append(s)
    return chosen or fallback


def generate_migration_plan(
    audit_dir: Path,
    framework_intel_dir: Path,
    contracts_dir: Path,
    target_kind: str,
    output_dir: Path,
    target_path: Path | None = None,
    *,
    source_dir: Path | None = None,
    check_versions: bool = False,
    discover_packages: bool = False,
    candidate_specs: dict[str, Any] | None = None,
    version_fetcher: Any = None,
    http_get: Any = None,
    http_post: Any = None,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Generate dependency-ordered Go, Rust, or custom-profile native migration plan with planning-time package discovery."""
    if str(ENGINE_DIR / "target-adapters") not in sys.path:
        sys.path.insert(0, str(ENGINE_DIR / "target-adapters"))
    from target_registry import is_supported_target  # noqa: E402

    if not is_supported_target(target_kind, workspace=workspace):
        raise ValueError(f"Unsupported target kind: {target_kind}")

    inventory = json.loads((audit_dir / "inventory.json").read_text(encoding="utf-8"))
    packages = json.loads((audit_dir / "packages.json").read_text(encoding="utf-8"))
    database = json.loads((audit_dir / "database.json").read_text(encoding="utf-8"))

    version_info: dict[str, Any] = {}
    skills_index: dict[str, Any] = {"skills": [], "area_mapping": {}}
    if (framework_intel_dir / "version.json").is_file():
        version_info = json.loads((framework_intel_dir / "version.json").read_text(encoding="utf-8"))
    if (framework_intel_dir / "skills-index.json").is_file():
        skills_index = json.loads((framework_intel_dir / "skills-index.json").read_text(encoding="utf-8"))

    discovered_skill_names = [s["name"] for s in skills_index.get("skills", [])]
    fw_pkgs = version_info.get("framework_packages") or []
    fw_version = (
        str(fw_pkgs[0].get("version") or fw_pkgs[0].get("spec"))
        if fw_pkgs
        else "uninitialized-or-unknown"
    )

    contracts: list[dict[str, Any]] = []
    if contracts_dir.is_dir():
        for p in sorted(contracts_dir.glob("*.json")):
            if p.name != "index.json":
                contracts.append(json.loads(p.read_text(encoding="utf-8")))

    feature_names: set[str] = set()
    for route in inventory.get("routes", []):
        feature_names.add(_slug_from_uri(str(route.get("uri", "/"))))
    if not feature_names:
        for ctrl in inventory.get("controllers", []):
            name = Path(ctrl).stem.replace("Controller", "").lower()
            if name:
                feature_names.add(name)
    if not feature_names:
        feature_names.add("core")

    def _priority(feat: str) -> tuple[int, str]:
        if feat in ("root", "health", "auth", "login", "register", "users"):
            return (1, feat)
        return (2, feat)

    ordered_features = sorted(feature_names, key=_priority)
    all_source_files = (
        inventory.get("controllers", [])
        + inventory.get("requests", [])
        + inventory.get("resources", [])
        + inventory.get("middleware", [])
        + inventory.get("models", [])
        + inventory.get("policies", [])
        + inventory.get("services", [])
        + inventory.get("actions", [])
        + inventory.get("jobs", [])
        + inventory.get("events", [])
        + inventory.get("listeners", [])
        + inventory.get("observers", [])
        + inventory.get("rules", [])
        + inventory.get("exceptions", [])
        + inventory.get("seeders", [])
        + inventory.get("factories", [])
        + inventory.get("mail", [])
        + inventory.get("notifications", [])
        + inventory.get("commands", [])
        + inventory.get("modular_files", [])
    )

    entries: list[dict[str, Any]] = []
    entries_by_feature: dict[str, dict[str, Any]] = {}

    ordered_migs = list(database.get("migrations") or [])
    schema_dumps = list(database.get("schema_dumps") or [])
    migration_ids = [
        str(m.get("migration_id") or Path(m.get("file", "")).stem)
        for m in (database.get("migration_history") or [])
    ] or [Path(m).stem for m in ordered_migs]

    if ordered_migs or schema_dumps:
        mig_targets = (
            ["database/migrations/<timestamp>_<name>.go", "database/migrations/migrations.go"]
            if target_kind == "go"
            else ["database/migrations/<timestamp>_<name>.rs", "src/app.rs"]
        )
        db_mig_entry = build_feature_plan_entry(
            feature="database_migrations",
            target_kind=target_kind,
            framework_version=fw_version,
            source_files=ordered_migs + schema_dumps,
            native_skills=[s for s in ("database-and-models",) if s in discovered_skill_names] or discovered_skill_names,
            contract_ids=["database.migrations.history.v1"],
            target_files=mig_targets,
            priority=1,
            depends_on=[],
            required_database_objects=list(database.get("created_tables") or []),
            required_state_boundaries=["state.database_records"],
            required_framework_capabilities=["migrations"],
        )
        db_mig_entry["required_checks"] = [
            "migration_history_parity",
            "fresh_db_schema_parity",
            "existing_db_continuity",
            "database_delta_parity",
        ]
        db_mig_entry["ordered_migration_ids"] = migration_ids
        entries.append(db_mig_entry)
        entries_by_feature["database_migrations"] = db_mig_entry

    state_boundaries = list(inventory.get("state_compatibility") or [])
    rp = inventory.get("roles_permissions") or {}
    tenancy_db = inventory.get("tenancy_and_databases") or {}
    mt = tenancy_db.get("multi_tenancy") or {}
    has_db_migrations = bool(ordered_migs or schema_dumps)
    has_roles_perms = bool(inventory.get("policies") or rp.get("gates") or rp.get("role_permission_files") or rp.get("route_authorization_middleware"))
    has_tenancy = bool(mt.get("detected"))

    start_prio = len(entries) + 1
    for idx, feat in enumerate(ordered_features, start=start_prio):
        matched_src = _match_files(all_source_files, feat)
        for route in inventory.get("routes", []):
            if _slug_from_uri(str(route.get("uri", "/"))) == feat and route.get("file"):
                matched_src.append(str(route["file"]))

        feat_contracts = [
            str(c["contract_id"])
            for c in contracts
            if c.get("feature") == feat
        ] or [f"{feat}.baseline.v1"]

        if target_kind == "go":
            target_files = [
                f"handlers/{feat}/",
                f"models/{feat.rstrip('s') or feat}.go",
                f"tests/feature/{feat}_test.go",
            ]
        elif target_kind == "rust":
            target_files = [
                f"src/http/handlers/{feat}.rs",
                f"src/models/{feat.rstrip('s') or feat}.rs",
                f"tests/{feat}_test.rs",
            ]
        else:
            target_files = [f"{feat}/"]

        feat_deps: list[str] = []
        if has_db_migrations:
            feat_deps.append("database_migrations")
        if feat not in ("root", "health") and has_tenancy:
            feat_deps.append("multi_tenancy")
        if feat not in ("root", "health", "auth", "login", "register") and has_roles_perms:
            feat_deps.append("roles_permissions")

        feat_skills = _skills_for_feature_areas(
            skills_index,
            ["application_structure", "database_and_models", "validation", "auth", "testing"],
            discovered_skill_names,
        )
        entry = build_feature_plan_entry(
            feature=feat,
            target_kind=target_kind,
            framework_version=fw_version,
            source_files=matched_src,
            native_skills=feat_skills,
            contract_ids=feat_contracts,
            target_files=target_files,
            priority=idx,
            depends_on=feat_deps,
            required_state_boundaries=[b["boundary_id"] for b in state_boundaries if b.get("boundary_id")] if feat not in ("root", "health") else [],
        )
        matched_tests = [
            tc["name"]
            for tc in ((inventory.get("tests") or {}).get("cases") or [])
            if feat.rstrip("s") in str(tc.get("file", "")).lower()
            or feat.rstrip("s") in str(tc.get("name", "")).lower()
        ]
        if matched_tests:
            entry["source_test_cases"] = matched_tests
        entries.append(entry)
        entries_by_feature[feat] = entry

    # Add or enrich cross-cutting & non-HTTP subsystems
    rp = inventory.get("roles_permissions") or {}
    wh = inventory.get("webhooks") or {}
    subsystem_specs: list[tuple[str, list[str], list[str], list[str]]] = []

    if inventory.get("policies") or rp.get("gates") or rp.get("role_permission_files") or rp.get("route_authorization_middleware"):
        src_files = list(inventory.get("policies", [])) + list(rp.get("role_permission_files", [])) + [
            g["file"] for g in rp.get("gates", []) if g.get("file")
        ]
        t_files = (
            ["models/", "policies/", "tests/feature/auth_test.go"]
            if target_kind == "go"
            else ["src/models/", "src/http/middleware/", "tests/auth_test.rs"]
        )
        subsystem_specs.append(("roles_permissions", src_files, ["auth-and-authorization", "database-and-models"], t_files))

    if inventory.get("commands"):
        t_files = (
            ["commands/", "bootstrap/app.go"]
            if target_kind == "go"
            else ["src/console/", "src/app.rs"]
        )
        subsystem_specs.append(("console", list(inventory.get("commands", [])), [f"writing-laravel-{target_kind}-apps", f"testing-laravel-{target_kind}-apps"], t_files))

    if inventory.get("schedules"):
        src_files = sorted({str(s.get("file", "")) for s in inventory.get("schedules", []) if s.get("file")})
        t_files = (
            ["commands/", "bootstrap/app.go", "deployment/scheduler/cron"]
            if target_kind == "go"
            else ["src/console/", "src/app.rs", "deployment/scheduler/cron"]
        )
        subsystem_specs.append(("scheduler", src_files, ["queues-and-workflows"], t_files))

    if inventory.get("mail") or inventory.get("notifications"):
        src_files = list(inventory.get("mail", [])) + list(inventory.get("notifications", []))
        t_files = (
            ["jobs/", "events/", "tests/feature/notifications_test.go"]
            if target_kind == "go"
            else ["src/events/", "src/listeners/", "tests/notifications_test.rs"]
        )
        subsystem_specs.append(("notifications_mail", src_files, ["queues-and-workflows"], t_files))

    if wh.get("inbound_routes") or wh.get("signature_verification_files") or wh.get("outbound_dispatcher_files"):
        src_files = (
            list(wh.get("signature_verification_files", []))
            + list(wh.get("outbound_dispatcher_files", []))
            + [str(r.get("file", "")) for r in wh.get("inbound_routes", []) if r.get("file")]
        )
        t_files = (
            ["handlers/webhooks/", "jobs/"]
            if target_kind == "go"
            else ["src/http/handlers/webhooks.rs", "src/http/middleware/"]
        )
        subsystem_specs.append(("webhooks", src_files, ["validation-and-input", "queues-and-workflows"], t_files))

    if inventory.get("broadcast_channels"):
        t_files = ["routes/channels.go"] if target_kind == "go" else ["src/routes/channels.rs"]
        subsystem_specs.append(("broadcasting", ["routes/channels.php"], ["auth-and-authorization"], t_files))

    non_local_disks = [d for d in inventory.get("storage_disks", []) if d not in ("local",)]
    if non_local_disks:
        t_files = ["bootstrap/app.go", "deployment/production.env.example"] if target_kind == "go" else ["src/config/", "deployment/production.env.example"]
        subsystem_specs.append(("storage", ["config/filesystems.php"], [f"writing-laravel-{target_kind}-apps"], t_files))

    data_compat = inventory.get("data_compatibility") or {}
    if data_compat.get("warnings"):
        dc_src: list[str] = []
        dc_src.extend(f["model"] for f in (data_compat.get("encryption") or {}).get("encrypted_model_fields", []) if f.get("model"))
        dc_src.extend((data_compat.get("encryption") or {}).get("crypt_call_files", []))
        dc_src.extend((data_compat.get("auth_tokens") or {}).get("signed_url_files", []))
        dc_src.extend((data_compat.get("polymorphic") or {}).get("enforce_morph_map_files", []))
        dc_src.extend((data_compat.get("soft_deletes") or {}).get("models", []))
        t_files = (
            ["models/", "http/middleware/", "tests/feature/"]
            if target_kind == "go"
            else ["src/models/", "src/http/middleware/", "tests/"]
        )
        subsystem_specs.append(("data_compatibility", sorted(set(dc_src)), ["auth-and-authorization", "database-and-models"], t_files))

    fs = inventory.get("frontend_stack") or {}
    if fs.get("uses_livewire"):
        lw_src = list(fs.get("livewire_components") or []) + list(fs.get("livewire_blade_refs") or [])
        subsystem_specs.append(
            (
                "frontend_livewire",
                sorted(set(lw_src)),
                ["inertia-frontend", f"writing-laravel-{target_kind}-apps"],
                ["resources/js/pages/"] if target_kind == "go" else ["resources/js/pages/"],
            )
        )
    elif fs.get("uses_inertia"):
        subsystem_specs.append(
            (
                "frontend_inertia",
                list(fs.get("inertia_files") or []),
                ["inertia-frontend"],
                ["http/middleware/", "resources/js/pages/"] if target_kind == "go" else ["src/http/middleware/", "resources/js/pages/"],
            )
        )

    if inventory.get("views"):
        blade_src = [v for v in (inventory.get("views") or []) if isinstance(v, str)]
        if blade_src and not (fs.get("uses_livewire") or fs.get("uses_inertia")):
            subsystem_specs.append(
                (
                    "blade_views",
                    blade_src,
                    [f"writing-laravel-{target_kind}-apps", "inertia-frontend"],
                    ["resources/views/", "http/handlers/"] if target_kind == "go" else ["resources/views/", "src/http/handlers/"],
                )
            )

    if inventory.get("observers") or inventory.get("events") or inventory.get("listeners"):
        evt_src = list(inventory.get("observers", [])) + list(inventory.get("events", [])) + list(inventory.get("listeners", []))
        subsystem_specs.append(
            (
                "events_and_observers",
                evt_src,
                ["queues-and-workflows", "database-and-models"],
                ["events/", "listeners/"] if target_kind == "go" else ["src/events/", "src/listeners/"],
            )
        )

    if inventory.get("exceptions") or inventory.get("rules"):
        exc_src = list(inventory.get("exceptions", [])) + list(inventory.get("rules", []))
        subsystem_specs.append(
            (
                "exceptions_and_validation_rules",
                exc_src,
                ["validation-and-input", f"writing-laravel-{target_kind}-apps"],
                ["http/middleware/", "requests/"] if target_kind == "go" else ["src/http/middleware/", "src/requests/"],
            )
        )

    seeder_details = list(inventory.get("seeder_details") or [])
    reference_seeders = [s for s in seeder_details if s.get("kind") == "reference"]
    if reference_seeders:
        ref_files = [str(s["file"]) for s in reference_seeders if s.get("file")]
        t_files = (
            ["database/seeders/", "tests/feature/"]
            if target_kind == "go"
            else ["src/database/seeders/", "tests/"]
        )
        subsystem_specs.append(("reference_seeders", ref_files, ["database-and-models"], t_files))

    tenancy_db = inventory.get("tenancy_and_databases") or {}
    mt = tenancy_db.get("multi_tenancy") or {}
    if mt.get("detected"):
        mt_files = list(mt.get("tenancy_files") or [])
        t_files = (
            ["http/middleware/tenant.go", "models/", "tests/feature/tenancy_test.go"]
            if target_kind == "go"
            else ["src/http/middleware/tenant.rs", "src/models/", "tests/tenancy_test.rs"]
        )
        subsystem_specs.append(("multi_tenancy", sorted(set(mt_files)), ["auth-and-authorization", "database-and-models"], t_files))

    for sub_name, sub_files, skill_hints, sub_targets in subsystem_specs:
        filtered_skills = [s for s in skill_hints if s in discovered_skill_names] or discovered_skill_names
        sub_contracts = [str(c["contract_id"]) for c in contracts if c.get("feature") == sub_name] or [f"{sub_name}.baseline.v1"]
        sub_deps: list[str] = ["database_migrations"] if has_db_migrations else []
        sub_caps: list[str] = []
        if sub_name == "scheduler":
            sub_caps.append("schedule_run")
        if sub_name in ("notifications_mail", "webhooks"):
            sub_caps.append("queue_work")
        if sub_name in entries_by_feature:
            existing = entries_by_feature[sub_name]
            existing["source"]["files"] = sorted(set(existing["source"]["files"]) | set(sub_files))
            existing["native_guidance"]["skills"] = sorted(set(existing["native_guidance"]["skills"]) | set(filtered_skills))
        else:
            entry = build_feature_plan_entry(
                feature=sub_name,
                target_kind=target_kind,
                framework_version=fw_version,
                source_files=sub_files,
                native_skills=filtered_skills,
                contract_ids=sub_contracts,
                target_files=sub_targets,
                priority=len(entries) + 1,
                depends_on=sub_deps,
                required_framework_capabilities=sub_caps,
            )
            entries.append(entry)
            entries_by_feature[sub_name] = entry

    precomputed_pkg_path = audit_dir / "package-recommendations.json"
    precomputed_pkg = (
        json.loads(precomputed_pkg_path.read_text(encoding="utf-8"))
        if precomputed_pkg_path.is_file()
        else None
    )
    resolved_src = source_dir or (Path(inventory["source_path"]) if inventory.get("source_path") else None)
    toolchains = _load_target_toolchains(framework_intel_dir)
    if target_kind not in toolchains and version_info.get("toolchain_version"):
        toolchains[target_kind] = str(version_info["toolchain_version"])
    fresh_pkg_report = assess_packages(
        packages,
        source_dir=resolved_src if resolved_src and resolved_src.is_dir() else None,
        check_versions=bool(check_versions or discover_packages),
        version_fetcher=version_fetcher,
        discover=bool(discover_packages),
        candidate_specs=candidate_specs,
        http_get=http_get,
        http_post=http_post,
        target_toolchains=toolchains,
        primary_ecosystem=target_kind,
    )
    discovery_diff = compute_discovery_diff(precomputed_pkg, fresh_pkg_report["packages"])
    pkg_assessments = analyze_package_compatibility(packages, precomputed=fresh_pkg_report)
    decisions_required = [p["package"] for p in pkg_assessments if p.get("requires_developer_decision")]

    model_details = inventory.get("model_details") or {}
    serialization_contracts = {
        "api_resources": list(inventory.get("resource_details") or []),
        "model_rules": {
            m: {
                "hidden": meta.get("hidden", []),
                "visible": meta.get("visible", []),
                "appends": meta.get("appends", []),
                "with": meta.get("with", []),
                "key_strategy": meta.get("key_strategy", "auto_increment_int"),
            }
            for m, meta in sorted(model_details.items())
            if meta.get("hidden") or meta.get("visible") or meta.get("appends") or meta.get("with") or meta.get("key_strategy") != "auto_increment_int"
        },
    }

    ext_integrations = list(inventory.get("external_integrations") or [])
    # Detect explicit feature dependency cycles when dependencies form cycles
    adj: dict[str, list[str]] = {
        str(e["feature"]): [str(d) for d in (e.get("depends_on") or [])]
        for e in entries
    }
    cycles: list[list[str]] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs(node: str, stack: list[str]) -> None:
        visiting.add(node)
        stack.append(node)
        for nxt in adj.get(node, []):
            if nxt in visiting and nxt in stack:
                idx = stack.index(nxt)
                cycles.append(stack[idx:] + [nxt])
            elif nxt not in visited and nxt in adj:
                _dfs(nxt, stack)
        stack.pop()
        visiting.remove(node)
        visited.add(node)

    for fname in sorted(adj):
        if fname not in visited:
            _dfs(fname, [])

    cycle_resolutions = [
        {
            "cycle": cyc,
            "resolution_strategy": (
                f"Break cycle {' -> '.join(cyc)} by implementing shared schema/DTO models first, "
                "decoupling side-effect calls via domain events/queued jobs, and wiring bidirectional handlers last."
            ),
        }
        for cyc in cycles
    ]

    state_boundaries = list(inventory.get("state_compatibility") or [])
    state_approvals_required = [b["boundary_id"] for b in state_boundaries if b.get("approval_required")]
    if state_boundaries:
        sb_notes = [
            f"{b['boundary_id']} ({b['strategy_selected']}): {b['cutover_requirement']}"
            for b in state_boundaries
        ]
        sc_entry = build_feature_plan_entry(
            feature="state_compatibility",
            target_kind=target_kind,
            framework_version=fw_version,
            source_files=[b["source_location"] for b in state_boundaries if b.get("source_location")],
            native_skills=discovered_skill_names,
            contract_ids=[str(c.get("contract_id")) for c in contracts if c.get("contract_id")],
            target_files=[".laravel-migrate/verification/state-compatibility.json"],
            priority=2 if "database_migrations" in entries_by_feature else 1,
            depends_on=["database_migrations"] if "database_migrations" in entries_by_feature else [],
            required_state_boundaries=[b["boundary_id"] for b in state_boundaries],
            required_framework_capabilities=["state_boundaries"],
        )
        sc_entry["required_checks"] = sorted({*sc_entry["required_checks"], *sb_notes})
        sc_entry["state_boundaries"] = [b["boundary_id"] for b in state_boundaries]
        entries.append(sc_entry)
        entries_by_feature["state_compatibility"] = sc_entry

    dep_graph = validate_feature_dependency_graph(entries)
    if not dep_graph["valid"]:
        raise ValueError(f"Invalid feature dependency graph in plan: {dep_graph}")

    plan = {
        "schema_version": 1,
        "source_path": inventory.get("source_path"),
        "target_kind": target_kind,
        "target_path": str(target_path.resolve()) if target_path else None,
        "framework": f"laravel-{target_kind}",
        "framework_version": fw_version,
        "approval_required": True,
        "decisions_required_packages": decisions_required,
        "dependency_cycles": cycles,
        "dependency_cycle_resolutions": cycle_resolutions,
        "external_integrations": ext_integrations,
        "state_boundaries": state_boundaries,
        "state_approvals_required": state_approvals_required,
        "database_continuity": {
            "driver": (database.get("env_metadata") or {}).get("DB_CONNECTION", "unknown"),
            "tables_to_preserve": database.get("created_tables", []),
            "migration_count": len(migration_ids),
            "ordered_migration_ids": migration_ids,
            "reference_seeders": [s.get("file") for s in reference_seeders if s.get("file")],
        },
        "subsystems_summary": {
            "commands": len(inventory.get("commands", [])),
            "schedules": len(inventory.get("schedules", [])),
            "mail": len(inventory.get("mail", [])),
            "notifications": len(inventory.get("notifications", [])),
            "webhooks_inbound": len(wh.get("inbound_routes", [])),
            "policies": len(inventory.get("policies", [])),
            "gates": len(rp.get("gates", [])),
            "observers": len(inventory.get("observers", [])),
            "broadcast_channels": len(inventory.get("broadcast_channels", [])),
            "storage_disks": inventory.get("storage_disks", []),
        },
        "data_compatibility_warnings": list(data_compat.get("warnings") or []),
        "frontend_stack": fs,
        "rate_limiters": list(inventory.get("rate_limiters") or []),
        "raw_sql_hazards": list(inventory.get("raw_sql_and_db_objects") or []),
        "api_serialization_contracts": serialization_contracts,
        "tenancy_and_databases": tenancy_db,
        "source_test_cases_count": len(((inventory.get("tests") or {}).get("cases") or [])),
        "discovered_target_skills": discovered_skill_names,
        "package_discovery_timestamp": fresh_pkg_report["discovery_timestamp"],
        "package_discovery_evidence_path": "package-discovery-evidence.json",
        "package_discovery_diff": discovery_diff,
        "package_compatibility": pkg_assessments,
        "feature_dependency_graph": dep_graph,
        "features": entries,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    evidence_snapshot = {
        "schema_version": 2,
        "target_kind": target_kind,
        "framework_version": fw_version,
        "target_toolchain": toolchains.get(target_kind),
        "discovery_timestamp": fresh_pkg_report["discovery_timestamp"],
        "versions_checked_online": fresh_pkg_report["versions_checked_online"],
        "ecosystem_discovery_executed": fresh_pkg_report["ecosystem_discovery_executed"],
        "diff_vs_audit": discovery_diff,
        "packages": fresh_pkg_report["packages"],
    }
    (output_dir / "package-discovery-evidence.json").write_text(
        json.dumps(evidence_snapshot, indent=2) + "\n", encoding="utf-8"
    )
    (output_dir / "plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")

    md_lines = [
        f"# Migration Plan: {inventory.get('app_name', 'app')} -> Laravel {target_kind.capitalize()}",
        "",
        f"- **Source Path**: `{plan['source_path']}`",
        f"- **Target Path**: `{plan['target_path'] or 'TBD (sibling directory)'}`",
        f"- **Target Framework Version**: `{fw_version}`",
        f"- **Database Continuity Driver**: `{plan['database_continuity']['driver']}`",
        f"- **Discovered Target Skills**: {', '.join(f'`{s}`' for s in discovered_skill_names) or 'Run inspect-framework after target initialization'}",
        "",
        "## Feature Backlog (Dependency Order)",
        "",
    ]
    for entry in entries:
        md_lines.extend(
            [
                f"### {entry['priority']}. `{entry['feature']}`",
                f"- **Source files**: {', '.join(f'`{f}`' for f in entry['source']['files']) or 'None matched statically'}",
                f"- **Target layout**: {', '.join(f'`{f}`' for f in entry['target_layout_hints'])}",
                f"- **Contracts**: {', '.join(f'`{c}`' for c in entry['behaviour_contracts'])}",
                f"- **Status**: `{entry['implementation']['status']}`",
                "",
            ]
        )

    md_lines.extend(
        render_package_report_markdown(
            pkg_assessments,
            target_kind,
            discovery_timestamp=fresh_pkg_report.get("discovery_timestamp"),
            diff_vs_audit=discovery_diff,
        )
    )

    md_lines.extend(
        [
            "",
            "## Data-Format & Cryptographic Compatibility Safeguards",
            "",
        ]
    )
    if plan["data_compatibility_warnings"]:
        md_lines.extend(f"- {w}" for w in plan["data_compatibility_warnings"])
    else:
        md_lines.append("- Standard schema & auth format rules apply.")

    if plan.get("raw_sql_hazards") or plan.get("rate_limiters"):
        md_lines.extend(["", "## Rate Limiters & Raw SQL / DB Object Hazards", ""])
        for rl in plan.get("rate_limiters", []):
            md_lines.append(f"- RateLimiter `{rl['name']}` (`{rl['file']}`) -> port limit policy & headers.")
        for hz in plan.get("raw_sql_hazards", []):
            md_lines.append(f"- Raw SQL / DB objects in `{hz['file']}`: {', '.join(hz['patterns'])}")

    ser_c = plan.get("api_serialization_contracts") or {}
    if ser_c.get("api_resources") or ser_c.get("model_rules"):
        md_lines.extend(["", "## API Resource & Model Serialization Rules", ""])
        for res in ser_c.get("api_resources", []):
            md_lines.append(f"- Resource `{res['file']}` ({res['kind']}): keys={res['wire_keys']} whenLoaded={res['when_loaded']}")
        for m, mrule in ser_c.get("model_rules", {}).items():
            md_lines.append(
                f"- Model `{m}`: key_strategy=`{mrule['key_strategy']}`, hidden={mrule['hidden']}, appends={mrule['appends']}, with={mrule['with']}"
            )

    db_conns = (tenancy_db.get("database_connections") or {})
    if mt.get("detected") or len(db_conns.get("configured_connections") or []) > 1 or db_conns.get("read_write_split_detected"):
        md_lines.extend(["", "## Multi-Tenancy & Multi-DB Connections", ""])
        md_lines.append(
            f"- Configured connections: {', '.join(f'`{c}`' for c in (db_conns.get('configured_connections') or [])) or 'default'} (read/write split: `{db_conns.get('read_write_split_detected', False)}`)"
        )
        if mt.get("detected"):
            md_lines.append(
                f"- Multi-tenancy active (packages={mt.get('packages', [])}, tables={mt.get('tenant_scoped_tables', [])}) -> enforce tenant scoping on all tenant queries."
            )

    if state_boundaries:
        md_lines.extend(
            [
                "",
                "## State Compatibility & Cutover Boundaries (Enforced)",
                "",
                "| Boundary | Strategy | Approval Required | Rollback Implication | Cutover Requirement |",
                "| :--- | :--- | :---: | :--- | :--- |",
            ]
        )
        for b in state_boundaries:
            md_lines.append(
                f"| `{b['boundary_id']}` | `{b['strategy_selected']}` | `{'YES' if b.get('approval_required') else 'no'}` "
                f"| {b['rollback_implication']} | {b['cutover_requirement']} |"
            )

    md_lines.extend(
        [
            "",
            "## Pre-Implementation Approval Gate",
            "",
            "1. Developer reviews every feature, migration timeline, and package strategy above.",
            "2. Confirm package choices and run `state_manager.py approve-plan` before writing target code.",
            "3. Any new package, feature, schema change, or architectural deviation discovered during implementation must be surfaced and confirmed via `state_manager.py propose-scope-change` before proceeding.",
        ]
    )

    (output_dir / "migration-plan.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return plan


def orchestrate_dependency_verified_features(
    workspace: Path,
    verifier_fn: Any,
    *,
    target_kind: str | None = None,
) -> dict[str, Any]:
    """M50: Execute feature migration verification in topological dependency waves, blocking downstream dependents on upstream failures."""
    sys.path.insert(0, str(ENGINE_DIR / "checkpoint-manager"))
    import state_manager as state_mod  # noqa: E402

    ws = workspace.resolve()
    state = state_mod.load_state(ws)
    target = target_kind or str(state.get("active_target") or "go")
    plan_p = ws / ".laravel-migrate" / "plans" / target / "plan.json"
    if not plan_p.is_file():
        raise FileNotFoundError(f"Migration plan not found: {plan_p}")
    plan = json.loads(plan_p.read_text(encoding="utf-8"))
    features = [f for f in (plan.get("features") or []) if f.get("feature")]

    graph = validate_feature_dependency_graph(features)
    if not graph["valid"]:
        return {
            "status": "blocked",
            "reason": "invalid feature dependency graph",
            "dependency_graph": graph,
            "execution_order": [],
            "waves": [],
            "results": {},
            "blocked_features": [str(f["feature"]) for f in features],
            "failed_features": [],
        }

    by_name = {str(f["feature"]): f for f in features}
    remaining = set(by_name.keys())
    resolved: set[str] = set()
    waves: list[list[str]] = []
    while remaining:
        wave = sorted(
            fn
            for fn in remaining
            if all(str(d) in resolved for d in (by_name[fn].get("depends_on") or []))
        )
        if not wave:
            break
        waves.append(wave)
        resolved.update(wave)
        remaining.difference_update(wave)

    execution_order: list[str] = []
    results: dict[str, dict[str, Any]] = {}
    blocked_features: list[str] = []
    failed_features: list[str] = []

    for wave in waves:
        for fn in wave:
            entry = by_name[fn]
            deps = [str(d) for d in (entry.get("depends_on") or []) if str(d)]
            bad_deps = [d for d in deps if (results.get(d) or {}).get("status") != "verified"]
            if bad_deps:
                reason = f"Blocked by unverified upstream dependencies: {', '.join(bad_deps)}"
                state_mod.update_feature(ws, fn, "blocked", target=target, notes=reason)
                results[fn] = {"feature": fn, "status": "blocked", "blocked_by": bad_deps, "executed": False}
                blocked_features.append(fn)
                continue

            state_mod.begin_feature_checkpoint(ws, fn, "orchestrate_verify", target=target)
            res = verifier_fn(entry)
            status_val = str((res or {}).get("status") or ("verified" if (res or {}).get("passed") else "failed"))
            if status_val not in ("verified", "implemented", "partially_verified", "unverified", "failed", "blocked"):
                status_val = "failed"
            notes = str((res or {}).get("notes") or f"Orchestrated result: {status_val}")
            state_mod.complete_feature_checkpoint(ws, fn, "orchestrate_verify", status=status_val, notes=notes, target=target)
            results[fn] = {"feature": fn, "status": status_val, "executed": True, **(res or {})}
            execution_order.append(fn)
            if status_val != "verified":
                failed_features.append(fn)

    overall = (
        "verified"
        if not failed_features and not blocked_features and len(results) == len(features)
        else ("failed" if failed_features else "blocked")
    )
    return {
        "status": overall,
        "target": target,
        "dependency_graph": graph,
        "waves": waves,
        "execution_order": execution_order,
        "results": results,
        "blocked_features": blocked_features,
        "failed_features": failed_features,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate framework-native Go/Rust migration plan.")
    parser.add_argument("--audit-dir", required=True)
    parser.add_argument("--framework-intel", required=True)
    parser.add_argument("--contracts-dir", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--workspace")
    parser.add_argument("--target-path")
    parser.add_argument("--source", help="Optional PHP source root override for fresh planning-time package usage scan.")
    parser.add_argument("--check-versions", action="store_true", help="Verify candidates online against registries, GitHub, OSV.dev, and ClearlyDefined.")
    parser.add_argument("--discover", action="store_true", help="Run live capability-based Go/Rust package discovery at planning time.")
    parser.add_argument("--candidates", help="Optional JSON file mapping PHP packages to LLM-evaluated Go/Rust candidates for verification.")
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)

    cand_specs = json.loads(Path(args.candidates).read_text(encoding="utf-8")) if args.candidates else None
    plan = generate_migration_plan(
        Path(args.audit_dir),
        Path(args.framework_intel),
        Path(args.contracts_dir),
        args.target,
        Path(args.output),
        Path(args.target_path) if args.target_path else None,
        source_dir=Path(args.source) if args.source else None,
        check_versions=bool(args.check_versions),
        discover_packages=bool(args.discover),
        candidate_specs=cand_specs,
        workspace=Path(args.workspace) if args.workspace else None,
    )
    print(json.dumps({"features": len(plan["features"]), "framework_version": plan["framework_version"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
