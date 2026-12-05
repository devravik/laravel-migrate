"""Tests for workspace discovery and read-only Laravel PHP source auditing."""

from __future__ import annotations

import importlib.util
import json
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


discover_mod = _load_module("project_discovery", "engine/project-discovery/discover.py")
audit_mod = _load_module("source_audit", "engine/source-analysis/audit_laravel.py")


def _create_sample_laravel_php(app_dir: Path) -> None:
    (app_dir / "app" / "Http" / "Controllers").mkdir(parents=True)
    (app_dir / "app" / "Models").mkdir(parents=True)
    (app_dir / "app" / "Policies").mkdir(parents=True)
    (app_dir / "app" / "Jobs").mkdir(parents=True)
    (app_dir / "bootstrap").mkdir(parents=True)
    (app_dir / "config").mkdir(parents=True)
    (app_dir / "database" / "migrations").mkdir(parents=True)
    (app_dir / "routes").mkdir(parents=True)
    (app_dir / "tests" / "Feature").mkdir(parents=True)

    (app_dir / "artisan").write_text("#!/usr/bin/env php\n", encoding="utf-8")
    (app_dir / "composer.json").write_text(
        json.dumps(
            {
                "require": {
                    "php": "^8.4",
                    "laravel/framework": "^12.0",
                }
            }
        ),
        encoding="utf-8",
    )
    (app_dir / "package.json").write_text(
        json.dumps({"dependencies": {"@inertiajs/react": "^2.0", "react": "^19.0"}}),
        encoding="utf-8",
    )
    (app_dir / ".env").write_text(
        "APP_KEY=base64:SUPER_SECRET_SHOULD_NOT_LEAK\n"
        "DB_CONNECTION=pgsql\n"
        "DB_DATABASE=orders_prod\n"
        "DB_PASSWORD=top_secret_password\n",
        encoding="utf-8",
    )
    (app_dir / "routes" / "web.php").write_text(
        "<?php\nRoute::get('/orders', [OrderController::class, 'index']);\n"
        "Route::post('/orders', [OrderController::class, 'store']);\n",
        encoding="utf-8",
    )
    (app_dir / "app" / "Http" / "Controllers" / "OrderController.php").write_text(
        "<?php\nclass OrderController {}\n", encoding="utf-8"
    )
    (app_dir / "app" / "Models" / "Order.php").write_text(
        "<?php\nclass Order { protected $table = 'orders'; }\n", encoding="utf-8"
    )
    (app_dir / "database" / "migrations" / "2026_01_01_000000_create_orders_table.php").write_text(
        "<?php\nSchema::create('orders', function ($table) {});\n", encoding="utf-8"
    )
    (app_dir / "tests" / "Feature" / "OrderTest.php").write_text(
        "<?php\nclass OrderTest {}\n", encoding="utf-8"
    )


