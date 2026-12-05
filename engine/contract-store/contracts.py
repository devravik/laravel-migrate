#!/usr/bin/env python3
"""Contract schema & storage helpers for .laravel-migrate/contracts/ (M3 foundation)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


REQUIRED_PARITY_CHECKS = (
    "response_parity",
    "validation_parity",
    "authorization_parity",
    "database_delta_parity",
    "transaction_parity",
    "event_parity",
)


@dataclass
class ActionContract:
    """Observable behavioural contract for a migrated feature or route action."""

    contract_id: str
    feature: str
    method: str
    uri: str
    source_files: list[str] = field(default_factory=list)
    required_checks: list[str] = field(default_factory=lambda: list(REQUIRED_PARITY_CHECKS))
    expected_status: int = 200
    notes: str = ""


def save_contract(contracts_dir: Path, contract: ActionContract) -> Path:
    contracts_dir.mkdir(parents=True, exist_ok=True)
    safe_name = contract.contract_id.replace("/", "_")
    out_path = contracts_dir / f"{safe_name}.json"
    out_path.write_text(json.dumps(asdict(contract), indent=2) + "\n", encoding="utf-8")
    return out_path


def load_contracts(contracts_dir: Path) -> list[dict[str, Any]]:
    if not contracts_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(contracts_dir.glob("*.json")):
        items.append(json.loads(path.read_text(encoding="utf-8")))
    return items
