"""Tests for complete unpatched Go/Rust workflow and negative readiness blocking on unsupported features."""

from __future__ import annotations

import importlib.util
import json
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


audit_mod = _load("wf_audit", "engine/source-analysis/audit_laravel.py")
fi_mod = _load("wf_fi", "engine/framework-intelligence/discover.py")
planner_mod = _load("wf_planner", "engine/migration-planner/planner.py")
scaffold_mod = _load("wf_scaffold", "engine/target-adapters/scaffold_target.py")
sec_mod = _load("wf_sec", "engine/target-adapters/security_scan.py")
report_mod = _load("wf_report", "engine/reporting/parity_report.py")
state_mod = _load("wf_state", "engine/checkpoint-manager/state_manager.py")


def _write_sample_php_app(php_app: Path, *, include_unsupported_route: bool = False, extra_package: str | None = None) -> None:
    (php_app / "app" / "Models").mkdir(parents=True, exist_ok=True)
    (php_app / "app" / "Http" / "Controllers").mkdir(parents=True, exist_ok=True)
    (php_app / "database" / "migrations").mkdir(parents=True, exist_ok=True)
    (php_app / "routes").mkdir(parents=True, exist_ok=True)
    (php_app / "config").mkdir(parents=True, exist_ok=True)

    require_map = {"php": "^8.2", "laravel/framework": "^11.0", "laravel/sanctum": "^4.0"}
    if extra_package:
        require_map[extra_package] = "^6.0"
    (php_app / "composer.json").write_text(json.dumps({"name": "acme/orders-api", "require": require_map}, indent=2), encoding="utf-8")

    (php_app / "app" / "Models" / "Order.php").write_text(
        """<?php
namespace App\\Models;
use Illuminate\\Database\\Eloquent\\Model;
use Illuminate\\Database\\Eloquent\\SoftDeletes;

class Order extends Model {
    use SoftDeletes;
    protected $fillable = ['reference', 'quantity'];
    protected $hidden = ['internal_note'];
}
""",
        encoding="utf-8",
    )
    (php_app / "app" / "Http" / "Controllers" / "OrderController.php").write_text(
        """<?php
namespace App\\Http\\Controllers;
use App\\Models\\Order;
use Illuminate\\Http\\Request;

class OrderController extends Controller {
    public function index() { return response()->json(Order::paginate(15)); }
    public function store(Request $r) {
        $data = $r->validate(['reference' => 'required|string', 'quantity' => 'required|integer|min:1']);
        return response()->json(Order::create($data), 201);
    }
    public function show(Order $order) { return response()->json($order); }
    public function update(Request $r, Order $order) {
        $order->update($r->validate(['reference' => 'sometimes|string', 'quantity' => 'sometimes|integer|min:1']));
        return response()->json($order);
    }
    public function destroy(Order $order) { $order->delete(); return response()->json(['deleted' => true]); }
}
""",
        encoding="utf-8",
    )
    (php_app / "database" / "migrations" / "2026_01_01_000001_create_orders_table.php").write_text(
        """<?php
use Illuminate\\Database\\Migrations\\Migration;
use Illuminate\\Database\\Schema\\Blueprint;
use Illuminate\\Support\\Facades\\Schema;

return new class extends Migration {
    public function up(): void {
        Schema::create('orders', function (Blueprint $table) {
            $table->id();
            $table->string('reference')->unique();
            $table->string('internal_note')->nullable();
            $table->integer('quantity')->default(1);
            $table->timestamps();
            $table->softDeletes();
        });
    }
};
""",
        encoding="utf-8",
    )
    api_routes = """<?php
use App\\Http\\Controllers\\OrderController;
use Illuminate\\Support\\Facades\\Route;

Route::get('/health', fn () => response()->json(['status' => 'ok']));
Route::apiResource('orders', OrderController::class);
"""
    if include_unsupported_route:
        api_routes += "Route::get('/legacy-xml', 'LegacyReportController@exportXml');\n"
    (php_app / "routes" / "api.php").write_text(api_routes, encoding="utf-8")


