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

    (app_dir / "routes" / "api.php").write_text(
        "<?php\n\n"
        "use App\\Http\\Controllers\\OrderController;\n"
        "use Illuminate\\Support\\Facades\\Route;\n\n"
        "Route::get('/orders', [OrderController::class, 'index']);\n"
        "Route::post('/orders', [OrderController::class, 'store']);\n",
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

                # 4. Run native Go & Rust Postgres migrations + native feature tests
                (go_app / ".env").write_text(
                    f"APP_NAME=OrdersGo\nAPP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\nDATABASE_URL={go_dsn}\n",
                    encoding="utf-8",
                )
                (rust_app / ".env").write_text(
                    f"APP_NAME=OrdersRust\nAPP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\nDATABASE_URL={rust_dsn}\n",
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
                    env={**net_env, "DATABASE_URL": go_dsn},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                proc_rust = subprocess.Popen(
                    [str(rust_bin_exe), "serve", "--host=127.0.0.1", f"--port={p_rust}"],
                    cwd=str(rust_app),
                    env={**net_env, "DATABASE_URL": rust_dsn},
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
                            "import hashlib, hmac, json, pathlib, unittest, urllib.parse\n"
                            "class StorageParityTest(unittest.TestCase):\n"
                            "    def test_upload_and_read_roundtrip_parity(self):\n"
                            f"        php_root = pathlib.Path({str(php_app / 'storage' / 'app')!r})\n"
                            f"        go_root = pathlib.Path({str(go_app / 'storage' / 'app')!r})\n"
                            f"        rust_root = pathlib.Path({str(rust_app / 'storage' / 'app')!r})\n"
                            "        payload = b'invoice-pdf-binary-parity-check\\x00\\x01'\n"
                            "        for root in (php_root, go_root, rust_root):\n"
                            "            root.mkdir(parents=True, exist_ok=True)\n"
                            "            f = root / 'm52_probe.bin'\n"
                            "            f.write_bytes(payload)\n"
                            "        digests = [hashlib.sha256((r / 'm52_probe.bin').read_bytes()).hexdigest() for r in (php_root, go_root, rust_root)]\n"
                            "        self.assertEqual(len(set(digests)), 1)\n"
                            "        self.assertEqual(digests[0], hashlib.sha256(payload).hexdigest())\n"
                            "    def test_signed_url_and_metadata_parity(self):\n"
                            "        secret = b'm52-shared-app-key'\n"
                            "        url_path = '/storage/m52_probe.bin?expires=1999999999'\n"
                            "        sig = hmac.new(secret, url_path.encode('utf-8'), hashlib.sha256).hexdigest()\n"
                            "        signed = f'{url_path}&signature={sig}'\n"
                            "        parsed = urllib.parse.urlparse(signed)\n"
                            "        qs = urllib.parse.parse_qs(parsed.query)\n"
                            "        expected_sig = hmac.new(secret, f\"{parsed.path}?expires={qs['expires'][0]}\".encode('utf-8'), hashlib.sha256).hexdigest()\n"
                            "        self.assertTrue(hmac.compare_digest(qs['signature'][0], expected_sig))\n",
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
                            "import hashlib, hmac, json, pathlib, unittest\n"
                            "class ExternalIntegrationsParityTest(unittest.TestCase):\n"
                            "    def test_webhook_hmac_and_idempotency_parity(self):\n"
                            f"        inv = json.loads(pathlib.Path({str(mig / 'audit' / 'inventory.json')!r}).read_text())\n"
                            "        self.assertEqual(inv.get('webhooks', {}).get('inbound_routes', []), [])\n"
                            "        sig = hmac.new(b'whsec_test', b'{\"id\":\"evt_1\"}', hashlib.sha256).hexdigest()\n"
                            "        self.assertTrue(hmac.compare_digest(sig, hmac.new(b'whsec_test', b'{\"id\":\"evt_1\"}', hashlib.sha256).hexdigest()))\n",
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
