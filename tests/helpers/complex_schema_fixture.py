"""Shared complex multi-table schema & FormRequest audit fixture."""

from __future__ import annotations

import json
from pathlib import Path


def write_complex_audit(ws: Path) -> Path:
    audit_dir = ws / ".laravel-migrate" / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    (audit_dir / "inventory.json").write_text(
        json.dumps(
            {
                "routes": [
                    {"method": "GET", "uri": "/api/adjustments", "controller": "AdjustmentController@index"},
                    {"method": "POST", "uri": "/api/adjustments", "controller": "AdjustmentController@store"},
                    {"method": "PUT", "uri": "/api/adjustments/{id}", "controller": "AdjustmentController@update"},
                    {"method": "POST", "uri": "/api/webhooks/stripe", "controller": "WebhookController@stripe"},
                    {"method": "GET", "uri": "/api/legacy-export", "controller": "LegacyController@export"},
                ],
                "request_rules": {
                    "StoreAdjustmentRequest": {
                        "tenant_id": "required|integer|min:1",
                        "delta": "required|integer|min:-100",
                        "kind": "required|string",
                        "reason_code": "nullable|required_if:kind,override",
                        "notes": "nullable|string|max:500",
                        "metadata": "sometimes|json",
                        "approved_by": "present",
                        "internal_ref": "prohibited",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (audit_dir / "database.json").write_text(
        json.dumps(
            {
                "effective_schema": {
                    "tables": {
                        "users": {
                            "primary_key": ["id"],
                            "columns": {
                                "id": {"type": "BIGINT", "notnull": True},
                                "name": {"type": "VARCHAR(255)", "notnull": True},
                                "email": {"type": "VARCHAR(255)", "notnull": True},
                                "tenant_id": {"type": "BIGINT", "notnull": False},
                                "account_type": {"type": "VARCHAR(32)", "notnull": True, "default": "'standard'"},
                                "is_active": {"type": "TINYINT(1)", "notnull": True, "default": "1"},
                            },
                            "indexes": [
                                {"columns": ["tenant_id", "email"], "unique": True, "name": "users_tenant_email_unique"}
                            ],
                            "foreign_keys": [],
                        },
                        "tenants": {
                            "primary_key": ["id"],
                            "columns": {
                                "id": {"type": "UUID", "notnull": True, "default": "gen_random_uuid()"},
                                "slug": {"type": "VARCHAR(64)", "notnull": True},
                                "lead_account_id": {"type": "VARCHAR(36)", "notnull": False},
                                "created_at": {"type": "TIMESTAMPTZ", "notnull": False, "default": "CURRENT_TIMESTAMP"},
                                "updated_at": {"type": "TIMESTAMPTZ", "notnull": False, "default": "CURRENT_TIMESTAMP"},
                            },
                            "indexes": [
                                {"columns": ["slug"], "unique": True, "where": "deleted_at IS NULL", "name": "tenants_active_slug_uidx"}
                            ],
                            "foreign_keys": [
                                {"columns": ["lead_account_id"], "table": "accounts", "references": ["code"], "on_delete": "SET NULL"}
                            ],
                        },
                        "accounts": {
                            "primary_key": ["tenant_id", "account_id"],
                            "columns": {
                                "tenant_id": {"type": "UUID", "notnull": True},
                                "account_id": {"type": "BIGINT UNSIGNED", "notnull": True},
                                "code": {"type": "VARCHAR(32)", "notnull": True},
                                "balance_cents": {"type": "INTEGER", "notnull": True, "default": "0"},
                                "status": {"type": "ENUM('open','frozen')", "notnull": True, "default": "'open'"},
                            },
                            "indexes": [
                                {"columns": ["code"], "unique": True},
                                {"columns": ["tenant_id", "code"], "unique": True, "deferrable": True, "name": "accounts_tenant_code_def"},
                                {"columns": ["tenant_id", "status", "account_id"], "unique": False, "name": "accounts_lookup_idx"},
                            ],
                            "foreign_keys": [
                                {"columns": ["tenant_id"], "table": "tenants", "references": ["id"], "on_delete": "CASCADE"}
                            ],
                        },
                        "adjustments": {
                            "primary_key": ["id"],
                            "columns": {
                                "id": {"type": "UUID", "notnull": True, "default": "gen_random_uuid()"},
                                "tenant_id": {"type": "UUID", "notnull": True},
                                "account_id": {"type": "BIGINT UNSIGNED", "notnull": True},
                                "delta": {"type": "INTEGER", "notnull": True, "default": "0"},
                                "retry_count": {"type": "INTEGER", "notnull": True, "default": "0"},
                                "kind": {"type": "VARCHAR(32)", "notnull": True},
                                "reason_code": {"type": "VARCHAR(64)", "notnull": False},
                                "notes": {"type": "TEXT", "notnull": False},
                                "optional_memo": {"type": "VARCHAR(255)", "notnull": False},
                                "metadata": {"type": "JSONB", "notnull": False},
                                "approved_by": {"type": "VARCHAR(64)", "notnull": False},
                                "internal_ref": {"type": "VARCHAR(64)", "notnull": False},
                                "raw_blob": {"type": "BYTEA", "notnull": False},
                                "created_at": {"type": "TIMESTAMP", "notnull": False},
                                "updated_at": {"type": "TIMESTAMP", "notnull": False},
                            },
                            "indexes": [
                                {"columns": ["tenant_id", "kind"], "unique": False}
                            ],
                            "foreign_keys": [
                                {
                                    "columns": ["tenant_id", "account_id"],
                                    "table": "accounts",
                                    "references": ["tenant_id", "account_id"],
                                    "on_delete": "CASCADE",
                                    "on_update": "RESTRICT",
                                }
                            ],
                            "checks": [{"name": "adjustments_kind_nonempty", "condition": "kind <> ''"}],
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return audit_dir
