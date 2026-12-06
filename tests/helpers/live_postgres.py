"""Shared live PHP Composer & PostgreSQL E2E helpers."""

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


REPO_ROOT = Path(__file__).resolve().parent.parent.parent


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


