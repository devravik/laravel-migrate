"""M65 & M67: Live PostgreSQL 16 schema execution, constraints, partial/expression indexes, generated columns, rollback & Go/Rust catalog parity."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.parse
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


scaffold_mod = _load("m65_scaffold", "engine/target-adapters/scaffold_target.py")
db_mod = _load("m65_db", "engine/database-comparator/compare_database.py")


class TestM65LiveSchemaExecution(unittest.TestCase):
    def test_m65_m67_live_schema_execution_constraints_rollback_and_rust_parity(self) -> None:
        pg_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not pg_dsn:
            self.skipTest("Set TEST_POSTGRES_DSN to run live M65/M67 schema execution & catalog parity test.")
        for tool in ("laravel", "go", "cargo", "psql"):
            if not shutil.which(tool):
                self.skipTest(f"Missing required toolchain: {tool}")

        parsed = urllib.parse.urlparse(pg_dsn)
        base_url = f"postgresql://{parsed.username or 'laravel'}:{parsed.password or 'secret'}@{parsed.hostname or '127.0.0.1'}:{parsed.port or 5432}"
        psql = shutil.which("psql")
        assert psql is not None
        go_db = "lm_m65_go"
        rust_db = "lm_m65_rust"
        go_dsn = f"{base_url}/{go_db}"
        rust_dsn = f"{base_url}/{rust_db}"
        for dbn in (go_db, rust_db):
            subprocess.run([psql, pg_dsn, "-v", "ON_ERROR_STOP=1", "-c", f'DROP DATABASE IF EXISTS "{dbn}";'], check=True, capture_output=True)
            subprocess.run([psql, pg_dsn, "-v", "ON_ERROR_STOP=1", "-c", f'CREATE DATABASE "{dbn}";'], check=True, capture_output=True)

        net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                audit_dir = ws / ".laravel-migrate" / "audit"
                audit_dir.mkdir(parents=True, exist_ok=True)
                (audit_dir / "inventory.json").write_text(
                    json.dumps(
                        {
                            "routes": [
                                {"method": "GET", "uri": "/api/adjustments", "controller": "AdjustmentController@index"},
                                {"method": "POST", "uri": "/api/adjustments", "controller": "AdjustmentController@store"},
                            ],
                            "request_rules": {
                                "StoreAdjustmentRequest": {
                                    "tenant_id": "required|uuid",
                                    "account_id": "required|integer|min:1",
                                    "delta": "required|integer|min:-500",
                                    "kind": "required|string|max:32",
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
                                "tenants": {
                                    "primary_key": ["id"],
                                    "columns": {
                                        "id": {"type": "UUID", "notnull": True, "default": "gen_random_uuid()"},
                                        "slug": {"type": "VARCHAR(64)", "notnull": True},
                                        "deleted_at": {"type": "TIMESTAMP", "notnull": False},
                                        "created_at": {"type": "TIMESTAMP", "notnull": False},
                                        "updated_at": {"type": "TIMESTAMP", "notnull": False},
                                    },
                                    "indexes": [
                                        {"columns": ["slug"], "unique": True, "where": "deleted_at IS NULL", "name": "tenants_active_slug_uidx"}
                                    ],
                                    "foreign_keys": [],
                                },
                                "accounts": {
                                    "primary_key": ["tenant_id", "account_id"],
                                    "columns": {
                                        "tenant_id": {"type": "UUID", "notnull": True},
                                        "account_id": {"type": "BIGINT", "notnull": True},
                                        "code": {"type": "VARCHAR(32)", "notnull": True},
                                        "status": {"type": "VARCHAR(24)", "notnull": True, "default": "'open'"},
                                        "balance_cents": {"type": "INTEGER", "notnull": True, "default": "0"},
                                    },
                                    "indexes": [
                                        {"columns": ["code"], "unique": True},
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
                                        "account_id": {"type": "BIGINT", "notnull": True},
                                        "delta": {"type": "INTEGER", "notnull": True},
                                        "abs_delta": {"type": "INTEGER", "notnull": False, "stored_as": "ABS(delta)"},
                                        "kind": {"type": "VARCHAR(32)", "notnull": True},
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
                                    "checks": [{"name": "adjustments_delta_nonzero", "condition": "delta <> 0"}],
                                },
                            }
                        }
                    ),
                    encoding="utf-8",
                )

                go_dir = ws / "schema-go"
                rust_dir = ws / "schema-rust"
                subprocess.run(["laravel", "new", "schema-go", "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True)
                subprocess.run(["laravel", "new", "schema-rust", "--rust"], cwd=str(ws), env=net_env, check=True, capture_output=True)

                scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)
                scaffold_mod.generate_from_audit(audit_dir, rust_dir, "rust", allow_overwrite=True)

                (go_dir / ".env").write_text(
                    f"APP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\nDATABASE_URL={go_dsn}\n",
                    encoding="utf-8",
                )
                (rust_dir / ".env").write_text(
                    f"APP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\nDATABASE_URL={rust_dsn}\n",
                    encoding="utf-8",
                )

                # Execute Go migrations live against PostgreSQL 16
                mig_go = subprocess.run(["go", "run", ".", "migrate"], cwd=str(go_dir), env={**net_env, "DATABASE_URL": go_dsn}, capture_output=True, text=True, check=False)
                self.assertEqual(mig_go.returncode, 0, f"M65 Go migrate failed:\n{mig_go.stdout}\n{mig_go.stderr}")

                # Compile & execute Rust migrations live against PostgreSQL 16
                mig_rs = subprocess.run(["cargo", "run", "--", "migrate"], cwd=str(rust_dir), env={**net_env, "DATABASE_URL": rust_dsn}, capture_output=True, text=True, check=False)
                self.assertEqual(mig_rs.returncode, 0, f"M67 Rust migrate failed:\n{mig_rs.stdout}\n{mig_rs.stderr}")

                # Verify PostgreSQL catalog & behavior on Go & Rust DBs
                go_snap = db_mod.snapshot_postgres(go_dsn)
                rust_snap = db_mod.snapshot_postgres(rust_dsn)
                for tbl in ("tenants", "accounts", "adjustments"):
                    self.assertIn(tbl, go_snap["schema"], go_snap["schema"].keys())
                    self.assertIn(tbl, rust_snap["schema"], rust_snap["schema"].keys())

                # Valid insert + generated column verification + constraint violations on live PostgreSQL
                tid = "11111111-1111-4111-8111-111111111111"
                aid = "22222222-2222-4222-8222-222222222222"
                subprocess.run(
                    [
                        psql,
                        go_dsn,
                        "-v",
                        "ON_ERROR_STOP=1",
                        "-c",
                        f"INSERT INTO tenants (id, slug) VALUES ('{tid}', 'acme');"
                        f"INSERT INTO accounts (tenant_id, account_id, code) VALUES ('{tid}', 10, 'ACT-10');"
                        f"INSERT INTO adjustments (id, tenant_id, account_id, delta, kind) VALUES ('{aid}', '{tid}', 10, -25, 'credit');",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                abs_val = subprocess.run(
                    [psql, go_dsn, "-At", "-c", f"SELECT abs_delta FROM adjustments WHERE id = '{aid}';"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                self.assertEqual(abs_val, "25")

                # Partial unique index allows reusing slug if previous row is soft-deleted, rejects active duplicate
                dup_active = subprocess.run(
                    [psql, go_dsn, "-v", "ON_ERROR_STOP=1", "-c", "INSERT INTO tenants (id, slug) VALUES ('33333333-3333-4333-8333-333333333333', 'acme');"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(dup_active.returncode, 0, "Expected partial unique index violation for active duplicate slug")
                subprocess.run(
                    [
                        psql,
                        go_dsn,
                        "-v",
                        "ON_ERROR_STOP=1",
                        "-c",
                        "INSERT INTO tenants (id, slug, deleted_at) VALUES ('44444444-4444-4444-8444-444444444444', 'soft-only', NOW());"
                        "INSERT INTO tenants (id, slug) VALUES ('55555555-5555-4555-8555-555555555555', 'soft-only');",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )

                # CHECK constraint rejects delta = 0
                bad_chk = subprocess.run(
                    [psql, go_dsn, "-v", "ON_ERROR_STOP=1", "-c", f"INSERT INTO adjustments (id, tenant_id, account_id, delta, kind) VALUES ('66666666-6666-4666-8666-666666666666', '{tid}', 10, 0, 'bad');"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(bad_chk.returncode, 0, "Expected CHECK constraint violation for delta=0")

                # Composite FK rejects unknown (tenant_id, account_id)
                bad_fk = subprocess.run(
                    [psql, go_dsn, "-v", "ON_ERROR_STOP=1", "-c", f"INSERT INTO adjustments (id, tenant_id, account_id, delta, kind) VALUES ('77777777-7777-4777-8777-777777777777', '{tid}', 999, 5, 'bad');"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(bad_fk.returncode, 0, "Expected composite FK violation for missing account")

                # Catalog comparison between Go-migrated and Rust-migrated DBs
                cmp_go_rust = db_mod.compare_schemas(
                    {t: go_snap["schema"][t] for t in ("tenants", "accounts", "adjustments")},
                    {t: rust_snap["schema"][t] for t in ("tenants", "accounts", "adjustments")},
                )
                self.assertTrue(cmp_go_rust["compatible"], cmp_go_rust)

                # Rollback teardown + re-migrate cleanly via Go
                subprocess.run(
                    [psql, go_dsn, "-v", "ON_ERROR_STOP=1", "-c", "DROP TABLE adjustments, accounts, tenants CASCADE; DELETE FROM migrations WHERE migration LIKE '2026_12_05_%' OR migration LIKE '9999_12_31_%';"],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                remig = subprocess.run(["go", "run", ".", "migrate"], cwd=str(go_dir), env={**net_env, "DATABASE_URL": go_dsn}, capture_output=True, text=True, check=False)
                self.assertEqual(remig.returncode, 0, f"M65 re-migrate after rollback failed:\n{remig.stdout}\n{remig.stderr}")
        finally:
            for dbn in (go_db, rust_db):
                subprocess.run([psql, pg_dsn, "-c", f'DROP DATABASE IF EXISTS "{dbn}";'], check=False, capture_output=True)


if __name__ == "__main__":
    unittest.main()
