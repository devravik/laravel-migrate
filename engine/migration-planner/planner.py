#!/usr/bin/env python3
"""Feature migration plan schema & generator scaffold (M2/M3 foundation)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def build_feature_plan_entry(
    feature: str,
    target_kind: str,
    framework_version: str,
    source_files: list[str],
    native_skills: list[str],
    contract_id: str,
) -> dict[str, Any]:
    return {
        "feature": feature,
        "source": {"files": source_files},
        "behaviour_contract": {
            "id": contract_id,
            "required_checks": [
                "response_parity",
                "validation_parity",
                "authorization_parity",
                "database_delta_parity",
                "transaction_parity",
                "event_parity",
            ],
        },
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


def write_plan(output_dir: Path, target_kind: str, entries: list[dict[str, Any]]) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    out = output_dir / "plan.json"
    payload = {
        "schema_version": 1,
        "target": f"laravel-{target_kind}",
        "features": entries,
    }
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return out