def _write_minimal_target_skeleton(target_dir: Path, target_kind: str) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    if target_kind == "go":
        (target_dir / "go.mod").write_text("module example.com/orders-go\n\ngo 1.22\n", encoding="utf-8")
        (target_dir / "AGENTS.md").write_text("# Laravel Go Target\n", encoding="utf-8")
        (target_dir / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")
    else:
        (target_dir / "Cargo.toml").write_text('[package]\nname = "orders_rust"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8")
        (target_dir / "AGENTS.md").write_text("# Laravel Rust Target\n", encoding="utf-8")
        (target_dir / "src").mkdir(exist_ok=True)
        (target_dir / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")


class TestWorkflowAndReadinessBlocking(unittest.TestCase):
    def test_unpatched_audit_plan_approve_generate_verify_go_and_rust(self) -> None:
        for tk in ("go", "rust"):
            with self.subTest(target=tk), tempfile.TemporaryDirectory() as td:
                ws = Path(td)
                mig = ws / ".laravel-migrate"
                php_app = ws / "app-php"
                tgt_app = ws / f"app-{tk}"
                _write_sample_php_app(php_app)
                _write_minimal_target_skeleton(tgt_app, tk)

                state_mod.init_workspace(
                    ws,
                    source_path=php_app,
                    go_target=(tgt_app if tk == "go" else None),
                    rust_target=(tgt_app if tk == "rust" else None),
                    active_target=tk,
                )
                audit_mod.audit_laravel_app(php_app, output_dir=mig / "audit")
                fi_mod.discover_framework_intelligence(tgt_app, tk, output_dir=mig / "framework-intelligence" / tk)
                (mig / "contracts").mkdir(parents=True, exist_ok=True)
                planner_mod.generate_migration_plan(
                    mig / "audit",
                    mig / "framework-intelligence" / tk,
                    mig / "contracts",
                    tk,
                    mig / "plans" / tk,
                    tgt_app,
                )
                plan_doc = json.loads((mig / "plans" / tk / "plan.json").read_text(encoding="utf-8"))
                decs = {
                    str(item.get("package")): str(item.get("recommended_strategy") or "built_in")
                    for item in (plan_doc.get("package_compatibility") or [])
                    if isinstance(item, dict) and item.get("package") in (plan_doc.get("decisions_required_packages") or [])
                }
                state_mod.approve_plan(ws, tk, package_decisions=decs)

                scaffold_mod.generate_from_audit(mig / "audit", tgt_app, tk, allow_overwrite=True)
                sec_res = sec_mod.scan_target(tgt_app, tk)
                self.assertEqual(sec_res["status"], "verified", sec_res)
                (mig / "verification" / tk).mkdir(parents=True, exist_ok=True)
                (mig / "verification" / tk / "security-scan.json").write_text(json.dumps(sec_res, indent=2), encoding="utf-8")

                rm = json.loads((mig / "generated" / tk / "route-mapping.json").read_text(encoding="utf-8"))
                statuses = {r["route"]: r["status"] for r in rm["routes"]}
                self.assertEqual(statuses.get("GET /api/orders"), "implemented", statuses)
                self.assertEqual(statuses.get("POST /api/orders"), "implemented", statuses)

    def test_unsupported_routes_unapproved_packages_and_failed_db_block_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            mig = ws / ".laravel-migrate"
            php_app = ws / "app-php"
            go_app = ws / "app-go"
            _write_sample_php_app(php_app, include_unsupported_route=True, extra_package="spatie/laravel-permission")
            _write_minimal_target_skeleton(go_app, "go")

            state_mod.init_workspace(ws, source_path=php_app, go_target=go_app, active_target="go")
            audit_mod.audit_laravel_app(php_app, output_dir=mig / "audit")
            fi_mod.discover_framework_intelligence(go_app, "go", output_dir=mig / "framework-intelligence" / "go")
            (mig / "contracts").mkdir(parents=True, exist_ok=True)
            planner_mod.generate_migration_plan(
                mig / "audit",
                mig / "framework-intelligence" / "go",
                mig / "contracts",
                "go",
                mig / "plans" / "go",
                go_app,
            )

            # Unapproved required package decisions must block approve_plan
            with self.assertRaises(ValueError):
                state_mod.approve_plan(ws, "go", package_decisions={})

            plan_doc = json.loads((mig / "plans" / "go" / "plan.json").read_text(encoding="utf-8"))
            decs = {
                str(p): "native_port"
                for p in (plan_doc.get("decisions_required_packages") or [])
            }
            state_mod.approve_plan(ws, "go", package_decisions=decs)
            scaffold_mod.generate_from_audit(mig / "audit", go_app, "go", allow_overwrite=True)

            # Unsupported route must be flagged in route-mapping.json and block switch_readiness
            rm = json.loads((mig / "generated" / "go" / "route-mapping.json").read_text(encoding="utf-8"))
            statuses = {r["route"]: r["status"] for r in rm["routes"]}
            self.assertEqual(statuses.get("GET /api/legacy-xml"), "unsupported", statuses)

            (mig / "verification" / "go").mkdir(parents=True, exist_ok=True)
            (mig / "verification" / "go" / "database-parity.json").write_text(
                json.dumps({"parity": False, "compatible": False, "status": "failed", "missing_tables": ["orders"]}),
                encoding="utf-8",
            )
            rep = report_mod.build_parity_report(ws)
            sr = rep["switch_readiness"]
            self.assertFalse(sr["ready_to_switch"], sr)
            self.assertIn(sr["status"], ("blocked", "failed", "partially_verified"), sr)
            blockers_joined = " ".join(sr.get("blockers") or [])
            self.assertIn("GET /api/legacy-xml", blockers_joined, sr)
            self.assertIn("database_parity", blockers_joined, sr)


if __name__ == "__main__":
    unittest.main()
