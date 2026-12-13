"""Offline Verification: Deep Legacy Audit, CRUD/$hidden/SoftDeletes/Sanctum/Async Codegen, Gateway Switcher, 3-Way Mock Parity & Switch Readiness."""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "engine" / "source-analysis"))
sys.path.insert(0, str(REPO_ROOT / "engine" / "target-adapters"))
sys.path.insert(0, str(REPO_ROOT / "engine" / "deployment-generator"))
sys.path.insert(0, str(REPO_ROOT / "engine" / "differential-runner"))
sys.path.insert(0, str(REPO_ROOT / "engine" / "reporting"))
sys.path.insert(0, str(REPO_ROOT / "engine" / "checkpoint-manager"))


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


audit_mod = _load("m68_audit", "engine/source-analysis/audit_laravel.py")
scaffold_mod = _load("m69_scaffold", "engine/target-adapters/scaffold_target.py")
deploy_mod = _load("m70_deploy", "engine/deployment-generator/generator.py")
runner_mod = _load("m70_runner", "engine/differential-runner/runner.py")
report_mod = _load("m71_report", "engine/reporting/parity_report.py")
legacy_fx = _load("legacy_erp_fx", "tests/helpers/legacy_erp_fixture.py")
_write_legacy_erp_fixture = legacy_fx._write_legacy_erp_fixture


