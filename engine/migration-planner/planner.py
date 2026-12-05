#!/usr/bin/env python3
"""M4/M5 Framework-Native Migration Planner & Package Compatibility Analyzer."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any


KNOWN_PACKAGE_CAPABILITIES: dict[str, dict[str, str]] = {
    "php": {"classification": "runtime_replaced", "note": "Replaced by compiled Go or Rust binary."},
    "laravel/framework": {"classification": "native_builtin", "note": "Covered by Laravel Go / Laravel Rust core."},
    "laravel/sanctum": {"classification": "native_review", "note": "Verify token/session auth APIs in target auth-and-authorization skill."},
    "laravel/breeze": {"classification": "native_review", "note": "Port auth routes/Inertia pages using target auth & frontend skills."},
    "laravel/horizon": {"classification": "custom_port_required", "note": "Dashboard UI has no automatic 1:1 port; use target queue worker metrics."},
    "laravel/tinker": {"classification": "not_required", "note": "Interactive PHP REPL not required in compiled target."},
    "inertiajs/inertia-laravel": {"classification": "native_builtin", "note": "Supported via target inertia-frontend skill."},
    "spatie/laravel-permission": {"classification": "custom_port_required", "note": "Port roles/permissions tables via database continuity & target policies."},
    "laravel/cashier": {"classification": "needs_review_or_unsupported", "note": "Stripe/Paddle billing webhooks & SDK require explicit native port."},
}


def analyze_package_compatibility(packages_json: dict[str, Any]) -> list[dict[str, str]]:
    """Classify PHP Composer packages transparently without guessing unsupported equivalents."""
    require = (packages_json.get("composer") or {}).get("require") or {}
    assessments: list[dict[str, str]] = []
    for pkg, meta in sorted(require.items()):
        if pkg.startswith("ext-"):
            assessments.append(
                {
                    "package": pkg,
                    "constraint": str(meta.get("constraint", "")),
                    "classification": "runtime_extension",
                    "note": "PHP extension; verify native stdlib/crate equivalent if feature uses it.",
                }
            )
            continue
        known = KNOWN_PACKAGE_CAPABILITIES.get(pkg)
        if known:
            assessments.append(
                {
                    "package": pkg,
                    "constraint": str(meta.get("constraint", "")),
                    **known,
                }
            )
        else:
            assessments.append(
                {
                    "package": pkg,
                    "constraint": str(meta.get("constraint", "")),
                    "classification": "needs_review_or_unsupported",
                    "note": "No verified automatic replacement in registry; review manually before planning.",
                }
            )
    return assessments


def _slug_from_uri(uri: str) -> str:
    clean = uri.strip("/").split("?")[0]
    if not clean:
        return "root"
    parts = [p for p in clean.split("/") if p and not p.startswith("{")]
    if parts and parts[0] in ("api", "v1", "v2") and len(parts) > 1:
        parts = parts[1:]
    return re.sub(r"[^a-z0-9_]+", "_", (parts[0] if parts else "root").lower()).strip("_") or "root"


def _match_files(files: list[str], token: str) -> list[str]:
    singular = token.rstrip("s")
    return [
        f
        for f in files
        if token in f.lower() or (singular and singular in f.lower())
    ]


def build_feature_plan_entry(
    feature: str,
    target_kind: str,
    framework_version: str,
    source_files: list[str],
    native_skills: list[str],
    contract_ids: list[str],
    target_files: list[str],
    priority: int,
) -> dict[str, Any]:
    return {
        "feature": feature,
        "priority": priority,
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
    }


def generate_migration_plan(
    audit_dir: Path,
    framework_intel_dir: Path,
    contracts_dir: Path,
    target_kind: str,
    output_dir: Path,
    target_path: Path | None = None,
) -> dict[str, Any]:
    """Generate dependency-ordered Go or Rust native migration plan."""
    if target_kind not in ("go", "rust"):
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
        + inventory.get("models", [])
        + inventory.get("policies", [])
        + inventory.get("services", [])
        + inventory.get("jobs", [])
        + inventory.get("events", [])
        + inventory.get("listeners", [])
    )

    entries: list[dict[str, Any]] = []
    for idx, feat in enumerate(ordered_features, start=1):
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
        else:
            target_files = [
                f"src/http/handlers/{feat}.rs",
                f"src/models/{feat.rstrip('s') or feat}.rs",
                f"tests/{feat}_test.rs",
            ]

        entries.append(
            build_feature_plan_entry(
                feature=feat,
                target_kind=target_kind,
                framework_version=fw_version,
                source_files=matched_src,
                native_skills=discovered_skill_names,
                contract_ids=feat_contracts,
                target_files=target_files,
                priority=idx,
            )
        )

    pkg_assessments = analyze_package_compatibility(packages)
    plan = {
        "schema_version": 1,
        "source_path": inventory.get("source_path"),
        "target_kind": target_kind,
        "target_path": str(target_path.resolve()) if target_path else None,
        "framework": f"laravel-{target_kind}",
        "framework_version": fw_version,
        "database_continuity": {
            "driver": (database.get("env_metadata") or {}).get("DB_CONNECTION", "unknown"),
            "tables_to_preserve": database.get("created_tables", []),
        },
        "discovered_target_skills": discovered_skill_names,
        "package_compatibility": pkg_assessments,
        "features": entries,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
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

    md_lines.extend(["## Package Compatibility Assessment", "", "| Package | Classification | Notes |", "| :--- | :--- | :--- |"])
    for p in pkg_assessments:
        md_lines.append(f"| `{p['package']}` | `{p['classification']}` | {p['note']} |")

    (output_dir / "migration-plan.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate framework-native Go/Rust migration plan.")
    parser.add_argument("--audit-dir", required=True)
    parser.add_argument("--framework-intel", required=True)
    parser.add_argument("--contracts-dir", required=True)
    parser.add_argument("--target", required=True, choices=["go", "rust"])
    parser.add_argument("--target-path")
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)

    plan = generate_migration_plan(
        Path(args.audit_dir),
        Path(args.framework_intel),
        Path(args.contracts_dir),
        args.target,
        Path(args.output),
        Path(args.target_path) if args.target_path else None,
    )
    print(json.dumps({"features": len(plan["features"]), "framework_version": plan["framework_version"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
