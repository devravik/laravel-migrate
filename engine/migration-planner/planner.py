#!/usr/bin/env python3
"""Framework-Native Migration Planner, Package Compatibility Analyzer & Wave Orchestrator."""

from __future__ import annotations

import argparse
import heapq
import json
import os
import re
import shlex
import subprocess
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


AREA_SKILL_FALLBACKS: dict[str, tuple[str, ...]] = {
    "application_structure": ("writing-laravel-go-apps", "writing-laravel-rust-apps"),
    "database_and_models": ("database-and-models",),
    "validation": ("validation-and-input",),
    "auth": ("auth-and-authorization",),
    "queues_and_workflows": ("queues-and-workflows",),
    "testing": ("testing-laravel-go-apps", "testing-laravel-rust-apps"),
    "frontend": ("inertia-frontend",),
    "console": ("console-and-commands", "console-commands", "artisan-commands"),
    "scheduler": ("scheduling", "scheduler", "queues-and-workflows"),
    "mail": ("mail-and-notifications", "mail", "notifications", "queues-and-workflows"),
    "storage": ("files-and-storage", "storage", "filesystems"),
    "broadcasting": ("broadcasting", "websockets", "queues-and-workflows"),
    "cache": ("cache-and-redis", "cache", "caching"),
    "routing": ("routing", "http-routing"),
}

_IRREGULAR_SINGULARS: dict[str, str] = {
    "people": "person",
    "men": "man",
    "women": "woman",
    "children": "child",
    "statuses": "status",
    "aliases": "alias",
    "buses": "bus",
    "news": "news",
    "data": "data",
    "metadata": "metadata",
    "media": "media",
    "auth": "auth",
    "root": "root",
    "health": "health",
}

_TIER_ORDER_FOUNDATION = {
    "multi_tenancy",
    "roles_permissions",
    "reference_seeders",
    "data_compatibility",
    "exceptions_and_validation_rules",
}
_TIER_ORDER_CORE_HTTP = {"root", "health", "auth", "login", "register", "users"}
_TIER_ORDER_SUBSYSTEM = {
    "blade_views",
    "frontend_livewire",
    "frontend_inertia",
    "events_and_observers",
    "notifications_mail",
    "webhooks",
    "broadcasting",
    "storage",
    "console",
    "scheduler",
}


def _singularize(word: str) -> str:
    """Convert plural English/Laravel resource slugs into singular identifiers."""
    w = word.strip().lower()
    if not w or len(w) <= 2:
        return w
    if w in _IRREGULAR_SINGULARS:
        return _IRREGULAR_SINGULARS[w]
    if w.endswith("ies") and len(w) > 3 and w[-4] not in "aeiou":
        return w[:-3] + "y"
    if w.endswith(("ches", "shes", "xes", "zes", "sses")) and len(w) > 4:
        return w[:-2]
    if w.endswith("ves") and len(w) > 3:
        return w[:-3] + "f"
    if w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) > 1:
        return w[:-1]
    return w


def _pluralize(word: str) -> str:
    """Convert a singular token into a plural table-name guess."""
    w = word.strip().lower()
    if not w:
        return w
    if w.endswith("y") and len(w) > 1 and w[-2] not in "aeiou":
        return w[:-1] + "ies"
    if w.endswith(("s", "x", "z", "ch", "sh")):
        return w + "es"
    return w + "s"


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
                "source_evidence": item.get("source_evidence", {}),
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
    while len(parts) > 1 and parts[0].lower() in ("api", "v1", "v2", "v3", "v4", "admin", "internal"):
        parts = parts[1:]
    if len(parts) >= 2:
        # Cluster nested resources such as /orders/{order}/items under orders_items when leaf is distinct
        base = parts[0].lower()
        leaf = parts[-1].lower()
        if leaf and leaf != base and leaf not in ("index", "store", "show", "update", "destroy", "edit", "create", "restore"):
            return re.sub(r"[^a-z0-9_]+", "_", base).strip("_") or "root"
    return re.sub(r"[^a-z0-9_]+", "_", (parts[0] if parts else "root").lower()).strip("_") or "root"