class TestDiscoveryAndAudit(unittest.TestCase):
    def test_discovers_php_source_and_ignores_arbitrary_go_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "shop-app"
            _create_sample_laravel_php(php_app)

            # Arbitrary Go folder must NOT be misidentified as Laravel Go
            plain_go = ws / "random-go-tool"
            plain_go.mkdir()
            (plain_go / "go.mod").write_text("module example.com/tool\n\ngo 1.24\n", encoding="utf-8")

            res = discover_mod.discover_workspace(ws)
            self.assertEqual(len(res["php_sources"]), 1)
            self.assertEqual(res["php_sources"][0]["name"], "shop-app")
            self.assertIn("@inertiajs/react", res["php_sources"][0]["frontend_stack"])
            self.assertEqual(res["go_targets"], [])
            self.assertEqual(res["rust_targets"], [])
            self.assertFalse(res["requires_disambiguation"])
            self.assertTrue(res["suggested_targets"]["go"].endswith("shop-app-go"))

    def test_verifies_official_go_and_rust_targets_and_ambiguity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            _create_sample_laravel_php(ws / "app-one")
            _create_sample_laravel_php(ws / "app-two")

            go_app = ws / "app-one-go"
            (go_app / "bootstrap").mkdir(parents=True)
            (go_app / ".agents" / "skills" / "writing-laravel-go-apps").mkdir(parents=True)
            (go_app / "go.mod").write_text(
                "module app-one-go\n\ngo 1.26\n\nrequire github.com/laravel/go v0.1.0\n",
                encoding="utf-8",
            )
            (go_app / "bootstrap" / "app.go").write_text("package bootstrap\n", encoding="utf-8")
            (go_app / "AGENTS.md").write_text("# Laravel Go\n", encoding="utf-8")

            rust_app = ws / "app-one-rust"
            (rust_app / "src").mkdir(parents=True)
            (rust_app / ".agents" / "skills" / "writing-laravel-rust-apps").mkdir(parents=True)
            (rust_app / "Cargo.toml").write_text(
                '[package]\nname = "app-one-rust"\nedition = "2024"\n\n[dependencies]\nlaravel = "0.1.0"\n',
                encoding="utf-8",
            )
            (rust_app / "src" / "app.rs").write_text("pub fn configure() {}\n", encoding="utf-8")

            res = discover_mod.discover_workspace(ws)
            self.assertTrue(res["requires_disambiguation"])
            self.assertEqual(len(res["go_targets"]), 1)
            self.assertTrue(res["go_targets"][0]["verified"])
            self.assertEqual(len(res["rust_targets"]), 1)
            self.assertTrue(res["rust_targets"][0]["verified"])

    def test_audit_redacts_secrets_and_outputs_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "billing"
            _create_sample_laravel_php(php_app)
            out_dir = ws / ".laravel-migrate" / "audit"

            result = audit_mod.audit_laravel_app(php_app, out_dir)
            self.assertEqual(result["summary"]["routes_discovered"], 2)
            self.assertEqual(result["summary"]["models"], 1)
            self.assertEqual(result["summary"]["tables"], 1)

            db_json = (out_dir / "database.json").read_text(encoding="utf-8")
            report_md = (out_dir / "audit-report.md").read_text(encoding="utf-8")
            self.assertNotIn("SUPER_SECRET_SHOULD_NOT_LEAK", db_json)
            self.assertNotIn("top_secret_password", db_json)
            self.assertNotIn("top_secret_password", report_md)
            self.assertIn("orders", result["database"]["created_tables"])

    def test_grouped_resource_routes_requests_policies_and_artisan_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "grouped-app"
            _create_sample_laravel_php(php_app)
            (php_app / "app" / "Http" / "Requests").mkdir(parents=True)
            (php_app / "routes" / "api.php").write_text(
                "<?php\n"
                "Route::prefix('v1')->middleware(['auth:sanctum'])->group(function () {\n"
                "    Route::apiResource('orders', OrderController::class);\n"
                "});\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Http" / "Requests" / "StoreOrderRequest.php").write_text(
                "<?php\nclass StoreOrderRequest { public function rules() { return ['sku' => 'required', 'qty' => 'integer']; } }\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Policies" / "OrderPolicy.php").write_text(
                "<?php\nclass OrderPolicy { public function viewAny($u) {} public function create($u) {} }\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Models" / "Order.php").write_text(
                "<?php\nclass Order { use SoftDeletes; protected $table = 'orders'; protected $fillable = ['sku', 'qty']; protected $casts = ['qty' => 'integer']; }\n",
                encoding="utf-8",
            )

            # run_artisan=True without vendor/ should cleanly fall back to static parser
            result = audit_mod.audit_laravel_app(php_app, run_artisan=True)
            inv = result["inventory"]
            self.assertEqual(inv["route_discovery_mode"], "static")
            api_uris = [r["uri"] for r in inv["routes"] if r["file"] == "routes/api.php"]
            self.assertIn("/api/v1/orders", api_uris)
            self.assertIn("/api/v1/orders/{id}", api_uris)
            self.assertEqual(len(api_uris), 5)
            api_mw = [r["middleware"] for r in inv["routes"] if r["file"] == "routes/api.php"][0]
            self.assertIn("auth:sanctum", api_mw)
            self.assertIn("sku", inv["request_rules"]["app/Http/Requests/StoreOrderRequest.php"])
            self.assertEqual(
                inv["policy_abilities"]["app/Policies/OrderPolicy.php"],
                ["viewAny", "create"],
            )
            self.assertTrue(inv["model_details"]["app/Models/Order.php"]["soft_deletes"])
            self.assertEqual(inv["model_details"]["app/Models/Order.php"]["fillable"], ["sku", "qty"])


if __name__ == "__main__":
    unittest.main()
