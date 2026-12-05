"""M53, M54 & M55: Schema fidelity, nullability/validation parity, custom/composite keys, FKs, extended framework tables & safe non-overwriting generation."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


scaffold_mod = _load("m53_scaffold", "engine/target-adapters/scaffold_target.py")


class TestM53M54M55SchemaValidationAndSafeWrites(unittest.TestCase):
    def _write_complex_audit(self, ws: Path) -> Path:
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

    def test_m53_m55_pks_defaults_nullability_validation_and_composite_constraints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            audit_dir = self._write_complex_audit(ws)
            go_dir = ws / "app-go"
            if shutil.which("laravel") and shutil.which("go"):
                net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
                subprocess.run(["laravel", "new", "app-go", "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True)
            else:
                (go_dir / "database" / "migrations").mkdir(parents=True)
                (go_dir / "go.mod").write_text("module appgo\n\ngo 1.25.0\n", encoding="utf-8")
                (go_dir / "database" / "migrations" / "migrations.go").write_text("package migrations\nimport \"go.laravel.com/db\"\nvar All = []db.Migration{}\n", encoding="utf-8")

            res = scaffold_mod.generate_from_audit(
                audit_dir,
                go_dir,
                "go",
                allow_overwrite=True,
                approved_route_removals=["GET /api/legacy-export"],
            )

            # 1) Custom framework table extensions preserved (`users`)
            self.assertIn("users", res["extended_framework_tables"])
            ext_user_mig = (go_dir / "database" / "migrations" / "2026_12_05_900001_extend_users_table.go").read_text(encoding="utf-8")
            self.assertIn('table.BigInteger("tenant_id").Nullable()', ext_user_mig)
            self.assertIn('table.Boolean("is_active")', ext_user_mig)
            self.assertIn('table.Unique("tenant_id", "email")', ext_user_mig)
            self.assertTrue((go_dir / "models" / "user.go").is_file())

            # 2) UUID PK, SQL expression default (`db.Raw("gen_random_uuid()")`), partial index WHERE clause preserved
            tenant_mig = next((go_dir / "database" / "migrations").glob("*create_tenants_table.go")).read_text(encoding="utf-8")
            self.assertIn('table.UUID("id").Primary()', tenant_mig)
            self.assertIn('db.Raw("gen_random_uuid()")', tenant_mig)
            self.assertIn("WHERE deleted_at IS NULL", tenant_mig)

            tenant_model = (go_dir / "models" / "tenant.go").read_text(encoding="utf-8")
            self.assertRegex(tenant_model, r"\bID\s+string\b")
            self.assertNotIn("ID int64", tenant_model)

            # 3) Composite PK + composite non-unique index + deferrable unique constraint + ENUM + UNSIGNED BIGINT
            acct_mig = next((go_dir / "database" / "migrations").glob("*create_accounts_table.go")).read_text(encoding="utf-8")
            self.assertIn('table.Primary("tenant_id", "account_id")', acct_mig)
            self.assertIn('table.BigInteger("account_id").Unsigned()', acct_mig)
            self.assertIn('table.Enum("status", "open", "frozen").Default("open")', acct_mig)
            self.assertIn('table.Index("tenant_id", "status", "account_id")', acct_mig)
            self.assertIn("DEFERRABLE INITIALLY DEFERRED", acct_mig)

            # 4) Composite & cyclic foreign keys deferred cleanly to schema.Alter
            def_fk_mig = (go_dir / "database" / "migrations" / "9999_12_31_000001_add_deferred_foreign_keys.go").read_text(encoding="utf-8")
            self.assertIn('table.Foreign("tenant_id", "account_id").References("accounts", "tenant_id", "account_id").CascadeOnDelete().RestrictOnUpdate()', def_fk_mig)
            self.assertIn('table.Foreign("lead_account_id").References("accounts", "code").NullOnDelete()', def_fk_mig)

            # 5) Nullable fields NOT required, integers WITHOUT `min:` rule NOT given `rule.Min(1)`, negative `min:-100` preserved, conditional rules preserved
            adj_h = (go_dir / "handlers" / "adjustments" / "adjustments.go").read_text(encoding="utf-8")
            self.assertIn("rule.Field(&f.RetryCount),", adj_h)
            self.assertIn("rule.Field(&f.AccountID),", adj_h)
            self.assertIn("rule.Min(-100)", adj_h)
            self.assertIn('rule.Field(&f.Notes, rule.Max(500)),', adj_h)
            self.assertIn('rule.Field(&f.OptionalMemo),', adj_h)
            self.assertNotIn('rule.Field(&f.OptionalMemo, rule.Required)', adj_h)
            self.assertIn("rule.Present", adj_h)
            self.assertIn("rule.Prohibited", adj_h)
            self.assertIn('rule.When(f.Kind == "override", rule.Required)', adj_h)

            # 6) Compile-check generated Go target when live Go toolchain & `laravel new --go` are present
            if shutil.which("laravel") and shutil.which("go"):
                net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
                bld = subprocess.run(["go", "build", "./..."], cwd=str(go_dir), env=net_env, capture_output=True, text=True, check=False)
                self.assertEqual(bld.returncode, 0, f"Complex schema Go build failed:\n{bld.stderr}\n{bld.stdout}")

            # 7) Explicit route mapping statuses
            by_route = {r["route"]: r["status"] for r in res["route_mappings"]}
            self.assertEqual(by_route["GET /api/adjustments"], "implemented")
            self.assertEqual(by_route["POST /api/adjustments"], "implemented")
            self.assertEqual(by_route["PUT /api/adjustments/{id}"], "unverified")
            self.assertEqual(by_route["POST /api/webhooks/stripe"], "unsupported")
            self.assertEqual(by_route["GET /api/legacy-export"], "intentionally_removed_with_approval")

    def test_m54_never_overwrites_existing_target_files_without_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            audit_dir = self._write_complex_audit(ws)
            go_dir = ws / "app-go"
            (go_dir / "routes").mkdir(parents=True)
            (go_dir / "handlers" / "adjustments").mkdir(parents=True)
            custom_routes = "package routes\n// DEVELOPER CUSTOM ROUTES DO NOT CLOBBER\n"
            custom_handler = "package adjustments\n// DEVELOPER CUSTOM HANDLER\n"
            (go_dir / "routes" / "api.go").write_text(custom_routes, encoding="utf-8")
            (go_dir / "handlers" / "adjustments" / "adjustments.go").write_text(custom_handler, encoding="utf-8")

            res_safe = scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=False)
            self.assertEqual((go_dir / "routes" / "api.go").read_text(encoding="utf-8"), custom_routes)
            self.assertEqual((go_dir / "handlers" / "adjustments" / "adjustments.go").read_text(encoding="utf-8"), custom_handler)
            self.assertIn("routes/api.go", res_safe["skipped_files"])
            self.assertIn("handlers/adjustments/adjustments.go", res_safe["skipped_files"])
            self.assertIn("routes/api.go", res_safe["diffs"])
            self.assertTrue((ws / ".laravel-migrate" / "generated" / "go" / "routes" / "api.go").is_file())
            self.assertTrue((go_dir / "routes" / "laravel_migrate_generated.go").is_file())

            # Re-running with allow_overwrite=True creates backup and applies overwrite
            res_ow = scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)
            self.assertEqual(res_ow["conflicts"], [])
            self.assertIn("RegisterGeneratedAPI", (go_dir / "routes" / "api.go").read_text(encoding="utf-8"))
            backups = list((ws / ".laravel-migrate" / "generated" / "go" / "backups").rglob("api.go"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), custom_routes)


if __name__ == "__main__":
    unittest.main()
