#!/usr/bin/env python3
"""Contract schema & storage helpers for .laravel-migrate/contracts/ (M3)."""

from __future__ import annotations

import json
import re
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
class HttpRequestSpec:
    method: str = "GET"
    uri: str = "/"
    headers: dict[str, str] = field(default_factory=dict)
    query: dict[str, str] = field(default_factory=dict)
    json_body: dict[str, Any] | list[Any] | None = None
    form_body: dict[str, str] | None = None


@dataclass
class HttpExpectation:
    status: int = 200
    content_type_prefix: str = "application/json"
    redirect_location: str | None = None
    json_schema: Any = None
    json_body: Any = None
    validation_error_keys: list[str] = field(default_factory=list)
    required_headers: list[str] = field(default_factory=list)
    volatile_fields: list[str] = field(
        default_factory=lambda: ["id", "uuid", "created_at", "updated_at", "timestamp"]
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
    request: dict[str, Any] = field(default_factory=dict)
    expected_response: dict[str, Any] = field(default_factory=dict)
    auth_required: bool = False
    policy_abilities: list[str] = field(default_factory=list)
    expected_db_tables: list[str] = field(default_factory=list)
    expected_events_or_jobs: list[str] = field(default_factory=list)
    capture_mode: str = "static"
    notes: str = ""


def _safe_filename(contract_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", contract_id).strip("_") or "contract"


def save_contract(contracts_dir: Path, contract: ActionContract | dict[str, Any]) -> Path:
    contracts_dir.mkdir(parents=True, exist_ok=True)
    payload = asdict(contract) if isinstance(contract, ActionContract) else dict(contract)
    out_path = contracts_dir / f"{_safe_filename(str(payload['contract_id']))}.json"
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return out_path


def load_contracts(contracts_dir: Path) -> list[dict[str, Any]]:
    if not contracts_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(contracts_dir.glob("*.json")):
        if path.name == "index.json":
            continue
        items.append(json.loads(path.read_text(encoding="utf-8")))
    return items


def write_contract_index(contracts_dir: Path) -> Path:
    contracts = load_contracts(contracts_dir)
    index = {
        "schema_version": 1,
        "count": len(contracts),
        "contracts": [
            {
                "contract_id": c.get("contract_id"),
                "feature": c.get("feature"),
                "method": c.get("method"),
                "uri": c.get("uri"),
                "capture_mode": c.get("capture_mode", "static"),
                "expected_status": c.get("expected_status"),
            }
            for c in contracts
        ],
    }
    out = contracts_dir / "index.json"
    out.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
    return out