class _MockBackendServer:
    """In-memory mock HTTP runtime simulating PHP, Go, or Rust sharing state."""

    def __init__(self, backend_name: str, shared_db: dict[str, Any], leak_hidden: bool = False) -> None:
        self.backend_name = backend_name
        self.shared_db = shared_db
        self.leak_hidden = leak_hidden
        self.httpd: _ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.base_url: str = ""

    def __enter__(self) -> "_MockBackendServer":
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send(self, code: int, payload: Any) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                ln = int(self.headers.get("Content-Length") or "0")
                if ln <= 0:
                    return {}
                return json.loads(self.rfile.read(ln).decode("utf-8"))

            def _authorized(self) -> bool:
                auth = self.headers.get("Authorization") or ""
                return auth == f"Bearer {parent.shared_db['token']}"

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path in ("/up", "/api/health"):
                    self._send(200, {"status": "ok"})
                    return
                if path == "/api/user":
                    if not self._authorized():
                        self._send(401, {"message": "Unauthenticated."})
                        return
                    user_payload: dict[str, Any] = {"id": 1, "email": "alice@example.com", "name": "Alice"}
                    if parent.leak_hidden:
                        user_payload["password"] = "$2y$12$SECRET_LEAKED_HASH"
                    self._send(200, user_payload)
                    return
                if path == "/api/orders":
                    if not self._authorized():
                        self._send(401, {"message": "Unauthenticated."})
                        return
                    active = [dict(o) for o in parent.shared_db["orders"].values() if o.get("deleted_at") is None]
                    if "page=" in self.path:
                        self._send(
                            200,
                            {
                                "current_page": 1,
                                "data": active,
                                "per_page": 15,
                                "total": len(active),
                            },
                        )
                    else:
                        self._send(200, {"orders": active})
                    return
                if path.startswith("/api/orders/"):
                    if not self._authorized():
                        self._send(401, {"message": "Unauthenticated."})
                        return
                    oid = int(path.rsplit("/", 1)[-1])
                    rec = parent.shared_db["orders"].get(oid)
                    if not rec or rec.get("deleted_at") is not None:
                        self._send(404, {"message": "Not Found"})
                        return
                    self._send(200, rec)
                    return
                self._send(404, {"message": "Not Found"})

            def do_POST(self) -> None:
                path = self.path.split("?", 1)[0]
                body = self._read_json()
                if path == "/api/login":
                    self._send(200, {"token": parent.shared_db["token"], "user": {"id": 1, "email": body.get("email")}})
                    return
                if path == "/api/orders":
                    if not self._authorized():
                        self._send(401, {"message": "Unauthenticated."})
                        return
                    if not body.get("reference"):
                        self._send(422, {"message": "The reference field is required.", "errors": {"reference": ["The reference field is required."]}})
                        return
                    oid = parent.shared_db["next_id"]
                    parent.shared_db["next_id"] += 1
                    rec = {
                        "id": oid,
                        "reference": body["reference"],
                        "total": body.get("total", "19.90"),
                        "deleted_at": None,
                    }
                    parent.shared_db["orders"][oid] = rec
                    self._send(201, rec)
                    return
                self._send(404, {"message": "Not Found"})

            def do_PUT(self) -> None:
                path = self.path.split("?", 1)[0]
                if not path.startswith("/api/orders/"):
                    self._send(404, {"message": "Not Found"})
                    return
                if not self._authorized():
                    self._send(401, {"message": "Unauthenticated."})
                    return
                oid = int(path.rsplit("/", 1)[-1])
                rec = parent.shared_db["orders"].get(oid)
                if not rec or rec.get("deleted_at") is not None:
                    self._send(404, {"message": "Not Found"})
                    return
                body = self._read_json()
                rec.update({k: v for k, v in body.items() if k in ("reference", "total")})
                self._send(200, rec)

            def do_DELETE(self) -> None:
                path = self.path.split("?", 1)[0]
                if not path.startswith("/api/orders/"):
                    self._send(404, {"message": "Not Found"})
                    return
                if not self._authorized():
                    self._send(401, {"message": "Unauthenticated."})
                    return
                oid = int(path.rsplit("/", 1)[-1])
                rec = parent.shared_db["orders"].get(oid)
                if not rec or rec.get("deleted_at") is not None:
                    self._send(404, {"message": "Not Found"})
                    return
                rec["deleted_at"] = "2026-12-06T00:00:00Z"
                self._send(200, {"deleted": True})

        self.httpd = _ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = int(self.httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.thread is not None:
            self.thread.join(timeout=2)


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


legacy_fx = _load("legacy_erp_fx", "tests/helpers/legacy_erp_fixture.py")
_write_legacy_erp_fixture = legacy_fx._write_legacy_erp_fixture


report_mod = _load("m71_report", "engine/reporting/parity_report.py")
legacy_fx = _load("legacy_erp_fx", "tests/helpers/legacy_erp_fixture.py")
_write_legacy_erp_fixture = legacy_fx._write_legacy_erp_fixture


class _MockBackendServer:
    """In-memory mock HTTP runtime simulating PHP, Go, or Rust sharing state."""

    def __init__(self, backend_name: str, shared_db: dict[str, Any], leak_hidden: bool = False) -> None:
        self.backend_name = backend_name
        self.shared_db = shared_db
        self.leak_hidden = leak_hidden
        self.httpd: _ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.base_url: str = ""

    def __enter__(self) -> "_MockBackendServer":
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send(self, code: int, payload: Any) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                ln = int(self.headers.get("Content-Length") or "0")
                if ln <= 0:
                    return {}
                return json.loads(self.rfile.read(ln).decode("utf-8"))

            def _authorized(self) -> bool:
                auth = self.headers.get("Authorization") or ""
                return auth == f"Bearer {parent.shared_db['token']}"

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path in ("/up", "/api/health"):
                    self._send(200, {"status": "ok"})
                    return
                if path == "/api/user":
                    if not self._authorized():
                        self._send(401, {"message": "Unauthenticated."})
                        return
                    user_payload: dict[str, Any] = {"id": 1, "email": "alice@example.com", "name": "Alice"}
                    if parent.leak_hidden:
                        user_payload["password"] = "$2y$12$SECRET_LEAKED_HASH"
                    self._send(200, user_payload)
                    return
                if path == "/api/orders":
                    if not self._authorized():
                        self._send(401, {"message": "Unauthenticated."})
                        return
                    active = [dict(o) for o in parent.shared_db["orders"].values() if o.get("deleted_at") is None]
                    if "page=" in self.path:
                        self._send(
                            200,
                            {
                                "current_page": 1,
                                "data": active,
                                "per_page": 15,
                                "total": len(active),
                            },
                        )
                    else:
                        self._send(200, {"orders": active})
                    return
                if path.startswith("/api/orders/"):
                    if not self._authorized():
                        self._send(401, {"message": "Unauthenticated."})
                        return
                    oid = int(path.rsplit("/", 1)[-1])
                    rec = parent.shared_db["orders"].get(oid)
                    if not rec or rec.get("deleted_at") is not None:
                        self._send(404, {"message": "Not Found"})
                        return
                    self._send(200, rec)
                    return
                self._send(404, {"message": "Not Found"})

            def do_POST(self) -> None:
                path = self.path.split("?", 1)[0]
                body = self._read_json()
                if path == "/api/login":
                    self._send(200, {"token": parent.shared_db["token"], "user": {"id": 1, "email": body.get("email")}})
                    return
                if path == "/api/orders":
                    if not self._authorized():
                        self._send(401, {"message": "Unauthenticated."})
                        return
                    if not body.get("reference"):
                        self._send(422, {"message": "The reference field is required.", "errors": {"reference": ["The reference field is required."]}})
                        return
                    oid = parent.shared_db["next_id"]
                    parent.shared_db["next_id"] += 1
                    rec = {
                        "id": oid,
                        "reference": body["reference"],
                        "total": body.get("total", "19.90"),
                        "deleted_at": None,
                    }
                    parent.shared_db["orders"][oid] = rec
                    self._send(201, rec)
                    return
                self._send(404, {"message": "Not Found"})

            def do_PUT(self) -> None:
                path = self.path.split("?", 1)[0]
                if not path.startswith("/api/orders/"):
                    self._send(404, {"message": "Not Found"})
                    return
                if not self._authorized():
                    self._send(401, {"message": "Unauthenticated."})
                    return
                oid = int(path.rsplit("/", 1)[-1])
                rec = parent.shared_db["orders"].get(oid)
                if not rec or rec.get("deleted_at") is not None:
                    self._send(404, {"message": "Not Found"})
                    return
                body = self._read_json()
                rec.update({k: v for k, v in body.items() if k in ("reference", "total")})
                self._send(200, rec)

            def do_DELETE(self) -> None:
                path = self.path.split("?", 1)[0]
                if not path.startswith("/api/orders/"):
                    self._send(404, {"message": "Not Found"})
                    return
                if not self._authorized():
                    self._send(401, {"message": "Unauthenticated."})
                    return
                oid = int(path.rsplit("/", 1)[-1])
                rec = parent.shared_db["orders"].get(oid)
                if not rec or rec.get("deleted_at") is not None:
                    self._send(404, {"message": "Not Found"})
                    return
                rec["deleted_at"] = "2026-12-06T00:00:00Z"
                self._send(200, {"deleted": True})

        self.httpd = _ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = int(self.httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.thread is not None:
            self.thread.join(timeout=2)


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _write_legacy_erp_fixture(php_dir: Path) -> None:
    """Create a realistic legacy Laravel PHP app with SQL dump, array validation, $hidden, SoftDeletes & async."""
    (php_dir / "app" / "Models").mkdir(parents=True, exist_ok=True)
    (php_dir / "app" / "Http" / "Controllers").mkdir(parents=True, exist_ok=True)
    (php_dir / "app" / "Http" / "Requests").mkdir(parents=True, exist_ok=True)
    (php_dir / "app" / "Console" / "Commands").mkdir(parents=True, exist_ok=True)
    (php_dir / "app" / "Jobs").mkdir(parents=True, exist_ok=True)
    (php_dir / "database" / "schema").mkdir(parents=True, exist_ok=True)
    (php_dir / "database" / "migrations").mkdir(parents=True, exist_ok=True)
    (php_dir / "routes").mkdir(parents=True, exist_ok=True)

    (php_dir / "composer.json").write_text(
        json.dumps(
            {
                "name": "acme/legacy-erp",
                "require": {
                    "php": "^8.2",
                    "laravel/framework": "^11.0",
                    "laravel/sanctum": "^4.0",
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # M68: Schema SQL dump (historical tables squashed)
    (php_dir / "database" / "schema" / "pgsql-schema.sql").write_text(
        """
CREATE TABLE public.users (
    id bigint NOT NULL,
    name character varying(255) NOT NULL,
    email character varying(255) NOT NULL,
    password character varying(255) NOT NULL,
    remember_token character varying(100),
    created_at timestamp(0) without time zone,
    updated_at timestamp(0) without time zone,
    PRIMARY KEY (id),
    CONSTRAINT users_email_unique UNIQUE (email)
);
CREATE TABLE public.tenants (
    id bigint NOT NULL,
    slug character varying(80) NOT NULL,
    PRIMARY KEY (id)
);
""",
        encoding="utf-8",
    )

    # Incremental migration on top of SQL dump
    (php_dir / "database" / "migrations" / "2025_01_10_000001_create_orders_table.php").write_text(
        """<?php
use Illuminate\\Database\\Migrations\\Migration;
use Illuminate\\Database\\Schema\\Blueprint;
use Illuminate\\Support\\Facades\\DB;
use Illuminate\\Support\\Facades\\Schema;

return new class extends Migration {
    public function up(): void {
        Schema::create('orders', function (Blueprint $table) {
            $table->id();
            $table->string('tenant_id', 64)->default('default');
            $table->string('reference', 80)->unique();
            $table->string('internal_note', 255)->nullable();
            $table->enum('status', ['pending', 'paid', 'cancelled'])->default('pending');
            $table->decimal('subtotal', 12, 2);
            $table->decimal('tax', 12, 2)->default('0.00');
            $table->decimal('total', 12, 2)->storedAs('subtotal + tax');
            $table->timestamps();
            $table->softDeletes();
            $table->index(['tenant_id', 'status'], 'orders_tenant_status_idx');
        });
        DB::statement("ALTER TABLE orders ADD CONSTRAINT orders_subtotal_positive CHECK (subtotal >= 0)");
    }
};
""",
        encoding="utf-8",
    )

    (php_dir / "app" / "Models" / "User.php").write_text(
        """<?php
namespace App\\Models;
use Illuminate\\Foundation\\Auth\\User as Authenticatable;
use Laravel\\Sanctum\\HasApiTokens;

class User extends Authenticatable {
    use HasApiTokens;
    protected $fillable = ['name', 'email', 'password'];
    protected $hidden = ['password', 'remember_token'];
}
""",
        encoding="utf-8",
    )

    (php_dir / "app" / "Models" / "Order.php").write_text(
        """<?php
namespace App\\Models;
use Illuminate\\Database\\Eloquent\\Model;
use Illuminate\\Database\\Eloquent\\SoftDeletes;

class Order extends Model {
    use SoftDeletes;
    protected $fillable = ['tenant_id', 'reference', 'internal_note', 'status', 'subtotal', 'tax'];
    protected $hidden = ['internal_note'];
}
""",
        encoding="utf-8",
    )

    # M68: Array-syntax validation + Rule::unique()->ignore()
    (php_dir / "app" / "Http" / "Requests" / "UpdateOrderRequest.php").write_text(
        """<?php
namespace App\\Http\\Requests;
use Illuminate\\Foundation\\Http\\FormRequest;
use Illuminate\\Validation\\Rule;

class UpdateOrderRequest extends FormRequest {
    public function rules(): array {
        return [
            'reference' => [
                'required',
                'string',
                'max:80',
                Rule::unique('orders', 'reference')->ignore($this->route('order')),
            ],
            'status' => ['required', Rule::in(['pending', 'paid', 'cancelled'])],
            'subtotal' => ['required', 'numeric', 'min:0'],
        ];
    }
}
""",
        encoding="utf-8",
    )

    # M68: Controller with inline validate + paginate
    (php_dir / "app" / "Http" / "Controllers" / "OrderController.php").write_text(
        """<?php
namespace App\\Http\\Controllers;
use App\\Models\\Order;
use Illuminate\\Http\\Request;

class OrderController extends Controller {
    public function index(Request $request) {
        return Order::query()->latest('id')->paginate(15);
    }

    public function store(Request $request) {
        $validated = $request->validate([
            'reference' => ['required', 'string', 'max:80', 'unique:orders,reference'],
            'subtotal' => 'required|numeric|min:0',
        ]);
        return response()->json(Order::create($validated), 201);
    }
}
""",
        encoding="utf-8",
    )

    (php_dir / "app" / "Console" / "Commands" / "PruneStaleOrders.php").write_text(
        """<?php
namespace App\\Console\\Commands;
use Illuminate\\Console\\Command;

class PruneStaleOrders extends Command {
    protected $signature = 'orders:prune';
    protected $description = 'Archive stale unpaid orders';
    public function handle(): int { return 0; }
}
""",
        encoding="utf-8",
    )

    (php_dir / "app" / "Jobs" / "DispatchOrderReceipt.php").write_text(
        """<?php
namespace App\\Jobs;
use Illuminate\\Contracts\\Queue\\ShouldQueue;

class DispatchOrderReceipt implements ShouldQueue {
    public int $tries = 3;
    public string $queue = 'emails';
    public function handle(): void {}
}
""",
        encoding="utf-8",
    )

    (php_dir / "routes" / "api.php").write_text(
        """<?php
use App\\Http\\Controllers\\OrderController;
use Illuminate\\Support\\Facades\\Route;

Route::middleware('auth:sanctum')->group(function () {
    Route::apiResource('orders', OrderController::class);
});
""",
        encoding="utf-8",
    )

    (php_dir / "routes" / "console.php").write_text(
        """<?php
use Illuminate\\Support\\Facades\\Schedule;
Schedule::command('orders:prune')->daily()->withoutOverlapping()->onOneServer();
""",
        encoding="utf-8",
    )


class TestOfflineLegacyCutoverParity(unittest.TestCase):
    def test_deep_legacy_audit_arrays_inline_rules_sql_dump_and_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            php_dir = Path(tmp) / "legacy-php"
            _write_legacy_erp_fixture(php_dir)
            out_dir = Path(tmp) / "audit"
            res_audit = audit_mod.audit_laravel_app(php_dir, out_dir)
            inv = res_audit["inventory"]

            # SQL dump + incremental migration merged chronologically
            tables = res_audit["database"]["effective_schema"]
            self.assertIn("users", tables)
            self.assertIn("tenants", tables)
            self.assertIn("orders", tables)
            order_cols = tables["orders"]["columns"]
            self.assertEqual(order_cols["tenant_id"]["default"], "'default'")
            self.assertIn("ENUM('pending','paid','cancelled')", order_cols["status"]["type"])
            self.assertEqual(order_cols["total"]["stored_as"], "subtotal + tax")
            self.assertEqual(order_cols["tax"]["default"], "'0.00'")
            self.assertIn("orders_subtotal_positive", [c["name"] for c in tables["orders"].get("checks") or []])
            self.assertIn("orders_tenant_status_idx", [ix.get("name") for ix in tables["orders"].get("indexes") or []])

            # $hidden + SoftDeletes + Array/Inline Validation Rules + Controller Actions
            user_model = inv["model_details"]["app/Models/User.php"]
            self.assertEqual(user_model["hidden"], ["password", "remember_token"])
            order_model = inv["model_details"]["app/Models/Order.php"]
            self.assertTrue(order_model["soft_deletes"])
            self.assertEqual(order_model["hidden"], ["internal_note"])

            req_upd = inv["request_rules"]["app/Http/Requests/UpdateOrderRequest.php"]
            self.assertIn("required", req_upd["reference"])
            self.assertIn("max:80", req_upd["reference"])
            self.assertIn("unique:orders,reference", req_upd["reference"])
            self.assertIn("in:pending,paid,cancelled", req_upd["status"])

            ctrl_rules = inv["request_rules"]["app/Http/Controllers/OrderController.php"]
            self.assertIn("required", ctrl_rules["reference"])
            self.assertIn("unique:orders,reference", ctrl_rules["reference"])

            ctrl = inv["controller_actions"]["OrderController"]
            self.assertIn("length_aware", ctrl["pagination_modes"])
            self.assertTrue(ctrl["has_inline_validation"])

            # Command, job, schedule captured cleanly
            self.assertTrue(any(c["signature"] == "orders:prune" for c in inv["command_details"]))
            self.assertTrue(any(j["queue"] == "emails" and j["tries"] == 3 for j in inv["job_details"]))
            self.assertTrue(any("orders:prune" in str(s.get("target")) for s in inv["schedules"]))

    def test_codegen_crud_hidden_softdeletes_pagination_sanctum_async_and_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "legacy-php"
            _write_legacy_erp_fixture(php_dir)
            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_mod.audit_laravel_app(php_dir, audit_dir)

            # Go generation
            go_dir = ws / "legacy-go"
            (go_dir / "handlers").mkdir(parents=True, exist_ok=True)
            (go_dir / "models").mkdir(parents=True, exist_ok=True)
            (go_dir / "routes").mkdir(parents=True, exist_ok=True)
            (go_dir / "database" / "migrations").mkdir(parents=True, exist_ok=True)
            (go_dir / "go.mod").write_text("module legacygo\n\ngo 1.25\n", encoding="utf-8")

            go_res = scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)
            go_order_model = (go_dir / "models" / "order.go").read_text(encoding="utf-8")
            self.assertIn('`json:"-"`', go_order_model)

            go_orders_h = (go_dir / "handlers" / "orders" / "orders.go").read_text(encoding="utf-8")
            for fn in ("func Index(", "func Show(", "func Store(", "func Update(", "func Destroy("):
                self.assertIn(fn, go_orders_h)
            self.assertIn('WhereNull("deleted_at")', go_orders_h)
            self.assertIn('.Where("tenant_id", "=", tenantID)', go_orders_h)
            self.assertIn("verifyTenantMembership(r)", go_orders_h)
            self.assertIn(".Paginate(r, r.Page(perPage))", go_orders_h)
            self.assertIn('db.Values{"deleted_at": time.Now().UTC()}', go_orders_h)
            self.assertIn("model.Unique[models.Order]().Ignore(&item)", go_orders_h)

            go_routes = (go_dir / "routes" / "laravel_migrate_generated.go").read_text(encoding="utf-8")
            self.assertIn('api.Get("/health"', go_routes)
            self.assertIn("authAPI :=", go_routes)
            self.assertIn("middleware.RequireSanctumBearer()", go_routes)
            self.assertIn('authAPI.Put("/orders/{id}"', go_routes)
            self.assertIn('authAPI.Delete("/orders/{id}"', go_routes)

            # M70 async Go scaffolds
            self.assertTrue((go_dir / "commands" / "laravel_migrate_generated_commands.go").is_file())
            self.assertTrue((go_dir / "jobs" / "laravel_migrate_generated_jobs.go").is_file())
            self.assertTrue((go_dir / "commands" / "schedule_generated.go").is_file())
            go_sched = (go_dir / "commands" / "schedule_generated.go").read_text(encoding="utf-8")
            self.assertIn("OnOneRunner()", go_sched)
            self.assertNotIn("OnOneServer()", go_sched)

            # All CRUD route mappings report implemented
            put_map = [r for r in go_res["route_mappings"] if r["method"] == "PUT" and "/orders" in r["uri"]]
            del_map = [r for r in go_res["route_mappings"] if r["method"] == "DELETE" and "/orders" in r["uri"]]
            self.assertEqual(put_map[0]["status"], "implemented")
            self.assertEqual(del_map[0]["status"], "implemented")

            # Rust generation
            rs_dir = ws / "legacy-rust"
            (rs_dir / "src" / "models").mkdir(parents=True, exist_ok=True)
            (rs_dir / "src" / "http" / "handlers").mkdir(parents=True, exist_ok=True)
            (rs_dir / "src" / "routes").mkdir(parents=True, exist_ok=True)
            (rs_dir / "database" / "migrations").mkdir(parents=True, exist_ok=True)
            (rs_dir / "Cargo.toml").write_text('[package]\nname = "legacy_rust"\nversion = "0.1.0"\n', encoding="utf-8")

            rs_res = scaffold_mod.generate_from_audit(audit_dir, rs_dir, "rust", allow_overwrite=True)
            rs_order_model = (rs_dir / "src" / "models" / "order.rs").read_text(encoding="utf-8")
            self.assertIn("#[serde(skip_serializing)]", rs_order_model)

            rs_orders_h = (rs_dir / "src" / "http" / "handlers" / "orders.rs").read_text(encoding="utf-8")
            self.assertIn("use laravel::db::{self, col};", rs_orders_h)
            for fn in ("pub async fn index(", "pub async fn show(", "pub async fn store(", "pub async fn update(", "pub async fn destroy("):
                self.assertIn(fn, rs_orders_h)
            self.assertIn('col("deleted_at").is_null()', rs_orders_h)
            self.assertIn("deleted_at: laravel::now()", rs_orders_h)
            self.assertIn(".paginate(per_page).await?", rs_orders_h)
            self.assertIn(".unwrap_or(15)", rs_orders_h)

            rs_routes = (rs_dir / "src" / "routes" / "api.rs").read_text(encoding="utf-8")
            self.assertIn('"/health"', rs_routes)
            self.assertIn("sanctum", rs_routes.lower())
            self.assertIn('route.put("/orders/{id}"', rs_routes)
            self.assertIn('route.delete("/orders/{id}"', rs_routes)

            # M70 async Rust scaffolds
            self.assertTrue((rs_dir / "src" / "console" / "generated.rs").is_file())
            self.assertTrue((rs_dir / "src" / "jobs" / "generated.rs").is_file())
            rs_console = (rs_dir / "src" / "console" / "generated.rs").read_text(encoding="utf-8")
            self.assertIn("on_one_runner()", rs_console)
            self.assertIn("implemented", [r["status"] for r in rs_res["route_mappings"]])

    def test_gateway_switcher_and_three_way_runtime_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_dir = root / "app-go"
            target_dir.mkdir(parents=True, exist_ok=True)

            dep_gen = deploy_mod.generate_deployment_artifacts(target_dir, "go", "erp_app")
            self.assertIn("gateway/nginx.conf", dep_gen["written"])
            self.assertIn("gateway/switch-backend.sh", dep_gen["written"])
            self.assertIn("docker-compose.coexistence.yml", dep_gen["written"])

            dep_ver = deploy_mod.verify_deployment(target_dir)
            self.assertTrue(dep_ver["ready"], f"Deployment check failed: {dep_ver}")
            self.assertTrue(dep_ver["gateway_switcher"]["configured"])

            # Exercise gateway/switch-backend.sh dry-run across php -> go -> rust -> php
            sw = target_dir / "deployment" / "gateway" / "switch-backend.sh"
            conf = target_dir / "deployment" / "gateway" / "active-backend.conf"
            for bk, expected_up in (("go", "go_backend"), ("rust", "rust_backend"), ("php", "php_backend")):
                proc = subprocess.run(["bash", str(sw), bk, "--dry-run"], capture_output=True, text=True, check=True)
                parsed = json.loads(proc.stdout.strip())
                self.assertEqual(parsed["switched_to"], bk)
                self.assertEqual(parsed["upstream"], expected_up)
                self.assertIn(f'set $active_backend "{expected_up}";', conf.read_text(encoding="utf-8"))

            # Run 3-way HTTP comparison + mid-session handoff across shared mock state
            shared = {"token": "tok_shared_123", "next_id": 100, "orders": {}}
            with _MockBackendServer("php", shared) as s_php, _MockBackendServer("go", shared) as s_go, _MockBackendServer("rust", shared) as s_rust:
                res = runner_mod.compare_three_way_runtimes(
                    s_php.base_url,
                    s_go.base_url,
                    s_rust.base_url,
                    requests_spec=[
                        {"name": "health", "method": "GET", "uri": "/api/health", "expected_status": 200},
                        {"name": "unauth_guard", "method": "GET", "uri": "/api/orders", "headers": {"Accept": "application/json"}, "expected_status": 401},
                        {
                            "name": "user_no_hidden_leak",
                            "method": "GET",
                            "uri": "/api/user",
                            "headers": {"Authorization": "Bearer tok_shared_123", "Accept": "application/json"},
                            "forbid_fields": ["password", "remember_token"],
                            "expected_status": 200,
                        },
                    ],
                    session_handoff_steps=[
                        {"name": "login_php", "backend": "php", "method": "POST", "uri": "/api/login", "json_body": {"email": "alice@example.com"}, "expected_status": 200, "capture_token_from_json": "token"},
                        {"name": "create_order_go", "backend": "go", "method": "POST", "uri": "/api/orders", "json_body": {"reference": "ORD-SW-1", "total": "49.50"}, "expected_status": 201, "capture_id_from_json": "id"},
                        {"name": "update_order_rust", "backend": "rust", "method": "PUT", "uri": "/api/orders/{id}", "json_body": {"reference": "ORD-SW-1-UPD", "total": "55.00"}, "expected_status": 200, "assert_json_contains": {"reference": "ORD-SW-1-UPD"}},
                        {"name": "soft_delete_go", "backend": "go", "method": "DELETE", "uri": "/api/orders/{id}", "expected_status": 200},
                        {"name": "confirm_gone_php", "backend": "php", "method": "GET", "uri": "/api/orders/{id}", "expected_status": 404},
                    ],
                )
                self.assertEqual(res["overall_status"], "verified", res)
                self.assertTrue(res["handoff_verified"])

            # Negative check: leaking $hidden password in one target must fail
            with _MockBackendServer("php", shared) as s_php, _MockBackendServer("go", shared, leak_hidden=True) as s_go, _MockBackendServer("rust", shared) as s_rust:
                bad = runner_mod.compare_three_way_runtimes(
                    s_php.base_url,
                    s_go.base_url,
                    s_rust.base_url,
                    requests_spec=[
                        {
                            "name": "user_no_hidden_leak",
                            "method": "GET",
                            "uri": "/api/user",
                            "headers": {"Authorization": "Bearer tok_shared_123", "Accept": "application/json"},
                            "forbid_fields": ["password"],
                        }
                    ],
                )
                self.assertEqual(bad["overall_status"], "failed")
                self.assertTrue(any("forbidden hidden field" in m for m in bad["mismatches"]))

    def test_switch_readiness_report_and_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            mig = ws / ".laravel-migrate"
            (mig / "audit").mkdir(parents=True, exist_ok=True)
            (mig / "verification").mkdir(parents=True, exist_ok=True)
            (mig / "contracts").mkdir(parents=True, exist_ok=True)
            (mig / "plans" / "go").mkdir(parents=True, exist_ok=True)
            go_dir = ws / "app-go"
            (go_dir / ".laravel-migrate-generated").mkdir(parents=True, exist_ok=True)
            (go_dir / "models").mkdir(parents=True, exist_ok=True)
            (go_dir / "models" / "user.go").write_text('type User struct {\n\tPassword string `json:"-"`\n}\n', encoding="utf-8")

            php_dir = ws / "legacy-php"
            php_dir.mkdir(parents=True, exist_ok=True)
            (php_dir / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            (mig / "audit" / "inventory.json").write_text(
                json.dumps(
                    {
                        "models": [{"name": "User", "table": "users", "hidden": ["password"]}],
                        "routes": [{"method": "GET", "uri": "/api/orders", "status": "implemented"}],
                        "state_compatibility": [],
                    }
                ),
                encoding="utf-8",
            )
            (mig / "audit" / "database.json").write_text(
                json.dumps({"created_tables": ["orders"], "effective_schema": {"tables": {"orders": {"columns": {"id": {"type": "BIGINT"}}}}}}),
                encoding="utf-8",
            )
            (mig / "plans" / "go" / "plan.json").write_text(
                json.dumps({"features": [{"feature": "orders", "name": "orders", "routes": [{"method": "GET", "uri": "/api/orders"}], "tables": ["orders"]}]}),
                encoding="utf-8",
            )
            state_mod = _load("cutover_state", "engine/checkpoint-manager/state_manager.py")
            state_mod.init_workspace(ws, source_path=php_dir, go_target=go_dir, active_target="go")
            state_mod.update_feature(ws, "orders", "verified", target="go")
            (go_dir / ".laravel-migrate-generated" / "route-mapping.json").write_text(
                json.dumps({"routes": [{"method": "GET", "uri": "/api/orders", "status": "implemented"}]}),
                encoding="utf-8",
            )
            (mig / "verification" / "native-gates.json").write_text(json.dumps({"overall_status": "passed"}), encoding="utf-8")
            (mig / "verification" / "security-scan.json").write_text(json.dumps({"status": "verified", "passed": True}), encoding="utf-8")
            (mig / "verification" / "differential-results.json").write_text(
                json.dumps({"overall_status": "verified", "results": [{"contract_id": "orders.get.1", "feature": "orders", "method": "GET", "uri": "/api/orders", "status": "verified", "evidence_tier": "target_replay"}]}),
                encoding="utf-8",
            )
            (mig / "verification" / "database-parity.json").write_text(json.dumps({"parity": True, "compatible": True, "status": "verified"}), encoding="utf-8")
            (mig / "verification" / "migration-history.json").write_text(json.dumps({"compatible": True}), encoding="utf-8")
            (mig / "verification" / "applied-migrations.json").write_text(json.dumps({"compatible": True}), encoding="utf-8")
            (mig / "verification" / "deployment-check.json").write_text(
                json.dumps({"status": "verified", "gateway_switcher": {"configured": True}}),
                encoding="utf-8",
            )
            (mig / "verification" / "rollback-rehearsal.json").write_text(
                json.dumps({"status": "verified", "rollback_tested": True, "missing_callbacks": []}),
                encoding="utf-8",
            )
            (mig / "verification" / "cutover-rehearsal.json").write_text(
                json.dumps({"status": "verified", "cutover_ready": True}),
                encoding="utf-8",
            )
            (mig / "verification" / "latency-query-gates.json").write_text(
                json.dumps({"passed": True, "status": "verified"}),
                encoding="utf-8",
            )
            (mig / "verification" / "three-way-parity.json").write_text(
                json.dumps(
                    {
                        "overall_status": "verified",
                        "passed": True,
                        "request_results": [{"name": "orders", "passed": True}],
                        "handoff_verified": True,
                        "handoff_results": [{"passed": True}],
                    }
                ),
                encoding="utf-8",
            )

            rep = report_mod.build_parity_report(ws)
            sr = rep["switch_readiness"]
            self.assertEqual(sr["status"], "verified", sr)
            self.assertTrue(sr["ready_to_switch"])
            self.assertEqual(sr["checks"]["model_hidden_redaction"], "verified")
            self.assertEqual(sr["checks"]["gateway_switcher"], "verified")
            self.assertEqual(sr["checks"]["target_drift"], "verified")
            self.assertEqual(sr["checks"]["rollback_rehearsal"], "verified")
            self.assertEqual(sr["checks"]["cutover_rehearsal"], "verified")
            self.assertEqual(sr["checks"]["latency_query_gates"], "verified")
            self.assertEqual(rep["compatibility_ledger_summary"]["switch_readiness"], "verified")

            # Missing latency gate or failed rollback or drifted target or missing inventory MUST block ready_to_switch
            (mig / "verification" / "latency-query-gates.json").unlink()
            rep_no_lat = report_mod.build_parity_report(ws)
            self.assertFalse(rep_no_lat["switch_readiness"]["ready_to_switch"])
            self.assertEqual(rep_no_lat["switch_readiness"]["checks"]["latency_query_gates"], "unverified")
            (mig / "verification" / "latency-query-gates.json").write_text(json.dumps({"passed": True, "status": "verified"}), encoding="utf-8")

            # Unapproved intentionally_removed_with_approval route must block readiness
            (go_dir / ".laravel-migrate-generated" / "route-mapping.json").write_text(
                json.dumps({"routes": [{"method": "GET", "uri": "/api/orders", "status": "intentionally_removed_with_approval"}]}),
                encoding="utf-8",
            )
            rep_unapp_rem = report_mod.build_parity_report(ws)
            self.assertFalse(rep_unapp_rem["switch_readiness"]["ready_to_switch"])
            (go_dir / ".laravel-migrate-generated" / "route-mapping.json").write_text(
                json.dumps({"routes": [{"method": "GET", "uri": "/api/orders", "status": "implemented"}]}),
                encoding="utf-8",
            )

            # Uncheckpointed target drift must fail target_drift and block ready_to_switch
            (go_dir / "models" / "drifted.go").write_text("package models\n", encoding="utf-8")
            rep_drift = report_mod.build_parity_report(ws)
            self.assertEqual(rep_drift["switch_readiness"]["checks"]["target_drift"], "failed")
            self.assertFalse(rep_drift["switch_readiness"]["ready_to_switch"])
            (go_dir / "models" / "drifted.go").unlink()

            # Missing audit/inventory.json MUST fail-close state_compatibility instead of passing verified
            inv_bak = (mig / "audit" / "inventory.json").read_text(encoding="utf-8")
            (mig / "audit" / "inventory.json").unlink()
            rep_no_inv = report_mod.build_parity_report(ws)
            self.assertEqual(rep_no_inv["switch_readiness"]["checks"]["state_compatibility"], "unverified")
            self.assertFalse(rep_no_inv["switch_readiness"]["ready_to_switch"])
            (mig / "audit" / "inventory.json").write_text(inv_bak, encoding="utf-8")

            # Dual target configured (go + rust) with unverified rust target MUST block ready_to_switch
            rs_dir = ws / "app-rust"
            (rs_dir / "src").mkdir(parents=True, exist_ok=True)
            state_mod.init_workspace(ws, source_path=php_dir, go_target=go_dir, rust_target=rs_dir, active_target="go")
            rep_dual_block = report_mod.build_parity_report(ws)
            self.assertTrue(rep_dual_block["dual_target_summary"]["both_targets_configured"])
            self.assertFalse(rep_dual_block["switch_readiness"]["ready_to_switch"])

            # Failing three-way parity must flip switch_readiness to failed
            (mig / "verification" / "three-way-parity.json").write_text(
                json.dumps({"overall_status": "failed", "passed": False, "mismatches": ["GET /api/orders [rust]: status 500 != php 200"]}),
                encoding="utf-8",
            )
            bad_rep = report_mod.build_parity_report(ws)
            self.assertEqual(bad_rep["switch_readiness"]["status"], "failed")
            self.assertFalse(bad_rep["switch_readiness"]["ready_to_switch"])
            self.assertEqual(bad_rep["overall_status"], "failed")


if __name__ == "__main__":
    unittest.main()
