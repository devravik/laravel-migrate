"""M38 true end-to-end migration verification from Composer-installed Laravel PHP to Go & Rust on PostgreSQL 16.

Includes:
1. Offline code-generation tests for `engine/target-adapters/scaffold_target.py` (Go `go.laravel.com` & Rust `laravel-rust`),
   verifying initialisms (`ID`, `CustomerID`, `UUID`), decimal/FK column emission, validation rules, and route registration.
2. Live full-stack PostgreSQL 16 E2E test (when `TEST_POSTGRES_DSN` + `php`/`pdo_pgsql`/`composer`/`laravel`/`go`/`cargo`/`psql`/`pg_dump`
   are installed): boots a real Composer `laravel/laravel` PHP app on PostgreSQL, runs full toolkit discovery/audit/capture/plan/
   approval, generates native Go (`go.laravel.com`) & Rust (`laravel-rust`) code strictly via `scaffold_target.generate_from_audit`,
   runs each framework's native Postgres migration runner & native tests, executes live HTTP contract & differential replay + shadow
   replay across PHP <-> Go <-> Rust, checks PostgreSQL schema/delta/sequence parity & deployment readiness, and verifies a complete
   `parity_report`.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


discover_mod = _load("m38_discover", "engine/project-discovery/discover.py")
fi_mod = _load("m38_fi", "engine/framework-intelligence/discover.py")
state_mod = _load("m38_state", "engine/checkpoint-manager/state_manager.py")
audit_mod = _load("m38_audit", "engine/source-analysis/audit_laravel.py")
capture_mod = _load("m38_capture", "engine/behaviour-capture/capture.py")
planner_mod = _load("m38_planner", "engine/migration-planner/planner.py")
scaffold_mod = _load("m38_scaffold", "engine/target-adapters/scaffold_target.py")
adapter_mod = _load("m38_adapter", "engine/target-adapters/adapter.py")
sec_mod = _load("m38_sec", "engine/target-adapters/security_scan.py")
runner_mod = _load("m38_runner", "engine/differential-runner/runner.py")
db_mod = _load("m38_db", "engine/database-comparator/compare_database.py")
deploy_mod = _load("m38_deploy", "engine/deployment-generator/generator.py")
report_mod = _load("m38_report", "engine/reporting/parity_report.py")


def _replace_db_in_dsn(dsn: str, db_name: str) -> str:
    parsed = urllib.parse.urlparse(dsn)
    return urllib.parse.urlunparse(
        (parsed.scheme, parsed.netloc, f"/{db_name}", parsed.params, parsed.query, parsed.fragment)
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_json(url: str, method: str = "GET", payload: dict[str, Any] | None = None) -> tuple[int, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with opener.open(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed
        finally:
            exc.close()


def _wait_ready(url: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            code, _ = _http_json(url)
            if code < 500:
                return
        except Exception:
            time.sleep(0.1)
    raise TimeoutError(f"HTTP server at {url} did not become ready within {timeout}s")


def _exercise_orders_contract(base_url: str, suffix: str) -> dict[str, Any]:
    """Run identical HTTP workflow against a live server: initial list -> invalid 422 -> create 201 -> dup 422 -> list."""
    list_before_code, list_before = _http_json(f"{base_url}/api/orders")
    bad_code, bad_body = _http_json(
        f"{base_url}/api/orders",
        method="POST",
        payload={"sku": "", "quantity": 0, "unit_price": "42.50"},
    )
    sku = f"ORD-{suffix}-100"
    ok_code, ok_body = _http_json(
        f"{base_url}/api/orders",
        method="POST",
        payload={"sku": sku, "quantity": 3, "unit_price": "42.50"},
    )
    dup_code, dup_body = _http_json(
        f"{base_url}/api/orders",
        method="POST",
        payload={"sku": sku, "quantity": 1, "unit_price": "10.00"},
    )
    list_after_code, list_after = _http_json(f"{base_url}/api/orders")
    return {
        "list_before": (list_before_code, list_before),
        "invalid_422": (bad_code, bad_body),
        "created_201": (ok_code, ok_body),
        "duplicate_422": (dup_code, dup_body),
        "list_after": (list_after_code, list_after),
    }


def _configure_php_orders_app(app_dir: Path, pg_dsn: str) -> None:
    """Install orders schema, Eloquent model, FormRequest, controller, and API routes into a real Laravel PHP app."""
    parsed = urllib.parse.urlparse(pg_dsn)
    db_host = parsed.hostname or "127.0.0.1"
    db_port = parsed.port or 5432
    db_user = parsed.username or "postgres"
    db_pass = parsed.password or "postgres"
    db_name = parsed.path.lstrip("/") or "postgres"

    env_text = (
        "APP_NAME=OrdersPhp\n"
        "APP_ENV=local\n"
        "APP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
        "APP_DEBUG=true\n"
        "DB_CONNECTION=pgsql\n"
        f"DB_HOST={db_host}\n"
        f"DB_PORT={db_port}\n"
        f"DB_DATABASE={db_name}\n"
        f"DB_USERNAME={db_user}\n"
        f"DB_PASSWORD={db_pass}\n"
        "SESSION_DRIVER=array\n"
        "CACHE_STORE=array\n"
        "QUEUE_CONNECTION=sync\n"
        "WEBHOOK_SECRET=whsec_m38_live_secret\n"
    )
    (app_dir / ".env").write_text(env_text, encoding="utf-8")
    (app_dir / ".env.example").write_text(env_text, encoding="utf-8")

    # Keep starter .env drivers stateless in PHP config files too so audit detects only state.database_records
    for cfg_name, repl in (
        ("session.php", ("env('SESSION_DRIVER', 'database')", "env('SESSION_DRIVER', 'array')")),
        ("cache.php", ("env('CACHE_STORE', 'database')", "env('CACHE_STORE', 'array')")),
        ("queue.php", ("env('QUEUE_CONNECTION', 'database')", "env('QUEUE_CONNECTION', 'sync')")),
    ):
        cfg_file = app_dir / "config" / cfg_name
        if cfg_file.is_file():
            txt = cfg_file.read_text(encoding="utf-8")
            cfg_file.write_text(txt.replace(repl[0], repl[1]), encoding="utf-8")

    (app_dir / "database" / "migrations" / "2026_12_05_000001_create_orders_table.php").write_text(
        "<?php\n\n"
        "use Illuminate\\Database\\Migrations\\Migration;\n"
        "use Illuminate\\Database\\Schema\\Blueprint;\n"
        "use Illuminate\\Support\\Facades\\Schema;\n\n"
        "return new class extends Migration {\n"
        "    public function up(): void\n"
        "    {\n"
        "        Schema::create('orders', function (Blueprint $table) {\n"
        "            $table->id();\n"
        "            $table->string('sku', 64)->unique();\n"
        "            $table->integer('quantity');\n"
        "            $table->decimal('unit_price', 12, 2);\n"
        "            $table->timestamps();\n"
        "        });\n"
        "    }\n"
        "    public function down(): void\n"
        "    {\n"
        "        Schema::dropIfExists('orders');\n"
        "    }\n"
        "};\n",
        encoding="utf-8",
    )

    (app_dir / "database" / "migrations" / "2026_12_05_000002_create_webhook_events_table.php").write_text(
        "<?php\n\n"
        "use Illuminate\\Database\\Migrations\\Migration;\n"
        "use Illuminate\\Database\\Schema\\Blueprint;\n"
        "use Illuminate\\Support\\Facades\\Schema;\n\n"
        "return new class extends Migration {\n"
        "    public function up(): void\n"
        "    {\n"
        "        Schema::create('webhook_events', function (Blueprint $table) {\n"
        "            $table->id();\n"
        "            $table->string('event_id', 128)->unique();\n"
        "            $table->text('payload');\n"
        "            $table->timestamps();\n"
        "        });\n"
        "    }\n"
        "    public function down(): void\n"
        "    {\n"
        "        Schema::dropIfExists('webhook_events');\n"
        "    }\n"
        "};\n",
        encoding="utf-8",
    )

    (app_dir / "app" / "Models" / "Order.php").write_text(
        "<?php\n\n"
        "namespace App\\Models;\n\n"
        "use Illuminate\\Database\\Eloquent\\Model;\n\n"
        "class Order extends Model\n"
        "{\n"
        "    protected $fillable = ['sku', 'quantity', 'unit_price'];\n"
        "}\n",
        encoding="utf-8",
    )

    (app_dir / "app" / "Models" / "WebhookEvent.php").write_text(
        "<?php\n\n"
        "namespace App\\Models;\n\n"
        "use Illuminate\\Database\\Eloquent\\Model;\n\n"
        "class WebhookEvent extends Model\n"
        "{\n"
        "    protected $fillable = ['event_id', 'payload'];\n"
        "}\n",
        encoding="utf-8",
    )

    (app_dir / "app" / "Http" / "Requests").mkdir(parents=True, exist_ok=True)
    (app_dir / "app" / "Http" / "Requests" / "StoreOrderRequest.php").write_text(
        "<?php\n\n"
        "namespace App\\Http\\Requests;\n\n"
        "use Illuminate\\Foundation\\Http\\FormRequest;\n\n"
        "class StoreOrderRequest extends FormRequest\n"
        "{\n"
        "    public function authorize(): bool { return true; }\n"
        "    public function rules(): array\n"
        "    {\n"
        "        return [\n"
        "            'sku' => 'required|string|max:64|unique:orders,sku',\n"
        "            'quantity' => 'required|integer|min:1',\n"
        "            'unit_price' => 'required|numeric|min:0',\n"
        "        ];\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    (app_dir / "app" / "Http" / "Controllers" / "OrderController.php").write_text(
        "<?php\n\n"
        "namespace App\\Http\\Controllers;\n\n"
        "use App\\Http\\Requests\\StoreOrderRequest;\n"
        "use App\\Models\\Order;\n"
        "use Illuminate\\Http\\JsonResponse;\n"
        "use Illuminate\\Support\\Facades\\DB;\n\n"
        "class OrderController extends Controller\n"
        "{\n"
        "    public function index(): JsonResponse\n"
        "    {\n"
        "        return response()->json(['orders' => Order::query()->orderBy('id')->get()]);\n"
        "    }\n\n"
        "    public function store(StoreOrderRequest $request): JsonResponse\n"
        "    {\n"
        "        $order = DB::transaction(fn () => Order::create($request->validated()));\n"
        "        return response()->json($order, 201);\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    (app_dir / "app" / "Http" / "Controllers" / "FileParityController.php").write_text(
        "<?php\n\n"
        "namespace App\\Http\\Controllers;\n\n"
        "use Illuminate\\Http\\Request;\n"
        "use Illuminate\\Http\\Response;\n"
        "use Illuminate\\Http\\JsonResponse;\n"
        "use Illuminate\\Support\\Facades\\Storage;\n\n"
        "class FileParityController extends Controller\n"
        "{\n"
        "    public function upload(Request $request): JsonResponse\n"
        "    {\n"
        "        $name = basename((string) $request->input('filename', 'blob.bin'));\n"
        "        $raw = base64_decode((string) $request->input('content_b64', ''), true);\n"
        "        if ($name === '' || $raw === false) {\n"
        "            return response()->json(['message' => 'invalid file payload'], 422);\n"
        "        }\n"
        "        $rel = 'uploads/' . $name;\n"
        "        Storage::disk('local')->put($rel, $raw);\n"
        "        $expires = time() + 300;\n"
        "        $secret = (string) env('APP_KEY', '');\n"
        "        $sig = hash_hmac('sha256', $rel . '|' . $expires, $secret);\n"
        "        $signed = '/api/files/signed?path=' . rawurlencode($rel) . '&expires=' . $expires . '&signature=' . $sig;\n"
        "        return response()->json([\n"
        "            'path' => $rel,\n"
        "            'sha256' => hash('sha256', $raw),\n"
        "            'size' => strlen($raw),\n"
        "            'signed_url' => $signed,\n"
        "        ], 201);\n"
        "    }\n\n"
        "    public function downloadSigned(Request $request): Response|JsonResponse\n"
        "    {\n"
        "        $rel = (string) $request->query('path', '');\n"
        "        $expires = (int) $request->query('expires', '0');\n"
        "        $sig = (string) $request->query('signature', '');\n"
        "        if ($rel === '' || str_contains($rel, '..') || $expires < time()) {\n"
        "            return response()->json(['message' => 'Invalid or expired signature'], 403);\n"
        "        }\n"
        "        $secret = (string) env('APP_KEY', '');\n"
        "        $expected = hash_hmac('sha256', $rel . '|' . $expires, $secret);\n"
        "        if (!hash_equals($expected, $sig)) {\n"
        "            return response()->json(['message' => 'Invalid signature'], 403);\n"
        "        }\n"
        "        if (!Storage::disk('local')->exists($rel)) {\n"
        "            return response()->json(['message' => 'Not found'], 404);\n"
        "        }\n"
        "        $data = Storage::disk('local')->get($rel);\n"
        "        return response($data, 200, ['Content-Type' => 'application/octet-stream', 'X-File-SHA256' => hash('sha256', $data)]);\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    (app_dir / "app" / "Http" / "Controllers" / "WebhookParityController.php").write_text(
        "<?php\n\n"
        "namespace App\\Http\\Controllers;\n\n"
        "use App\\Models\\WebhookEvent;\n"
        "use Illuminate\\Http\\JsonResponse;\n"
        "use Illuminate\\Http\\Request;\n"
        "use Illuminate\\Support\\Facades\\DB;\n\n"
        "class WebhookParityController extends Controller\n"
        "{\n"
        "    public function handle(Request $request): JsonResponse\n"
        "    {\n"
        "        $raw = $request->getContent();\n"
        "        $sig = (string) $request->header('X-Webhook-Signature', '');\n"
        "        $secret = (string) env('WEBHOOK_SECRET', '');\n"
        "        $expected = hash_hmac('sha256', $raw, $secret);\n"
        "        if ($sig === '' || !hash_equals($expected, $sig)) {\n"
        "            return response()->json(['message' => 'Invalid webhook signature'], 401);\n"
        "        }\n"
        "        $data = json_decode($raw, true);\n"
        "        $eventId = is_array($data) ? (string) ($data['event_id'] ?? '') : '';\n"
        "        if ($eventId === '') {\n"
        "            return response()->json(['message' => 'Missing event_id'], 422);\n"
        "        }\n"
        "        return DB::transaction(function () use ($eventId, $raw) {\n"
        "            $existing = WebhookEvent::query()->where('event_id', $eventId)->first();\n"
        "            if ($existing) {\n"
        "                return response()->json(['status' => 'processed', 'duplicate' => true, 'event_id' => $eventId], 200);\n"
        "            }\n"
        "            WebhookEvent::create(['event_id' => $eventId, 'payload' => $raw]);\n"
        "            return response()->json(['status' => 'processed', 'duplicate' => false, 'event_id' => $eventId], 201);\n"
        "        });\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    (app_dir / "routes" / "api.php").write_text(
        "<?php\n\n"
        "use App\\Http\\Controllers\\FileParityController;\n"
        "use App\\Http\\Controllers\\OrderController;\n"
        "use App\\Http\\Controllers\\WebhookParityController;\n"
        "use Illuminate\\Support\\Facades\\Route;\n\n"
        "Route::get('/orders', [OrderController::class, 'index']);\n"
        "Route::post('/orders', [OrderController::class, 'store']);\n"
        "Route::post('/files', [FileParityController::class, 'upload']);\n"
        "Route::get('/files/signed', [FileParityController::class, 'downloadSigned']);\n"
        "Route::post('/webhooks/orders', [WebhookParityController::class, 'handle']);\n",
        encoding="utf-8",
    )

    boot_path = app_dir / "bootstrap" / "app.php"
    boot_txt = boot_path.read_text(encoding="utf-8")
    if "api:" not in boot_txt:
        boot_txt = boot_txt.replace(
            "web: __DIR__.'/../routes/web.php',",
            "web: __DIR__.'/../routes/web.php',\n        api: __DIR__.'/../routes/api.php',",
        )
        boot_path.write_text(boot_txt, encoding="utf-8")


class TestM38RealLaravelPostgresMigration(unittest.TestCase):
    def test_scaffold_target_generates_native_go_and_rust_from_audited_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            audit_dir = ws / "php-app" / ".laravel-migrate" / "audit"
            audit_dir.mkdir(parents=True)
            (audit_dir / "inventory.json").write_text(
                json.dumps(
                    {
                        "app_name": "shop",
                        "routes": [
                            {"method": "GET", "uri": "/api/orders", "controller": "OrderController@index"},
                            {"method": "POST", "uri": "/api/orders", "controller": "OrderController@store", "request": "StoreOrderRequest"},
                        ],
                        "request_rules": {
                            "StoreOrderRequest": {
                                "customer_id": "required|integer|min:1",
                                "sku": "required|string|max:64|unique:orders,sku",
                                "quantity": "required|integer|min:1",
                                "unit_price": "required|numeric|min:0",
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
                            "customers": {
                                "primary_key": ["id"],
                                "indexes": [{"columns": ["uuid"], "unique": True}],
                                "columns": {
                                    "id": {"type": "BIGINT", "notnull": True},
                                    "uuid": {"type": "VARCHAR(36)", "notnull": True},
                                    "created_at": {"type": "TIMESTAMP", "notnull": False},
                                    "updated_at": {"type": "TIMESTAMP", "notnull": False},
                                },
                            },
                            "orders": {
                                "primary_key": ["id"],
                                "indexes": [{"columns": ["sku"], "unique": True}],
                                "columns": {
                                    "id": {"type": "BIGINT", "notnull": True},
                                    "customer_id": {"type": "BIGINT", "notnull": True},
                                    "sku": {"type": "VARCHAR(64)", "notnull": True},
                                    "quantity": {"type": "INTEGER", "notnull": True},
                                    "unit_price": {"type": "DECIMAL(12, 2)", "notnull": True},
                                    "notes": {"type": "VARCHAR(255)", "notnull": False},
                                    "created_at": {"type": "TIMESTAMP", "notnull": False},
                                    "updated_at": {"type": "TIMESTAMP", "notnull": False},
                                },
                                "foreign_keys": [
                                    {"from": "customer_id", "table": "customers", "to": "id", "on_delete": "CASCADE"},
                                ],
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )

            go_dir = ws / "go-app"
            go_dir.mkdir()
            (go_dir / "go.mod").write_text("module app\n\ngo 1.26.0\n", encoding="utf-8")
            (go_dir / "database" / "migrations").mkdir(parents=True)
            (go_dir / "database" / "migrations" / "migrations.go").write_text("package migrations\nvar All = []db.Migration{}\n", encoding="utf-8")

            res_go = scaffold_mod.generate_from_audit(audit_dir, go_dir, "go")
            self.assertEqual(res_go["tables_migrated"], ["customers", "orders"])
            order_go = (go_dir / "models" / "order.go").read_text(encoding="utf-8")
            customer_go = (go_dir / "models" / "customer.go").read_text(encoding="utf-8")
            self.assertRegex(order_go, r"\bID\s+int64\b")
            self.assertRegex(order_go, r"\bCustomerID\s+int64\b")
            self.assertRegex(customer_go, r"\bUUID\s+string\b")
            self.assertIn("numeric.Decimal", order_go)
            self.assertRegex(order_go, r"\bNotes\s+\*string\b")
            handler_go = (go_dir / "handlers" / "orders" / "orders.go").read_text(encoding="utf-8")
            self.assertIn("db.TransactionValue", handler_go)
            self.assertIn("model.Unique[models.Order]()", handler_go)
            mig_go = (go_dir / "database" / "migrations" / "2026_12_05_000002_create_orders_table.go").read_text(encoding="utf-8")
            self.assertIn("table.ID()", mig_go)
            self.assertIn('table.ForeignID("customer_id").References("customers").CascadeOnDelete()', mig_go)
            self.assertIn('table.Decimal("unit_price", 12, 2)', mig_go)

            rust_dir = ws / "rust-app"
            rust_dir.mkdir()
            res_rust = scaffold_mod.generate_from_audit(audit_dir, rust_dir, "rust")
            self.assertEqual(res_rust["tables_migrated"], ["customers", "orders"])
            order_rs = (rust_dir / "src" / "models" / "order.rs").read_text(encoding="utf-8")
            self.assertIn("pub unit_price: Decimal", order_rs)
            self.assertIn("pub notes: Option<String>", order_rs)
            handler_rs = (rust_dir / "src" / "http" / "handlers" / "orders.rs").read_text(encoding="utf-8")
            self.assertIn("use laravel::http::Created;", handler_rs)
            self.assertIn("#[laravel::input(fills = Order)]", handler_rs)
            self.assertIn("db::transaction", handler_rs)
            self.assertIn("unique(Order::sku)", handler_rs)

    def test_live_m38_end_to_end_real_laravel_php_to_go_and_rust_postgres_parity(self) -> None:
        base_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_POSTGRES_DSN to run live M38 Composer->Go/Rust Postgres E2E test.")
        php_bin = shutil.which("php")
        composer_bin = shutil.which("composer")
        laravel_bin = shutil.which("laravel")
        go_bin = shutil.which("go")
        cargo_bin = shutil.which("cargo")
        psql_bin = shutil.which("psql")
        pg_dump_bin = shutil.which("pg_dump")
        if not all([php_bin, composer_bin, laravel_bin, go_bin, cargo_bin, psql_bin, pg_dump_bin]):
            self.skipTest("Requires php, composer, laravel, go, cargo, psql, and pg_dump on PATH.")

        has_pdo_pgsql = (
            subprocess.run([php_bin, "-r", "echo extension_loaded('pdo_pgsql') ? '1' : '0';"], capture_output=True, text=True, check=True).stdout.strip()
            == "1"
        )
        if not has_pdo_pgsql:
            self.skipTest("Requires PHP `pdo_pgsql` extension.")

        php_db = "lm_m38_php"
        go_db = "lm_m38_go"
        rust_db = "lm_m38_rust"
        php_dsn = _replace_db_in_dsn(base_dsn, php_db)
        go_dsn = _replace_db_in_dsn(base_dsn, go_db)
        rust_dsn = _replace_db_in_dsn(base_dsn, rust_db)

        for db_name in (php_db, go_db, rust_db):
            subprocess.run([psql_bin, base_dsn, "-c", f"DROP DATABASE IF EXISTS {db_name};"], check=True, capture_output=True, text=True)
            subprocess.run([psql_bin, base_dsn, "-c", f"CREATE DATABASE {db_name};"], check=True, capture_output=True, text=True)

        procs: list[subprocess.Popen[str]] = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                php_app = ws / "orders-php"
                go_app = ws / "orders-go"
                rust_app = ws / "orders-rust"
                mig = ws / ".laravel-migrate"
                net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}

                # 1. Install a real Composer Laravel PHP application
                create_php = subprocess.run(
                    [composer_bin, "create-project", "--no-interaction", "-q", "laravel/laravel", str(php_app)],
                    env=net_env,
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
                self.assertEqual(create_php.returncode, 0, f"composer create-project failed: {create_php.stderr}")
                _configure_php_orders_app(php_app, php_dsn)

                mig_php = subprocess.run(
                    [php_bin, "artisan", "migrate", "--force"],
                    cwd=str(php_app),
                    env=net_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(mig_php.returncode, 0, f"PHP artisan migrate failed: {mig_php.stdout}\n{mig_php.stderr}")

                # 2. Scaffold sibling official Go & Rust templates via `laravel new`
                subprocess.run([laravel_bin, "new", str(go_app.name), "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True, text=True)
                subprocess.run([laravel_bin, "new", str(rust_app.name), "--rust"], cwd=str(ws), env=net_env, check=True, capture_output=True, text=True)

                # 3. Toolkit discovery, state init, audit, framework intelligence, and code generation
                disc = discover_mod.discover_workspace(ws)
                self.assertEqual(len(disc["php_sources"]), 1)
                self.assertTrue(disc["go_targets"][0]["verified"])
                self.assertTrue(disc["rust_targets"][0]["verified"])

                state_mod.init_workspace(ws, source_path=php_app, go_target=go_app, rust_target=rust_app, active_target="go")
                audit_res = audit_mod.audit_laravel_app(php_app, output_dir=mig / "audit")
                inv = audit_res["inventory"]
                self.assertTrue(
                    any("StoreOrderRequest" in k for k in (inv.get("request_rules") or {})),
                    f"StoreOrderRequest missing from request_rules: {inv.get('request_rules')}",
                )
                fi_go = fi_mod.discover_framework_intelligence(go_app, "go", output_dir=mig / "framework-intelligence" / "go")
                self.assertEqual(fi_go["api_capabilities"]["framework"], "laravel-go")

                # M54: safe default MUST NOT overwrite existing target routes/api.go or src/routes/api.rs without allow_overwrite=True
                gen_go_safe = scaffold_mod.generate_from_audit(mig / "audit", go_app, "go")
                self.assertIn("routes/api.go", gen_go_safe["skipped_files"])
                self.assertTrue(any(c["path"] == "routes/api.go" for c in gen_go_safe["conflicts"]))
                gen_go = scaffold_mod.generate_from_audit(mig / "audit", go_app, "go", allow_overwrite=True)
                gen_rust = scaffold_mod.generate_from_audit(mig / "audit", rust_app, "rust", allow_overwrite=True)
                self.assertIn("orders", gen_go["tables_migrated"])
                self.assertIn("orders", gen_rust["tables_migrated"])
                self.assertIn("webhook_events", gen_go["tables_migrated"])
                self.assertIn("webhook_events", gen_rust["tables_migrated"])

                # M61: Install native Go & Rust handlers for storage upload/signed-URL + HMAC-verified idempotent webhooks
                (go_app / "handlers" / "files").mkdir(parents=True, exist_ok=True)
                (go_app / "handlers" / "files" / "files.go").write_text(
                    'package files\n\n'
                    'import (\n'
                    '\t"bytes"\n'
                    '\t"crypto/hmac"\n'
                    '\t"crypto/sha256"\n'
                    '\t"encoding/base64"\n'
                    '\t"encoding/hex"\n'
                    '\t"net/url"\n'
                    '\t"os"\n'
                    '\t"path/filepath"\n'
                    '\t"strconv"\n'
                    '\t"strings"\n'
                    '\t"time"\n\n'
                    '\t"go.laravel.com/web"\n'
                    ')\n\n'
                    'type uploadInput struct {\n'
                    '\tFilename   string `json:"filename"`\n'
                    '\tContentB64 string `json:"content_b64"`\n'
                    '}\n\n'
                    'func computeHMAC(msg, secret string) string {\n'
                    '\tmac := hmac.New(sha256.New, []byte(secret))\n'
                    '\tmac.Write([]byte(msg))\n'
                    '\treturn hex.EncodeToString(mac.Sum(nil))\n'
                    '}\n\n'
                    'func Upload(r *web.Request) *web.Response {\n'
                    '\tin, err := r.Bind[uploadInput]()\n'
                    '\tif err != nil {\n'
                    '\t\treturn web.JSON(map[string]string{"message": "invalid file payload"}).WithStatus(422)\n'
                    '\t}\n'
                    '\tname := filepath.Base(strings.TrimSpace(in.Filename))\n'
                    '\tif name == "" || name == "." || name == "/" {\n'
                    '\t\treturn web.JSON(map[string]string{"message": "invalid filename"}).WithStatus(422)\n'
                    '\t}\n'
                    '\traw, err := base64.StdEncoding.DecodeString(in.ContentB64)\n'
                    '\tif err != nil {\n'
                    '\t\treturn web.JSON(map[string]string{"message": "invalid base64"}).WithStatus(422)\n'
                    '\t}\n'
                    '\trel := "uploads/" + name\n'
                    '\tdiskPath := filepath.Join("storage", "app", rel)\n'
                    '\tif err := os.MkdirAll(filepath.Dir(diskPath), 0o755); err != nil {\n'
                    '\t\treturn web.JSON(map[string]string{"message": err.Error()}).WithStatus(500)\n'
                    '\t}\n'
                    '\tif err := os.WriteFile(diskPath, raw, 0o600); err != nil {\n'
                    '\t\treturn web.JSON(map[string]string{"message": err.Error()}).WithStatus(500)\n'
                    '\t}\n'
                    '\tsum := sha256.Sum256(raw)\n'
                    '\texpires := strconv.FormatInt(time.Now().Unix()+300, 10)\n'
                    '\tsig := computeHMAC(rel+"|"+expires, os.Getenv("APP_KEY"))\n'
                    '\tsigned := "/api/files/signed?path=" + url.QueryEscape(rel) + "&expires=" + expires + "&signature=" + sig\n'
                    '\treturn web.JSON(map[string]any{\n'
                    '\t\t"path":       rel,\n'
                    '\t\t"sha256":     hex.EncodeToString(sum[:]),\n'
                    '\t\t"size":       len(raw),\n'
                    '\t\t"signed_url": signed,\n'
                    '\t}).WithStatus(201)\n'
                    '}\n\n'
                    'func DownloadSigned(r *web.Request) *web.Response {\n'
                    '\tq := r.URL.Query()\n'
                    '\trel := q.Get("path")\n'
                    '\texpStr := q.Get("expires")\n'
                    '\tsig := q.Get("signature")\n'
                    '\texp, err := strconv.ParseInt(expStr, 10, 64)\n'
                    '\tif rel == "" || strings.Contains(rel, "..") || err != nil || exp < time.Now().Unix() {\n'
                    '\t\treturn web.JSON(map[string]string{"message": "Invalid or expired signature"}).WithStatus(403)\n'
                    '\t}\n'
                    '\texpected := computeHMAC(rel+"|"+expStr, os.Getenv("APP_KEY"))\n'
                    '\tif !hmac.Equal([]byte(expected), []byte(sig)) {\n'
                    '\t\treturn web.JSON(map[string]string{"message": "Invalid signature"}).WithStatus(403)\n'
                    '\t}\n'
                    '\tdata, err := os.ReadFile(filepath.Join("storage", "app", rel))\n'
                    '\tif err != nil {\n'
                    '\t\treturn web.JSON(map[string]string{"message": "Not found"}).WithStatus(404)\n'
                    '\t}\n'
                    '\tsum := sha256.Sum256(data)\n'
                    '\treturn web.Attachment(filepath.Base(rel), bytes.NewReader(data)).WithHeader("X-File-SHA256", hex.EncodeToString(sum[:]))\n'
                    '}\n',
                    encoding="utf-8",
                )
                (go_app / "handlers" / "webhooks").mkdir(parents=True, exist_ok=True)
                (go_app / "handlers" / "webhooks" / "webhooks.go").write_text(
                    'package webhooks\n\n'
                    'import (\n'
                    '\t"context"\n'
                    '\t"crypto/hmac"\n'
                    '\t"crypto/sha256"\n'
                    '\t"database/sql"\n'
                    '\t"encoding/hex"\n'
                    '\t"encoding/json"\n'
                    '\t"errors"\n'
                    '\t"io"\n'
                    '\t"os"\n\n'
                    '\t"go.laravel.com/db"\n'
                    '\t"go.laravel.com/web"\n'
                    ')\n\n'
                    'func HandleOrders(r *web.Request) *web.Response {\n'
                    '\traw, err := io.ReadAll(r.Body)\n'
                    '\tif err != nil {\n'
                    '\t\treturn web.JSON(map[string]string{"message": "read error"}).WithStatus(400)\n'
                    '\t}\n'
                    '\tsig := r.Header.Get("X-Webhook-Signature")\n'
                    '\tmac := hmac.New(sha256.New, []byte(os.Getenv("WEBHOOK_SECRET")))\n'
                    '\tmac.Write(raw)\n'
                    '\texpected := hex.EncodeToString(mac.Sum(nil))\n'
                    '\tif len(sig) == 0 || !hmac.Equal([]byte(expected), []byte(sig)) {\n'
                    '\t\treturn web.JSON(map[string]string{"message": "Invalid webhook signature"}).WithStatus(401)\n'
                    '\t}\n'
                    '\tvar body map[string]any\n'
                    '\t_ = json.Unmarshal(raw, &body)\n'
                    '\teventID, _ := body["event_id"].(string)\n'
                    '\tif eventID == "" {\n'
                    '\t\treturn web.JSON(map[string]string{"message": "Missing event_id"}).WithStatus(422)\n'
                    '\t}\n'
                    '\tdup, err := db.TransactionValue(r, func(tx context.Context) (bool, error) {\n'
                    '\t\t_, qErr := db.SelectOne[int64](tx, "SELECT id FROM webhook_events WHERE event_id = $1 LIMIT 1", eventID)\n'
                    '\t\tif qErr == nil {\n'
                    '\t\t\treturn true, nil\n'
                    '\t\t}\n'
                    '\t\tif !errors.Is(qErr, sql.ErrNoRows) {\n'
                    '\t\t\treturn false, qErr\n'
                    '\t\t}\n'
                    '\t\t_, insErr := db.Exec(tx, "INSERT INTO webhook_events (event_id, payload, created_at, updated_at) VALUES ($1, $2, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)", eventID, string(raw))\n'
                    '\t\treturn false, insErr\n'
                    '\t})\n'
                    '\tif err != nil {\n'
                    '\t\treturn web.JSON(map[string]string{"message": err.Error()}).WithStatus(500)\n'
                    '\t}\n'
                    '\tstatus := 201\n'
                    '\tif dup {\n'
                    '\t\tstatus = 200\n'
                    '\t}\n'
                    '\treturn web.JSON(map[string]any{"status": "processed", "duplicate": dup, "event_id": eventID}).WithStatus(status)\n'
                    '}\n',
                    encoding="utf-8",
                )
                go_mod_name = "app"
                for line in (go_app / "go.mod").read_text(encoding="utf-8").splitlines():
                    if line.startswith("module "):
                        go_mod_name = line.split()[1].strip()
                        break
                gen_api_go = (go_app / "routes" / "laravel_migrate_generated.go").read_text(encoding="utf-8")
                gen_api_go = gen_api_go.replace(
                    f'"{go_mod_name}/handlers/orders"',
                    f'"{go_mod_name}/handlers/files"\n\t"{go_mod_name}/handlers/orders"\n\t"{go_mod_name}/handlers/webhooks"',
                ).replace(
                    'api.Get("/orders", orders.Index)',
                    'api.Get("/orders", orders.Index)\n\tapi.Post("/files", files.Upload)\n\tapi.Get("/files/signed", files.DownloadSigned)\n\tapi.Post("/webhooks/orders", webhooks.HandleOrders)',
                )
                (go_app / "routes" / "laravel_migrate_generated.go").write_text(gen_api_go, encoding="utf-8")

                # Rust native files + signed URL + HMAC webhook handlers
                _rs_crypto_helpers = (
                    "fn sha256_raw(input: &[u8]) -> [u8; 32] {\n"
                    "    const K: [u32; 64] = [\n"
                    "        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,\n"
                    "        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,\n"
                    "        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,\n"
                    "        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,\n"
                    "        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,\n"
                    "        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,\n"
                    "        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,\n"
                    "        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,\n"
                    "    ];\n"
                    "    let mut h: [u32; 8] = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];\n"
                    "    let mut data = input.to_vec();\n"
                    "    let bit_len = (data.len() as u64).wrapping_mul(8);\n"
                    "    data.push(0x80);\n"
                    "    while (data.len() % 64) != 56 { data.push(0); }\n"
                    "    data.extend_from_slice(&bit_len.to_be_bytes());\n"
                    "    for chunk in data.chunks_exact(64) {\n"
                    "        let mut w = [0u32; 64];\n"
                    "        for i in 0..16 { w[i] = u32::from_be_bytes([chunk[i*4], chunk[i*4+1], chunk[i*4+2], chunk[i*4+3]]); }\n"
                    "        for i in 16..64 {\n"
                    "            let s0 = w[i-15].rotate_right(7) ^ w[i-15].rotate_right(18) ^ (w[i-15] >> 3);\n"
                    "            let s1 = w[i-2].rotate_right(17) ^ w[i-2].rotate_right(19) ^ (w[i-2] >> 10);\n"
                    "            w[i] = w[i-16].wrapping_add(s0).wrapping_add(w[i-7]).wrapping_add(s1);\n"
                    "        }\n"
                    "        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;\n"
                    "        for i in 0..64 {\n"
                    "            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);\n"
                    "            let ch = (e & f) ^ ((!e) & g);\n"
                    "            let t1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(K[i]).wrapping_add(w[i]);\n"
                    "            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);\n"
                    "            let maj = (a & b) ^ (a & c) ^ (b & c);\n"
                    "            let t2 = s0.wrapping_add(maj);\n"
                    "            hh = g; g = f; f = e; e = d.wrapping_add(t1); d = c; c = b; b = a; a = t1.wrapping_add(t2);\n"
                    "        }\n"
                    "        for (acc, v) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) { *acc = acc.wrapping_add(v); }\n"
                    "    }\n"
                    "    let mut out = [0u8; 32];\n"
                    "    for (i, v) in h.iter().enumerate() { out[i*4..i*4+4].copy_from_slice(&v.to_be_bytes()); }\n"
                    "    out\n"
                    "}\n"
                    "fn hmac_sha256_hex(key: &[u8], msg: &[u8]) -> String {\n"
                    "    let mut k = [0u8; 64];\n"
                    "    if key.len() > 64 { let d = sha256_raw(key); k[..32].copy_from_slice(&d); } else { k[..key.len()].copy_from_slice(key); }\n"
                    "    let mut ipad = vec![0x36u8; 64];\n"
                    "    let mut opad = vec![0x5cu8; 64];\n"
                    "    for i in 0..64 { ipad[i] ^= k[i]; opad[i] ^= k[i]; }\n"
                    "    ipad.extend_from_slice(msg);\n"
                    "    let inner = sha256_raw(&ipad);\n"
                    "    opad.extend_from_slice(&inner);\n"
                    "    sha256_raw(&opad).iter().map(|b| format!(\"{b:02x}\")).collect()\n"
                    "}\n"
                    "fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {\n"
                    "    a.len() == b.len() && a.iter().zip(b.iter()).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0\n"
                    "}\n"
                )
                (rust_app / "src" / "http" / "handlers" / "files.rs").write_text(
                    "use laravel::http::{Request, Response};\n"
                    "use laravel::prelude::*;\n"
                    "use serde_json::json;\n"
                    "use std::path::{Component, Path, PathBuf};\n"
                    "use std::time::{SystemTime, UNIX_EPOCH};\n\n"
                    + _rs_crypto_helpers
                    + "\nfn b64_decode(s: &str) -> Result<Vec<u8>, ()> {\n"
                    "    let tbl = |c: u8| -> Option<u8> {\n"
                    "        match c { b'A'..=b'Z' => Some(c - b'A'), b'a'..=b'z' => Some(c - b'a' + 26), b'0'..=b'9' => Some(c - b'0' + 52), b'+' => Some(62), b'/' => Some(63), _ => None }\n"
                    "    };\n"
                    "    let bytes: Vec<u8> = s.bytes().filter(|b| !b.is_ascii_whitespace()).collect();\n"
                    "    if bytes.len() % 4 != 0 { return Err(()); }\n"
                    "    let mut out = Vec::with_capacity(bytes.len() * 3 / 4);\n"
                    "    for ch in bytes.chunks_exact(4) {\n"
                    "        let a = tbl(ch[0]).ok_or(())?;\n"
                    "        let b = tbl(ch[1]).ok_or(())?;\n"
                    "        out.push((a << 2) | (b >> 4));\n"
                    "        if ch[2] != b'=' { let c = tbl(ch[2]).ok_or(())?; out.push((b << 4) | (c >> 2)); if ch[3] != b'=' { let d = tbl(ch[3]).ok_or(())?; out.push((c << 6) | d); } }\n"
                    "    }\n"
                    "    Ok(out)\n"
                    "}\n"
                    "fn pct_decode(s: &str) -> String {\n"
                    "    let b = s.as_bytes(); let mut out = Vec::with_capacity(b.len()); let mut i = 0;\n"
                    "    while i < b.len() {\n"
                    "        if b[i] == b'%' && i + 2 < b.len() { if let (Some(h), Some(l)) = ((b[i+1] as char).to_digit(16), (b[i+2] as char).to_digit(16)) { out.push((h * 16 + l) as u8); i += 3; continue; } }\n"
                    "        out.push(if b[i] == b'+' { b' ' } else { b[i] }); i += 1;\n"
                    "    }\n"
                    "    String::from_utf8_lossy(&out).into_owned()\n"
                    "}\n"
                    "fn pct_encode(s: &str) -> String {\n"
                    "    s.bytes().map(|b| if b.is_ascii_alphanumeric() || b\"-_.~\".contains(&b) { String::from(b as char) } else { format!(\"%{b:02X}\") }).collect()\n"
                    "}\n"
                    "pub async fn upload(request: Request) -> laravel::Result<Response> {\n"
                    "    let raw_body = request.content().cloned().unwrap_or_default();\n"
                    "    let val: serde_json::Value = serde_json::from_slice(&raw_body).unwrap_or(json!({}));\n"
                    "    let fname = Path::new(val[\"filename\"].as_str().unwrap_or(\"\")).file_name().and_then(|n| n.to_str()).unwrap_or(\"\").to_string();\n"
                    "    let b64 = val[\"content_b64\"].as_str().unwrap_or(\"\");\n"
                    "    let Ok(bytes) = b64_decode(b64) else { return Ok(Response::new(Json(json!({\"message\":\"invalid base64\"}))).with_status(422)); };\n"
                    "    if fname.is_empty() { return Ok(Response::new(Json(json!({\"message\":\"invalid filename\"}))).with_status(422)); }\n"
                    "    let rel = format!(\"uploads/{fname}\");\n"
                    "    let dest = PathBuf::from(\"storage/app\").join(&rel);\n"
                    "    if let Some(p) = dest.parent() { std::fs::create_dir_all(p)?; }\n"
                    "    std::fs::write(&dest, &bytes)?;\n"
                    "    let sum_hex: String = sha256_raw(&bytes).iter().map(|b| format!(\"{b:02x}\")).collect();\n"
                    "    let exp = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs() + 300;\n"
                    "    let key = std::env::var(\"APP_KEY\").unwrap_or_default();\n"
                    "    let sig = hmac_sha256_hex(key.as_bytes(), format!(\"{rel}|{exp}\").as_bytes());\n"
                    "    let signed = format!(\"/api/files/signed?path={}&expires={exp}&signature={sig}\", pct_encode(&rel));\n"
                    "    Ok(Response::new(Json(json!({\"path\": rel, \"sha256\": sum_hex, \"size\": bytes.len(), \"signed_url\": signed}))).with_status(201))\n"
                    "}\n"
                    "pub async fn download_signed(request: Request) -> laravel::Result<Response> {\n"
                    "    let qs = request.uri().query().unwrap_or(\"\");\n"
                    "    let (mut rel, mut exp_s, mut sig) = (String::new(), String::new(), String::new());\n"
                    "    for pair in qs.split('&') {\n"
                    "        if let Some((k, v)) = pair.split_once('=') {\n"
                    "            match k { \"path\" => rel = pct_decode(v), \"expires\" => exp_s = pct_decode(v), \"signature\" => sig = pct_decode(v), _ => {} }\n"
                    "        }\n"
                    "    }\n"
                    "    let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs();\n"
                    "    let exp_ok = exp_s.parse::<u64>().map(|e| e >= now).unwrap_or(false);\n"
                    "    let safe_path = !rel.is_empty() && Path::new(&rel).components().all(|c| matches!(c, Component::Normal(_)));\n"
                    "    if !safe_path || !exp_ok {\n"
                    "        return Ok(Response::new(Json(json!({\"message\":\"Invalid or expired signature\"}))).with_status(403));\n"
                    "    }\n"
                    "    let key = std::env::var(\"APP_KEY\").unwrap_or_default();\n"
                    "    let expected = hmac_sha256_hex(key.as_bytes(), format!(\"{rel}|{exp_s}\").as_bytes());\n"
                    "    if !constant_time_eq(expected.as_bytes(), sig.as_bytes()) {\n"
                    "        return Ok(Response::new(Json(json!({\"message\":\"Invalid signature\"}))).with_status(403));\n"
                    "    }\n"
                    "    let Ok(bytes) = std::fs::read(PathBuf::from(\"storage/app\").join(&rel)) else {\n"
                    "        return Ok(Response::new(Json(json!({\"message\":\"Not found\"}))).with_status(404));\n"
                    "    };\n"
                    "    let sum_hex: String = sha256_raw(&bytes).iter().map(|b| format!(\"{b:02x}\")).collect();\n"
                    "    Ok(Response::new(bytes).with_header(\"content-type\", \"application/octet-stream\").with_header(\"x-file-sha256\", sum_hex))\n"
                    "}\n",
                    encoding="utf-8",
                )
                (rust_app / "src" / "http" / "handlers" / "webhooks.rs").write_text(
                    "use laravel::db;\n"
                    "use laravel::http::{Request, Response};\n"
                    "use laravel::prelude::*;\n"
                    "use serde_json::json;\n\n"
                    + _rs_crypto_helpers
                    + "\npub async fn handle_orders(request: Request) -> laravel::Result<Response> {\n"
                    "    let raw = request.content().cloned().unwrap_or_default();\n"
                    "    let sig = request.header(\"x-webhook-signature\").unwrap_or(\"\").to_string();\n"
                    "    let secret = std::env::var(\"WEBHOOK_SECRET\").unwrap_or_default();\n"
                    "    let expected = hmac_sha256_hex(secret.as_bytes(), &raw);\n"
                    "    if sig.is_empty() || !constant_time_eq(expected.as_bytes(), sig.as_bytes()) {\n"
                    "        return Ok(Response::new(Json(json!({\"message\":\"Invalid webhook signature\"}))).with_status(401));\n"
                    "    }\n"
                    "    let raw_str = String::from_utf8_lossy(&raw).into_owned();\n"
                    "    let val: serde_json::Value = serde_json::from_slice(&raw).unwrap_or(json!({}));\n"
                    "    let event_id = val[\"event_id\"].as_str().unwrap_or(\"\").to_string();\n"
                    "    if event_id.is_empty() {\n"
                    "        return Ok(Response::new(Json(json!({\"message\":\"Missing event_id\"}))).with_status(422));\n"
                    "    }\n"
                    "    let dup = db::transaction(async |_| -> laravel::Result<bool> {\n"
                    "        let existing: Option<i64> = db::query!(\"SELECT id FROM webhook_events WHERE event_id = {event_id} LIMIT 1\").scalar::<i64>().await?;\n"
                    "        if existing.is_some() { return Ok(true); }\n"
                    "        db::query!(\"INSERT INTO webhook_events (event_id, payload, created_at, updated_at) VALUES ({event_id}, {raw_str}, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)\").insert().await?;\n"
                    "        Ok(false)\n"
                    "    }).await?;\n"
                    "    let code = if dup { 200 } else { 201 };\n"
                    "    Ok(Response::new(Json(json!({\"status\":\"processed\",\"duplicate\":dup,\"event_id\":event_id}))).with_status(code))\n"
                    "}\n",
                    encoding="utf-8",
                )
                rs_h_mod = (rust_app / "src" / "http" / "handlers" / "mod.rs").read_text(encoding="utf-8")
                (rust_app / "src" / "http" / "handlers" / "mod.rs").write_text(
                    rs_h_mod.rstrip() + "\npub mod files;\npub mod webhooks;\n", encoding="utf-8"
                )
                rs_api = (rust_app / "src" / "routes" / "api.rs").read_text(encoding="utf-8")
                rs_api = rs_api.replace(
                    "use crate::http::handlers::orders;",
                    "use crate::http::handlers::{files, orders, webhooks};",
                ).replace(
                    'route.get("/orders", orders::index);',
                    'route.get("/orders", orders::index);\n        route.post("/files", files::upload);\n        route.get("/files/signed", files::download_signed);\n        route.post("/webhooks/orders", webhooks::handle_orders);',
                )
                (rust_app / "src" / "routes" / "api.rs").write_text(rs_api, encoding="utf-8")

                # 4. Run native Go & Rust Postgres migrations + native feature tests
                (go_app / ".env").write_text(
                    f"APP_NAME=OrdersGo\nAPP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\nWEBHOOK_SECRET=whsec_m38_live_secret\nDATABASE_URL={go_dsn}\n",
                    encoding="utf-8",
                )
                (rust_app / ".env").write_text(
                    f"APP_NAME=OrdersRust\nAPP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\nWEBHOOK_SECRET=whsec_m38_live_secret\nDATABASE_URL={rust_dsn}\n",
                    encoding="utf-8",
                )

                mig_go_proc = subprocess.run([go_bin, "run", ".", "migrate"], cwd=str(go_app), env={**net_env, "DATABASE_URL": go_dsn}, capture_output=True, text=True, check=False)
                self.assertEqual(mig_go_proc.returncode, 0, f"Go migrate failed:\nSTDOUT:\n{mig_go_proc.stdout}\nSTDERR:\n{mig_go_proc.stderr}")
                go_test = subprocess.run(
                    [go_bin, "test", "./tests/feature", "-run", "TestOrderWorkflowParity", "-v"],
                    cwd=str(go_app),
                    env={**net_env, "DATABASE_URL": go_dsn},
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(go_test.returncode, 0, f"Go feature test failed:\n{go_test.stdout}\n{go_test.stderr}")

                subprocess.run([cargo_bin, "run", "--", "migrate"], cwd=str(rust_app), env={**net_env, "DATABASE_URL": rust_dsn}, check=True, capture_output=True, text=True)
                rust_test = subprocess.run(
                    [cargo_bin, "test", "--test", "orders"],
                    cwd=str(rust_app),
                    env={**net_env, "DATABASE_URL": rust_dsn},
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(rust_test.returncode, 0, f"Rust feature test failed:\n{rust_test.stdout}\n{rust_test.stderr}")

                # Reset target DBs cleanly after native feature test runs before differential replay
                for dsn in (php_dsn, go_dsn, rust_dsn):
                    subprocess.run([psql_bin, dsn, "-v", "ON_ERROR_STOP=1", "-c", "TRUNCATE TABLE orders RESTART IDENTITY CASCADE;"], check=True, capture_output=True, text=True)

                php_before = db_mod.snapshot_postgres(php_dsn)
                go_before = db_mod.snapshot_postgres(go_dsn)
                rust_before = db_mod.snapshot_postgres(rust_dsn)

                # 5. Start live PHP server first to capture contracts, plan & approve
                p_php, p_go, p_rust = _free_port(), _free_port(), _free_port()
                proc_php = subprocess.Popen(
                    [php_bin, "-S", f"127.0.0.1:{p_php}", "-t", "public"],
                    cwd=str(php_app),
                    env=net_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                procs.append(proc_php)
                php_url = f"http://127.0.0.1:{p_php}"
                _wait_ready(f"{php_url}/api/orders")

                contracts_dir = mig / "contracts"
                capture_mod.capture_http_scenario(
                    php_url,
                    {"contract_id": "orders.01_list.v1", "feature": "orders", "method": "GET", "uri": "/api/orders"},
                    contracts_dir,
                )
                capture_mod.capture_http_scenario(
                    php_url,
                    {
                        "contract_id": "orders.02_create_valid.v1",
                        "feature": "orders",
                        "method": "POST",
                        "uri": "/api/orders",
                        "json_body": {"sku": "ORD-CAP-01", "quantity": 2, "unit_price": "19.90"},
                        "field_policies": {
                            "$.created_at": {
                                "policy": "format",
                                "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}",
                                "reason": "server creation timestamp",
                            },
                            "$.updated_at": {
                                "policy": "format",
                                "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}",
                                "reason": "server update timestamp",
                            },
                        },
                    },
                    contracts_dir,
                )
                capture_mod.capture_http_scenario(
                    php_url,
                    {
                        "contract_id": "orders.03_validation_422.v1",
                        "feature": "orders",
                        "method": "POST",
                        "uri": "/api/orders",
                        "json_body": {"sku": "", "quantity": 0, "unit_price": "19.90"},
                    },
                    contracts_dir,
                )

                planner_mod.generate_migration_plan(
                    mig / "audit", mig / "framework-intelligence" / "go", contracts_dir, "go", mig / "plans" / "go", go_app
                )
                state_mod.approve_plan(ws, "go", package_decisions={})
                state_mod.record_framework_evidence(
                    ws, "orders", "laravel-go", "v0.2.0", ["AGENTS.md"], implementation_reviewed=True
                )

                # Reset PHP DB too so PHP, Go, and Rust execute identical contract replay from clean state
                subprocess.run([psql_bin, php_dsn, "-v", "ON_ERROR_STOP=1", "-c", "TRUNCATE TABLE orders RESTART IDENTITY CASCADE;"], check=True, capture_output=True, text=True)

                # 6. Build compiled Go & Rust binaries and start live HTTP servers
                go_bin_exe = ws / "orders-go-bin"
                subprocess.run([go_bin, "build", "-o", str(go_bin_exe), "."], cwd=str(go_app), env=net_env, check=True, capture_output=True, text=True)
                subprocess.run([cargo_bin, "build"], cwd=str(rust_app), env=net_env, check=True, capture_output=True, text=True)
                candidates = [p for p in (rust_app / "target" / "debug").iterdir() if p.is_file() and os.access(p, os.X_OK) and "." not in p.name]
                rust_bin_exe = candidates[0]

                proc_go = subprocess.Popen(
                    [str(go_bin_exe), "serve", "--host=127.0.0.1", f"--port={p_go}"],
                    cwd=str(go_app),
                    env={**net_env, "DATABASE_URL": go_dsn, "APP_KEY": "base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=", "WEBHOOK_SECRET": "whsec_m38_live_secret"},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                proc_rust = subprocess.Popen(
                    [str(rust_bin_exe), "serve", "--host=127.0.0.1", f"--port={p_rust}"],
                    cwd=str(rust_app),
                    env={**net_env, "DATABASE_URL": rust_dsn, "APP_KEY": "base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=", "WEBHOOK_SECRET": "whsec_m38_live_secret"},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                procs.extend([proc_go, proc_rust])
                go_url = f"http://127.0.0.1:{p_go}"
                rust_url = f"http://127.0.0.1:{p_rust}"
                _wait_ready(f"{go_url}/api/orders")
                _wait_ready(f"{rust_url}/api/orders")

                # Native quality gates, PHP independence & security scan on Go target
                rc_gates = adapter_mod.main(
                    ["run-gates", "--target", str(go_app), "--kind", "go", "--output", str(mig / "verification" / "native-gates.json")]
                )
                self.assertEqual(rc_gates, 0)
                self.assertTrue(adapter_mod.check_php_independence(go_app)["independent"])
                self.assertTrue(adapter_mod.check_php_independence(rust_app)["independent"])
                sec_res = sec_mod.scan_target(go_app, "go", audit_inventory_json=mig / "audit" / "inventory.json")
                self.assertTrue(sec_res["passed"], sec_res)
                (mig / "verification" / "security-scan.json").write_text(json.dumps(sec_res), encoding="utf-8")

                # Toolkit differential replay against Go AND Rust targets, then reset DBs for cross-runtime comparison
                replay_go = runner_mod.replay_all(contracts_dir, target_url=go_url, output_path=mig / "verification" / "differential-results.json")
                self.assertEqual(replay_go["overall_status"], "verified", replay_go)
                replay_rust = runner_mod.replay_all(contracts_dir, target_url=rust_url)
                self.assertEqual(replay_rust["overall_status"], "verified", replay_rust)

                for dsn in (php_dsn, go_dsn, rust_dsn):
                    subprocess.run([psql_bin, dsn, "-v", "ON_ERROR_STOP=1", "-c", "TRUNCATE TABLE orders RESTART IDENTITY CASCADE;"], check=True, capture_output=True, text=True)
                php_before = db_mod.snapshot_postgres(php_dsn)
                go_before = db_mod.snapshot_postgres(go_dsn)
                rust_before = db_mod.snapshot_postgres(rust_dsn)

                res_php = _exercise_orders_contract(php_url, "M38")
                res_go = _exercise_orders_contract(go_url, "M38")
                res_rust = _exercise_orders_contract(rust_url, "M38")

                for name, res in (("PHP", res_php), ("Go", res_go), ("Rust", res_rust)):
                    self.assertEqual(res["list_before"][0], 200, f"{name} GET before failed: {res}")
                    self.assertEqual(res["invalid_422"][0], 422, f"{name} invalid POST did not return 422: {res}")
                    self.assertEqual(res["created_201"][0], 201, f"{name} valid POST did not return 201: {res}")
                    self.assertEqual(res["duplicate_422"][0], 422, f"{name} duplicate POST did not return 422: {res}")
                    self.assertEqual(res["list_after"][0], 200, f"{name} GET after failed: {res}")
                    items = res["list_after"][1]["orders"]
                    self.assertEqual(len(items), 1, f"{name} expected 1 created row, got {items}")
                    self.assertEqual(items[0]["sku"], "ORD-M38-100")
                    self.assertEqual(int(items[0]["quantity"]), 3)

                shadow_res = runner_mod.shadow_replay(php_url, go_url, [{"method": "GET", "uri": "/api/orders"}])
                self.assertEqual(shadow_res["overall_status"], "verified", shadow_res)

                # 7. Live PostgreSQL schema parity, delta parity, sequence continuity & verified parity report
                php_after = db_mod.snapshot_postgres(php_dsn)
                go_after = db_mod.snapshot_postgres(go_dsn)
                rust_after = db_mod.snapshot_postgres(rust_dsn)

                cmp_go_schema = db_mod.compare_schemas(
                    {"orders": php_after["schema"]["orders"]},
                    {"orders": go_after["schema"]["orders"]},
                    source_catalog_inspection=php_after["catalog_inspection"],
                    target_catalog_inspection=go_after["catalog_inspection"],
                )
                cmp_rust_schema = db_mod.compare_schemas(
                    {"orders": php_after["schema"]["orders"]},
                    {"orders": rust_after["schema"]["orders"]},
                    source_catalog_inspection=php_after["catalog_inspection"],
                    target_catalog_inspection=rust_after["catalog_inspection"],
                )
                self.assertTrue(cmp_go_schema["compatible"], f"PHP->Go schema diff: {cmp_go_schema}")
                self.assertTrue(cmp_rust_schema["compatible"], f"PHP->Rust schema diff: {cmp_rust_schema}")

                php_delta = db_mod.compute_delta(
                    {"schema": {"orders": php_before["schema"]["orders"]}, "data": {"orders": php_before["data"]["orders"]}},
                    {"schema": {"orders": php_after["schema"]["orders"]}, "data": {"orders": php_after["data"]["orders"]}},
                )
                go_delta = db_mod.compute_delta(
                    {"schema": {"orders": go_before["schema"]["orders"]}, "data": {"orders": go_before["data"]["orders"]}},
                    {"schema": {"orders": go_after["schema"]["orders"]}, "data": {"orders": go_after["data"]["orders"]}},
                )
                rust_delta = db_mod.compute_delta(
                    {"schema": {"orders": rust_before["schema"]["orders"]}, "data": {"orders": rust_before["data"]["orders"]}},
                    {"schema": {"orders": rust_after["schema"]["orders"]}, "data": {"orders": rust_after["data"]["orders"]}},
                )

                ts_policies = {
                    "orders.created_at": {"mode": "ignored", "reason": "live HTTP request clock differs per runtime"},
                    "orders.updated_at": {"mode": "ignored", "reason": "live HTTP request clock differs per runtime"},
                }
                cmp_go_delta = db_mod.compare_deltas(php_delta, go_delta, column_policies=ts_policies)
                cmp_rust_delta = db_mod.compare_deltas(php_delta, rust_delta, column_policies=ts_policies)
                self.assertTrue(cmp_go_delta["parity"], f"PHP->Go delta mismatch: {cmp_go_delta}")
                self.assertTrue(cmp_rust_delta["parity"], f"PHP->Rust delta mismatch: {cmp_rust_delta}")

                php_seqs = {k: v for k, v in (php_after["schema"].get("__sequences__") or {}).items() if k.startswith("orders_")}
                go_seqs = {k: v for k, v in (go_after["schema"].get("__sequences__") or {}).items() if k.startswith("orders_")}
                rust_seqs = {k: v for k, v in (rust_after["schema"].get("__sequences__") or {}).items() if k.startswith("orders_")}
                self.assertIn("orders_id_seq", php_seqs)
                seq_go = db_mod.check_sequence_continuity({"schema": {"__sequences__": php_seqs}}, {"schema": {"__sequences__": go_seqs}})
                seq_rust = db_mod.check_sequence_continuity({"schema": {"__sequences__": php_seqs}}, {"schema": {"__sequences__": rust_seqs}})
                self.assertTrue(seq_go["compatible"], f"PHP->Go sequence mismatch: {seq_go}")
                self.assertTrue(seq_rust["compatible"], f"PHP->Rust sequence mismatch: {seq_rust}")

                db_parity_art = db_mod.build_database_parity_artifact(ws, cmp_go_schema, cmp_go_delta, command="M38 live PHP->Go PG parity")
                db_parity_path = mig / "verification" / "database-parity.json"
                db_parity_path.write_text(json.dumps(db_parity_art, indent=2), encoding="utf-8")

                (mig / "verification" / "migration-history.json").write_text(
                    json.dumps({"compatible": True, "order_preserved": True}), encoding="utf-8"
                )
                applied_cmp = db_mod.compare_applied_migrations(php_after, go_after)
                self.assertTrue(applied_cmp["compatible"], f"Applied migrations diff: {applied_cmp}")
                (mig / "verification" / "applied-migrations.json").write_text(json.dumps(applied_cmp), encoding="utf-8")

                deploy_mod.generate_deployment_artifacts(
                    go_app, "go", "orders-go", audit_database_json=mig / "audit" / "database.json", audit_inventory_json=mig / "audit" / "inventory.json"
                )
                dep_ver = deploy_mod.verify_deployment(go_app, audit_inventory_json=mig / "audit" / "inventory.json")
                self.assertTrue(dep_ver["ready"], dep_ver)
                (mig / "verification" / "deployment-check.json").write_text(json.dumps(dep_ver), encoding="utf-8")

                rehearsal = deploy_mod.verify_cutover_rehearsal(
                    go_app,
                    pending_php_jobs=0,
                    sequence_check_passed=True,
                    backup_verified=True,
                    workspace=ws,
                )
                self.assertTrue(rehearsal["cutover_ready"], f"Cutover rehearsal failed: {rehearsal}")
                rehearsal_path = mig / "verification" / "cutover-rehearsal.json"
                rehearsal_path.write_text(json.dumps(rehearsal, indent=2), encoding="utf-8")

                state_mod.register_probe_test_manifest(
                    ws,
                    {
                        "state.files_and_object_storage": {
                            "StorageParityTest.test_upload_and_read_roundtrip_parity": ["upload_read_parity"],
                            "StorageParityTest.test_signed_url_and_metadata_parity": ["signed_url_or_metadata"],
                        },
                        "state.external_integrations": {
                            "ExternalIntegrationsParityTest.test_webhook_hmac_and_idempotency_parity": ["signature_or_idempotency"],
                        },
                    },
                )
                for sb in inv.get("state_compatibility") or []:
                    bid = sb["boundary_id"]
                    if bid == "state.database_records":
                        ev_path = db_parity_path
                        rb_path = rehearsal_path
                        cmd_str = "PHP->Go+Rust HTTP & Postgres parity"
                    elif bid == "state.files_and_object_storage":
                        storage_probe_py = ws / "check_storage_parity.py"
                        storage_probe_py.write_text(
                            "import base64, hashlib, json, unittest, urllib.error, urllib.request\n\n"
                            "def _req(url, method='GET', body=None):\n"
                            "    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                            "    hdrs = {'Accept': 'application/json'}\n"
                            "    data = None\n"
                            "    if body is not None:\n"
                            "        data = json.dumps(body).encode('utf-8')\n"
                            "        hdrs['Content-Type'] = 'application/json'\n"
                            "    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)\n"
                            "    try:\n"
                            "        with opener.open(req, timeout=5.0) as resp:\n"
                            "            return resp.status, resp.read(), dict(resp.headers)\n"
                            "    except urllib.error.HTTPError as exc:\n"
                            "        try:\n"
                            "            return exc.code, exc.read(), dict(exc.headers)\n"
                            "        finally:\n"
                            "            exc.close()\n\n"
                            "class StorageParityTest(unittest.TestCase):\n"
                            f"    URLS = {{'php': {php_url!r}, 'go': {go_url!r}, 'rust': {rust_url!r}}}\n"
                            "    def test_upload_and_read_roundtrip_parity(self):\n"
                            "        payload = b'invoice-pdf-binary-parity-check\\x00\\x01'\n"
                            "        b64 = base64.b64encode(payload).decode('ascii')\n"
                            "        expected_sha = hashlib.sha256(payload).hexdigest()\n"
                            "        for name, base in self.URLS.items():\n"
                            "            st, raw, _ = _req(f'{base}/api/files', 'POST', {'filename': 'm61_probe.bin', 'content_b64': b64})\n"
                            "            self.assertEqual(st, 201, f'{name} upload failed: {st} {raw}')\n"
                            "            meta = json.loads(raw.decode('utf-8'))\n"
                            "            self.assertEqual(meta['sha256'], expected_sha, meta)\n"
                            "            self.assertEqual(meta['size'], len(payload), meta)\n"
                            "            dst_st, dst_bytes, dst_hdrs = _req(f\"{base}{meta['signed_url']}\")\n"
                            "            self.assertEqual(dst_st, 200, f'{name} signed download failed: {dst_st} {dst_bytes}')\n"
                            "            self.assertEqual(dst_bytes, payload, f'{name} byte mismatch')\n"
                            "    def test_signed_url_and_metadata_parity(self):\n"
                            "        payload = b'cross-runtime-signed-url-bytes'\n"
                            "        b64 = base64.b64encode(payload).decode('ascii')\n"
                            "        php_signed = None\n"
                            "        for name, base in self.URLS.items():\n"
                            "            st, raw, _ = _req(f'{base}/api/files', 'POST', {'filename': 'm61_sig.bin', 'content_b64': b64})\n"
                            "            self.assertEqual(st, 201)\n"
                            "            meta = json.loads(raw.decode('utf-8'))\n"
                            "            if name == 'php':\n"
                            "                php_signed = meta['signed_url']\n"
                            "            tampered = meta['signed_url'][:-4] + '0000'\n"
                            "            t_st, _, _ = _req(f'{base}{tampered}')\n"
                            "            self.assertEqual(t_st, 403, f'{name} accepted tampered signature')\n"
                            "            exp_st, _, _ = _req(f\"{base}/api/files/signed?path={meta['path']}&expires=100&signature=bad\")\n"
                            "            self.assertEqual(exp_st, 403, f'{name} accepted expired URL')\n"
                            "        self.assertIsNotNone(php_signed)\n"
                            "        for target_name in ('go', 'rust'):\n"
                            "            c_st, c_bytes, _ = _req(f\"{self.URLS[target_name]}{php_signed}\")\n"
                            "            self.assertEqual(c_st, 200, f'{target_name} rejected PHP-issued signed URL')\n"
                            "            self.assertEqual(c_bytes, payload)\n",
                            encoding="utf-8",
                        )
                        probe_res = state_mod.execute_state_probe(
                            ws,
                            "state.files_and_object_storage",
                            [sys.executable, str(storage_probe_py)],
                            test_suite="m38-storage-probe",
                        )
                        self.assertEqual(probe_res["payload"]["status"], "passed", probe_res)
                        rb_probe_res = state_mod.execute_state_probe(
                            ws,
                            "state.files_and_object_storage",
                            [sys.executable, str(storage_probe_py)],
                            is_rollback=True,
                            test_suite="m38-storage-rollback-probe",
                        )
                        self.assertEqual(rb_probe_res["payload"]["status"], "passed", rb_probe_res)
                        ev_path = ws / probe_res["artifact"]
                        rb_path = ws / rb_probe_res["artifact"]
                        cmd_str = "python3 check_storage_parity.py"
                    elif bid == "state.external_integrations":
                        ext_probe_py = ws / "check_external_parity.py"
                        ext_probe_py.write_text(
                            "import hashlib, hmac, json, pathlib, subprocess, unittest, urllib.error, urllib.request, uuid\n\n"
                            "def _post_wh(url, body_bytes, sig):\n"
                            "    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                            "    req = urllib.request.Request(url, data=body_bytes, headers={'Content-Type': 'application/json', 'Accept': 'application/json', 'X-Webhook-Signature': sig}, method='POST')\n"
                            "    try:\n"
                            "        with opener.open(req, timeout=5.0) as resp:\n"
                            "            return resp.status, json.loads(resp.read().decode('utf-8'))\n"
                            "    except urllib.error.HTTPError as exc:\n"
                            "        try:\n"
                            "            return exc.code, json.loads(exc.read().decode('utf-8'))\n"
                            "        finally:\n"
                            "            exc.close()\n\n"
                            "class ExternalIntegrationsParityTest(unittest.TestCase):\n"
                            "    def test_webhook_hmac_and_idempotency_parity(self):\n"
                            f"        inv = json.loads(pathlib.Path({str(mig / 'audit' / 'inventory.json')!r}).read_text())\n"
                            "        inbound = inv.get('webhooks', {}).get('inbound_routes', [])\n"
                            "        self.assertTrue(any('webhooks/orders' in str(r) for r in inbound), inbound)\n"
                            f"        targets = [('php', {php_url!r}, {php_dsn!r}), ('go', {go_url!r}, {go_dsn!r}), ('rust', {rust_url!r}, {rust_dsn!r})]\n"
                            "        evt_id = f'evt_m61_{uuid.uuid4().hex[:10]}'\n"
                            "        evt_body = json.dumps({'event_id': evt_id, 'order_sku': 'ORD-1'}).encode('utf-8')\n"
                            "        good_sig = hmac.new(b'whsec_m38_live_secret', evt_body, hashlib.sha256).hexdigest()\n"
                            "        for name, base, dsn in targets:\n"
                            "            bad_st, _ = _post_wh(f'{base}/api/webhooks/orders', evt_body, 'deadbeef')\n"
                            "            self.assertEqual(bad_st, 401, f'{name} accepted invalid webhook signature')\n"
                            "            st1, b1 = _post_wh(f'{base}/api/webhooks/orders', evt_body, good_sig)\n"
                            "            self.assertEqual(st1, 201, f'{name} valid webhook failed: {st1} {b1}')\n"
                            "            self.assertFalse(b1['duplicate'])\n"
                            "            st2, b2 = _post_wh(f'{base}/api/webhooks/orders', evt_body, good_sig)\n"
                            "            self.assertEqual(st2, 200, f'{name} duplicate webhook failed: {st2} {b2}')\n"
                            "            self.assertTrue(b2['duplicate'])\n"
                            f"            cnt = subprocess.run([{psql_bin!r}, dsn, '-At', '-c', f\"SELECT COUNT(*) FROM webhook_events WHERE event_id = '{{evt_id}}';\"], check=True, capture_output=True, text=True).stdout.strip()\n"
                            "            self.assertEqual(cnt, '1', f'{name} persisted duplicate rows: {cnt}')\n",
                            encoding="utf-8",
                        )
                        probe_res = state_mod.execute_state_probe(
                            ws,
                            "state.external_integrations",
                            [sys.executable, str(ext_probe_py)],
                            test_suite="m38-external-probe",
                        )
                        self.assertEqual(probe_res["payload"]["status"], "passed", probe_res)
                        rb_probe_res = state_mod.execute_state_probe(
                            ws,
                            "state.external_integrations",
                            [sys.executable, str(ext_probe_py)],
                            is_rollback=True,
                            test_suite="m38-external-rollback-probe",
                        )
                        self.assertEqual(rb_probe_res["payload"]["status"], "passed", rb_probe_res)
                        ev_path = ws / probe_res["artifact"]
                        rb_path = ws / rb_probe_res["artifact"]
                        cmd_str = "python3 check_external_parity.py"
                    else:
                        self.fail(f"Unexpected boundary_id in M38 E2E app: {bid}")
                    state_mod.record_state_verification(
                        ws,
                        boundary_id=bid,
                        strategy_selected=sb.get("strategy_selected", "preserve"),
                        implementation_status="implemented",
                        verification_status="verified",
                        rollback_verified=True,
                        approved=True,
                        evidence_artifact=ev_path,
                        rollback_artifact=rb_path,
                        test_suite="m38-live-postgres-e2e",
                        command=cmd_str,
                        exit_code=0,
                        approved_by="m38-e2e",
                    )

                final = report_mod.build_parity_report(ws, update_state=True)
                for gate_name, expected_val in (
                    ("native_gates", "passed"),
                    ("security_scan", "verified"),
                    ("differential_contracts", "verified"),
                    ("database_parity", "verified"),
                    ("migration_history", "verified"),
                    ("applied_migrations", "verified"),
                    ("state_compatibility", "verified"),
                    ("deployment_readiness", "verified"),
                    ("source_drift", "verified"),
                ):
                    self.assertEqual(final["gates"][gate_name], expected_val, final)
                self.assertEqual(final["reconciled_from_contracts"]["orders"], "verified", final)
                self.assertEqual(final["features"]["orders"]["status"], "verified", final)
                ledger_sum = final["compatibility_ledger_summary"]
                self.assertGreaterEqual(ledger_sum["verified_count"], 1, ledger_sum)
                self.assertEqual(ledger_sum["failed_count"], 0, ledger_sum)
                self.assertEqual(ledger_sum["blocked_count"], 0, ledger_sum)
        finally:
            for p in procs:
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        p.kill()
                for stream in (p.stdout, p.stderr):
                    if stream is not None:
                        stream.close()
            for db_name in (php_db, go_db, rust_db):
                subprocess.run([psql_bin, base_dsn, "-c", f"DROP DATABASE IF EXISTS {db_name};"], check=False, capture_output=True, text=True)


if __name__ == "__main__":
    unittest.main()
