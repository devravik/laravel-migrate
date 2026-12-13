"""Tests for M1 drift check, M4-M5 planner & target adapters, and M6 deployment & reporting."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


state_mod = _load_module("state_manager_m6", "engine/checkpoint-manager/state_manager.py")
audit_mod = _load_module("audit_m4", "engine/source-analysis/audit_laravel.py")
fi_mod = _load_module("fi_m4", "engine/framework-intelligence/discover.py")
capture_mod = _load_module("capture_m4", "engine/behaviour-capture/capture.py")
planner_mod = _load_module("planner_m4", "engine/migration-planner/planner.py")
adapter_mod = _load_module("adapter_m4", "engine/target-adapters/adapter.py")
deploy_mod = _load_module("deploy_m6", "engine/deployment-generator/generator.py")
db_mod = _load_module("db_m6", "engine/database-comparator/compare_database.py")
report_mod = _load_module("report_m6", "engine/reporting/parity_report.py")


class TestPlannerAdaptersAndDeploymentPipeline(unittest.TestCase):
    def test_end_to_end_drift_plan_adapter_deploy_and_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "shop"
            (php_app / "routes").mkdir(parents=True)
            (php_app / "app" / "Http" / "Controllers").mkdir(parents=True)
            (php_app / "app" / "Models").mkdir(parents=True)
            (php_app / "database" / "migrations").mkdir(parents=True)

            (php_app / "composer.json").write_text(
                json.dumps(
                    {
                        "require": {
                            "php": "^8.4",
                            "laravel/framework": "^12.0",
                            "vendor/mystery-package": "^1.0",
                        }
                    }
                ),
                encoding="utf-8",
            )
            (php_app / ".env.example").write_text("DB_CONNECTION=pgsql\nAPP_KEY=\n", encoding="utf-8")
            (php_app / "routes" / "web.php").write_text(
                "<?php\nRoute::post('/orders', [OrderController::class, 'store']);\n"
                "Route::post('/auth/login', [AuthController::class, 'login']);\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Http" / "Controllers" / "OrderController.php").write_text("<?php\n", encoding="utf-8")
            (php_app / "database" / "migrations" / "001_orders.php").write_text(
                "<?php\nSchema::create('orders', function ($t) {});\n", encoding="utf-8"
            )

            go_app = ws / "shop-go"
            (go_app / "handlers" / "auth").mkdir(parents=True)
            (go_app / ".agents" / "skills" / "writing-laravel-go-apps").mkdir(parents=True)
            (go_app / "go.mod").write_text(
                "module shop-go\n\ngo 1.26\n\nrequire github.com/laravel/go v0.3.0\n",
                encoding="utf-8",
            )
            (go_app / "AGENTS.md").write_text("# Laravel Go\n", encoding="utf-8")
            (go_app / ".agents" / "skills" / "writing-laravel-go-apps" / "SKILL.md").write_text(
                "---\nname: writing-laravel-go-apps\ndescription: Native Go apps.\n---\n",
                encoding="utf-8",
            )
            (go_app / "handlers" / "auth" / "login.go").write_text("package auth\n", encoding="utf-8")

            # M1 state + drift detection
            state_mod.init_workspace(ws, source_path=php_app, go_target=go_app, active_target="go")
            self.assertFalse(state_mod.check_source_drift(ws)["has_drift"])
            (php_app / "routes" / "web.php").write_text(
                "<?php\nRoute::post('/orders', [OrderController::class, 'store']);\n"
                "Route::post('/auth/login', [AuthController::class, 'login']);\n"
                "Route::get('/orders', [OrderController::class, 'index']);\n",
                encoding="utf-8",
            )
            drift = state_mod.check_source_drift(ws)
            self.assertTrue(drift["has_drift"])
            self.assertIn("routes/web.php", drift["modified_files"])

            # M1 audit + M2 FI + M3 static contracts + M4 plan
            mig = ws / ".laravel-migrate"
            audit_mod.audit_laravel_app(php_app, mig / "audit")
            fi_mod.discover_framework_intelligence(go_app, "go", mig / "framework-intelligence" / "go")
            capture_mod.extract_contracts_from_audit(mig / "audit", php_app, mig / "contracts")

            plan = planner_mod.generate_migration_plan(
                mig / "audit",
                mig / "framework-intelligence" / "go",
                mig / "contracts",
                "go",
                mig / "plans" / "go",
                go_app,
            )
            self.assertEqual(plan["framework_version"], "v0.3.0")
            self.assertEqual(plan["features"][0]["feature"], "database_migrations")
            self.assertEqual(plan["features"][1]["feature"], "auth")
            self.assertTrue((mig / "plans" / "go" / "migration-plan.md").is_file())
            mystery = [p for p in plan["package_compatibility"] if p["package"] == "vendor/mystery-package"][0]
            self.assertEqual(mystery["classification"], "unsupported_or_needs_decision")

            # M4/M5 target inspection & PHP independence check
            existing = adapter_mod.inspect_existing_target(go_app, "go")
            self.assertEqual(existing["handlers"], ["handlers/auth/login.go"])
            self.assertTrue(adapter_mod.check_php_independence(go_app)["independent"])

            # Accidental PHP call must be caught
            (go_app / "handlers" / "auth" / "bad.go").write_text(
                'package auth\nfunc bad() { exec.Command("php", "artisan") }\n',
                encoding="utf-8",
            )
            self.assertFalse(adapter_mod.check_php_independence(go_app)["independent"])
            (go_app / "handlers" / "auth" / "bad.go").unlink()

            # M6 deployment generation & verification
            gen = deploy_mod.generate_deployment_artifacts(
                go_app, "go", "shop-go", audit_database_json=mig / "audit" / "database.json"
            )
            self.assertIn("Dockerfile", gen["written"])
            # Second run should preserve existing customized files without --force
            gen2 = deploy_mod.generate_deployment_artifacts(go_app, "go", "shop-go")
            self.assertEqual(gen2["written"], [])
            self.assertIn("Dockerfile", gen2["skipped_existing"])

            dep_out = mig / "verification" / "deployment-check.json"
            rc_dep = deploy_mod.main(["verify", "--target", str(go_app), "--output", str(dep_out)])
            self.assertEqual(rc_dep, 0)
            self.assertTrue(json.loads(dep_out.read_text(encoding="utf-8"))["ready"])

            # Simulate native gates + differential contract results and verify --update-state reconciliation
            (mig / "verification" / "native-gates.json").write_text(
                json.dumps({"overall_status": "passed"}), encoding="utf-8"
            )
            (mig / "verification" / "differential-results.json").write_text(
                json.dumps(
                    {
                        "overall_status": "verified",
                        "results": [
                            {"contract_id": "auth.1", "feature": "auth", "status": "verified", "evidence_tier": "target_replay"},
                            {"contract_id": "orders.1", "feature": "orders", "status": "failed"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (mig / "verification" / "database-parity.json").write_text(
                json.dumps({"compatible": True, "parity": True}), encoding="utf-8"
            )

            report = report_mod.build_parity_report(ws, update_state=True)
            self.assertEqual(report["gates"]["deployment_readiness"], "verified")
            self.assertEqual(report["reconciled_from_contracts"]["auth"], "verified")
            self.assertEqual(report["reconciled_from_contracts"]["orders"], "failed")
            reloaded_state = state_mod.load_state(ws)
            self.assertEqual(reloaded_state["features"]["auth"]["status"], "verified")
            self.assertEqual(reloaded_state["features"]["orders"]["status"], "failed")
            self.assertTrue((mig / "reports" / "parity-report.md").is_file())

    def test_planner_covers_console_scheduler_mail_webhooks_roles_broadcast_storage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "enterprise-php"
            for rel in (
                "routes",
                "config",
                "app/Console/Commands",
                "app/Mail",
                "app/Notifications",
                "app/Policies",
                "app/Providers",
                "app/Http/Middleware",
                "database/migrations",
            ):
                (php_app / rel).mkdir(parents=True, exist_ok=True)
            (php_app / "composer.json").write_text(
                json.dumps(
                    {
                        "require": {
                            "laravel/framework": "^12.0",
                            "spatie/laravel-webhook-server": "^3.0",
                            "laravel/scout": "^10.0",
                        }
                    }
                ),
                encoding="utf-8",
            )
            (php_app / "routes" / "web.php").write_text(
                "<?php\nRoute::post('/webhooks/billing', [BillingWebhook::class, 'handle']);\n",
                encoding="utf-8",
            )
            (php_app / "routes" / "console.php").write_text(
                "<?php\nSchedule::command('billing:sync')->daily();\n",
                encoding="utf-8",
            )
            (php_app / "routes" / "channels.php").write_text(
                "<?php\nBroadcast::channel('users.{id}', fn() => true);\n",
                encoding="utf-8",
            )
            (php_app / "config" / "filesystems.php").write_text(
                "<?php return ['disks' => [\n  'local' => [],\n  's3' => [],\n]];\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Console" / "Commands" / "SyncBilling.php").write_text(
                "<?php class SyncBilling { protected $signature = 'billing:sync'; }\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Mail" / "InvoiceMail.php").write_text("<?php class InvoiceMail {}\n", encoding="utf-8")
            (php_app / "app" / "Notifications" / "PaidNotice.php").write_text(
                "<?php class PaidNotice { public function via() { return ['mail', 'database']; } }\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Policies" / "InvoicePolicy.php").write_text(
                "<?php class InvoicePolicy { public function view($u) {} }\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Providers" / "AppServiceProvider.php").write_text(
                "<?php Gate::define('export-ledger', fn($u) => true);\n",
                encoding="utf-8",
            )
            (php_app / "database" / "migrations" / "2021_01_01_000000_create_invoices_table.php").write_text(
                "<?php Schema::create('invoices', function ($t) { $t->id(); });\n",
                encoding="utf-8",
            )

            mig = ws / ".laravel-migrate"
            audit_mod.audit_laravel_app(php_app, mig / "audit")
            (mig / "framework-intelligence" / "rust").mkdir(parents=True)
            (mig / "framework-intelligence" / "rust" / "skills-index.json").write_text(
                json.dumps(
                    {
                        "skills": [
                            {"name": "writing-laravel-rust-apps"},
                            {"name": "auth-and-authorization"},
                            {"name": "queues-and-workflows"},
                            {"name": "database-and-models"},
                            {"name": "validation-and-input"},
                            {"name": "testing-laravel-rust-apps"},
                        ]
                    }
                ),
                encoding="utf-8",
            )

            plan = planner_mod.generate_migration_plan(
                mig / "audit",
                mig / "framework-intelligence" / "rust",
                mig / "contracts",
                "rust",
                mig / "plans" / "rust",
            )
            feature_names = {f["feature"] for f in plan["features"]}
            self.assertEqual(plan["features"][0]["feature"], "database_migrations")
            self.assertEqual(
                plan["features"][0]["ordered_migration_ids"],
                ["2021_01_01_000000_create_invoices_table"],
            )
            for expected in (
                "database_migrations",
                "roles_permissions",
                "console",
                "scheduler",
                "notifications_mail",
                "webhooks",
                "broadcasting",
                "storage",
            ):
                self.assertIn(expected, feature_names)

            pkgs = {p["package"]: p for p in plan["package_compatibility"]}
            self.assertEqual(pkgs["spatie/laravel-webhook-server"]["classification"], "custom_implementation_recommended")
            self.assertTrue(pkgs["spatie/laravel-webhook-server"]["requires_developer_decision"])
            self.assertIn("hmac_sha256_signature_verification", pkgs["spatie/laravel-webhook-server"]["required_capabilities"])
            # Without online discovery or curated candidates, third-party ecosystem packages stay unverified & require decision
            self.assertEqual(pkgs["laravel/scout"]["classification"], "unsupported_or_needs_decision")
            self.assertEqual(pkgs["laravel/scout"]["verification_status"], "unverified")
            self.assertIn("full_text_search", pkgs["laravel/scout"]["required_capabilities"])

            # Verify schedule/queue/storage/broadcast-aware deployment generation
            rust_app = ws / "enterprise-rust"
            rust_app.mkdir()
            # Add a custom queue job in inventory.json to verify worker queue flags
            inv_path = mig / "audit" / "inventory.json"
            inv_data = json.loads(inv_path.read_text(encoding="utf-8"))
            inv_data["job_details"] = [{"file": "app/Jobs/SendMail.php", "queued": True, "queue": "emails"}]
            inv_data["frontend_stack"] = {"uses_vite": True}
            inv_path.write_text(json.dumps(inv_data), encoding="utf-8")

            (rust_app / "Cargo.toml").write_text('[package]\nname = "enterprise"\nrust-version = "1.87"\n', encoding="utf-8")
            (rust_app / "package.json").write_text('{"name":"enterprise"}\n', encoding="utf-8")
            (rust_app / "resources").mkdir(exist_ok=True)

            deploy_mod.generate_deployment_artifacts(
                rust_app,
                "rust",
                "enterprise-rust",
                audit_database_json=mig / "audit" / "database.json",
                audit_inventory_json=inv_path,
            )
            cron_text = (rust_app / "deployment" / "scheduler" / "cron").read_text(encoding="utf-8")
            worker_text = (rust_app / "deployment" / "workers" / "worker.conf").read_text(encoding="utf-8")
            env_text = (rust_app / "deployment" / "production.env.example").read_text(encoding="utf-8")
            cutover_text = (rust_app / "deployment" / "cutover-checklist.md").read_text(encoding="utf-8")
            self.assertIn("billing:sync", cron_text)
            self.assertIn("--queue=emails,default", worker_text)
            self.assertIn("AWS_BUCKET=", env_text)
            self.assertIn("REVERB_APP_KEY=", env_text)
            self.assertIn("WEBHOOK_SIGNING_SECRET=", env_text)
            self.assertIn("APP_KEY=", env_text)
            self.assertIn("LOG_CHANNEL=json", env_text)
            self.assertIn("Verify queues (`emails`) are idle during cutover.", cutover_text)
            self.assertIn("compare-applied-migrations", cutover_text)
            ci_text = (rust_app / "deployment" / "ci" / "ci.yml").read_text(encoding="utf-8")
            dockerfile_text = (rust_app / "deployment" / "Dockerfile").read_text(encoding="utf-8")
            compose_text = (rust_app / "deployment" / "docker-compose.yml").read_text(encoding="utf-8")
            self.assertIn("cargo clippy", ci_text)
            self.assertIn("cargo test", ci_text)
            self.assertIn("FROM rust:1.87-bookworm", dockerfile_text)
            self.assertIn("AS frontend", dockerfile_text)
            self.assertRegex(dockerfile_text, r"COPY --from=builder(?:\s+--chown=\S+)?\s+/app/resources\s+\./resources")
            self.assertNotIn("- production.env.example", compose_text)
            self.assertIn("- .env", compose_text)

            (rust_app / "src").mkdir()
            (rust_app / "src" / "main.rs").write_text(
                'fn routes() { let h = "/up"; let c = ["queue:work", "schedule:run"]; tracing::info!("started"); }\n',
                encoding="utf-8",
            )
            dep_ver = deploy_mod.verify_deployment(rust_app, audit_inventory_json=inv_path)
            self.assertTrue(dep_ver["ready"])
            self.assertFalse(dep_ver["compose_uses_example_env"])
            self.assertTrue(dep_ver["observability"]["health_check_script_configured"])
            self.assertTrue(dep_ver["observability"]["target_health_route_detected"])
            self.assertTrue(dep_ver["observability"]["structured_logging_or_metrics_detected"])
            self.assertTrue(dep_ver["observability"]["queue_work_subcommand_detected"])
            self.assertTrue(dep_ver["observability"]["schedule_run_subcommand_detected"])

            # Verify per-feature framework instruction evidence persistence
            state_mod.init_workspace(ws, source_path=php_app, rust_target=rust_app, active_target="rust")
            state_mod.record_framework_evidence(
                ws,
                feature_id="webhooks",
                framework="laravel-rust",
                framework_version="0.2",
                loaded_instructions=["AGENTS.md", "queues-and-workflows/SKILL.md"],
                documentation_references=["docs/queues.md"],
                implementation_reviewed=True,
            )
            st_loaded = state_mod.load_state(ws)
            self.assertEqual(
                st_loaded["framework_evidence"]["webhooks"]["loaded_instructions"],
                ["AGENTS.md", "queues-and-workflows/SKILL.md"],
            )

            # Verify parity_report picks up cutover checks and fails overall status if applied-migrations fails
            ver_dir = mig / "verification"
            ver_dir.mkdir(parents=True, exist_ok=True)
            (ver_dir / "native-gates.json").write_text(json.dumps({"overall_status": "passed"}), encoding="utf-8")
            (ver_dir / "differential-results.json").write_text(json.dumps({"overall_status": "verified", "results": []}), encoding="utf-8")
            (ver_dir / "database-parity.json").write_text(json.dumps({"compatible": True, "parity": True}), encoding="utf-8")
            (ver_dir / "deployment-check.json").write_text(json.dumps(dep_ver), encoding="utf-8")
            (ver_dir / "migration-history.json").write_text(json.dumps({"compatible": True}), encoding="utf-8")
            (ver_dir / "applied-migrations.json").write_text(json.dumps({"compatible": False}), encoding="utf-8")
            rep = report_mod.build_parity_report(ws)
            self.assertEqual(rep["cutover_checks"]["migration_history"], "verified")
            self.assertEqual(rep["cutover_checks"]["applied_migrations"], "failed")
            self.assertEqual(rep["overall_status"], "failed")

    def test_lockfile_toolchain_entrypoint_gates_and_compatibility_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            go_app = ws / "ledger-go"
            (go_app / "handlers").mkdir(parents=True)
            (go_app / "go.mod").write_text(
                "module ledger\n\ngo 1.24.2\n\nrequire github.com/mattn/go-sqlite3 v1.14.24\n",
                encoding="utf-8",
            )
            (go_app / "package.json").write_text('{"name":"ledger"}\n', encoding="utf-8")
            (go_app / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
            (go_app / "handlers" / "orders.go").write_text("package handlers\n", encoding="utf-8")

            mig = ws / ".laravel-migrate"
            (mig / "audit").mkdir(parents=True)
            (mig / "plans" / "go").mkdir(parents=True)
            (mig / "verification").mkdir(parents=True)

            inv_path = mig / "audit" / "inventory.json"
            inv_path.write_text(
                json.dumps(
                    {
                        "routes": [{"file": "routes/api.php", "method": "get", "uri": "/api/orders"}],
                        "job_details": [{"file": "app/Jobs/SyncJob.php", "queued": True, "queue": "default"}],
                        "schedules": [{"file": "routes/console.php", "target": "cleanup", "frequencies": ["daily"]}],
                        "frontend_stack": {"uses_vite": True},
                    }
                ),
                encoding="utf-8",
            )
            (mig / "audit" / "database.json").write_text(
                json.dumps({"created_tables": ["orders"], "env_metadata": {"DB_CONNECTION": "sqlite"}}),
                encoding="utf-8",
            )
            (mig / "plans" / "go" / "plan.json").write_text(
                json.dumps({"features": [{"feature": "orders", "target_artifacts": ["handlers/orders.go"]}]}),
                encoding="utf-8",
            )
            (mig / "verification" / "differential-results.json").write_text(
                json.dumps(
                    {
                        "overall_status": "verified",
                        "results": [
                            {
                                "contract_id": "orders.index.v1",
                                "feature": "orders",
                                "method": "GET",
                                "uri": "/api/orders",
                                "status": "verified",
                                "evidence_tier": "target_replay",
                                "mismatches": [],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (mig / "verification" / "database-parity.json").write_text(
                json.dumps({"compatible": True, "status": "verified", "parity": True, "missing_tables": [], "table_diffs": {}}),
                encoding="utf-8",
            )

            deploy_mod.generate_deployment_artifacts(
                go_app, "go", "ledger-go", audit_database_json=mig / "audit" / "database.json", audit_inventory_json=inv_path
            )
            df_text = (go_app / "deployment" / "Dockerfile").read_text(encoding="utf-8")
            ci_text = (go_app / "deployment" / "ci" / "ci.yml").read_text(encoding="utf-8")
            self.assertIn("FROM golang:1.24-bookworm AS builder", df_text)
            self.assertIn("pnpm install --frozen-lockfile", df_text)
            self.assertIn("CGO_ENABLED=1 go build", df_text)
            self.assertIn("go-version: '1.24'", ci_text)
            self.assertIn("pnpm install --frozen-lockfile", ci_text)

            # verify_deployment MUST fail when /up route, queue:work, or schedule:run are missing
            dep_fail = deploy_mod.verify_deployment(go_app, audit_inventory_json=inv_path)
            self.assertFalse(dep_fail["ready"])
            self.assertIn("queue:work", dep_fail["missing_entrypoints"])
            self.assertIn("schedule:run", dep_fail["missing_entrypoints"])
            self.assertIn("health_route (/up or /health)", dep_fail["missing_entrypoints"])

            (go_app / "handlers" / "orders.go").write_text(
                'package handlers\nconst h = "/up"\nconst q = "queue:work"\nconst s = "schedule:run"\n',
                encoding="utf-8",
            )
            dep_ok = deploy_mod.verify_deployment(go_app, audit_inventory_json=inv_path)
            self.assertTrue(dep_ok["ready"])
            (mig / "verification" / "deployment-check.json").write_text(json.dumps(dep_ok), encoding="utf-8")

            state_mod.init_workspace(ws, source_path=ws, go_target=go_app, active_target="go")
            rep = report_mod.build_parity_report(ws)
            self.assertTrue((mig / "reports" / "compatibility-ledger.json").is_file())
            ledger = json.loads((mig / "reports" / "compatibility-ledger.json").read_text(encoding="utf-8"))
            kinds = {e["kind"]: e for e in ledger["entries"]}
            self.assertEqual(kinds["route"]["verification_status"], "verified")
            self.assertEqual(kinds["table"]["verification_status"], "verified")
            self.assertEqual(kinds["queue_job"]["verification_status"], "partially_verified")
            self.assertEqual(kinds["schedule"]["verification_status"], "partially_verified")
            self.assertIn("Compatibility Ledger", (mig / "reports" / "parity-report.md").read_text(encoding="utf-8"))
            self.assertEqual(rep["compatibility_ledger_summary"]["total_entries"], 5)

    def test_ledger_and_parity_report_truthfulness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_src = ws / "app-php"
            (php_src / "routes").mkdir(parents=True)
            (php_src / "routes" / "api.php").write_text("<?php\n", encoding="utf-8")
            go_app = ws / "app-go"
            go_app.mkdir()
            (go_app / "go.mod").write_text("module appgo\n\ngo 1.25\n", encoding="utf-8")

            mig = ws / ".laravel-migrate"
            (mig / "audit").mkdir(parents=True)
            (mig / "plans" / "go").mkdir(parents=True)
            (mig / "verification").mkdir(parents=True)
            state_mod.init_workspace(ws, source_path=php_src, go_target=go_app, active_target="go")

            (mig / "audit" / "inventory.json").write_text(
                json.dumps(
                    {
                        "routes": [
                            {"file": "routes/api.php", "method": "get", "uri": "/api/orders"},
                            {"file": "routes/api.php", "method": "post", "uri": "/api/orders"},
                        ],
                        "state_compatibility": [
                            {
                                "boundary_id": "state.database_records",
                                "strategy": "preserve",
                                "strategy_selected": "preserve",
                                "cutover_requirement": "sqlite schema parity",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (mig / "plans" / "go" / "plan.json").write_text(
                json.dumps(
                    {
                        "features": [{"feature": "orders", "target_artifacts": []}],
                        "state_boundaries": [
                            {"boundary_id": "state.database_records", "strategy_selected": "preserve"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            # Route GET has ONE verified contract + ONE unverified contract -> must NOT become verified!
            # Route POST has verified status WITHOUT evidence_tier -> must NOT be promoted to target_replay!
            (mig / "verification" / "differential-results.json").write_text(
                json.dumps(
                    {
                        "overall_status": "verified",
                        "results": [
                            {
                                "contract_id": "orders.get.happy",
                                "feature": "orders",
                                "method": "GET",
                                "uri": "/api/orders",
                                "status": "verified",
                                "evidence_tier": "target_replay",
                                "source_evidence_tier": "source_live_capture",
                            },
                            {
                                "contract_id": "orders.get.auth",
                                "feature": "orders",
                                "method": "GET",
                                "uri": "/api/orders",
                                "status": "unverified",
                                "evidence_tier": "unverified",
                            },
                            {
                                "contract_id": "orders.post.create",
                                "feature": "billing",
                                "method": "POST",
                                "uri": "/api/orders",
                                "status": "verified",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (mig / "verification" / "native-gates.json").write_text(json.dumps({"overall_status": "passed"}), encoding="utf-8")
            (mig / "verification" / "database-parity.json").write_text(json.dumps({"compatible": True, "parity": True}), encoding="utf-8")
            (mig / "verification" / "deployment-check.json").write_text(json.dumps({"status": "verified", "ready": True, "static_ready": True}), encoding="utf-8")

            # Missing security-scan, migration-history, applied-migrations, state-compatibility MUST prevent overall verified
            rep_incomplete = report_mod.build_parity_report(ws)
            self.assertEqual(rep_incomplete["gates"]["security_scan"], "unverified")
            self.assertEqual(rep_incomplete["gates"]["migration_history"], "unverified")
            self.assertEqual(rep_incomplete["gates"]["applied_migrations"], "unverified")
            self.assertEqual(rep_incomplete["gates"]["state_compatibility"], "unverified")
            self.assertNotEqual(rep_incomplete["overall_status"], "verified")

            ledger = json.loads((mig / "reports" / "compatibility-ledger.json").read_text(encoding="utf-8"))
            by_id = {e["id"]: e for e in ledger["entries"]}
            self.assertEqual(by_id["GET /api/orders"]["verification_status"], "partially_verified")
            self.assertEqual(by_id["POST /api/orders"]["verification_status"], "unverified")
            self.assertEqual(by_id["orders"]["verification_status"], "partially_verified")

            # Fallback catalog inspection in database-parity.json must keep database_parity unverified
            (mig / "verification" / "security-scan.json").write_text(json.dumps({"status": "verified", "passed": True}), encoding="utf-8")
            (mig / "verification" / "migration-history.json").write_text(json.dumps({"compatible": True}), encoding="utf-8")
            (mig / "verification" / "applied-migrations.json").write_text(json.dumps({"compatible": True}), encoding="utf-8")
            (go_app / "deployment").mkdir(parents=True, exist_ok=True)
            (go_app / "deployment" / "rollback.md").write_text("# rollback\n", encoding="utf-8")
            (go_app / "deployment" / "cutover-checklist.md").write_text("# checklist\n", encoding="utf-8")
            (mig / "verification" / "cutover-rehearsal.json").write_text(
                json.dumps(deploy_mod.verify_cutover_rehearsal(go_app, workspace=ws)),
                encoding="utf-8",
            )
            (mig / "verification" / "database-parity.json").write_text(
                json.dumps(
                    db_mod.build_database_parity_artifact(
                        ws,
                        {"compatible": True, "missing_tables": [], "table_diffs": {}, "catalog_inspection": {"status": "fallback", "method": "ddl_fallback"}},
                        {"parity": True, "tables_compared": ["orders"]},
                    )
                ),
                encoding="utf-8",
            )
            rep_fallback = report_mod.build_parity_report(ws)
            self.assertEqual(rep_fallback["gates"]["database_parity"], "unverified")
            self.assertNotEqual(rep_fallback["overall_status"], "verified")

            # Now write valid database-parity.json; M37.7 compatibility_ledger must STILL block overall `verified`
            # because `orders.get.auth` in differential-results.json is still `unverified`!
            (mig / "verification" / "database-parity.json").write_text(
                json.dumps(
                    db_mod.build_database_parity_artifact(
                        ws,
                        {"compatible": True, "missing_tables": [], "table_diffs": {}, "catalog_inspection": {"status": "complete"}},
                        {"parity": True, "tables_compared": ["orders"]},
                    )
                ),
                encoding="utf-8",
            )
            state_mod.record_state_verification(
                ws,
                "state.database_records",
                "preserve",
                implementation_status="implemented",
                verification_status="verified",
                rollback_verified=True,
                approved=True,
                evidence_artifact=mig / "verification" / "database-parity.json",
                rollback_artifact=mig / "verification" / "cutover-rehearsal.json",
                test_suite="m18-parity",
                command="compare_schemas + verify_cutover_rehearsal",
                exit_code=0,
                approved_by="qa",
            )
            rep_partial_ledger = report_mod.build_parity_report(ws)
            self.assertEqual(rep_partial_ledger["gates"]["state_compatibility"], "verified")
            self.assertEqual(rep_partial_ledger["gates"]["compatibility_ledger"], "partially_verified")
            self.assertNotEqual(rep_partial_ledger["overall_status"], "verified")

            # Verify all mandatory orders contracts cleanly -> all 10 gates + overall_status become verified!
            (mig / "verification" / "differential-results.json").write_text(
                json.dumps(
                    {
                        "overall_status": "verified",
                        "results": [
                            {"contract_id": "orders.get.happy", "feature": "orders", "method": "GET", "uri": "/api/orders", "status": "verified", "evidence_tier": "target_replay"},
                            {"contract_id": "orders.get.auth", "feature": "orders", "method": "GET", "uri": "/api/orders", "status": "verified", "evidence_tier": "target_replay"},
                            {"contract_id": "orders.post.create", "feature": "billing", "method": "POST", "uri": "/api/orders", "status": "verified", "evidence_tier": "target_replay"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (mig / "generated" / "go").mkdir(parents=True, exist_ok=True)
            (mig / "generated" / "go" / "route-mapping.json").write_text(
                json.dumps(
                    {
                        "routes": [
                            {"method": "GET", "uri": "/api/orders", "status": "implemented"},
                            {"method": "POST", "uri": "/api/orders", "status": "implemented"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (mig / "verification" / "rollback-rehearsal.json").write_text(
                json.dumps({"status": "verified", "rollback_tested": True, "missing_callbacks": []}),
                encoding="utf-8",
            )
            (mig / "verification" / "latency-query-gates.json").write_text(
                json.dumps({"passed": True, "status": "verified"}),
                encoding="utf-8",
            )
            state_mod.record_target_fingerprint(ws, "go")
            dep_p = mig / "verification" / "deployment-check.json"
            dep_cur = json.loads(dep_p.read_text(encoding="utf-8")) if dep_p.is_file() else {"status": "verified"}
            dep_cur["gateway_switcher"] = {"configured": True}
            dep_p.write_text(json.dumps(dep_cur), encoding="utf-8")
            rep_full = report_mod.build_parity_report(ws)
            self.assertEqual(rep_full["gates"]["state_compatibility"], "verified")
            self.assertEqual(rep_full["gates"]["compatibility_ledger"], "verified")
            self.assertEqual(rep_full["overall_status"], "verified")

            # M37.1 hardening checks:
            # 1) Text-only / missing evidence or rollback artifacts must fail
            with self.assertRaises(ValueError):
                state_mod.record_state_verification(
                    ws, "state.database_records", "preserve", implementation_status="implemented", verification_status="verified", approved=True
                )
            # 2) Unknown boundary ID must fail
            with self.assertRaises(ValueError):
                state_mod.record_state_verification(
                    ws,
                    "state.unknown_boundary",
                    "preserve",
                    implementation_status="implemented",
                    verification_status="verified",
                    rollback_verified=True,
                    approved=True,
                    evidence_artifact=mig / "verification" / "database-parity.json",
                    rollback_artifact=mig / "verification" / "cutover-rehearsal.json",
                    exit_code=0,
                )
            # 3) Strategy conflicting with plan without explicit override must fail
            with self.assertRaises(ValueError):
                state_mod.record_state_verification(
                    ws,
                    "state.database_records",
                    "drain",
                    implementation_status="implemented",
                    verification_status="verified",
                    rollback_verified=True,
                    approved=True,
                    evidence_artifact=mig / "verification" / "database-parity.json",
                    rollback_artifact=mig / "verification" / "cutover-rehearsal.json",
                    exit_code=0,
                )
            # 4) M37.3: fabricated {"passed": true}, external/symlink paths, and cross-boundary artifact reuse must fail
            fake_json = mig / "verification" / "fake.json"
            fake_json.write_text(json.dumps({"passed": True}), encoding="utf-8")
            with self.assertRaises(ValueError):
                state_mod.record_state_verification(
                    ws,
                    "state.database_records",
                    "preserve",
                    implementation_status="implemented",
                    verification_status="verified",
                    rollback_verified=True,
                    approved=True,
                    evidence_artifact=fake_json,
                    rollback_artifact=mig / "verification" / "cutover-rehearsal.json",
                )
            outside_json = ws / "outside.json"
            outside_json.write_text(json.dumps({"compatible": True, "parity": True, "catalog_inspection": {"status": "complete"}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                state_mod.record_state_verification(
                    ws,
                    "state.database_records",
                    "preserve",
                    implementation_status="implemented",
                    verification_status="verified",
                    rollback_verified=True,
                    approved=True,
                    evidence_artifact=outside_json,
                    rollback_artifact=mig / "verification" / "cutover-rehearsal.json",
                )
            symlink_art = mig / "verification" / "escape-link.json"
            symlink_art.symlink_to(outside_json)
            with self.assertRaises(ValueError):
                state_mod._validate_evidence_artifact(ws, symlink_art, expected_boundary_id="state.database_records")

            # Cross-boundary reuse (database-parity.json for sessions_and_auth) & irreversible drain without ack must fail
            inv_with_sess = json.loads((mig / "audit" / "inventory.json").read_text(encoding="utf-8"))
            inv_with_sess["state_compatibility"].extend(
                [
                    {"boundary_id": "state.sessions_and_auth", "strategy": "bridge", "strategy_selected": "bridge", "approval_required": True, "cutover_requirement": "session probe"},
                    {"boundary_id": "state.queues_and_events", "strategy": "drain", "strategy_selected": "drain", "approval_required": True, "cutover_requirement": "drain ack"},
                ]
            )
            (mig / "audit" / "inventory.json").write_text(json.dumps(inv_with_sess), encoding="utf-8")
            with self.assertRaises(ValueError):
                state_mod.record_state_verification(
                    ws,
                    "state.sessions_and_auth",
                    "bridge",
                    implementation_status="implemented",
                    verification_status="verified",
                    rollback_verified=True,
                    approved=True,
                    evidence_artifact=mig / "verification" / "database-parity.json",
                    rollback_artifact=mig / "verification" / "cutover-rehearsal.json",
                )
            # M52: Trusted execute_state_probe MUST reject arbitrary print/fabricated stdout/JSON commands!
            import sys
            for fake_cmd in (
                [sys.executable, "-c", "print('session ok')"],
                [
                    sys.executable,
                    "-c",
                    'import json; print("LARAVEL_MIGRATE_PROBE_RESULT=" + json.dumps({"test_framework":"unittest","assertions_total":3,"assertions_passed":3,"assertions_failed":0,"checks_verified":["login_roundtrip","session_restoration","logout_or_revocation"]}))',
                ],
                [sys.executable, "-c", "print('Ran 3 tests in 0.01s\\n\\nOK')"],
            ):
                fake_cmd_probe = state_mod.execute_state_probe(ws, "state.sessions_and_auth", fake_cmd)
                self.assertEqual(fake_cmd_probe["payload"]["status"], "unverified", fake_cmd_probe)
                self.assertEqual(fake_cmd_probe["payload"]["assertions_total"], 0)
                with self.assertRaises(ValueError):
                    state_mod.record_state_verification(
                        ws,
                        "state.sessions_and_auth",
                        "bridge",
                        implementation_status="implemented",
                        verification_status="verified",
                        approved=True,
                        evidence_artifact=Path(fake_cmd_probe["artifact"]),
                        approved_by="security-lead",
                    )

            # Destructive commands are blocked in execute_state_probe without explicit approval
            with self.assertRaises(ValueError):
                state_mod.execute_state_probe(ws, "state.database_records", ["php", "artisan", "migrate:fresh"])

            # Skipped tests inside a real unittest file MUST NOT count as passing!
            skip_probe_py = ws / "session_skip_probe.py"
            skip_probe_py.write_text(
                "import unittest\n"
                "class SessionSkipTest(unittest.TestCase):\n"
                "    def test_login_roundtrip(self): self.assertTrue(True)\n"
                "    @unittest.skip('skipped on purpose')\n"
                "    def test_session_restoration(self): pass\n"
                "    def test_logout_or_revocation(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            state_mod.register_probe_test_manifest(
                ws,
                {
                    "state.sessions_and_auth": {
                        "SessionPartialTest.test_login_roundtrip": ["login_roundtrip"],
                        "SessionSkipTest.test_login_roundtrip": ["login_roundtrip"],
                        "SessionSkipTest.test_session_restoration": ["session_restoration"],
                        "SessionSkipTest.test_logout_or_revocation": ["logout_or_revocation"],
                        "SessionRealTest.test_login_roundtrip": ["login_roundtrip"],
                        "SessionRealTest.test_session_restoration": ["session_restoration"],
                        "SessionRealTest.test_logout_or_revocation": ["logout_or_revocation"],
                    },
                    "state.queues_and_events": {
                        "QueueRealTest.test_php_payload_handling": ["php_payload_handling"],
                        "QueueRealTest.test_retry_or_drain_safety": ["retry_or_drain_safety"],
                    },
                },
            )
            skip_probe = state_mod.execute_state_probe(
                ws,
                "state.sessions_and_auth",
                [sys.executable, str(skip_probe_py)],
                test_suite="session-skipped",
            )
            self.assertEqual(skip_probe["payload"]["status"], "failed", skip_probe)
            self.assertEqual(skip_probe["payload"]["assertions_skipped"], 1)
            with self.assertRaises(ValueError):
                state_mod._validate_evidence_artifact(ws, Path(skip_probe["artifact"]), expected_boundary_id="state.sessions_and_auth")

            # Subset check: declaring only 1 of 3 required session checks must fail!
            partial_probe_py = ws / "session_partial_probe.py"
            partial_probe_py.write_text(
                "import unittest\n"
                "class SessionPartialTest(unittest.TestCase):\n"
                "    def test_login_roundtrip(self): self.assertEqual(1 + 1, 2)\n",
                encoding="utf-8",
            )
            partial_probe = state_mod.execute_state_probe(
                ws,
                "state.sessions_and_auth",
                [sys.executable, str(partial_probe_py)],
                test_suite="session-partial",
            )
            with self.assertRaises(ValueError):
                state_mod._validate_evidence_artifact(ws, Path(partial_probe["artifact"]), expected_boundary_id="state.sessions_and_auth")

            # Unstructured shortcut database-parity.json without schema_version/producer/run_id/fingerprints must FAIL!
            shortcut_db = mig / "verification" / "shortcut-db.json"
            shortcut_db.write_text(json.dumps({"compatible": True, "parity": True, "catalog_inspection": {"status": "complete"}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                state_mod._validate_evidence_artifact(ws, shortcut_db, expected_boundary_id="state.database_records")

            # Real unittest execution mapped via trusted manifest passes with full required checks
            real_sess_py = ws / "session_real_probe.py"
            real_sess_py.write_text(
                "import unittest\n"
                "class SessionRealTest(unittest.TestCase):\n"
                "    def test_login_roundtrip(self): self.assertEqual('ok', 'ok')\n"
                "    def test_session_restoration(self): self.assertTrue(bool({'user_id': 1}))\n"
                "    def test_logout_or_revocation(self): self.assertNotIn('user_id', {})\n",
                encoding="utf-8",
            )
            ev_probe = state_mod.execute_state_probe(
                ws,
                "state.sessions_and_auth",
                [sys.executable, str(real_sess_py)],
                test_suite="session-interop",
            )
            rb_probe = state_mod.execute_state_probe(
                ws,
                "state.sessions_and_auth",
                [sys.executable, str(real_sess_py)],
                test_suite="session-rollback",
                is_rollback=True,
            )
            # import_state_evidence must reject mismatched source_fingerprint instead of rewriting it!
            ext_stale = ws / "ci-stale.json"
            ext_stale.write_text(
                json.dumps({**ev_probe["payload"], "source_fingerprint": "0" * 64, "ci_provenance": {"workflow_run_id": "100", "commit_sha": "abc123"}}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                state_mod.import_state_evidence(ws, ext_stale, "state.sessions_and_auth")

            state_mod.record_state_verification(
                ws,
                "state.sessions_and_auth",
                "bridge",
                implementation_status="implemented",
                verification_status="verified",
                rollback_verified=True,
                approved=True,
                evidence_artifact=Path(ev_probe["artifact"]),
                rollback_artifact=Path(rb_probe["artifact"]),
                approved_by="security-lead",
            )
            # M37.4: irreversible strategy `drain` without rollback artifact AND without recovery_limitation_acknowledged must fail
            real_q_py = ws / "queue_real_probe.py"
            real_q_py.write_text(
                "import unittest\n"
                "class QueueRealTest(unittest.TestCase):\n"
                "    def test_php_payload_handling(self): self.assertEqual(2, 2)\n"
                "    def test_retry_or_drain_safety(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            q_probe = state_mod.execute_state_probe(
                ws,
                "state.queues_and_events",
                [sys.executable, str(real_q_py)],
            )
            with self.assertRaises(ValueError):
                state_mod.record_state_verification(
                    ws,
                    "state.queues_and_events",
                    "drain",
                    implementation_status="implemented",
                    verification_status="verified",
                    rollback_verified=False,
                    approved=True,
                    evidence_artifact=Path(q_probe["artifact"]),
                    approved_by="ops-lead",
                )
            # With explicit recovery limitation acknowledgement, `drain` is verified with irreversible_acknowledged status
            state_mod.record_state_verification(
                ws,
                "state.queues_and_events",
                "drain",
                implementation_status="implemented",
                verification_status="verified",
                rollback_verified=False,
                approved=True,
                evidence_artifact=Path(q_probe["artifact"]),
                approved_by="ops-lead",
                recovery_limitation_acknowledged=True,
                recovery_limitation_reason="Queue drained to zero pre-cutover; post-cutover PHP rollback requires re-enqueue",
            )
            # Re-recording DB state against updated audit/inventory.json with stale database-parity.json must fail until re-run!
            with self.assertRaises(ValueError):
                state_mod.record_state_verification(
                    ws,
                    "state.database_records",
                    "preserve",
                    implementation_status="implemented",
                    verification_status="verified",
                    rollback_verified=True,
                    approved=True,
                    evidence_artifact=mig / "verification" / "database-parity.json",
                    rollback_artifact=mig / "verification" / "cutover-rehearsal.json",
                    approved_by="qa",
                )
            (mig / "verification" / "cutover-rehearsal.json").write_text(
                json.dumps(deploy_mod.verify_cutover_rehearsal(go_app, workspace=ws)),
                encoding="utf-8",
            )
            (mig / "verification" / "database-parity.json").write_text(
                json.dumps(
                    db_mod.build_database_parity_artifact(
                        ws,
                        {"compatible": True, "missing_tables": [], "table_diffs": {}, "catalog_inspection": {"status": "complete"}},
                        {"parity": True, "tables_compared": ["orders"]},
                    )
                ),
                encoding="utf-8",
            )
            state_mod.record_state_verification(
                ws,
                "state.database_records",
                "preserve",
                implementation_status="implemented",
                verification_status="verified",
                rollback_verified=True,
                approved=True,
                evidence_artifact=mig / "verification" / "database-parity.json",
                rollback_artifact=mig / "verification" / "cutover-rehearsal.json",
                approved_by="qa",
            )
            rep_multi_boundary = report_mod.build_parity_report(ws)
            self.assertEqual(rep_multi_boundary["gates"]["state_compatibility"], "verified", rep_multi_boundary["state_compatibility"])
            self.assertEqual(rep_multi_boundary["gates"]["compatibility_ledger"], "verified")

            # M37.7: Missing/cyclic feature dependencies in plan.json must block compatibility_ledger & overall_status!
            saved_plan = (mig / "plans" / "go" / "plan.json").read_text(encoding="utf-8")
            (mig / "plans" / "go" / "plan.json").write_text(
                json.dumps(
                    {
                        "features": [
                            {"feature": "orders", "depends_on": ["payments"], "target_artifacts": []},
                            {"feature": "payments", "depends_on": ["orders"], "target_artifacts": []},
                        ],
                        "state_boundaries": [{"boundary_id": "state.database_records", "strategy_selected": "preserve"}],
                    }
                ),
                encoding="utf-8",
            )
            rep_cycle = report_mod.build_parity_report(ws)
            self.assertTrue(rep_cycle["compatibility_ledger_summary"]["has_dependency_cycles"])
            self.assertEqual(rep_cycle["gates"]["compatibility_ledger"], "blocked")
            self.assertNotEqual(rep_cycle["overall_status"], "verified")
            (mig / "plans" / "go" / "plan.json").write_text(saved_plan, encoding="utf-8")

            # 5) Tampered evidence artifact must break state_compatibility gate via SHA-256 mismatch
            (mig / "verification" / "database-parity.json").write_text(
                json.dumps(
                    db_mod.build_database_parity_artifact(
                        ws,
                        {"compatible": True, "missing_tables": [], "table_diffs": {}, "catalog_inspection": {"status": "complete"}},
                        {"parity": True, "tables_compared": ["orders", "tampered"]},
                    )
                ),
                encoding="utf-8",
            )
            rep_tampered = report_mod.build_parity_report(ws)
            self.assertEqual(rep_tampered["gates"]["state_compatibility"], "failed")
            self.assertNotEqual(rep_tampered["overall_status"], "verified")
            # 6) Missing audit/inventory.json must never fall back to verified state_compatibility
            (mig / "audit" / "inventory.json").unlink()
            rep_no_audit = report_mod.build_parity_report(ws)
            self.assertEqual(rep_no_audit["gates"]["state_compatibility"], "unverified")

            # Verify generator Compose DB env & static_ready flag
            deploy_mod.generate_deployment_artifacts(go_app, "go", "appgo")
            compose_txt = (go_app / "deployment" / "docker-compose.yml").read_text(encoding="utf-8")
            env_txt = (go_app / "deployment" / "production.env.example").read_text(encoding="utf-8")
            self.assertIn("healthcheck:", compose_txt)
            self.assertIn("DB_HOST=db", env_txt)
            dep_ver = deploy_mod.verify_deployment(go_app)
            self.assertTrue(dep_ver["static_ready"])
            self.assertFalse(dep_ver["runtime_verified"])

    def test_runtime_deployment_verification_cycles_and_crypto_interop(self) -> None:
        import base64
        import hashlib
        import hmac
        import importlib.util
        import sys
        from unittest.mock import patch

        repo_root = Path(__file__).resolve().parent.parent
        runner_spec = importlib.util.spec_from_file_location(
            "m23_runner", repo_root / "engine" / "differential-runner" / "runner.py"
        )
        assert runner_spec and runner_spec.loader
        runner_mod = importlib.util.module_from_spec(runner_spec)
        runner_spec.loader.exec_module(runner_mod)

        # 1. M21/M24 runtime deployment probe & .dockerignore validation
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            app_dir = ws / "rt-go"
            app_dir.mkdir()
            (app_dir / "go.mod").write_text("module rtgo\n\ngo 1.25\n", encoding="utf-8")
            deploy_mod.generate_deployment_artifacts(app_dir, "go", "rtgo")
            self.assertTrue((app_dir / ".dockerignore").is_file())
            ig_txt = (app_dir / ".dockerignore").read_text(encoding="utf-8")
            self.assertIn(".env", ig_txt)
            self.assertIn(".laravel-migrate/", ig_txt)

            # Deleting .dockerignore must fail static deployment verification
            (app_dir / ".dockerignore").unlink()
            missing_ig = deploy_mod.verify_deployment(app_dir)
            self.assertFalse(missing_ig["static_ready"])
            self.assertTrue(missing_ig["dockerignore_gaps"])
            deploy_mod.generate_deployment_artifacts(app_dir, "go", "rtgo")

            # Calling verify --verify-runtime with zero probes MUST fail!
            rc_zero = deploy_mod.main(["verify", "--target", str(app_dir), "--verify-runtime"])
            self.assertEqual(rc_zero, 1)

            # Executable serving /up and /api/ping + handling SIGTERM cleanly (exit 0)
            bin_script = app_dir / "probe_srv.py"
            bin_script.write_text(
                f"#!{sys.executable}\n"
                "import os, signal, sys\n"
                "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
                "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
                "class H(BaseHTTPRequestHandler):\n"
                "  def log_message(self, *a): pass\n"
                "  def do_GET(self):\n"
                "    self.send_response(200 if self.path in ('/up', '/api/ping') else 404)\n"
                "    self.end_headers()\n"
                "    self.wfile.write(b'ok')\n"
                "HTTPServer(('127.0.0.1', int(os.environ['PORT'])), H).serve_forever()\n",
                encoding="utf-8",
            )
            bin_script.chmod(0o755)

            # Without docker_build when Dockerfile exists -> runtime_verified MUST stay False (not_run)
            rt_partial = deploy_mod.verify_deployment_runtime(
                app_dir,
                binary_path=bin_script,
                business_route="/api/ping",
                worker_cmd=[sys.executable, "-c", "print('queue ok')"],
                scheduler_cmd=[sys.executable, "-c", "print('sched ok')"],
                db_check_cmd=[sys.executable, "-c", "print('db ok')"],
            )
            self.assertFalse(rt_partial["runtime_verified"])
            self.assertEqual(rt_partial["runtime_check_statuses"]["image_build_verified"], "not_run")
            self.assertEqual(rt_partial["verification_scope"], "runtime_incomplete")

            # Host binary verification passes binary_start_verified without faking container_start_verified
            rt_host_only = deploy_mod.verify_deployment_runtime(
                app_dir,
                binary_path=bin_script,
                business_route="/api/ping",
                worker_cmd=[sys.executable, "-c", "print('queue ok')"],
                scheduler_cmd=[sys.executable, "-c", "print('sched ok')"],
                db_check_cmd=[sys.executable, "-c", "print('db ok')"],
            )
            # Dockerfile exists in deployment/, so skipping docker_build leaves image_build_verified = not_run
            self.assertFalse(rt_host_only["runtime_verified"])
            self.assertEqual(rt_host_only["runtime_check_statuses"]["binary_start_verified"], "passed")
            self.assertEqual(rt_host_only["runtime_check_statuses"]["container_start_verified"], "not_applicable")
            self.assertEqual(rt_host_only["runtime_check_statuses"]["image_build_verified"], "not_run")

            # Running docker_build without docker_run MUST leave container_start_verified = not_run (never host-spoofed!)
            real_sub = subprocess.run
            def _sub_with_docker(cmd, *a, **kw):
                if cmd and str(cmd[0]).endswith("docker"):
                    class DR:
                        returncode, stdout, stderr = 0, "built\n", ""
                    return DR()
                return real_sub(cmd, *a, **kw)

            real_which = shutil.which
            with patch("shutil.which", side_effect=lambda x: "/usr/bin/docker" if x == "docker" else real_which(x)):
                with patch("subprocess.run", side_effect=_sub_with_docker):
                    rt_ok = deploy_mod.verify_deployment_runtime(
                        app_dir,
                        binary_path=bin_script,
                        business_route="/api/ping",
                        docker_build=True,
                        worker_cmd=[sys.executable, "-c", "print('queue ok')"],
                        scheduler_cmd=[sys.executable, "-c", "print('sched ok')"],
                        db_check_cmd=[sys.executable, "-c", "print('db ok')"],
                    )
            self.assertFalse(rt_ok["runtime_verified"], rt_ok)
            self.assertEqual(rt_ok["runtime_check_statuses"]["container_start_verified"], "not_run")
            for k in (
                "image_build_verified",
                "binary_start_verified",
                "health_endpoint_verified",
                "business_endpoint_verified",
                "worker_execution_verified",
                "scheduler_execution_verified",
                "database_connectivity_verified",
                "graceful_shutdown_verified",
            ):
                self.assertEqual(rt_ok["runtime_check_statuses"][k], "passed", rt_ok)

            # Failing worker command via CLI MUST fail runtime_verified
            rc_fail = deploy_mod.main(
                ["verify", "--target", str(app_dir), "--verify-runtime", "--worker-cmd", f"{sys.executable} -c 'import sys; sys.exit(1)'"]
            )
            self.assertEqual(rc_fail, 1)

        # 2. M23 Crypt/Sanctum/bcrypt interop helpers
        raw_key = b"0123456789abcdef0123456789abcdef"
        app_key = "base64:" + base64.b64encode(raw_key).decode("ascii")
        iv_b64 = base64.b64encode(b"1234567890abcdef").decode("ascii")
        val_b64 = base64.b64encode(b"encrypted_bytes").decode("ascii")
        mac = hmac.new(raw_key, (iv_b64 + val_b64).encode("utf-8"), hashlib.sha256).hexdigest()
        payload = base64.b64encode(json.dumps({"iv": iv_b64, "value": val_b64, "mac": mac}).encode("utf-8")).decode("ascii")
        self.assertTrue(runner_mod.verify_laravel_crypt_envelope(payload, app_key)["valid"])
        self.assertFalse(runner_mod.verify_laravel_crypt_envelope(payload, "base64:" + base64.b64encode(b"wrongkeywrongkeywrongkeywrongkey").decode("ascii"))["valid"])

        sanctum_plain = "42|secret_tok_abc"
        sanctum_hash = hashlib.sha256(b"secret_tok_abc").hexdigest()
        self.assertTrue(runner_mod.verify_sanctum_token_hash(sanctum_plain, sanctum_hash))
        self.assertFalse(runner_mod.verify_sanctum_token_hash("42|wrong", sanctum_hash))

        self.assertEqual(runner_mod.classify_php_password_hash("$2y$12$abcdefghij")["normalized_prefix_for_go_rust"], "$2b$")
        self.assertEqual(runner_mod.classify_php_password_hash("$argon2id$v=19$m=65536")["algorithm"], "argon2id")

    def test_topological_plan_sorting_db_objects_go_paths_and_cycle_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "shop-php"
            for rel in (
                "routes",
                "config",
                "app/Models",
                "app/Console/Commands",
                "app/Mail",
                "resources/views/mail",
                "database/migrations",
            ):
                (php_app / rel).mkdir(parents=True, exist_ok=True)
            (php_app / "composer.json").write_text(
                json.dumps({"require": {"laravel/framework": "^12.0"}}), encoding="utf-8"
            )
            (php_app / "routes" / "web.php").write_text(
                "<?php\n"
                "Route::get('/', fn() => 'ok');\n"
                "Route::get('/categories', [CategoryController::class, 'index']);\n"
                "Route::get('/statuses', [StatusController::class, 'index']);\n"
                "Route::post('/orders', [OrderController::class, 'store']);\n",
                encoding="utf-8",
            )
            (php_app / "routes" / "console.php").write_text(
                "<?php\nSchedule::command('orders:sync')->daily();\n", encoding="utf-8"
            )
            (php_app / "app" / "Console" / "Commands" / "SyncOrders.php").write_text(
                "<?php class SyncOrders { protected $signature = 'orders:sync'; }\n", encoding="utf-8"
            )
            (php_app / "app" / "Mail" / "OrderMail.php").write_text("<?php class OrderMail {}\n", encoding="utf-8")
            (php_app / "resources" / "views" / "mail" / "order.blade.php").write_text("<p>Order</p>\n", encoding="utf-8")
            (php_app / "config" / "filesystems.php").write_text(
                "<?php return ['disks' => ['local' => [], 's3' => []]];\n", encoding="utf-8"
            )
            (php_app / "database" / "migrations" / "2024_01_01_000001_create_categories_table.php").write_text(
                "<?php Schema::create('categories', function ($t) { $t->id(); $t->string('name'); });\n",
                encoding="utf-8",
            )
            (php_app / "database" / "migrations" / "2024_01_01_000002_create_orders_table.php").write_text(
                "<?php Schema::create('orders', function ($t) { $t->id(); $t->foreignId('category_id')->constrained('categories'); });\n",
                encoding="utf-8",
            )

            mig = ws / ".laravel-migrate"
            audit_mod.audit_laravel_app(php_app, mig / "audit")
            fi_dir = mig / "framework-intelligence" / "go"
            fi_dir.mkdir(parents=True)
            (fi_dir / "version.json").write_text(json.dumps({"framework": "laravel-go", "toolchain_version": "1.25"}), encoding="utf-8")
            (fi_dir / "skills-index.json").write_text(
                json.dumps({"skills": [{"name": "writing-laravel-go-apps"}, {"name": "database-and-models"}]}),
                encoding="utf-8",
            )

            plan = planner_mod.generate_migration_plan(
                mig / "audit", fi_dir, mig / "contracts", "go", mig / "plans" / "go"
            )
            priorities = [f["priority"] for f in plan["features"]]
            self.assertEqual(priorities, list(range(1, len(plan["features"]) + 1)))

            by_name = {f["feature"]: f for f in plan["features"]}
            # Topological order: categories precedes orders (FK), console precedes scheduler, blade_views precedes notifications_mail
            self.assertLess(by_name["categories"]["priority"], by_name["orders"]["priority"])
            self.assertIn("categories", by_name["orders"]["depends_on"])
            self.assertIn("console", by_name["scheduler"]["depends_on"])
            self.assertLess(by_name["console"]["priority"], by_name["scheduler"]["priority"])
            self.assertIn("blade_views", by_name["notifications_mail"]["depends_on"])
            self.assertLess(by_name["blade_views"]["priority"], by_name["notifications_mail"]["priority"])

            # Singularization, no bogus models/root.go, Go middleware/handlers/storage_compat paths, target_artifacts
            self.assertIn("models/category.go", by_name["categories"]["target_artifacts"])
            self.assertIn("models/status.go", by_name["statuses"]["target_artifacts"])
            self.assertNotIn("models/root.go", by_name["root"]["target_artifacts"])
            self.assertEqual(by_name["categories"]["target_artifacts"], by_name["categories"]["target_layout_hints"])
            self.assertIn("handlers/storage_compat/storage_compat.go", by_name["storage"]["target_artifacts"])
            for f in plan["features"]:
                for p in f["target_artifacts"]:
                    self.assertNotIn("http/middleware", p)
                    self.assertNotIn("http/handlers", p)

            # DB objects populated and state boundaries scoped specifically
            self.assertIn("orders", by_name["orders"]["required_database_objects"])
            self.assertIn("categories", by_name["categories"]["required_database_objects"])
            self.assertEqual(by_name["root"]["required_state_boundaries"], [])
            self.assertEqual(by_name["statuses"]["required_state_boundaries"], [])
            self.assertIn("state.database_records", by_name["orders"]["required_state_boundaries"])

            # Mutual FK cycle produces diagnostics file + cycle_resolutions and breaks soft cycle cleanly
            db_path = mig / "audit" / "database.json"
            db_data = json.loads(db_path.read_text(encoding="utf-8"))
            db_data["effective_schema"]["categories"]["foreign_keys"] = [
                {"columns": ["featured_order_id"], "table": "orders", "references": ["id"]}
            ]
            db_path.write_text(json.dumps(db_data), encoding="utf-8")

            cycle_plan = planner_mod.generate_migration_plan(
                mig / "audit", fi_dir, mig / "contracts", "go", mig / "plans" / "go-cycle"
            )
            self.assertTrue(cycle_plan["dependency_cycles"])
            self.assertTrue(cycle_plan["dependency_cycle_resolutions"])
            self.assertTrue((mig / "plans" / "go-cycle" / "dependency-diagnostics.json").is_file())
            self.assertTrue(cycle_plan["feature_dependency_graph"]["valid"])

            with self.assertRaises(ValueError):
                planner_mod.generate_migration_plan(
                    mig / "audit",
                    fi_dir,
                    mig / "contracts",
                    "go",
                    mig / "plans" / "go-strict",
                    strict_cycles=True,
                )
            self.assertTrue((mig / "plans" / "go-strict" / "dependency-diagnostics.json").is_file())

    def test_custom_business_logic_hybrid_blade_livewire_framework_intel_and_custom_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "rich-php"
            for rel in (
                "routes",
                "app/Http/Controllers",
                "app/Http/Requests",
                "app/Models",
                "app/Services",
                "app/Actions",
                "app/Rules",
                "app/Exceptions",
                "app/Livewire",
                "resources/views/layouts",
                "resources/views/components",
                "resources/views/orders",
                "database/migrations",
            ):
                (php_app / rel).mkdir(parents=True, exist_ok=True)
            (php_app / "composer.json").write_text(
                json.dumps(
                    {
                        "require": {
                            "laravel/framework": "^12.0",
                            "livewire/livewire": "^3.0",
                            "spatie/laravel-query-builder": "^6.0",
                        }
                    }
                ),
                encoding="utf-8",
            )
            (php_app / "routes" / "web.php").write_text(
                "<?php\nRoute::post('/orders', [OrderController::class, 'store']);\n", encoding="utf-8"
            )
            (php_app / "app" / "Http" / "Controllers" / "OrderController.php").write_text(
                "<?php\nclass OrderController {\n"
                "  public function store(StoreOrderRequest $r) {\n"
                "    return DB::transaction(fn() => view('orders.show'));\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Http" / "Requests" / "StoreOrderRequest.php").write_text(
                "<?php\nclass StoreOrderRequest {\n"
                "  protected $stopOnFirstFailure = true;\n"
                "  protected function prepareForValidation() {}\n"
                "  public function rules() { return ['sku' => 'required|string']; }\n"
                "}\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Models" / "Order.php").write_text(
                "<?php\nclass Order extends Model {\n"
                "  use SoftDeletes;\n"
                "  protected $connection = 'reporting';\n"
                "  protected static function booted() {}\n"
                "  public function scopePaid($q) { return $q; }\n"
                "  public function items() { return $this->hasMany(OrderItem::class); }\n"
                "}\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Services" / "OrderPricingService.php").write_text("<?php\n", encoding="utf-8")
            (php_app / "app" / "Rules" / "ValidOrderSku.php").write_text("<?php\n", encoding="utf-8")
            (php_app / "app" / "Exceptions" / "OrderRejectedException.php").write_text("<?php\n", encoding="utf-8")
            (php_app / "app" / "Livewire" / "OrderBoard.php").write_text("<?php\nclass OrderBoard {}\n", encoding="utf-8")
            (php_app / "resources" / "views" / "layouts" / "app.blade.php").write_text(
                "<html><x-alert />@livewire('order-board')</html>\n", encoding="utf-8"
            )
            (php_app / "resources" / "views" / "orders" / "show.blade.php").write_text(
                "@csrf <form>@method('PUT')</form>\n", encoding="utf-8"
            )
            (php_app / "database" / "migrations" / "2024_01_01_000001_create_orders_table.php").write_text(
                "<?php\nSchema::create('orders', function ($t) { $t->id(); $t->softDeletes(); });\n"
                "DB::statement('CREATE VIEW order_summary_view AS SELECT id FROM orders');\n",
                encoding="utf-8",
            )

            mig = ws / ".laravel-migrate"
            audit_mod.audit_laravel_app(php_app, mig / "audit")
            # Simulate inventory emitting "views", "rules", "exceptions", "modular_files"
            inv_p = mig / "audit" / "inventory.json"
            inv = json.loads(inv_p.read_text(encoding="utf-8"))
            inv["views"] = list(inv.get("blade_views") or [])
            inv["rules"] = ["app/Rules/ValidOrderSku.php"]
            inv["exceptions"] = ["app/Exceptions/OrderRejectedException.php"]
            inv["modular_files"] = ["Modules/Orders/Domain/OrderCalculator.php"]
            inv_p.write_text(json.dumps(inv, indent=2), encoding="utf-8")

            # Custom non-Go/non-Rust target profile in .laravel-migrate/targets/ts.json
            (mig / "targets").mkdir(parents=True, exist_ok=True)
            (mig / "targets" / "ts.json").write_text(
                json.dumps(
                    {
                        "kind": "ts",
                        "framework": "laravel-ts",
                        "source_extensions": [".ts"],
                        "bootstrap_files": ["src/app.ts"],
                        "native_skills": ["writing-ts-apps"],
                        "layout_globs": {
                            "handlers": ["app/handlers/**/*.ts"],
                            "models": ["app/models/**/*.ts"],
                            "middleware": ["app/middleware/**/*.ts"],
                            "migrations": ["migrations/**/*"],
                            "tests": ["tests/**/*.test.ts"],
                        },
                    }
                ),
                encoding="utf-8",
            )

            fi_dir = mig / "framework-intelligence" / "ts"
            fi_dir.mkdir(parents=True)
            (fi_dir / "version.json").write_text(json.dumps({"framework": "laravel-ts", "toolchain_version": "5.8"}), encoding="utf-8")
            (fi_dir / "agents-instructions.md").write_text("# TypeScript Target Rules\n- Use strict DTOs.\n", encoding="utf-8")
            (fi_dir / "api-capabilities.json").write_text(
                json.dumps({"framework": "laravel-ts", "baseline_validation_commands": ["pnpm test"]}), encoding="utf-8"
            )
            (fi_dir / "documentation-index.json").write_text(
                json.dumps({"referenced_docs": ["docs/database.md", "docs/validation.md"], "skill_supporting_files": {}}),
                encoding="utf-8",
            )
            (fi_dir / "skills-index.json").write_text(
                json.dumps(
                    {
                        "skills": [
                            {
                                "name": "writing-ts-apps",
                                "description": "TS conventions",
                                "headings": ["Handlers", "Controllers"],
                                "summary": "Write clean TS handlers.",
                            },
                            {
                                "name": "database-and-models",
                                "description": "ORM and migrations",
                                "headings": ["Transactions", "Scopes"],
                                "summary": "Port Eloquent scopes and transactions.",
                            },
                        ],
                        "area_mapping": {
                            "application_structure": ["writing-ts-apps"],
                            "database_and_models": ["database-and-models"],
                        },
                    }
                ),
                encoding="utf-8",
            )

            plan = planner_mod.generate_migration_plan(
                mig / "audit",
                fi_dir,
                mig / "contracts",
                "ts",
                mig / "plans" / "ts",
                workspace=ws,
            )
            by_name = {f["feature"]: f for f in plan["features"]}

            # blade_views is NOT dropped even when Livewire is detected, and both emit ui_decomposition
            self.assertIn("frontend_livewire", by_name)
            self.assertIn("blade_views", by_name)
            self.assertIn("exceptions_and_validation_rules", by_name)
            self.assertTrue(by_name["frontend_livewire"]["ui_decomposition"]["decomposition_guidance"])
            self.assertIn("x-alert", by_name["blade_views"]["ui_decomposition"]["blade_component_tags"])

            # Custom profile uses .ts paths and custom skill, never Rust .rs paths
            self.assertEqual(plan["framework"], "laravel-ts")
            self.assertIn("app/handlers/orders.ts", by_name["orders"]["target_artifacts"])
            self.assertIn("app/models/order.ts", by_name["orders"]["target_artifacts"])
            self.assertNotIn("writing-laravel-ts-apps", by_name["orders"]["native_guidance"]["skills"])

            # Rich business logic, request metadata, locks, package usages, quirk policy, and FI injection
            orders_f = by_name["orders"]
            self.assertIn("app/Services/OrderPricingService.php", orders_f["business_logic"]["services_and_actions"])
            self.assertIn("Modules/Orders/Domain/OrderCalculator.php", orders_f["business_logic"]["services_and_actions"])
            self.assertTrue(orders_f["business_logic"]["locks_and_transactions"])
            self.assertIn("app/Http/Requests/StoreOrderRequest.php", orders_f["request_metadata"])
            self.assertEqual(orders_f["quirk_policy"]["mode"], "preserve_legacy_unless_approved")
            self.assertIn("eloquent_boot_hooks_or_global_scopes", orders_f["quirk_policy"]["detected_quirks"])
            self.assertIn("explicit_transactions_or_locks", orders_f["quirk_policy"]["detected_quirks"])
            self.assertEqual(orders_f["intentional_divergence"], [])
            self.assertTrue(orders_f["native_guidance"]["agents_highlights"])
            self.assertTrue(orders_f["native_guidance"]["skill_details"])
            self.assertIn("docs/database.md", orders_f["native_guidance"]["documentation_references"])

            md_text = (mig / "plans" / "ts" / "migration-plan.md").read_text(encoding="utf-8")
            self.assertIn("## Framework Intelligence Context", md_text)
            self.assertIn("**Depends on**:", md_text)
            self.assertIn("**Required DB objects**:", md_text)
            self.assertIn("**Required state boundaries**:", md_text)
            self.assertIn("**Native skills**:", md_text)


if __name__ == "__main__":
    unittest.main()