def _match_files(files: list[str], token: str) -> list[str]:
    singular = _singularize(token)
    if len(token) < 3:
        return []
    words = [token]
    if singular and singular != token and len(singular) >= 3:
        words.append(singular)
    ci_pats = [
        re.compile(rf"(?:^|[/_\-.]){re.escape(w)}(?:s|es)?(?:[/_\-.]|$)", re.IGNORECASE)
        for w in words
    ]
    camel_pats = [
        re.compile(rf"(?:^|[/_\-.]|[a-z]){re.escape(w[:1].upper() + w[1:])}(?:s|es)?(?=[A-Z0-9/_.\-]|$)")
        for w in words
    ]
    matched: list[str] = []
    for f in files:
        fl = f.lower()
        if any(p.search(fl) for p in ci_pats) or any(p.search(f) for p in camel_pats):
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
    framework_name: str | None = None,
    native_guidance_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    guidance: dict[str, Any] = {"skills": list(native_skills)}
    if native_guidance_extra:
        guidance.update(native_guidance_extra)
    target_list = list(target_files)
    return {
        "feature": feature,
        "priority": priority,
        "depends_on": sorted(set(depends_on or [])),
        "required_contracts": sorted(set(contract_ids)),
        "required_database_objects": sorted(set(required_database_objects or [])),
        "required_state_boundaries": sorted(set(required_state_boundaries or [])),
        "required_framework_capabilities": sorted(set(required_framework_capabilities or [])),
        "source": {"files": sorted(set(source_files))},
        "target_artifacts": target_list,
        "target_layout_hints": target_list,
        "behaviour_contracts": list(contract_ids),
        "required_checks": [
            "response_parity",
            "validation_parity",
            "authorization_parity",
            "database_delta_parity",
            "transaction_parity",
            "event_parity",
        ],
        "target": {
            "framework": framework_name or f"laravel-{target_kind}",
            "framework_version": framework_version,
        },
        "native_guidance": guidance,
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
    seen_cycle_keys: set[tuple[str, ...]] = set()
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
                cyc = [*stack[idx:], nxt]
                core = cyc[:-1]
                if core:
                    min_i = min(range(len(core)), key=lambda i: core[i])
                    canon = tuple(core[min_i:] + core[:min_i])
                    if canon not in seen_cycle_keys:
                        seen_cycle_keys.add(canon)
                        cycles.append(cyc)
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


def _load_json_if_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _extract_agents_highlights(agents_text: str) -> list[str]:
    """Extract concise headings and directive highlights from agents-instructions.md."""
    highlights: list[str] = []
    in_fence = False
    for raw_line in agents_text.splitlines():
        line = raw_line.strip()
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not line:
            continue
        if line.startswith("#"):
            title = re.sub(r"^#+\s*", "", line).strip()
            if title and title not in highlights:
                highlights.append(title)
        elif line.startswith(("- ", "* ")) and len(line) > 4:
            bullet = line[2:].strip()
            if bullet not in highlights:
                highlights.append(bullet[:160])
        if len(highlights) >= 12:
            break
    return highlights


def _load_framework_intelligence(
    framework_intel_dir: Path,
    target_kind: str,
    profile: dict[str, Any],
) -> dict[str, Any]:
    version_info = _load_json_if_file(framework_intel_dir / "version.json")
    skills_index = _load_json_if_file(framework_intel_dir / "skills-index.json")
    api_caps = _load_json_if_file(framework_intel_dir / "api-capabilities.json")
    doc_index = _load_json_if_file(framework_intel_dir / "documentation-index.json")
    agents_path = framework_intel_dir / "agents-instructions.md"
    agents_text = agents_path.read_text(encoding="utf-8", errors="replace") if agents_path.is_file() else ""

    skills_list = [s for s in (skills_index.get("skills") or []) if isinstance(s, dict) and s.get("name")]
    skills_by_name = {str(s["name"]): s for s in skills_list}
    discovered_skill_names = [str(s["name"]) for s in skills_list]
    if not discovered_skill_names and api_caps.get("skills_discovered"):
        discovered_skill_names = [str(s) for s in api_caps.get("skills_discovered") or [] if s]

    area_mapping = dict(skills_index.get("area_mapping") or api_caps.get("area_mapping") or {})
    fw_pkgs = version_info.get("framework_packages") or []
    fw_version = (
        str(fw_pkgs[0].get("version") or fw_pkgs[0].get("spec"))
        if fw_pkgs
        else str(api_caps.get("toolchain_version") or version_info.get("toolchain_version") or "uninitialized-or-unknown")
    )
    if not fw_pkgs and version_info.get("language_version"):
        fw_version = str(version_info["language_version"])

    baseline_cmds = list(api_caps.get("baseline_validation_commands") or profile.get("default_validation_commands") or [])
    referenced_docs = list(doc_index.get("referenced_docs") or [])
    agents_highlights = _extract_agents_highlights(agents_text)

    return {
        "framework": str(api_caps.get("framework") or profile.get("framework") or f"laravel-{target_kind}"),
        "framework_version": fw_version,
        "toolchain_version": version_info.get("toolchain_version") or api_caps.get("toolchain_version"),
        "version_info": version_info,
        "skills_index": skills_index,
        "skills_list": skills_list,
        "skills_by_name": skills_by_name,
        "discovered_skill_names": discovered_skill_names,
        "area_mapping": area_mapping,
        "api_capabilities": api_caps,
        "documentation_index": doc_index,
        "referenced_docs": referenced_docs,
        "baseline_validation_commands": baseline_cmds,
        "agents_highlights": agents_highlights,
        "agents_md_present": bool(api_caps.get("agents_md_present") or agents_highlights),
    }


def _skills_for_feature_areas(
    skills_index: dict[str, Any],
    areas: list[str],
    fallback: list[str],
    *,
    target_kind: str | None = None,
    profile: dict[str, Any] | None = None,
) -> list[str]:
    area_map = skills_index.get("area_mapping") or {}
    discovered = [str(s.get("name")) for s in (skills_index.get("skills") or []) if isinstance(s, dict) and s.get("name")]
    chosen: list[str] = []
    for area in areas:
        for s in area_map.get(area) or []:
            if s not in chosen:
                chosen.append(s)
        if not area_map.get(area):
            for hint in AREA_SKILL_FALLBACKS.get(area, ()):
                if target_kind in ("go", "rust") or hint in discovered:
                    if hint in discovered and hint not in chosen:
                        chosen.append(hint)
    if not chosen and profile:
        for ps in profile.get("native_skills") or []:
            if (not discovered or ps in discovered) and ps not in chosen:
                chosen.append(ps)
    if not chosen:
        for fb in fallback:
            if (not discovered or fb in discovered) and fb not in chosen:
                chosen.append(fb)
    return chosen or list(discovered)


def _match_docs_for_feature(areas: list[str], skills: list[str], intel: dict[str, Any]) -> list[str]:
    doc_refs = list(intel.get("referenced_docs") or [])
    supporting_map = (intel.get("documentation_index") or {}).get("skill_supporting_files") or {}
    matched: list[str] = []
    tokens = {t.lower() for a in areas for t in a.split("_") if len(t) >= 3}
    for s in skills:
        for ref in supporting_map.get(s) or []:
            item = f"{s}/{ref}"
            if item not in matched:
                matched.append(item)
    for doc in doc_refs:
        dl = doc.lower()
        if any(tok in dl for tok in tokens) or any(s.lower() in dl for s in skills):
            if doc not in matched:
                matched.append(doc)
    return matched[:10]


def _build_native_guidance_extra(
    areas: list[str],
    skills: list[str],
    intel: dict[str, Any],
) -> dict[str, Any]:
    by_name = intel.get("skills_by_name") or {}
    skill_details: list[dict[str, Any]] = []
    for sname in skills:
        meta = by_name.get(sname)
        if meta:
            skill_details.append(
                {
                    "name": sname,
                    "description": str(meta.get("description") or ""),
                    "headings": list(meta.get("headings") or [])[:8],
                    "summary": str(meta.get("summary") or "")[:300],
                    "supporting_files": list(meta.get("supporting_files") or []),
                }
            )
    return {
        "areas": list(areas),
        "skill_details": skill_details,
        "documentation_references": _match_docs_for_feature(areas, skills, intel),
        "baseline_validation_commands": list(intel.get("baseline_validation_commands") or []),
        "agents_highlights": list(intel.get("agents_highlights") or [])[:6],
    }


def _profile_dir_prefix(profile: dict[str, Any], key: str, default_dir: str) -> str:
    globs = (profile.get("layout_globs") or {}).get(key) or []
    if globs:
        raw = str(globs[0]).split("**", 1)[0].split("*", 1)[0].rstrip("/")
        if raw:
            return raw + "/"
    return default_dir


def _profile_ext(profile: dict[str, Any], target_kind: str) -> str:
    exts = profile.get("source_extensions") or []
    if exts:
        ext = str(exts[0])
        return ext if ext.startswith(".") else f".{ext}"
    if target_kind == "go":
        return ".go"
    if target_kind == "rust":
        return ".rs"
    return f".{target_kind}"


def _target_paths_for_feature(
    feature: str,
    target_kind: str,
    profile: dict[str, Any],
    *,
    has_matched_model: bool = False,
) -> list[str]:
    singular = _singularize(feature)
    if target_kind == "go":
        if feature in ("root", "health"):
            paths = [f"handlers/{feature}.go", f"tests/feature/{feature}_test.go"]
            if has_matched_model:
                paths.insert(1, f"models/{singular}.go")
            return paths
        return [
            f"handlers/{feature}/",
            f"models/{singular}.go",
            f"tests/feature/{feature}_test.go",
        ]
    if target_kind == "rust":
        if feature in ("root", "health"):
            paths = [f"src/http/handlers/{feature}.rs", f"tests/{feature}_test.rs"]
            if has_matched_model:
                paths.insert(1, f"src/models/{singular}.rs")
            return paths
        return [
            f"src/http/handlers/{feature}.rs",
            f"src/models/{singular}.rs",
            f"tests/{feature}_test.rs",
        ]

    ext = _profile_ext(profile, target_kind)
    handlers_dir = _profile_dir_prefix(profile, "handlers", "handlers/")
    models_dir = _profile_dir_prefix(profile, "models", "models/")
    tests_dir = _profile_dir_prefix(profile, "tests", "tests/")
    out = [f"{handlers_dir}{feature}{ext}"]
    if feature not in ("root", "health") or has_matched_model:
        out.append(f"{models_dir}{singular}{ext}")
    out.append(f"{tests_dir}{feature}_test{ext}")
    return out


def _target_paths_for_subsystem(
    sub_name: str,
    target_kind: str,
    profile: dict[str, Any],
) -> list[str]:
    if target_kind == "go":
        mapping_go: dict[str, list[str]] = {
            "database_migrations": ["database/migrations/<timestamp>_<name>.go", "database/migrations/migrations.go"],
            "roles_permissions": ["models/", "policies/", "middleware/rbac.go", "tests/feature/auth_test.go"],
            "console": ["commands/", "bootstrap/app.go"],
            "scheduler": ["commands/", "bootstrap/app.go", "deployment/scheduler/cron"],
            "notifications_mail": ["jobs/", "events/", "mail/", "tests/feature/notifications_test.go"],
            "webhooks": ["handlers/webhooks/", "middleware/", "jobs/"],
            "broadcasting": ["routes/channels.go"],
            "storage": ["handlers/storage_compat/storage_compat.go", "bootstrap/app.go", "deployment/production.env.example"],
            "data_compatibility": ["models/", "middleware/", "tests/feature/"],
            "frontend_livewire": ["handlers/", "resources/js/pages/", "resources/views/"],
            "frontend_inertia": ["middleware/", "resources/js/pages/"],
            "blade_views": ["resources/views/", "handlers/"],
            "events_and_observers": ["events/", "listeners/"],
            "exceptions_and_validation_rules": ["middleware/", "requests/"],
            "reference_seeders": ["database/seeders/", "tests/feature/"],
            "multi_tenancy": ["middleware/tenant.go", "models/", "tests/feature/tenancy_test.go"],
        }
        return mapping_go.get(sub_name, [f"{sub_name}/"])

    if target_kind == "rust":
        mapping_rust: dict[str, list[str]] = {
            "database_migrations": ["database/migrations/<timestamp>_<name>.rs", "src/app.rs"],
            "roles_permissions": ["src/models/", "src/policies/", "src/http/middleware/rbac.rs", "tests/auth_test.rs"],
            "console": ["src/console/", "src/app.rs"],
            "scheduler": ["src/console/", "src/app.rs", "deployment/scheduler/cron"],
            "notifications_mail": ["src/events/", "src/listeners/", "src/mail/", "src/notifications/", "tests/notifications_test.rs"],
            "webhooks": ["src/http/handlers/webhooks.rs", "src/http/middleware/"],
            "broadcasting": ["src/routes/channels.rs"],
            "storage": ["src/http/handlers/storage_compat.rs", "src/config/", "deployment/production.env.example"],
            "data_compatibility": ["src/models/", "src/http/middleware/", "tests/"],
            "frontend_livewire": ["src/http/handlers/", "resources/js/pages/", "resources/views/"],
            "frontend_inertia": ["src/http/middleware/", "resources/js/pages/"],
            "blade_views": ["resources/views/", "src/http/handlers/"],
            "events_and_observers": ["src/events/", "src/listeners/"],
            "exceptions_and_validation_rules": ["src/http/middleware/", "src/requests/"],
            "reference_seeders": ["src/database/seeders/", "tests/"],
            "multi_tenancy": ["src/http/middleware/tenant.rs", "src/models/", "tests/tenancy_test.rs"],
        }
        return mapping_rust.get(sub_name, [f"src/{sub_name}/"])

    ext = _profile_ext(profile, target_kind)
    boot = (profile.get("bootstrap_files") or [f"app{ext}"])[0]
    mig_dir = _profile_dir_prefix(profile, "migrations", "database/migrations/")
    handlers_dir = _profile_dir_prefix(profile, "handlers", "handlers/")
    mw_dir = _profile_dir_prefix(profile, "middleware", "middleware/")
    models_dir = _profile_dir_prefix(profile, "models", "models/")
    tests_dir = _profile_dir_prefix(profile, "tests", "tests/")

    mapping_custom: dict[str, list[str]] = {
        "database_migrations": [f"{mig_dir}<timestamp>_<name>{ext}", boot],
        "roles_permissions": [models_dir, mw_dir, f"{tests_dir}auth_test{ext}"],
        "console": [_profile_dir_prefix(profile, "commands", "commands/"), boot],
        "scheduler": [_profile_dir_prefix(profile, "commands", "commands/"), boot, "deployment/scheduler/cron"],
        "notifications_mail": [_profile_dir_prefix(profile, "jobs", "jobs/"), _profile_dir_prefix(profile, "events", "events/")],
        "webhooks": [f"{handlers_dir}webhooks{ext}", mw_dir],
        "broadcasting": [_profile_dir_prefix(profile, "routes", "routes/") + f"channels{ext}"],
        "storage": [f"{handlers_dir}storage_compat{ext}", boot, "deployment/production.env.example"],
        "data_compatibility": [models_dir, mw_dir, tests_dir],
        "frontend_livewire": [handlers_dir, "resources/js/pages/", "resources/views/"],
        "frontend_inertia": [mw_dir, "resources/js/pages/"],
        "blade_views": ["resources/views/", handlers_dir],
        "events_and_observers": [_profile_dir_prefix(profile, "events", "events/"), _profile_dir_prefix(profile, "listeners", "listeners/")],
        "exceptions_and_validation_rules": [mw_dir, f"{sub_name}/"],
        "reference_seeders": ["database/seeders/", tests_dir],
        "multi_tenancy": [f"{mw_dir}tenant{ext}", models_dir, f"{tests_dir}tenancy_test{ext}"],
    }
    return mapping_custom.get(sub_name, [f"{handlers_dir}{sub_name}{ext}"])


def _extract_effective_tables(database: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    raw_eff = database.get("effective_schema") or {}
    if isinstance(raw_eff.get("tables"), dict):
        eff_tables = {
            str(k): v for k, v in raw_eff["tables"].items() if isinstance(v, dict)
        }
    else:
        eff_tables = {
            str(k): v
            for k, v in raw_eff.items()
            if isinstance(v, dict) and not str(k).startswith("__")
        }
    db_objects = raw_eff.get("__objects__") or database.get("db_objects") or {}
    if not isinstance(db_objects, dict):
        db_objects = {}
    return eff_tables, db_objects


def _extract_db_object_names_from_raw_sql(
    raw_sql_items: list[dict[str, Any]],
    source_dir: Path | None,
) -> dict[str, list[dict[str, str]]]:
    """Classify views, triggers, procedures, and functions from raw SQL audit entries."""
    out: dict[str, list[dict[str, str]]] = {
        "views": [],
        "triggers": [],
        "procedures": [],
        "functions": [],
    }
    ddl_re = re.compile(
        r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:(MATERIALIZED\s+)?VIEW|TRIGGER|PROCEDURE|FUNCTION)\s+[`\"']?([a-zA-Z0-9_.]+)[`\"']?",
        re.IGNORECASE,
    )
    for item in raw_sql_items:
        rel = str(item.get("file") or "")
        patterns = [str(p) for p in (item.get("patterns") or [])]
        matched_named = False
        if source_dir and rel and (source_dir / rel).is_file():
            try:
                txt = (source_dir / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                txt = ""
            for m in ddl_re.finditer(txt):
                full_head = m.group(0).upper()
                obj_name = m.group(2)
                if "VIEW" in full_head:
                    out["views"].append({"name": obj_name, "file": rel})
                    matched_named = True
                elif "TRIGGER" in full_head:
                    out["triggers"].append({"name": obj_name, "file": rel})
                    matched_named = True
                elif "PROCEDURE" in full_head:
                    out["procedures"].append({"name": obj_name, "file": rel})
                    matched_named = True
                elif "FUNCTION" in full_head:
                    out["functions"].append({"name": obj_name, "file": rel})
                    matched_named = True
        if not matched_named:
            for p in patterns:
                pu = p.upper()
                if "VIEW" in pu:
                    out["views"].append({"name": f"view_in:{rel}", "file": rel})
                elif "TRIGGER" in pu:
                    out["triggers"].append({"name": f"trigger_in:{rel}", "file": rel})
                elif "PROCEDURE" in pu:
                    out["procedures"].append({"name": f"procedure_in:{rel}", "file": rel})
                elif "FUNCTION" in pu:
                    out["functions"].append({"name": f"function_in:{rel}", "file": rel})
    return out


def _match_tables_for_feature(
    feature: str,
    matched_src: list[str],
    known_tables: set[str],
    eff_tables: dict[str, dict[str, Any]],
    explicit_model_tables: dict[str, str],
    model_details: dict[str, Any],
    *,
    reference_seeders: list[dict[str, Any]],
    tenant_scoped_tables: list[str],
) -> tuple[list[str], list[str], list[str]]:
    """Map matched tables, FK edges, and referenced parent tables for a feature."""
    if feature == "database_migrations":
        all_tbls = sorted(known_tables)
        fks: list[str] = []
        for tbl in all_tbls:
            for fk in (eff_tables.get(tbl) or {}).get("foreign_keys") or []:
                if isinstance(fk, dict) and fk.get("table"):
                    cols = ",".join(fk.get("columns") or ([fk["from"]] if fk.get("from") else []))
                    fks.append(f"{tbl}.{cols}->{fk['table']}")
        return all_tbls, sorted(set(fks)), []

    matched_tables: set[str] = set()
    sing = _singularize(feature)
    plur = _pluralize(sing)
    candidates = {feature.lower(), sing, plur}

    if feature in ("auth", "login", "register", "users", "sessions"):
        candidates.update({"users", "password_reset_tokens", "personal_access_tokens", "sessions"})
    elif feature == "roles_permissions":
        candidates.update({"roles", "permissions", "model_has_roles", "model_has_permissions", "role_has_permissions"})
    elif feature == "webhooks":
        candidates.update({"webhooks", "webhook_calls", "webhook_events"})
    elif feature == "notifications_mail":
        candidates.update({"notifications", "jobs", "failed_jobs"})
    elif feature == "reference_seeders":
        for sd in reference_seeders:
            for t in sd.get("tables") or []:
                candidates.add(str(t).lower())
            for m in sd.get("models") or []:
                candidates.add(_pluralize(re.sub(r"(?<!^)(?=[A-Z])", "_", str(m)).lower()))
    elif feature == "multi_tenancy":
        candidates.add("tenants")
        for t in tenant_scoped_tables:
            candidates.add(str(t).lower())

    for src in matched_src:
        if src in explicit_model_tables:
            candidates.add(str(explicit_model_tables[src]).lower())
        md = model_details.get(src) or {}
        if md.get("table"):
            candidates.add(str(md["table"]).lower())
        if src.startswith("app/Models/") or "/Models/" in src:
            stem = Path(src).stem
            snake = re.sub(r"(?<!^)(?=[A-Z])", "_", stem).lower()
            candidates.add(_pluralize(snake))

    for tbl in known_tables:
        tl = tbl.lower()
        if tl in candidates or any(tl.startswith(c + "_") or tl.endswith("_" + c) for c in (feature.lower(), sing) if len(c) >= 3):
            matched_tables.add(tbl)

    fk_edges: list[str] = []
    fk_parent_tables: set[str] = set()
    for tbl in sorted(matched_tables):
        for fk in (eff_tables.get(tbl) or {}).get("foreign_keys") or []:
            if not isinstance(fk, dict):
                continue
            ref_tbl = str(fk.get("table") or "").strip()
            if not ref_tbl:
                continue
            cols = ",".join(fk.get("columns") or ([fk["from"]] if fk.get("from") else []))
            fk_edges.append(f"{tbl}.{cols}->{ref_tbl}")
            if ref_tbl in known_tables and ref_tbl != tbl:
                fk_parent_tables.add(ref_tbl)

    return sorted(matched_tables), sorted(set(fk_edges)), sorted(fk_parent_tables)


def _scope_state_boundaries_for_feature(
    feature: str,
    available_boundaries: set[str],
    *,
    matched_tables: list[str],
    matched_src: list[str],
    matched_routes: list[dict[str, Any]],
    matched_controllers: dict[str, Any],
    data_compat: dict[str, Any],
    rate_limiters: list[dict[str, str]],
    external_integrations: list[dict[str, Any]],
    has_downloads_or_storage: bool,
) -> list[str]:
    if not available_boundaries:
        return []
    if feature == "state_compatibility":
        return sorted(available_boundaries)
    if feature == "database_migrations":
        return ["state.database_records"] if "state.database_records" in available_boundaries else []
    if feature in ("root", "health"):
        return []

    scoped: set[str] = set()
    src_set = set(matched_src)

    if "state.database_records" in available_boundaries:
        if matched_tables or feature in ("reference_seeders", "multi_tenancy", "data_compatibility"):
            scoped.add("state.database_records")

    if "state.sessions_and_auth" in available_boundaries:
        auth_feats = {"auth", "login", "register", "users", "sessions", "profile", "roles_permissions", "broadcasting"}
        has_auth_mw = any(
            any(tok in str(mw).lower() for tok in ("auth", "sanctum", "session", "verified", "role", "permission", "can:"))
            for rt in matched_routes
            for mw in (rt.get("middleware") or [])
        ) or any(
            any(tok in str(mw).lower() for tok in ("auth", "sanctum", "session"))
            for cm in matched_controllers.values()
            for mw in (cm.get("constructor_middleware") or [])
        )
        if feature in auth_feats or has_auth_mw:
            scoped.add("state.sessions_and_auth")

    if "state.queues_and_events" in available_boundaries:
        queue_feats = {"notifications_mail", "events_and_observers", "scheduler", "webhooks"}
        has_async_src = any("/Jobs/" in f or "/Events/" in f or "/Listeners/" in f for f in matched_src)
        if feature in queue_feats or has_async_src:
            scoped.add("state.queues_and_events")

    if "state.crypt_encrypted_fields" in available_boundaries:
        enc_files = {
            f.get("model") for f in (data_compat.get("encryption") or {}).get("encrypted_model_fields", []) if f.get("model")
        }
        enc_files.update((data_compat.get("encryption") or {}).get("crypt_call_files") or [])
        enc_files.update((data_compat.get("auth_tokens") or {}).get("signed_url_files") or [])
        if feature in ("data_compatibility",) or bool(src_set & enc_files):
            scoped.add("state.crypt_encrypted_fields")

    if "state.cache_and_redis" in available_boundaries:
        rl_files = {str(rl.get("file") or "") for rl in rate_limiters}
        has_throttle = any(
            "throttle" in str(mw).lower()
            for rt in matched_routes
            for mw in (rt.get("middleware") or [])
        )
        if feature in ("scheduler", "multi_tenancy") or has_throttle or bool(src_set & rl_files):
            scoped.add("state.cache_and_redis")

    if "state.files_and_object_storage" in available_boundaries:
        if feature == "storage" or has_downloads_or_storage:
            scoped.add("state.files_and_object_storage")

    if "state.external_integrations" in available_boundaries:
        ext_files = {
            str(f)
            for item in external_integrations
            for f in (item.get("files") or ([item["file"]] if item.get("file") else []))
        }
        if feature == "webhooks" or bool(src_set & ext_files):
            scoped.add("state.external_integrations")

    return sorted(scoped)


def _detect_locks_and_transactions(
    matched_src: list[str],
    inventory: dict[str, Any],
    source_dir: Path | None,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    pre_locks = [
        *(inventory.get("locks_and_transactions") or []),
        *(inventory.get("concurrency_and_locks") or []),
    ]
    src_set = set(matched_src)
    if isinstance(pre_locks, list):
        for item in pre_locks:
            if isinstance(item, dict) and (not item.get("file") or item.get("file") in src_set):
                norm_item = dict(item)
                if "patterns" not in norm_item and isinstance(norm_item.get("primitives"), list):
                    norm_item["patterns"] = list(norm_item["primitives"])
                if norm_item not in findings:
                    findings.append(norm_item)
    if source_dir and matched_src:
        lock_re = re.compile(
            r"\b(DB::transaction|DB::beginTransaction|lockForUpdate|sharedLock|Cache::lock|withoutGlobalScope|withoutGlobalScopes)\b"
        )
        seen_files = {f.get("file") for f in findings if isinstance(f, dict)}
        for rel in matched_src:
            if rel in seen_files or not (source_dir / rel).is_file():
                continue
            try:
                txt = (source_dir / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            pats = sorted(set(lock_re.findall(txt)))
            if pats:
                findings.append({"file": rel, "patterns": pats})
    return findings


def _match_packages_for_feature(
    feature: str,
    matched_src: list[str],
    matched_tables: list[str],
    pkg_assessments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    src_set = set(matched_src)
    tbl_set = {t.lower() for t in matched_tables}
    linked: list[dict[str, Any]] = []
    feat_l = feature.lower()
    sing = _singularize(feat_l)

    cap_feature_map: dict[str, set[str]] = {
        "auth": {"auth", "login", "register", "users", "sessions", "roles_permissions"},
        "rbac": {"roles_permissions"},
        "authorization": {"roles_permissions"},
        "webhook": {"webhooks"},
        "hmac": {"webhooks"},
        "livewire": {"frontend_livewire"},
        "inertia": {"frontend_inertia"},
        "tenancy": {"multi_tenancy"},
        "storage": {"storage"},
        "s3": {"storage"},
        "broadcast": {"broadcasting"},
        "queue": {"notifications_mail", "webhooks", "scheduler"},
        "mail": {"notifications_mail"},
    }

    for p in pkg_assessments:
        pkg_name = str(p.get("package") or "")
        if pkg_name == "laravel/framework":
            continue
        ev = p.get("source_evidence") or {}
        ev_files = set(ev.get("matched_files") or [])
        ev_tables = {str(t).lower() for t in (ev.get("related_tables") or [])}
        caps = [str(c).lower() for c in (p.get("required_capabilities") or [])]

        matched_reason = ""
        if src_set & ev_files:
            matched_reason = "source_file_usage"
        elif tbl_set & ev_tables:
            matched_reason = "database_table_usage"
        elif any(
            feat_l in feats
            for tok, feats in cap_feature_map.items()
            if tok in pkg_name.lower() or any(tok in c for c in caps)
        ):
            matched_reason = "capability_domain_match"
        elif len(sing) >= 4 and (sing in pkg_name.lower() or feat_l in pkg_name.lower()):
            matched_reason = "package_name_match"

        if matched_reason:
            linked.append(
                {
                    "package": pkg_name,
                    "classification": p.get("classification"),
                    "verification_status": p.get("verification_status"),
                    "requires_developer_decision": bool(p.get("requires_developer_decision")),
                    "matched_by": matched_reason,
                    "required_capabilities": list(p.get("required_capabilities") or []),
                }
            )
    return linked


def _build_ui_decomposition(
    feature: str,
    blade_views: list[str],
    fs: dict[str, Any],
    source_dir: Path | None,
) -> dict[str, Any]:
    blade_features = dict(fs.get("blade_features") or {})
    shared_layouts: list[str] = []
    mail_views: list[str] = []
    component_views: list[str] = []
    hybrid_views: list[str] = []

    for bv in blade_views:
        bl = bv.lower()
        if any(tok in bl for tok in ("/mail/", "/emails/", "/notifications/", "/pdf/")):
            mail_views.append(bv)
        elif "/components/" in bl:
            component_views.append(bv)
        elif "/layouts/" in bl or bl.endswith("/app.blade.php") or bl.endswith("/layout.blade.php"):
            shared_layouts.append(bv)
        else:
            hybrid_views.append(bv)

    blade_tags: set[str] = set()
    livewire_tags: set[str] = set()
    volt_views: list[str] = []
    if source_dir:
        for bv in blade_views:
            fp = source_dir / bv
            if not fp.is_file():
                continue
            try:
                txt = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            blade_tags.update(re.findall(r"<(x-[a-zA-Z0-9_.:-]+)", txt))
            livewire_tags.update(re.findall(r"<(livewire:[a-zA-Z0-9_.:-]+)", txt))
            if "@volt" in txt or "Volt\\volt" in txt or "Livewire\\Volt" in txt:
                volt_views.append(bv)

    guidance: list[str] = []
    if feature == "frontend_livewire":
        guidance.extend(
            [
                "Decompose Livewire component public properties into typed API/page props and form request schemas.",
                "Extract Livewire #[On]/action methods into explicit HTTP/JSON endpoints or Inertia form submissions.",
                "Preserve Blade layout slots and translate <livewire:...> / @volt stateful islands into native target templates or SPA islands.",
            ]
        )
    elif feature == "blade_views":
        if shared_layouts:
            guidance.append("Preserve shared root/layout templates (app.blade.php / layouts) for Inertia root shell or server-rendered pages.")
        if mail_views:
            guidance.append("Migrate mail/notification/PDF Blade templates alongside notifications_mail renderers.")
        if blade_features.get("uses_components") or component_views or blade_tags:
            guidance.append("Map Blade <x-...> class/anonymous components and slots to typed target view partials or frontend components.")
        if blade_features.get("uses_csrf") or blade_features.get("uses_method_spoofing"):
            guidance.append("Preserve @csrf token verification and @method('PUT'/'PATCH'/'DELETE') form method spoofing middleware.")
        if blade_features.get("uses_validation_errors"):
            guidance.append("Preserve session/Inertia validation error bag key mapping ($errors / @error).")
    elif feature == "frontend_inertia":
        guidance.append("Preserve Inertia X-Inertia protocol headers, shared props middleware, and page component names.")

    return {
        "primary_stack": fs.get("primary_stack"),
        "shared_layouts": sorted(shared_layouts),
        "mail_and_notification_views": sorted(mail_views),
        "blade_components": sorted(component_views),
        "hybrid_page_views": sorted(hybrid_views),
        "blade_component_tags": sorted(blade_tags),
        "livewire_components": list(fs.get("livewire_components") or []),
        "livewire_blade_refs": list(fs.get("livewire_blade_refs") or []),
        "livewire_tags": sorted(livewire_tags),
        "volt_views": sorted(set(volt_views)),
        "blade_features": blade_features,
        "decomposition_guidance": guidance,
    }


def _feature_tier_rank(feature: str) -> int:
    if feature == "database_migrations":
        return 0
    if feature in _TIER_ORDER_FOUNDATION:
        return 1
    if feature in _TIER_ORDER_CORE_HTTP:
        return 2
    if feature in _TIER_ORDER_SUBSYSTEM:
        return 4
    if feature == "state_compatibility":
        return 5
    return 3


def _resolve_and_sort_feature_dag(
    entries: list[dict[str, Any]],
    *,
    strict_cycles: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[list[str]], list[dict[str, Any]], list[str]]:
    """Detect cycles, resolve soft cycles if permitted, and topologically sort with monotonic priorities."""
    dep_graph = validate_feature_dependency_graph(entries)
    original_cycles = [list(c) for c in (dep_graph.get("cycles") or [])]
    cycle_resolutions: list[dict[str, Any]] = []
    warnings: list[str] = []

    if dep_graph["missing_dependencies"]:
        return entries, dep_graph, original_cycles, cycle_resolutions, warnings

    by_name = {str(e["feature"]): e for e in entries if e.get("feature")}
    if original_cycles:
        if strict_cycles:
            for cyc in original_cycles:
                cycle_resolutions.append(
                    {
                        "cycle": cyc,
                        "status": "unresolved_error",
                        "resolution_strategy": (
                            f"Break cycle {' -> '.join(cyc)} by implementing shared schema/DTO models first, "
                            "decoupling side-effect calls via domain events/queued jobs, and wiring bidirectional handlers last."
                        ),
                    }
                )
            return entries, dep_graph, original_cycles, cycle_resolutions, warnings

        # Break each cycle deterministically by dropping the back-edge into the highest-priority-tier or alphabetically earlier node
        for cyc in original_cycles:
            cycle_nodes = cyc[:-1] if len(cyc) >= 2 and cyc[0] == cyc[-1] else cyc
            broken_edge: list[str] | None = None
            if len(cycle_nodes) >= 2:
                # Choose edge (u -> v) where u has `v` in depends_on and u has lower/equal tier priority (higher rank)
                candidates = [(cycle_nodes[i], cycle_nodes[(i + 1) % len(cycle_nodes)]) for i in range(len(cycle_nodes))]
                # Prefer removing edge from the node with higher (tier, name) to the node with lower (tier, name)
                u_pick, v_pick = max(
                    candidates,
                    key=lambda pair: (_feature_tier_rank(pair[0]), pair[0]),
                )
                entry_u = by_name.get(u_pick)
                if entry_u and v_pick in (entry_u.get("depends_on") or []):
                    entry_u["depends_on"] = [d for d in entry_u["depends_on"] if d != v_pick]
                    broken_edge = [u_pick, v_pick]
            warn_msg = (
                f"Soft dependency cycle {' -> '.join(cyc)} resolved by breaking edge {broken_edge[0]} -> {broken_edge[1]}."
                if broken_edge
                else f"Dependency cycle detected: {' -> '.join(cyc)}."
            )
            warnings.append(warn_msg)
            cycle_resolutions.append(
                {
                    "cycle": cyc,
                    "broken_edge": broken_edge,
                    "status": "soft_cycle_broken" if broken_edge else "unresolved",
                    "resolution_strategy": (
                        f"Break cycle {' -> '.join(cyc)} by implementing shared schema/DTO models first, "
                        "decoupling side-effect calls via domain events/queued jobs, and wiring bidirectional handlers last."
                    ),
                }
            )
        dep_graph = validate_feature_dependency_graph(entries)
        if original_cycles:
            dep_graph["resolved_cycles"] = original_cycles

    # Kahn topological sort with min-heap ordered by (tier_rank, feature_name)
    in_degree: dict[str, int] = {fn: 0 for fn in by_name}
    dependents: dict[str, list[str]] = {fn: [] for fn in by_name}
    for fn, entry in by_name.items():
        for dep in entry.get("depends_on") or []:
            if dep in by_name and dep != fn:
                in_degree[fn] += 1
                dependents[dep].append(fn)

    heap: list[tuple[int, str]] = [
        (_feature_tier_rank(fn), fn)
        for fn, deg in in_degree.items()
        if deg == 0
    ]
    heapq.heapify(heap)
    sorted_entries: list[dict[str, Any]] = []
    while heap:
        _, fn = heapq.heappop(heap)
        sorted_entries.append(by_name[fn])
        for child in dependents[fn]:
            in_degree[child] -= 1
            if in_degree[child] == 0:
                heapq.heappush(heap, (_feature_tier_rank(child), child))

    if len(sorted_entries) < len(entries):
        seen_names = {e["feature"] for e in sorted_entries}
        for e in entries:
            if e["feature"] not in seen_names:
                sorted_entries.append(e)

    for idx, entry in enumerate(sorted_entries, start=1):
        entry["priority"] = idx

    return sorted_entries, dep_graph, original_cycles, cycle_resolutions, warnings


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
    strict_cycles: bool = False,
) -> dict[str, Any]:
    """Generate dependency-ordered Go, Rust, or custom-profile native migration plan with planning-time package discovery."""
    if str(ENGINE_DIR / "target-adapters") not in sys.path:
        sys.path.insert(0, str(ENGINE_DIR / "target-adapters"))
    from target_registry import get_target_profile, is_supported_target  # noqa: E402

    if not is_supported_target(target_kind, workspace=workspace):
        raise ValueError(f"Unsupported target kind: {target_kind}")
    profile = get_target_profile(target_kind, workspace=workspace) or {
        "kind": target_kind,
        "framework": f"laravel-{target_kind}",
    }

    inventory = json.loads((audit_dir / "inventory.json").read_text(encoding="utf-8"))
    packages = json.loads((audit_dir / "packages.json").read_text(encoding="utf-8"))
    database = json.loads((audit_dir / "database.json").read_text(encoding="utf-8"))

    intel = _load_framework_intelligence(framework_intel_dir, target_kind, profile)
    skills_index = intel["skills_index"]
    discovered_skill_names = intel["discovered_skill_names"]
    fw_version = intel["framework_version"]
    fw_name = intel["framework"]

    contracts: list[dict[str, Any]] = []
    if contracts_dir.is_dir():
        for p in sorted(contracts_dir.glob("*.json")):
            if p.name != "index.json":
                contracts.append(json.loads(p.read_text(encoding="utf-8")))

    resolved_src = source_dir or (Path(inventory["source_path"]) if inventory.get("source_path") else None)
    if resolved_src and not resolved_src.is_dir():
        resolved_src = None

    eff_tables, db_objects_from_schema = _extract_effective_tables(database)
    known_tables = set(database.get("created_tables") or []) | set(eff_tables.keys())
    explicit_model_tables = dict(database.get("explicit_model_tables") or {})
    model_details = dict(inventory.get("model_details") or {})
    controller_actions = dict(inventory.get("controller_actions") or {})
    request_rules = dict(inventory.get("request_rules") or {})
    request_metadata = dict(inventory.get("request_metadata") or {})
    raw_sql_items = list(inventory.get("raw_sql_and_db_objects") or [])
    extracted_sql_objs = _extract_db_object_names_from_raw_sql(raw_sql_items, resolved_src)

    # Read BOTH blade_views and views cleanly (deduplicated)
    raw_blade_views = list(inventory.get("blade_views") or []) + list(inventory.get("views") or [])
    blade_views: list[str] = []
    for bv in raw_blade_views:
        b_str = bv.get("file") if isinstance(bv, dict) else bv
        if isinstance(b_str, str) and b_str and b_str not in blade_views:
            blade_views.append(b_str)

    rules_files = [str(r) for r in (inventory.get("rules") or []) if r]
    exception_files = [str(e) for e in (inventory.get("exceptions") or []) if e]
    modular_files = [str(m) for m in (inventory.get("modular_files") or []) if m]
    seeders_files = [str(s) for s in (inventory.get("seeders") or database.get("seeders") or []) if s]
    factories_files = [str(f) for f in (inventory.get("factories") or database.get("factories") or []) if f]

    # Run planning-time package assessment early so feature entries can link package_usages directly
    precomputed_pkg_path = audit_dir / "package-recommendations.json"
    precomputed_pkg = (
        json.loads(precomputed_pkg_path.read_text(encoding="utf-8"))
        if precomputed_pkg_path.is_file()
        else None
    )
    toolchains = _load_target_toolchains(framework_intel_dir)
    if target_kind not in toolchains and intel.get("toolchain_version"):
        toolchains[target_kind] = str(intel["toolchain_version"])
    fresh_pkg_report = assess_packages(
        packages,
        source_dir=resolved_src,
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

    all_source_files = (
        list(inventory.get("controllers", []))
        + list(inventory.get("requests", []))
        + list(inventory.get("resources", []))
        + list(inventory.get("middleware", []))
        + list(inventory.get("models", []))
        + list(inventory.get("policies", []))
        + list(inventory.get("services", []))
        + list(inventory.get("actions", []))
        + list(inventory.get("jobs", []))
        + list(inventory.get("events", []))
        + list(inventory.get("listeners", []))
        + list(inventory.get("observers", []))
        + rules_files
        + exception_files
        + seeders_files
        + factories_files
        + list(inventory.get("mail", []))
        + list(inventory.get("notifications", []))
        + list(inventory.get("commands", []))
        + modular_files
    )

    entries: list[dict[str, Any]] = []
    entries_by_feature: dict[str, dict[str, Any]] = {}

    ordered_migs = list(database.get("migrations") or [])
    schema_dumps = list(database.get("schema_dumps") or [])
    migration_ids = [
        str(m.get("migration_id") or Path(m.get("file", "")).stem)
        for m in (database.get("migration_history") or [])
    ] or [Path(m).stem for m in ordered_migs]

    state_boundaries = list(inventory.get("state_compatibility") or [])
    available_boundary_ids = {str(b["boundary_id"]) for b in state_boundaries if b.get("boundary_id")}
    rp = inventory.get("roles_permissions") or {}
    wh = inventory.get("webhooks") or {}
    tenancy_db = inventory.get("tenancy_and_databases") or {}
    mt = tenancy_db.get("multi_tenancy") or {}
    db_conns = tenancy_db.get("database_connections") or {}
    data_compat = inventory.get("data_compatibility") or {}
    fs = inventory.get("frontend_stack") or {}
    rate_limiters = list(inventory.get("rate_limiters") or [])
    ext_integrations = list(inventory.get("external_integrations") or [])
    seeder_details = list(inventory.get("seeder_details") or [])
    reference_seeders = [s for s in seeder_details if s.get("kind") == "reference"]
    tenant_scoped_tables = list(mt.get("tenant_scoped_tables") or [])

    has_db_migrations = bool(ordered_migs or schema_dumps)
    has_roles_perms = bool(inventory.get("policies") or rp.get("gates") or rp.get("role_permission_files") or rp.get("route_authorization_middleware"))
    has_tenancy = bool(mt.get("detected"))
    has_console = bool(inventory.get("commands"))
    has_blade_views = bool(blade_views)
    has_livewire = bool(fs.get("uses_livewire"))
    has_inertia = bool(fs.get("uses_inertia"))
    has_exceptions_rules = bool(exception_files or rules_files or inventory.get("has_custom_exception_handler"))
    has_data_compat = bool(data_compat.get("warnings"))
    has_events_obs = bool(inventory.get("observers") or inventory.get("events") or inventory.get("listeners"))
    has_notifications_mail = bool(inventory.get("mail") or inventory.get("notifications"))
    non_local_disks = [d for d in inventory.get("storage_disks", []) if d not in ("local",)]
    has_storage = bool(non_local_disks)
    has_ref_seeders = bool(reference_seeders)

    if has_db_migrations:
        mig_areas = ["database_and_models"]
        mig_skills = _skills_for_feature_areas(
            skills_index, mig_areas, discovered_skill_names, target_kind=target_kind, profile=profile
        )
        mig_targets = _target_paths_for_subsystem("database_migrations", target_kind, profile)
        db_mig_entry = build_feature_plan_entry(
            feature="database_migrations",
            target_kind=target_kind,
            framework_version=fw_version,
            framework_name=fw_name,
            source_files=ordered_migs + schema_dumps,
            native_skills=mig_skills,
            native_guidance_extra=_build_native_guidance_extra(mig_areas, mig_skills, intel),
            contract_ids=["database.migrations.history.v1"],
            target_files=mig_targets,
            priority=1,
            depends_on=[],
            required_database_objects=sorted(known_tables),
            required_state_boundaries=["state.database_records"] if "state.database_records" in available_boundary_ids else [],
            required_framework_capabilities=["migrations"],
        )
        db_mig_entry["database_objects"] = {
            "tables": sorted(known_tables),
            "views": extracted_sql_objs["views"] or list(db_objects_from_schema.get("views") or []),
            "triggers": extracted_sql_objs["triggers"] or list(db_objects_from_schema.get("triggers") or []),
            "procedures": extracted_sql_objs["procedures"] or list(db_objects_from_schema.get("procedures") or []),
            "functions": extracted_sql_objs["functions"] or list(db_objects_from_schema.get("functions") or []),
            "foreign_keys": sorted(
                f"{tbl}.{','.join(fk.get('columns') or ([fk['from']] if fk.get('from') else []))}->{fk['table']}"
                for tbl in sorted(eff_tables)
                for fk in (eff_tables.get(tbl) or {}).get("foreign_keys") or []
                if isinstance(fk, dict) and fk.get("table")
            ),
        }
        db_mig_entry["required_checks"] = [
            "migration_history_parity",
            "fresh_db_schema_parity",
            "existing_db_continuity",
            "database_delta_parity",
        ]
        db_mig_entry["ordered_migration_ids"] = migration_ids
        entries.append(db_mig_entry)
        entries_by_feature["database_migrations"] = db_mig_entry

    # Track table ownership to infer FK dependencies between HTTP features cleanly
    http_feature_meta: dict[str, dict[str, Any]] = {}
    table_to_features: dict[str, set[str]] = {}
    ordered_http_features = sorted(feature_names)

    for feat in ordered_http_features:
        matched_routes = [
            r for r in inventory.get("routes", [])
            if _slug_from_uri(str(r.get("uri", "/"))) == feat
        ]
        matched_src = _match_files(all_source_files, feat)
        ctrl_by_short: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for ck, cm in controller_actions.items():
            short_ck = str(ck).split("\\")[-1]
            ctrl_by_short.setdefault(short_ck, []).append((str(ck), cm))

        matched_ctrl_fqcns: set[str] = set()
        for route in matched_routes:
            if route.get("file"):
                matched_src.append(str(route["file"]))
            ctrl_fqcn_h = str(route.get("controller_fqcn") or "").split("@")[0].lstrip("\\")
            ctrl_hint = str(route.get("controller") or route.get("action") or "")
            if ctrl_fqcn_h and ctrl_fqcn_h in controller_actions and controller_actions[ctrl_fqcn_h].get("file"):
                matched_src.append(str(controller_actions[ctrl_fqcn_h]["file"]))
                matched_ctrl_fqcns.add(ctrl_fqcn_h)
            elif ctrl_hint:
                ctrl_cls = ctrl_hint.split("@")[0].split("::")[0].split("\\")[-1]
                if ctrl_cls in controller_actions and controller_actions[ctrl_cls].get("file"):
                    matched_src.append(str(controller_actions[ctrl_cls]["file"]))
                    matched_ctrl_fqcns.add(ctrl_cls)
                else:
                    cands = ctrl_by_short.get(ctrl_cls) or []
                    if len(cands) == 1 and cands[0][1].get("file"):
                        matched_src.append(str(cands[0][1]["file"]))
                        matched_ctrl_fqcns.add(cands[0][0])
                    elif cands:
                        # Prefer controller whose file path matches feature slug or route file prefix
                        for fq, cm in cands:
                            cf = str(cm.get("file") or "")
                            if cf and (_match_files([cf], feat) or any(tok in cf.lower() for tok in feat.split("_") if len(tok) >= 3)):
                                matched_src.append(cf)
                                matched_ctrl_fqcns.add(fq)
        matched_src = sorted(set(matched_src))

        # Match controllers & follow form_requests / views / api_resources references
        matched_ctrl_map: dict[str, Any] = {}
        for cname, cmeta in controller_actions.items():
            cfile = str(cmeta.get("file") or "")
            if cname in matched_ctrl_fqcns or cfile in matched_src or (len(ctrl_by_short.get(str(cname).split("\\")[-1], [])) <= 1 and _match_files([cfile], feat)):
                matched_ctrl_map[cname] = cmeta
                if cfile and cfile not in matched_src:
                    matched_src.append(cfile)
                for fr in cmeta.get("form_requests") or []:
                    for rf in inventory.get("requests", []):
                        if Path(rf).stem == fr and rf not in matched_src:
                            matched_src.append(rf)
                for ar in cmeta.get("api_resources") or []:
                    for res_f in inventory.get("resources", []):
                        if Path(res_f).stem == ar and res_f not in matched_src:
                            matched_src.append(res_f)

        matched_src = sorted(set(matched_src))
        matched_tables, fk_edges, fk_parents = _match_tables_for_feature(
            feat,
            matched_src,
            known_tables,
            eff_tables,
            explicit_model_tables,
            model_details,
            reference_seeders=reference_seeders,
            tenant_scoped_tables=tenant_scoped_tables,
        )
        for tbl in matched_tables:
            table_to_features.setdefault(tbl, set()).add(feat)
        http_feature_meta[feat] = {
            "matched_routes": matched_routes,
            "matched_src": matched_src,
            "matched_ctrl_map": matched_ctrl_map,
            "matched_tables": matched_tables,
            "fk_edges": fk_edges,
            "fk_parents": fk_parents,
        }

    for feat in ordered_http_features:
        fmeta = http_feature_meta[feat]
        matched_routes = fmeta["matched_routes"]
        matched_src = fmeta["matched_src"]
        matched_ctrl_map = fmeta["matched_ctrl_map"]
        matched_tables = fmeta["matched_tables"]
        fk_edges = fmeta["fk_edges"]
        fk_parents = fmeta["fk_parents"]

        feat_contracts = [
            str(c["contract_id"])
            for c in contracts
            if c.get("feature") == feat
        ] or [f"{feat}.baseline.v1"]

        has_matched_model = any(
            (s.startswith("app/Models/") or "/Models/" in s or s in model_details)
            for s in matched_src
        )
        target_files = _target_paths_for_feature(
            feat, target_kind, profile, has_matched_model=has_matched_model
        )

        # Build rich per-feature dependencies (migrations, tenancy, roles, subsystems, FK parent features)
        feat_deps: set[str] = set()
        if has_db_migrations:
            feat_deps.add("database_migrations")
        if feat not in ("root", "health") and has_tenancy:
            feat_deps.add("multi_tenancy")
        if feat not in ("root", "health", "auth", "login", "register") and has_roles_perms:
            feat_deps.add("roles_permissions")
        if feat not in ("root", "health") and has_exceptions_rules and any(s in request_rules or s in request_metadata or s in exception_files or s in rules_files for s in matched_src):
            feat_deps.add("exceptions_and_validation_rules")

        uses_blade_here = any(cm.get("views") for cm in matched_ctrl_map.values())
        uses_inertia_here = any(cm.get("inertia_pages") or rt.get("inertia_component") for cm in matched_ctrl_map.values() for rt in (matched_routes or [{}]))
        has_downloads = any(cm.get("has_downloads") for cm in matched_ctrl_map.values())
        if has_blade_views and uses_blade_here:
            feat_deps.add("blade_views")
        if has_inertia and uses_inertia_here:
            feat_deps.add("frontend_inertia")
        if has_livewire and any("livewire" in s.lower() for s in matched_src):
            feat_deps.add("frontend_livewire")
        if has_storage and has_downloads:
            feat_deps.add("storage")
        if has_notifications_mail and any("/Mail/" in s or "/Notifications/" in s for s in matched_src):
            feat_deps.add("notifications_mail")
        if has_events_obs and any("/Events/" in s or "/Observers/" in s or "/Listeners/" in s for s in matched_src):
            feat_deps.add("events_and_observers")
        if has_ref_seeders:
            ref_tbls = {str(t).lower() for sd in reference_seeders for t in (sd.get("tables") or [])}
            if {t.lower() for t in matched_tables} & ref_tbls:
                feat_deps.add("reference_seeders")

        # Schema FK parent feature dependencies
        for ptbl in fk_parents:
            for parent_feat in sorted(table_to_features.get(ptbl) or ()):
                if parent_feat != feat:
                    feat_deps.add(parent_feat)

        # Capability-specific Framework Intelligence areas
        feat_areas: list[str] = ["routing", "application_structure"]
        if matched_tables or has_matched_model:
            feat_areas.append("database_and_models")
        if (
            any(str(rt.get("method") or "").upper() in ("POST", "PUT", "PATCH") for rt in matched_routes)
            or any(cm.get("form_requests") or cm.get("has_inline_validation") for cm in matched_ctrl_map.values())
            or any(s in request_rules for s in matched_src)
        ):
            feat_areas.append("validation")
        if feat in ("auth", "login", "register", "users", "sessions") or any(
            any(tok in str(mw).lower() for tok in ("auth", "sanctum", "can:", "role", "permission"))
            for rt in matched_routes
            for mw in (rt.get("middleware") or [])
        ):
            feat_areas.append("auth")
        if uses_blade_here or uses_inertia_here:
            feat_areas.append("frontend")
        if has_downloads:
            feat_areas.append("storage")
        if any("/Jobs/" in s or "/Events/" in s or "/Mail/" in s or "/Notifications/" in s for s in matched_src):
            feat_areas.append("queues_and_workflows")
        feat_areas.append("testing")

        feat_skills = _skills_for_feature_areas(
            skills_index,
            feat_areas,
            discovered_skill_names,
            target_kind=target_kind,
            profile=profile,
        )

        # Match raw SQL / DB objects & business-logic metadata
        matched_raw_sql = [
            hz for hz in raw_sql_items
            if str(hz.get("file") or "") in set(matched_src) or _match_files([str(hz.get("file") or "")], feat)
        ]
        matched_raw_files = {str(hz.get("file") or "") for hz in matched_raw_sql}
        feat_views = [v for v in extracted_sql_objs["views"] if v["file"] in matched_raw_files]
        feat_triggers = [t for t in extracted_sql_objs["triggers"] if t["file"] in matched_raw_files]
        feat_procs = [p for p in extracted_sql_objs["procedures"] if p["file"] in matched_raw_files]
        feat_funcs = [fn for fn in extracted_sql_objs["functions"] if fn["file"] in matched_raw_files]

        matched_req_rules = {f: request_rules[f] for f in matched_src if f in request_rules}
        matched_req_meta = {f: request_metadata[f] for f in matched_src if f in request_metadata}
        matched_models_meta: dict[str, Any] = {}
        conn_overrides = {
            str(o.get("model")): str(o.get("connection"))
            for o in (db_conns.get("model_connection_overrides") or [])
            if isinstance(o, dict) and o.get("model")
        }
        for s in matched_src:
            if s in model_details:
                md = dict(model_details[s])
                if s in conn_overrides:
                    md["connection_override"] = conn_overrides[s]
                matched_models_meta[s] = md

        matched_services_actions = sorted(
            s for s in matched_src if "/Services/" in s or "/Actions/" in s or s in modular_files
        )
        matched_locks = _detect_locks_and_transactions(matched_src, inventory, resolved_src)
        matched_db_calls = [
            dc for dc in (db_conns.get("db_connection_calls") or [])
            if isinstance(dc, dict) and dc.get("file") in set(matched_src)
        ]

        # Data compatibility & quirks
        detected_quirks: list[str] = []
        if any(md.get("has_boot_hooks") for md in matched_models_meta.values()):
            detected_quirks.append("eloquent_boot_hooks_or_global_scopes")
        if any(md.get("scopes") for md in matched_models_meta.values()):
            detected_quirks.append("eloquent_local_scopes")
        if any(md.get("route_key_name") for md in matched_models_meta.values()):
            detected_quirks.append("custom_route_key_binding")
        if any(md.get("soft_deletes") for md in matched_models_meta.values()) or any(cm.get("uses_soft_deletes_queries") for cm in matched_ctrl_map.values()):
            detected_quirks.append("soft_deletes_query_scoping")
        if any(rm.get("has_prepare_for_validation") or rm.get("has_with_validator") for rm in matched_req_meta.values()):
            detected_quirks.append("form_request_validation_hooks")
        if matched_raw_sql:
            detected_quirks.append("raw_sql_or_db_objects")
        if matched_locks:
            detected_quirks.append("explicit_transactions_or_locks")
        if any(md.get("connection_override") for md in matched_models_meta.values()) or matched_db_calls:
            detected_quirks.append("multi_db_connection_override")
        if feat_deps & {"data_compatibility"}:
            detected_quirks.append("data_format_compatibility_boundary")

        if has_data_compat and any(q in detected_quirks for q in ("soft_deletes_query_scoping", "eloquent_boot_hooks_or_global_scopes")):
            feat_deps.add("data_compatibility")

        scoped_boundaries = _scope_state_boundaries_for_feature(
            feat,
            available_boundary_ids,
            matched_tables=matched_tables,
            matched_src=matched_src,
            matched_routes=matched_routes,
            matched_controllers=matched_ctrl_map,
            data_compat=data_compat,
            rate_limiters=rate_limiters,
            external_integrations=ext_integrations,
            has_downloads_or_storage=has_downloads,
        )

        entry = build_feature_plan_entry(
            feature=feat,
            target_kind=target_kind,
            framework_version=fw_version,
            framework_name=fw_name,
            source_files=matched_src,
            native_skills=feat_skills,
            native_guidance_extra=_build_native_guidance_extra(feat_areas, feat_skills, intel),
            contract_ids=feat_contracts,
            target_files=target_files,
            priority=len(entries) + 1,
            depends_on=sorted(feat_deps),
            required_database_objects=matched_tables,
            required_state_boundaries=scoped_boundaries,
        )
        entry["database_objects"] = {
            "tables": matched_tables,
            "views": feat_views,
            "triggers": feat_triggers,
            "procedures": feat_procs,
            "functions": feat_funcs,
            "foreign_keys": fk_edges,
        }
        entry["business_logic"] = {
            "controllers": matched_ctrl_map,
            "services_and_actions": matched_services_actions,
            "models": matched_models_meta,
            "request_rules": matched_req_rules,
            "rules_and_exceptions": sorted(s for s in matched_src if s in rules_files or s in exception_files),
            "raw_sql_and_db_objects": matched_raw_sql,
            "locks_and_transactions": matched_locks,
            "db_connection_calls": matched_db_calls,
        }
        entry["request_metadata"] = matched_req_meta
        entry["package_usages"] = _match_packages_for_feature(feat, matched_src, matched_tables, pkg_assessments)
        entry["quirk_policy"] = {
            "mode": "preserve_legacy_unless_approved",
            "detected_quirks": sorted(set(detected_quirks)),
            "intentional_divergences": [],
            "requires_developer_review": bool(detected_quirks),
        }
        entry["intentional_divergence"] = []

        feat_sing = _singularize(feat)
        matched_tests = [
            tc["name"]
            for tc in ((inventory.get("tests") or {}).get("cases") or [])
            if feat_sing in str(tc.get("file", "")).lower()
            or feat_sing in str(tc.get("name", "")).lower()
            or feat.lower() in str(tc.get("file", "")).lower()
            or feat.lower() in str(tc.get("name", "")).lower()
        ]
        if matched_tests:
            entry["source_test_cases"] = matched_tests
        entries.append(entry)
        entries_by_feature[feat] = entry

    # Add or enrich cross-cutting & non-HTTP subsystems
    subsystem_specs: list[tuple[str, list[str], list[str], list[str], list[str]]] = []
    # Tuple: (sub_name, src_files, areas, skill_hints, extra_deps)

    if has_roles_perms:
        src_files = list(inventory.get("policies", [])) + list(rp.get("role_permission_files", [])) + [
            g["file"] for g in rp.get("gates", []) if g.get("file")
        ]
        extra_d = ["multi_tenancy"] if has_tenancy else []
        subsystem_specs.append(("roles_permissions", src_files, ["auth", "database_and_models", "testing"], ["auth-and-authorization", "database-and-models"], extra_d))

    if has_console:
        extra_d = ["multi_tenancy"] if has_tenancy else []
        subsystem_specs.append(("console", list(inventory.get("commands", [])), ["console", "application_structure", "testing"], ["console-and-commands", "writing-laravel-go-apps", "writing-laravel-rust-apps"], extra_d))

    if inventory.get("jobs") or inventory.get("job_details"):
        q_files = sorted(
            {
                *(str(j) for j in (inventory.get("jobs") or []) if j),
                *(str(j.get("file")) for j in (inventory.get("job_details") or []) if isinstance(j, dict) and j.get("file")),
            }
        )
        subsystem_specs.append(("queues", q_files, ["queues_and_workflows", "testing"], ["queues-and-workflows"], []))

    if inventory.get("schedules"):
        src_files = sorted({str(s.get("file", "")) for s in inventory.get("schedules", []) if s.get("file")})
        extra_d = ["console"] if has_console else []
        subsystem_specs.append(("scheduler", src_files, ["scheduler", "queues_and_workflows", "console"], ["scheduling", "queues-and-workflows"], extra_d))

    if has_blade_views:
        # Never drop blade_views when Inertia or Livewire is also detected; preserve shared layouts, mail, and hybrid views
        extra_d: list[str] = []
        subsystem_specs.append(("blade_views", blade_views, ["frontend", "application_structure", "validation"], ["inertia-frontend", "writing-laravel-go-apps", "writing-laravel-rust-apps"], extra_d))

    if has_notifications_mail:
        src_files = list(inventory.get("mail", [])) + list(inventory.get("notifications", []))
        extra_d = ["blade_views"] if has_blade_views else []
        subsystem_specs.append(("notifications_mail", src_files, ["mail", "queues_and_workflows", "testing"], ["mail-and-notifications", "queues-and-workflows"], extra_d))

    if wh.get("inbound_routes") or wh.get("signature_verification_files") or wh.get("outbound_dispatcher_files"):
        src_files = (
            list(wh.get("signature_verification_files", []))
            + list(wh.get("outbound_dispatcher_files", []))
            + [str(r.get("file", "")) for r in wh.get("inbound_routes", []) if r.get("file")]
        )
        subsystem_specs.append(("webhooks", src_files, ["validation", "queues_and_workflows", "routing"], ["validation-and-input", "queues-and-workflows"], []))

    if inventory.get("broadcast_channels"):
        extra_d = ["roles_permissions"] if has_roles_perms else []
        subsystem_specs.append(("broadcasting", ["routes/channels.php"], ["broadcasting", "auth", "queues_and_workflows"], ["auth-and-authorization", "queues-and-workflows"], extra_d))

    if has_storage:
        subsystem_specs.append(("storage", ["config/filesystems.php"], ["storage", "application_structure", "testing"], ["files-and-storage", "writing-laravel-go-apps", "writing-laravel-rust-apps"], []))

    if has_data_compat:
        dc_src: list[str] = []
        dc_src.extend(f["model"] for f in (data_compat.get("encryption") or {}).get("encrypted_model_fields", []) if f.get("model"))
        dc_src.extend((data_compat.get("encryption") or {}).get("crypt_call_files", []))
        dc_src.extend((data_compat.get("auth_tokens") or {}).get("signed_url_files", []))
        dc_src.extend((data_compat.get("polymorphic") or {}).get("enforce_morph_map_files", []))
        dc_src.extend((data_compat.get("soft_deletes") or {}).get("models", []))
        subsystem_specs.append(("data_compatibility", sorted(set(dc_src)), ["auth", "database_and_models", "queues_and_workflows"], ["auth-and-authorization", "database-and-models"], []))

    if has_livewire:
        lw_src = list(fs.get("livewire_components") or []) + list(fs.get("livewire_blade_refs") or [])
        extra_d = ["blade_views"] if has_blade_views else []
        subsystem_specs.append(("frontend_livewire", sorted(set(lw_src)), ["frontend", "validation", "application_structure"], ["inertia-frontend", "validation-and-input"], extra_d))
    elif has_inertia:
        extra_d = ["blade_views"] if has_blade_views else []
        subsystem_specs.append(("frontend_inertia", list(fs.get("inertia_files") or []), ["frontend", "routing"], ["inertia-frontend"], extra_d))

    if has_events_obs:
        evt_src = list(inventory.get("observers", [])) + list(inventory.get("events", [])) + list(inventory.get("listeners", []))
        subsystem_specs.append(("events_and_observers", evt_src, ["queues_and_workflows", "database_and_models", "testing"], ["queues-and-workflows", "database-and-models"], []))

    if has_exceptions_rules:
        exc_src = list(exception_files) + list(rules_files)
        if not exc_src and inventory.get("has_custom_exception_handler"):
            exc_src = ["bootstrap/app.php"]
        subsystem_specs.append(("exceptions_and_validation_rules", exc_src, ["validation", "application_structure", "testing"], ["validation-and-input"], []))

    if has_ref_seeders:
        ref_files = [str(s["file"]) for s in reference_seeders if s.get("file")]
        subsystem_specs.append(("reference_seeders", ref_files, ["database_and_models"], ["database-and-models"], []))

    if has_tenancy:
        mt_files = list(mt.get("tenancy_files") or [])
        subsystem_specs.append(("multi_tenancy", sorted(set(mt_files)), ["database_and_models", "auth", "application_structure"], ["auth-and-authorization", "database-and-models"], []))

    for sub_name, sub_files, sub_areas, skill_hints, extra_deps in subsystem_specs:
        filtered_skills = _skills_for_feature_areas(
            skills_index,
            sub_areas,
            [s for s in skill_hints if not discovered_skill_names or s in discovered_skill_names] or discovered_skill_names,
            target_kind=target_kind,
            profile=profile,
        )
        sub_contracts = [str(c["contract_id"]) for c in contracts if c.get("feature") == sub_name] or [f"{sub_name}.baseline.v1"]
        sub_deps = (["database_migrations"] if has_db_migrations else []) + list(extra_deps)
        sub_caps: list[str] = []
        if sub_name == "scheduler":
            sub_caps.append("schedule_run")
        if sub_name in ("notifications_mail", "webhooks"):
            sub_caps.append("queue_work")
        sub_targets = _target_paths_for_subsystem(sub_name, target_kind, profile)
        sub_tables, sub_fks, _ = _match_tables_for_feature(
            sub_name,
            sub_files,
            known_tables,
            eff_tables,
            explicit_model_tables,
            model_details,
            reference_seeders=reference_seeders,
            tenant_scoped_tables=tenant_scoped_tables,
        )
        sub_boundaries = _scope_state_boundaries_for_feature(
            sub_name,
            available_boundary_ids,
            matched_tables=sub_tables,
            matched_src=sub_files,
            matched_routes=[],
            matched_controllers={},
            data_compat=data_compat,
            rate_limiters=rate_limiters,
            external_integrations=ext_integrations,
            has_downloads_or_storage=(sub_name == "storage"),
        )
        sub_quirks: list[str] = []
        if sub_name == "data_compatibility":
            sub_quirks.extend(["laravel_crypt_or_signed_urls", "polymorphic_morph_map_or_soft_deletes"])
        if sub_name == "multi_tenancy":
            sub_quirks.append("tenant_isolation_scoping")
        if sub_name == "exceptions_and_validation_rules":
            sub_quirks.append("custom_exception_and_validation_rules")

        if sub_name in entries_by_feature:
            existing = entries_by_feature[sub_name]
            existing["source"]["files"] = sorted(set(existing["source"]["files"]) | set(sub_files))
            existing["native_guidance"]["skills"] = sorted(set(existing["native_guidance"]["skills"]) | set(filtered_skills))
            existing["depends_on"] = sorted(set(existing.get("depends_on") or []) | set(sub_deps))
            existing["required_database_objects"] = sorted(set(existing.get("required_database_objects") or []) | set(sub_tables))
            existing["required_state_boundaries"] = sorted(set(existing.get("required_state_boundaries") or []) | set(sub_boundaries))
            if sub_name in ("frontend_livewire", "frontend_inertia", "blade_views"):
                existing["ui_decomposition"] = _build_ui_decomposition(sub_name, blade_views, fs, resolved_src)
        else:
            entry = build_feature_plan_entry(
                feature=sub_name,
                target_kind=target_kind,
                framework_version=fw_version,
                framework_name=fw_name,
                source_files=sub_files,
                native_skills=filtered_skills,
                native_guidance_extra=_build_native_guidance_extra(sub_areas, filtered_skills, intel),
                contract_ids=sub_contracts,
                target_files=sub_targets,
                priority=len(entries) + 1,
                depends_on=sub_deps,
                required_database_objects=sub_tables,
                required_state_boundaries=sub_boundaries,
                required_framework_capabilities=sub_caps,
            )
            entry["database_objects"] = {
                "tables": sub_tables,
                "views": [],
                "triggers": [],
                "procedures": [],
                "functions": [],
                "foreign_keys": sub_fks,
            }
            entry["package_usages"] = _match_packages_for_feature(sub_name, sub_files, sub_tables, pkg_assessments)
            entry["quirk_policy"] = {
                "mode": "preserve_legacy_unless_approved",
                "detected_quirks": sorted(set(sub_quirks)),
                "intentional_divergences": [],
                "requires_developer_review": bool(sub_quirks),
            }
            entry["intentional_divergence"] = []
            if sub_name in ("frontend_livewire", "frontend_inertia", "blade_views"):
                entry["ui_decomposition"] = _build_ui_decomposition(sub_name, blade_views, fs, resolved_src)
            if sub_name == "exceptions_and_validation_rules":
                entry["business_logic"] = {
                    "rules": rules_files,
                    "exceptions": exception_files,
                    "has_custom_exception_handler": bool(inventory.get("has_custom_exception_handler")),
                }
            entries.append(entry)
            entries_by_feature[sub_name] = entry

    model_serialization_rules = {
        m: {
            "hidden": meta.get("hidden", []),
            "visible": meta.get("visible", []),
            "appends": meta.get("appends", []),
            "with": meta.get("with", []),
            "key_strategy": meta.get("key_strategy", "auto_increment_int"),
        }
        for m, meta in sorted(model_details.items())
        if meta.get("hidden") or meta.get("visible") or meta.get("appends") or meta.get("with") or meta.get("key_strategy") != "auto_increment_int"
    }
    serialization_contracts = {
        "api_resources": list(inventory.get("resource_details") or []),
        "model_rules": model_serialization_rules,
    }

    state_approvals_required = [b["boundary_id"] for b in state_boundaries if b.get("approval_required")]
    if state_boundaries:
        sb_notes = [
            f"{b['boundary_id']} ({b['strategy_selected']}): {b['cutover_requirement']}"
            for b in state_boundaries
        ]
        sc_areas = ["database_and_models", "auth", "queues_and_workflows"]
        sc_skills = _skills_for_feature_areas(
            skills_index, sc_areas, discovered_skill_names, target_kind=target_kind, profile=profile
        )
        sc_entry = build_feature_plan_entry(
            feature="state_compatibility",
            target_kind=target_kind,
            framework_version=fw_version,
            framework_name=fw_name,
            source_files=[b["source_location"] for b in state_boundaries if b.get("source_location")],
            native_skills=sc_skills,
            native_guidance_extra=_build_native_guidance_extra(sc_areas, sc_skills, intel),
            contract_ids=[str(c.get("contract_id")) for c in contracts if c.get("contract_id")],
            target_files=[".laravel-migrate/verification/state-compatibility.json"],
            priority=len(entries) + 1,
            depends_on=["database_migrations"] if "database_migrations" in entries_by_feature else [],
            required_state_boundaries=[b["boundary_id"] for b in state_boundaries if b.get("boundary_id")],
            required_framework_capabilities=["state_boundaries"],
        )
        sc_entry["required_checks"] = sorted({*sc_entry["required_checks"], *sb_notes})
        sc_entry["state_boundaries"] = [b["boundary_id"] for b in state_boundaries if b.get("boundary_id")]
        sc_entry["quirk_policy"] = {
            "mode": "preserve_legacy_unless_approved",
            "detected_quirks": ["cross_runtime_state_cutover_boundaries"],
            "intentional_divergences": [],
            "requires_developer_review": bool(state_approvals_required),
        }
        sc_entry["intentional_divergence"] = []
        entries.append(sc_entry)
        entries_by_feature["state_compatibility"] = sc_entry

    # Detect cycles, write diagnostics BEFORE any failure, resolve soft cycles, and topologically sort
    output_dir.mkdir(parents=True, exist_ok=True)
    sorted_entries, dep_graph, cycles, cycle_resolutions, plan_warnings = _resolve_and_sort_feature_dag(
        entries, strict_cycles=strict_cycles
    )
    diagnostics_payload = {
        "valid": dep_graph["valid"],
        "missing_dependencies": dep_graph.get("missing_dependencies") or [],
        "dependency_cycles": cycles,
        "dependency_cycle_resolutions": cycle_resolutions,
        "warnings": plan_warnings,
    }
    diagnostics_written = False
    if cycles or dep_graph.get("missing_dependencies") or plan_warnings:
        (output_dir / "dependency-diagnostics.json").write_text(
            json.dumps(diagnostics_payload, indent=2) + "\n", encoding="utf-8"
        )
        diagnostics_written = True

    if not dep_graph["valid"]:
        raise ValueError(
            f"Invalid feature dependency graph in plan (diagnostics written to {output_dir / 'dependency-diagnostics.json'}): {dep_graph}"
        )

    entries = sorted_entries
    plan: dict[str, Any] = {
        "schema_version": 1,
        "source_path": inventory.get("source_path"),
        "target_kind": target_kind,
        "target_path": str(target_path.resolve()) if target_path else None,
        "framework": fw_name,
        "framework_version": fw_version,
        "approval_required": True,
        "decisions_required_packages": decisions_required,
        "dependency_cycles": cycles,
        "dependency_cycle_resolutions": cycle_resolutions,
        "warnings": plan_warnings,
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
            "blade_views": len(blade_views),
            "rules": len(rules_files),
            "exceptions": len(exception_files),
            "modular_files": len(modular_files),
            "seeders": len(seeders_files),
            "factories": len(factories_files),
            "webhooks_inbound": len(wh.get("inbound_routes", [])),
            "policies": len(inventory.get("policies", [])),
            "gates": len(rp.get("gates", [])),
            "observers": len(inventory.get("observers", [])),
            "broadcast_channels": len(inventory.get("broadcast_channels", [])),
            "storage_disks": inventory.get("storage_disks", []),
        },
        "data_compatibility_warnings": list(data_compat.get("warnings") or []),
        "frontend_stack": fs,
        "rate_limiters": rate_limiters,
        "raw_sql_hazards": raw_sql_items,
        "api_serialization_contracts": serialization_contracts,
        "tenancy_and_databases": tenancy_db,
        "source_test_cases_count": len(((inventory.get("tests") or {}).get("cases") or [])),
        "discovered_target_skills": discovered_skill_names,
        "framework_intelligence_context": {
            "framework": fw_name,
            "toolchain_version": intel.get("toolchain_version"),
            "agents_md_present": intel.get("agents_md_present"),
            "agents_highlights": intel.get("agents_highlights"),
            "baseline_validation_commands": intel.get("baseline_validation_commands"),
            "referenced_docs": intel.get("referenced_docs"),
            "skills_summary": [
                {
                    "name": s.get("name"),
                    "description": s.get("description", ""),
                    "headings": s.get("headings") or [],
                }
                for s in intel.get("skills_list") or []
            ],
        },
        "package_discovery_timestamp": fresh_pkg_report["discovery_timestamp"],
        "package_discovery_evidence_path": "package-discovery-evidence.json",
        "package_discovery_diff": discovery_diff,
        "package_compatibility": pkg_assessments,
        "feature_dependency_graph": dep_graph,
        "features": entries,
    }
    if diagnostics_written:
        plan["dependency_diagnostics_path"] = "dependency-diagnostics.json"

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
        f"# Migration Plan: {inventory.get('app_name', 'app')} -> {fw_name}",
        "",
        f"- **Source Path**: `{plan['source_path']}`",
        f"- **Target Path**: `{plan['target_path'] or 'TBD (sibling directory)'}`",
        f"- **Target Framework**: `{fw_name}` (`{fw_version}`)",
        f"- **Database Continuity Driver**: `{plan['database_continuity']['driver']}`",
        f"- **Discovered Target Skills**: {', '.join(f'`{s}`' for s in discovered_skill_names) or 'Run inspect-framework after target initialization'}",
        f"- **Baseline Validation Commands**: {', '.join(f'`{c}`' for c in (intel.get('baseline_validation_commands') or [])) or 'None discovered'}",
        "",
    ]

    if intel.get("agents_highlights") or intel.get("referenced_docs"):
        md_lines.extend(["## Framework Intelligence Context", ""])
        if intel.get("agents_highlights"):
            md_lines.append(f"- **AGENTS.md Highlights**: {'; '.join(intel['agents_highlights'][:6])}")
        if intel.get("referenced_docs"):
            md_lines.append(f"- **Referenced Docs**: {', '.join(f'`{d}`' for d in intel['referenced_docs'][:10])}")
        md_lines.append("")

    if cycles or plan_warnings:
        md_lines.extend(["## Dependency Cycle Diagnostics", ""])
        for warn in plan_warnings:
            md_lines.append(f"- **Warning**: {warn}")
        for res in cycle_resolutions:
            md_lines.append(f"- **Cycle**: `{' -> '.join(res['cycle'])}` ({res['status']}): {res['resolution_strategy']}")
        md_lines.append("")

    md_lines.extend(["## Feature Backlog (Topological Dependency Order)", ""])
    for entry in entries:
        deps_str = ", ".join(f"`{d}`" for d in (entry.get("depends_on") or [])) or "None"
        skills_str = ", ".join(f"`{s}`" for s in ((entry.get("native_guidance") or {}).get("skills") or [])) or "None"
        db_objs_str = ", ".join(f"`{o}`" for o in (entry.get("required_database_objects") or [])) or "None"
        state_b_str = ", ".join(f"`{b}`" for b in (entry.get("required_state_boundaries") or [])) or "None"
        quirks_list = ((entry.get("quirk_policy") or {}).get("detected_quirks") or [])
        quirks_str = ", ".join(f"`{q}`" for q in quirks_list) or "None"
        pkg_str = ", ".join(f"`{p['package']}`" for p in (entry.get("package_usages") or [])) or "None"
        md_lines.extend(
            [
                f"### {entry['priority']}. `{entry['feature']}`",
                f"- **Depends on**: {deps_str}",
                f"- **Source files**: {', '.join(f'`{f}`' for f in entry['source']['files']) or 'None matched statically'}",
                f"- **Target artifacts**: {', '.join(f'`{f}`' for f in entry['target_artifacts'])}",
                f"- **Native skills**: {skills_str}",
                f"- **Required DB objects**: {db_objs_str}",
                f"- **Required state boundaries**: {state_b_str}",
                f"- **Linked packages**: {pkg_str}",
                f"- **Detected quirks**: {quirks_str}",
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
            "1. Developer reviews every feature, migration timeline, quirk policy, and package strategy above.",
            "2. Confirm package choices and run `state_manager.py approve-plan` before writing target code.",
            "3. Any new package, feature, schema change, or architectural deviation discovered during implementation must be surfaced and confirmed via `state_manager.py propose-scope-change` before proceeding.",
        ]
    )

    (output_dir / "migration-plan.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return plan


def _persisted_features_for_target(state: dict[str, Any], target: str) -> dict[str, dict[str, Any]]:
    by_target = (state.get("features_by_target") or {}).get(target)
    if isinstance(by_target, dict) and by_target:
        return {str(k): v for k, v in by_target.items() if isinstance(v, dict)}
    raw = state.get("features") or {}
    return {
        str(k): v
        for k, v in raw.items()
        if isinstance(v, dict) and v.get("target") in (None, target)
    }


def _compute_dependency_waves(features: list[dict[str, Any]]) -> list[list[str]]:
    by_name = {str(f["feature"]): f for f in features if f.get("feature")}
    remaining = set(by_name.keys())
    resolved: set[str] = set()
    waves: list[list[str]] = []
    while remaining:
        wave = sorted(
            fn
            for fn in remaining
            if all(str(d) in resolved for d in (by_name[fn].get("depends_on") or []) if str(d))
        )
        if not wave:
            break
        waves.append(wave)
        resolved.update(wave)
        remaining.difference_update(wave)
    return waves


def orchestrate_dependency_verified_features(
    workspace: Path,
    verifier_fn: Any,
    *,
    target_kind: str | None = None,
    skip_verified: bool = False,
    allow_implemented_deps: bool = False,
    phase: str = "verify",
    features_filter: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute feature migration or verification in topological dependency waves, blocking downstream dependents on upstream failures."""
    if str(ENGINE_DIR / "checkpoint-manager") not in sys.path:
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
            "verified_features": [],
            "implemented_features": [],
            "blocked_features": [str(f["feature"]) for f in features],
            "failed_features": [],
        }

    by_name = {str(f["feature"]): f for f in features}
    waves = _compute_dependency_waves(features)
    persisted_features = _persisted_features_for_target(state, target)
    filter_set = set(features_filter) if features_filter else None
    step_name = "orchestrate_implement" if phase == "implement" else "orchestrate_verify"
    allowed_dep_statuses = {"verified", "implemented"} if allow_implemented_deps else {"verified"}

    if dry_run:
        return {
            "status": "dry_run",
            "target": target,
            "phase": phase,
            "dry_run": True,
            "dependency_graph": graph,
            "waves": waves,
            "execution_order": [],
            "persisted_statuses": {
                fn: str((persisted_features.get(fn) or {}).get("status") or "unverified")
                for fn in by_name
            },
            "results": {},
            "verified_features": [],
            "implemented_features": [],
            "blocked_features": [],
            "failed_features": [],
        }

    execution_order: list[str] = []
    results: dict[str, dict[str, Any]] = {}
    verified_features: list[str] = []
    implemented_features: list[str] = []
    blocked_features: list[str] = []
    failed_features: list[str] = []
    journal_path = ws / ".laravel-migrate" / "progress" / "journal.jsonl"

    def _effective_dep_status(dep_name: str) -> str:
        if dep_name in results:
            return str(results[dep_name].get("status") or "unverified")
        return str((persisted_features.get(dep_name) or {}).get("status") or "unverified")

    for wave in waves:
        for fn in wave:
            entry = by_name[fn]
            persisted_status = str((persisted_features.get(fn) or {}).get("status") or "")
            deps = [str(d) for d in (entry.get("depends_on") or []) if str(d)]
            bad_deps = [d for d in deps if _effective_dep_status(d) not in allowed_dep_statuses]
            if bad_deps:
                dep_details = ", ".join(f"{d} ({_effective_dep_status(d)})" for d in bad_deps)
                reason = f"Blocked by upstream dependencies not ready: {dep_details}"
                state_mod.complete_feature_checkpoint(
                    ws, fn, step_name, status="blocked", notes=reason, target=target
                )
                results[fn] = {
                    "feature": fn,
                    "status": "blocked",
                    "blocked_by": bad_deps,
                    "executed": False,
                    "notes": reason,
                }
                blocked_features.append(fn)
                continue

            if filter_set is not None and fn not in filter_set:
                results[fn] = {
                    "feature": fn,
                    "status": persisted_status or "unverified",
                    "executed": False,
                    "filtered_out": True,
                }
                continue

            if skip_verified and persisted_status == "verified":
                with state_mod.workspace_lock(ws, holder="orchestrate_skip"):
                    state_mod._append_journal_unlocked(
                        journal_path,
                        {
                            "event": "orchestrate_skip",
                            "target": target,
                            "feature_id": fn,
                            "step": step_name,
                            "status": "verified",
                            "ts": state_mod.utc_now(),
                        },
                    )
                results[fn] = {
                    "feature": fn,
                    "status": "verified",
                    "executed": False,
                    "skipped_already_verified": True,
                }
                verified_features.append(fn)
                continue

            state_mod.begin_feature_checkpoint(ws, fn, step_name, target=target)
            try:
                res = verifier_fn(entry)
                if isinstance(res, dict) and res.get("status"):
                    status_val = str(res["status"])
                elif isinstance(res, dict) and "passed" in res:
                    if res.get("passed"):
                        status_val = "implemented" if phase == "implement" else "verified"
                    else:
                        status_val = "failed"
                else:
                    status_val = "failed"
                notes = str((res or {}).get("notes") or f"Orchestrated result ({phase}): {status_val}")
            except Exception as exc:
                res = {"error": str(exc)}
                status_val = "failed"
                notes = f"Orchestration execution error: {exc}"

            if status_val not in ("verified", "implemented", "partially_verified", "unverified", "failed", "blocked"):
                status_val = "failed"

            state_mod.complete_feature_checkpoint(
                ws, fn, step_name, status=status_val, notes=notes, target=target
            )
            results[fn] = {"feature": fn, "status": status_val, "executed": True, **(res or {})}
            execution_order.append(fn)
            if status_val == "verified":
                verified_features.append(fn)
            elif status_val == "implemented":
                implemented_features.append(fn)
            elif status_val == "blocked":
                blocked_features.append(fn)
            else:
                failed_features.append(fn)

    if failed_features:
        overall = "failed"
    elif blocked_features:
        overall = "blocked"
    elif implemented_features and not verified_features:
        overall = "implemented"
    elif implemented_features:
        overall = "implemented"
    elif len(verified_features) == len(features) or (filter_set is not None and len(execution_order) > 0):
        overall = "verified"
    else:
        overall = "blocked"

    return {
        "status": overall,
        "target": target,
        "phase": phase,
        "dependency_graph": graph,
        "waves": waves,
        "execution_order": execution_order,
        "results": results,
        "verified_features": verified_features,
        "implemented_features": implemented_features,
        "blocked_features": blocked_features,
        "failed_features": failed_features,
    }


def _run_orchestrate_cli(args: argparse.Namespace) -> int:
    if str(ENGINE_DIR / "checkpoint-manager") not in sys.path:
        sys.path.insert(0, str(ENGINE_DIR / "checkpoint-manager"))
    if str(ENGINE_DIR / "target-adapters") not in sys.path:
        sys.path.insert(0, str(ENGINE_DIR / "target-adapters"))
    import state_manager as state_mod  # noqa: E402
    from adapter import run_native_quality_gates  # noqa: E402

    ws = Path(args.workspace or ".").resolve()
    st = state_mod.load_state(ws)
    tgt_kind = args.target or str(st.get("active_target") or "go")
    tgt_meta = (st.get("targets") or {}).get(tgt_kind) or {}
    tgt_dir = Path(tgt_meta["path"]) if isinstance(tgt_meta, dict) and tgt_meta.get("path") else ws
    phase = str(args.phase or "verify")
    allow_impl_deps = bool(args.allow_implemented_deps or phase == "implement")

    def _cli_verifier(entry: dict[str, Any]) -> dict[str, Any]:
        feat_id = str(entry.get("feature") or "")
        if args.verify_cmd:
            cmd_str = args.verify_cmd.replace("{feature}", feat_id).replace("{target}", tgt_kind)
            env = {
                **os.environ,
                "LARAVEL_MIGRATE_FEATURE": feat_id,
                "LARAVEL_MIGRATE_TARGET": tgt_kind,
                "LARAVEL_MIGRATE_PHASE": phase,
                "LARAVEL_MIGRATE_WORKSPACE": str(ws),
                "LARAVEL_MIGRATE_TARGET_PATH": str(tgt_dir),
            }
            proc = subprocess.run(
                shlex.split(cmd_str),
                cwd=str(tgt_dir if tgt_dir.is_dir() else ws),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            ok = proc.returncode == 0
            out_status = ("implemented" if phase == "implement" else "verified") if ok else "failed"
            return {
                "status": out_status,
                "passed": ok,
                "exit_code": proc.returncode,
                "notes": (proc.stdout or proc.stderr or "").strip()[:300] or f"exit_code={proc.returncode}",
            }
        if tgt_dir.is_dir():
            gates = run_native_quality_gates(tgt_dir, tgt_kind, workspace=ws)
            ok = gates.get("overall_status") == "passed"
            out_status = ("implemented" if phase == "implement" else "verified") if ok else "failed"
            return {
                "status": out_status,
                "passed": ok,
                "notes": f"native_gates={gates.get('overall_status')}",
            }
        return {
            "status": "failed",
            "passed": False,
            "notes": f"No --verify-cmd provided and target directory missing: {tgt_dir}",
        }

    res = orchestrate_dependency_verified_features(
        ws,
        _cli_verifier,
        target_kind=tgt_kind,
        skip_verified=bool(args.skip_verified),
        allow_implemented_deps=allow_impl_deps,
        phase=phase,
        features_filter=list(args.feature or []) or None,
        dry_run=bool(args.dry_run),
    )

    if not args.dry_run:
        out_path = (
            Path(args.output)
            if args.output
            else (ws / ".laravel-migrate" / "verification" / tgt_kind / "wave-orchestration.json")
        )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(res, indent=2))
    return 0 if res.get("status") in ("verified", "implemented", "dry_run") else 1


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "orchestrate":
        raw_argv = ["--orchestrate", *raw_argv[1:]]
    elif raw_argv and raw_argv[0] == "plan":
        raw_argv = raw_argv[1:]

    parser = argparse.ArgumentParser(description="Generate framework-native migration plan or execute dependency waves.")
    parser.add_argument("--orchestrate", action="store_true", help="Execute feature waves in topological dependency order.")
    parser.add_argument("--audit-dir")
    parser.add_argument("--framework-intel")
    parser.add_argument("--contracts-dir")
    parser.add_argument("--target")
    parser.add_argument("--workspace")
    parser.add_argument("--target-path")
    parser.add_argument("--source", help="Optional PHP source root override for fresh planning-time package usage scan.")
    parser.add_argument("--check-versions", action="store_true", help="Verify candidates online against registries, GitHub, OSV.dev, and ClearlyDefined.")
    parser.add_argument("--discover", action="store_true", help="Run live capability-based package discovery at planning time.")
    parser.add_argument("--candidates", help="Optional JSON file mapping PHP packages to candidate specs for verification.")
    parser.add_argument("--strict-cycles", action="store_true", help="Fail instead of resolving soft dependency cycles.")
    parser.add_argument("--phase", choices=["verify", "implement"], default="verify", help="Wave orchestration phase.")
    parser.add_argument("--verify-cmd", help="Command template executed per dependency-ready feature during --orchestrate.")
    parser.add_argument("--skip-verified", action="store_true", help="Skip features already marked verified in state.json.")
    parser.add_argument("--allow-implemented-deps", action="store_true", help="Allow downstream waves when upstream deps are implemented.")
    parser.add_argument("--feature", action="append", help="Filter orchestration to specific feature(s).")
    parser.add_argument("--dry-run", action="store_true", help="Print computed dependency waves without executing or mutating state.")
    parser.add_argument("--output")
    args = parser.parse_args(raw_argv)

    if args.orchestrate:
        return _run_orchestrate_cli(args)

    missing = [
        flag
        for flag, val in (
            ("--audit-dir", args.audit_dir),
            ("--framework-intel", args.framework_intel),
            ("--contracts-dir", args.contracts_dir),
            ("--target", args.target),
            ("--output", args.output),
        )
        if not val
    ]
    if missing:
        parser.error(f"the following arguments are required for planning: {', '.join(missing)}")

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
        strict_cycles=bool(args.strict_cycles),
    )
    print(json.dumps({"features": len(plan["features"]), "framework_version": plan["framework_version"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
