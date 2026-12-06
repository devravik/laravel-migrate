#!/usr/bin/env python3
"""Dynamic, capability-driven package advisor with deterministic ecosystem verification."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_ADVISOR_PKG_DIR = Path(__file__).resolve().parent.parent / "package-advisor"
if str(_ADVISOR_PKG_DIR) not in sys.path:
    sys.path.insert(0, str(_ADVISOR_PKG_DIR))

from analyzer.capability_extractor import extract_capabilities, register_capability_rule  # noqa: E402
from analyzer.composer import (  # noqa: E402
    CORE_FRAMEWORK_RULES,
    extract_composer_lock_metadata,
    infer_php_namespaces,
)
from analyzer.usage_scanner import collect_source_corpus, scan_package_usage  # noqa: E402
from discovery.github import extract_github_slug, fetch_github_metadata  # noqa: E402
from discovery.go_ecosystem import fetch_go_module_metadata, search_go_packages  # noqa: E402
from discovery.providers import (  # noqa: E402
    fetch_vcs_metadata,
    list_registered_ecosystems,
    register_advisory_provider,
    register_ecosystem_provider,
    register_vcs_provider,
)
from discovery.rust_ecosystem import fetch_rust_crate_metadata, search_rust_crates  # noqa: E402
from recommendation import DECISION_HIERARCHY  # noqa: E402
from recommendation.advisor import (  # noqa: E402
    MANDATORY_CRITERIA,
    assess_packages,
    evaluate_single_package,
    lookup_latest_version,
)
from report.renderer import compute_discovery_diff, render_package_report_markdown  # noqa: E402
from verification.compatibility import check_toolchain_compatibility, evaluate_mandatory_criteria  # noqa: E402
from verification.license import fetch_clearlydefined_license, verify_license  # noqa: E402
from verification.maintenance import verify_maintenance  # noqa: E402
from verification.security import verify_security_osv  # noqa: E402


__all__ = [
    "CORE_FRAMEWORK_RULES",
    "DECISION_HIERARCHY",
    "MANDATORY_CRITERIA",
    "assess_packages",
    "check_toolchain_compatibility",
    "collect_source_corpus",
    "compute_discovery_diff",
    "evaluate_mandatory_criteria",
    "evaluate_single_package",
    "extract_capabilities",
    "extract_composer_lock_metadata",
    "extract_github_slug",
    "fetch_clearlydefined_license",
    "fetch_github_metadata",
    "fetch_go_module_metadata",
    "fetch_rust_crate_metadata",
    "fetch_vcs_metadata",
    "infer_php_namespaces",
    "list_registered_ecosystems",
    "lookup_latest_version",
    "register_advisory_provider",
    "register_capability_rule",
    "register_ecosystem_provider",
    "register_vcs_provider",
    "render_package_report_markdown",
    "scan_package_usage",
    "search_go_packages",
    "search_rust_crates",
    "verify_license",
    "verify_maintenance",
    "verify_security_osv",
]


def _load_target_toolchains(framework_intel_dir: Path | None) -> dict[str, str | None]:
    if framework_intel_dir is None or not framework_intel_dir.is_dir():
        return {}
    out: dict[str, str | None] = {}
    for fname in ("api-capabilities.json", "version.json"):
        fp = framework_intel_dir / fname
        if fp.is_file():
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                fw = str(data.get("framework") or "")
                ver = data.get("toolchain_version") or data.get("go_version") or data.get("rust_version")
                if "go" in fw and ver:
                    out["go"] = str(ver)
                elif "rust" in fw and ver:
                    out["rust"] = str(ver)
            except (OSError, json.JSONDecodeError):
                pass
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Analyze PHP third-party packages via capability extraction & deterministic Go/Rust verification."
    )
    parser.add_argument("--packages", required=True, help="Path to .laravel-migrate/audit/packages.json.")
    parser.add_argument("--source", help="Path to Laravel PHP source directory for actual usage scanning.")
    parser.add_argument("--discover", action="store_true", help="Discover Go/Rust candidates online via pkg.go.dev & crates.io.")
    parser.add_argument("--check-versions", action="store_true", help="Verify candidates online against registries, GitHub, OSV.dev, and ClearlyDefined.")
    parser.add_argument("--candidates", help="Optional JSON file mapping PHP packages to LLM-proposed Go/Rust candidates for deterministic verification.")
    parser.add_argument("--framework-intel", help="Optional .laravel-migrate/framework-intelligence/<target> directory.")
    parser.add_argument("--emit-discovery-briefs", action="store_true", help="Print structured capability briefs & search queries for LLM candidate research.")
    parser.add_argument("--output", help="Optional JSON output path.")
    args = parser.parse_args(argv)

    pkg_data = json.loads(Path(args.packages).read_text(encoding="utf-8"))
    candidate_specs: dict[str, Any] | None = None
    if args.candidates:
        candidate_specs = json.loads(Path(args.candidates).read_text(encoding="utf-8"))

    toolchains = _load_target_toolchains(Path(args.framework_intel) if args.framework_intel else None)
    report = assess_packages(
        pkg_data,
        source_dir=Path(args.source) if args.source else None,
        check_versions=bool(args.check_versions),
        discover=bool(args.discover),
        candidate_specs=candidate_specs,
        target_toolchains=toolchains,
    )

    output_payload: dict[str, Any] = report
    if args.emit_discovery_briefs:
        output_payload = {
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
                if item.get("classification") not in ("runtime_replaced", "runtime_extension", "not_required", "dev_only_review")
            ],
        }

    encoded = json.dumps(output_payload, indent=2) + "\n"
    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(encoded, encoding="utf-8")
    print(encoded.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
