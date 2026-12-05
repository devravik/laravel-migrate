#!/usr/bin/env python3
"""M6 Final Parity Report Aggregator."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def _load_optional(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def build_parity_report(workspace: Path, output_dir: Path | None = None) -> dict[str, Any]:
    """Aggregate audit, framework intelligence, gates, contracts, and deployment into a parity report."""
    ws = workspace.resolve()
    mig = ws / ".laravel-migrate"
    state = _load_optional(mig / "state.json") or {}
    diff = _load_optional(mig / "verification" / "differential-results.json")
    gates = _load_optional(mig / "verification" / "native-gates.json")
    dep = _load_optional(mig / "verification" / "deployment-check.json")
    db_cmp = _load_optional(mig / "verification" / "database-parity.json")

    component_statuses = {
        "native_gates": (gates or {}).get("overall_status", "unverified"),
        "differential_contracts": (diff or {}).get("overall_status", "unverified"),
        "database_parity": (
            "verified"
            if db_cmp and db_cmp.get("parity") is True and db_cmp.get("compatible", True)
            else ("failed" if db_cmp else "unverified")
        ),
        "deployment_readiness": (dep or {}).get("status", "unverified"),
    }

    vals = set(component_statuses.values())
    if "failed" in vals:
        overall = "failed"
    elif "blocked" in vals:
        overall = "blocked"
    elif vals == {"verified"} or vals == {"passed", "verified"}:
        overall = "verified"
    elif "verified" in vals or "passed" in vals or "partially_verified" in vals:
        overall = "partially_verified"
    else:
        overall = "unverified"

    report = {
        "schema_version": 1,
        "workspace_root": str(ws),
        "active_target": state.get("active_target"),
        "overall_status": overall,
        "gates": component_statuses,
        "features": state.get("features", {}),
    }

    md_lines = [
        "# Laravel Migrate — Parity & Readiness Report",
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
    (target_out / "parity-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (target_out / "parity-report.md").write_text(md_text, encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build final parity and readiness report.")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--output")
    args = parser.parse_args(argv)

    rep = build_parity_report(
        Path(args.workspace),
        Path(args.output) if args.output else None,
    )
    print(json.dumps({"overall_status": rep["overall_status"], "gates": rep["gates"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
