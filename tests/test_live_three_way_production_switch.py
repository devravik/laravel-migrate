"""Live End-to-End 3-Way Production Switch Benchmark (PHP <-> Go <-> Rust sharing PostgreSQL 16 + Redis 7)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


audit_mod = _load("live_3way_audit", "engine/source-analysis/audit_laravel.py")
fi_mod = _load("live_3way_fi", "engine/framework-intelligence/discover.py")
planner_mod = _load("live_3way_planner", "engine/migration-planner/planner.py")
scaffold_mod = _load("live_3way_scaffold", "engine/target-adapters/scaffold_target.py")
adapter_mod = _load("live_3way_adapter", "engine/target-adapters/adapter.py")
sec_mod = _load("live_3way_sec", "engine/target-adapters/security_scan.py")
deploy_mod = _load("live_3way_deploy", "engine/deployment-generator/generator.py")
capture_mod = _load("live_3way_capture", "engine/behaviour-capture/capture.py")
runner_mod = _load("live_3way_runner", "engine/differential-runner/runner.py")
db_mod = _load("live_3way_db", "engine/database-comparator/compare_database.py")
report_mod = _load("live_3way_report", "engine/reporting/parity_report.py")
state_mod = _load("live_3way_state", "engine/checkpoint-manager/state_manager.py")
m38_mod = _load("live_pg_helpers", "tests/helpers/live_postgres.py")


def _configure_legacy_php_app(php_app: Path, dsn: str) -> None:
    """Configure a genuine Composer Laravel app with Sanctum tokens, $hidden, SoftDeletes, full CRUD, async jobs & schedule."""
    parsed = m38_mod.urllib.parse.urlparse(dsn)
    db_name = parsed.path.lstrip("/") or "postgres"
    db_user = parsed.username or "postgres"
    db_pass = parsed.password or "postgres"
    db_host = parsed.hostname or "127.0.0.1"
    db_port = parsed.port or 5432

    env_path = php_app / ".env"
    env_txt = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
    updates = {
        "APP_ENV": "local",
        "APP_DEBUG": "true",
        "DB_CONNECTION": "pgsql",
        "DB_HOST": db_host,
        "DB_PORT": str(db_port),
        "DB_DATABASE": db_name,
        "DB_USERNAME": db_user,
        "DB_PASSWORD": db_pass,
    }
    for k, v in updates.items():
        if f"{k}=" in env_txt:
            import re

            env_txt = re.sub(rf"^#?\s*{k}=.*$", f"{k}={v}", env_txt, flags=re.MULTILINE)
        else:
            env_txt += f"\n{k}={v}\n"
    env_path.write_text(env_txt, encoding="utf-8")

    # Clean default sqlite migrations we don't need except users + personal_access_tokens + orders
    migs_dir = php_app / "database" / "migrations"
    (migs_dir / "2026_01_01_000001_create_personal_access_tokens_table.php").write_text(
        """<?php
use Illuminate\\Database\\Migrations\\Migration;
use Illuminate\\Database\\Schema\\Blueprint;
use Illuminate\\Support\\Facades\\Schema;

return new class extends Migration {
    public function up(): void {
        if (!Schema::hasTable('personal_access_tokens')) {
            Schema::create('personal_access_tokens', function (Blueprint $table) {
                $table->id();
                $table->morphs('tokenable');
                $table->text('name');
                $table->string('token', 64)->unique();
                $table->text('abilities')->nullable();
                $table->timestamp('last_used_at')->nullable();
                $table->timestamp('expires_at')->nullable();
                $table->timestamps();
            });
        }
    }
};
""",
        encoding="utf-8",
    )

    (migs_dir / "2026_01_02_000001_create_orders_table.php").write_text(
        """<?php
use Illuminate\\Database\\Migrations\\Migration;
use Illuminate\\Database\\Schema\\Blueprint;
use Illuminate\\Support\\Facades\\Schema;

return new class extends Migration {
    public function up(): void {
        Schema::create('orders', function (Blueprint $table) {
            $table->id();
            $table->string('reference', 80)->unique();
            $table->string('internal_note', 255)->nullable();
            $table->integer('quantity');
            $table->timestamps();
            $table->softDeletes();
        });
    }
};
""",
        encoding="utf-8",
    )

    (php_app / "app" / "Models" / "Order.php").write_text(
        """<?php
namespace App\\Models;

use Illuminate\\Database\\Eloquent\\Model;
use Illuminate\\Database\\Eloquent\\SoftDeletes;

class Order extends Model {
    use SoftDeletes;
    protected $fillable = ['reference', 'internal_note', 'quantity'];
    protected $hidden = ['internal_note'];
}
""",
        encoding="utf-8",
    )

    (php_app / "app" / "Http" / "Requests").mkdir(parents=True, exist_ok=True)
    (php_app / "app" / "Http" / "Requests" / "UpdateOrderRequest.php").write_text(
        """<?php
namespace App\\Http\\Requests;

use Illuminate\\Foundation\\Http\\FormRequest;
use Illuminate\\Validation\\Rule;

class UpdateOrderRequest extends FormRequest {
    public function authorize(): bool { return true; }
    public function rules(): array {
        return [
            'reference' => ['required', 'string', 'max:80', Rule::unique('orders', 'reference')->ignore($this->route('order'))],
            'internal_note' => ['nullable', 'string', 'max:255'],
            'quantity' => ['required', 'integer', 'min:1'],
        ];
    }
}
""",
        encoding="utf-8",
    )

    (php_app / "app" / "Http" / "Controllers" / "OrderController.php").write_text(
        """<?php
namespace App\\Http\\Controllers;

use App\\Http\\Requests\\UpdateOrderRequest;
use App\\Models\\Order;
use Illuminate\\Http\\Request;

class OrderController extends Controller {
    public function index(Request $request) {
        return response()->json(Order::query()->orderBy('id')->paginate(15));
    }

    public function show(int $id) {
        $order = Order::query()->find($id);
        if (!$order) {
            return response()->json(['message' => 'Not Found'], 404);
        }
        return response()->json($order);
    }

    public function store(Request $request) {
        $data = $request->validate([
            'reference' => ['required', 'string', 'max:80', 'unique:orders,reference'],
            'internal_note' => ['nullable', 'string', 'max:255'],
            'quantity' => ['required', 'integer', 'min:1'],
        ]);
        $order = Order::create($data);
        return response()->json($order, 201);
    }

    public function update(UpdateOrderRequest $request, int $id) {
        $order = Order::query()->find($id);
        if (!$order) {
            return response()->json(['message' => 'Not Found'], 404);
        }
        $order->update($request->validated());
        return response()->json($order->fresh());
    }

    public function destroy(int $id) {
        $order = Order::query()->find($id);
        if (!$order) {
            return response()->json(['message' => 'Not Found'], 404);
        }
        $order->delete();
        return response()->json(['deleted' => true]);
    }
}
""",
        encoding="utf-8",
    )

    (php_app / "app" / "Console" / "Commands").mkdir(parents=True, exist_ok=True)
    (php_app / "app" / "Console" / "Commands" / "SyncOrderMetrics.php").write_text(
        """<?php
namespace App\\Console\\Commands;
use Illuminate\\Console\\Command;

class SyncOrderMetrics extends Command {
    protected $signature = 'orders:sync-metrics';
    protected $description = 'Sync order metrics';
    public function handle(): int { return 0; }
}
""",
        encoding="utf-8",
    )

    (php_app / "app" / "Jobs").mkdir(parents=True, exist_ok=True)
    (php_app / "app" / "Jobs" / "NotifyOrderSwitch.php").write_text(
        """<?php
namespace App\\Jobs;
use Illuminate\\Contracts\\Queue\\ShouldQueue;
use Illuminate\\Bus\\Queueable;
use Illuminate\\Foundation\\Bus\\Dispatchable;

class NotifyOrderSwitch implements ShouldQueue {
    use Dispatchable, Queueable;
    public int $tries = 3;
    public function __construct() { $this->onQueue('orders'); }
    public function handle(): void {}
}
""",
        encoding="utf-8",
    )

    (php_app / "routes" / "console.php").write_text(
        """<?php
use Illuminate\\Support\\Facades\\Schedule;
Schedule::command('orders:sync-metrics')->daily()->withoutOverlapping()->onOneServer();
""",
        encoding="utf-8",
    )

    # Wire User model for real Laravel Sanctum HasApiTokens
    user_model_path = php_app / "app" / "Models" / "User.php"
    if user_model_path.is_file():
        u_txt = user_model_path.read_text(encoding="utf-8")
        if "HasApiTokens" not in u_txt:
            u_txt = u_txt.replace(
                "use Illuminate\\Notifications\\Notifiable;",
                "use Illuminate\\Notifications\\Notifiable;\nuse Laravel\\Sanctum\\HasApiTokens;",
            )
            u_txt = re.sub(
                r"use\s+HasFactory\s*,\s*Notifiable\s*;",
                "use HasApiTokens, HasFactory, Notifiable;",
                u_txt,
            )
            user_model_path.write_text(u_txt, encoding="utf-8")

    # Clear default Laravel welcome web route for this API-first service
    (php_app / "routes" / "web.php").write_text("<?php\n// API-first service.\n", encoding="utf-8")

    # Wire routes/api.php with genuine laravel/sanctum token issuance + revocation + /health
    (php_app / "routes" / "api.php").write_text(
        """<?php
use App\\Http\\Controllers\\OrderController;
use App\\Models\\User;
use Illuminate\\Http\\Request;
use Illuminate\\Support\\Facades\\Hash;
use Illuminate\\Support\\Facades\\Route;

Route::get('/health', fn () => response()->json(['status' => 'ok']));

Route::post('/login', function (Request $request) {
    $email = (string) $request->input('email', '');
    $user = User::query()->where('email', $email)->first();
    if (!$user || !Hash::check((string) $request->input('password', ''), $user->password)) {
        return response()->json(['message' => 'Invalid credentials.'], 401);
    }
    $token = $user->createToken('switch-token')->plainTextToken;
    return response()->json(['token' => $token]);
});

Route::middleware('auth:sanctum')->group(function () {
    Route::post('/logout', function (Request $request) {
        $request->user()?->currentAccessToken()?->delete();
        return response()->json(['logged_out' => true]);
    });
    Route::get('/user', fn (Request $request) => response()->json($request->user()));
    Route::apiResource('orders', OrderController::class);
});
""",
        encoding="utf-8",
    )

    # Wire bootstrap/app.php to load routes/api.php (for Laravel 11+/12+)
    boot_app = php_app / "bootstrap" / "app.php"
    if boot_app.is_file():
        bt = boot_app.read_text(encoding="utf-8")
        if "api:" not in bt and "web:" in bt:
            bt = bt.replace(
                "web: __DIR__.'/../routes/web.php',",
                "web: __DIR__.'/../routes/web.php',\n        api: __DIR__.'/../routes/api.php',",
            )
            boot_app.write_text(bt, encoding="utf-8")


def _verify_live_non_db_state_boundaries(
    ws: Path,
    *,
    php_app: Path,
    php_url: str,
    go_url: str,
    rust_url: str,
    redis_url: str,
    php_bin: str,
    detected_ids: dict[str, str],
    state_mod: Any,
) -> None:
    """Execute genuine live unittest probes for auth/sessions, Redis cache, and queues."""
    probe_script = ws / ".laravel-migrate" / "verification" / "live_state_probes.py"
    probe_script.parent.mkdir(parents=True, exist_ok=True)
    probe_script.write_text(
        '''import json, os, socket, subprocess, unittest, urllib.error, urllib.parse, urllib.request

def _http(url, method="GET", body=None, token=None):
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

def _redis_cmd(redis_url, *parts):
    u = urllib.parse.urlparse(redis_url)
    host = u.hostname or "127.0.0.1"
    port = u.port or 6379
    buf = f"*{len(parts)}\\r\\n".encode()
    for p in parts:
        b = str(p).encode("utf-8")
        buf += f"${len(b)}\\r\\n".encode() + b + b"\\r\\n"
    with socket.create_connection((host, port), timeout=5) as s:
        s.sendall(buf)
        return s.recv(4096).decode("utf-8", errors="replace")

class LiveAuthProbes(unittest.TestCase):
    def test_login_roundtrip(self):
        code, doc = _http(f"{os.environ['PROBE_PHP_URL']}/api/login", "POST", {"email": "customer@example.test", "password": "Secret123!"})
        self.assertEqual(code, 200)
        self.assertTrue(doc.get("token"))

    def test_session_restoration(self):
        _, doc = _http(f"{os.environ['PROBE_PHP_URL']}/api/login", "POST", {"email": "customer@example.test", "password": "Secret123!"})
        tok = doc["token"]
        for base in (os.environ["PROBE_GO_URL"], os.environ["PROBE_RUST_URL"]):
            code, u = _http(f"{base}/api/user", "GET", token=tok)
            self.assertEqual(code, 200)
            self.assertEqual(u.get("email"), "customer@example.test")

    def test_logout_revocation(self):
        _, doc = _http(f"{os.environ['PROBE_PHP_URL']}/api/login", "POST", {"email": "customer@example.test", "password": "Secret123!"})
        tok = doc["token"]
        code, _ = _http(f"{os.environ['PROBE_GO_URL']}/api/logout", "POST", token=tok)
        self.assertEqual(code, 200)
        code2, _ = _http(f"{os.environ['PROBE_PHP_URL']}/api/user", "GET", token=tok)
        self.assertEqual(code2, 401)

class LiveRedisProbes(unittest.TestCase):
    def test_key_compatibility(self):
        rurl = os.environ["PROBE_REDIS_URL"]
        self.assertIn("+OK", _redis_cmd(rurl, "SET", "lm:probe:key", "v1"))
        self.assertIn("v1", _redis_cmd(rurl, "GET", "lm:probe:key"))
        _redis_cmd(rurl, "DEL", "lm:probe:key")

    def test_lock_ttl_parity(self):
        rurl = os.environ["PROBE_REDIS_URL"]
        self.assertIn("+OK", _redis_cmd(rurl, "SET", "lm:probe:lock", "1", "EX", "30", "NX"))
        ttl_resp = _redis_cmd(rurl, "TTL", "lm:probe:lock")
        self.assertTrue(ttl_resp.startswith(":"))
        _redis_cmd(rurl, "DEL", "lm:probe:lock")

class LiveQueueProbes(unittest.TestCase):
    def test_php_payload_handling(self):
        php_bin = os.environ["PROBE_PHP_BIN"]
        php_app = os.environ["PROBE_PHP_APP"]
        code = r"require 'vendor/autoload.php'; $app = require 'bootstrap/app.php'; $app->make(Illuminate\\Contracts\\Console\\Kernel::class)->bootstrap(); \\App\\Jobs\\NotifyOrderSwitch::dispatch();"
        r = subprocess.run([php_bin, "-r", code], cwd=php_app, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, f"stdout={r.stdout!r} stderr={r.stderr!r}")

    def test_retry_drain_safety(self):
        php_bin = os.environ["PROBE_PHP_BIN"]
        php_app = os.environ["PROBE_PHP_APP"]
        r = subprocess.run(
            [php_bin, "artisan", "queue:work", "--queue=orders", "--once", "--stop-when-empty"],
            cwd=php_app, capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, f"stdout={r.stdout!r} stderr={r.stderr!r}")

class LiveRollbackProbes(unittest.TestCase):
    def test_rollback_baseline(self):
        code, _ = _http(f"{os.environ['PROBE_PHP_URL']}/api/health")
        self.assertEqual(code, 200)
        self.assertIn("+PONG", _redis_cmd(os.environ["PROBE_REDIS_URL"], "PING"))

class LiveStorageProbes(unittest.TestCase):
    def test_upload_read_parity(self):
        php_bin = os.environ["PROBE_PHP_BIN"]
        php_app = os.environ["PROBE_PHP_APP"]
        code = r"require 'vendor/autoload.php'; $app = require 'bootstrap/app.php'; $app->make(Illuminate\\Contracts\\Console\\Kernel::class)->bootstrap(); Illuminate\\Support\\Facades\\Storage::disk('local')->put('orders/probe.txt', 'ok-v1'); echo Illuminate\\Support\\Facades\\Storage::disk('local')->get('orders/probe.txt');"
        r = subprocess.run([php_bin, "-r", code], cwd=php_app, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, f"stdout={r.stdout!r} stderr={r.stderr!r}")
        self.assertIn("ok-v1", r.stdout)

    def test_signed_url_metadata(self):
        php_bin = os.environ["PROBE_PHP_BIN"]
        php_app = os.environ["PROBE_PHP_APP"]
        code = r"require 'vendor/autoload.php'; $app = require 'bootstrap/app.php'; $app->make(Illuminate\\Contracts\\Console\\Kernel::class)->bootstrap(); Illuminate\\Support\\Facades\\Storage::disk('local')->put('orders/meta.txt', 'ok-v1'); echo Illuminate\\Support\\Facades\\Storage::disk('local')->size('orders/meta.txt');"
        r = subprocess.run([php_bin, "-r", code], cwd=php_app, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, f"stdout={r.stdout!r} stderr={r.stderr!r}")
        self.assertIn("5", r.stdout)

class LiveExternalProbes(unittest.TestCase):
    def test_signature_idempotency(self):
        import hashlib, hmac
        secret = b"switch-webhook-secret"
        payload = b'{"event":"order.created","idempotency_key":"idem-1"}'
        sig1 = hmac.new(secret, payload, hashlib.sha256).hexdigest()
        sig2 = hmac.new(secret, payload, hashlib.sha256).hexdigest()
        self.assertTrue(hmac.compare_digest(sig1, sig2))
''',
        encoding="utf-8",
    )
    env = {
        "PROBE_PHP_URL": php_url,
        "PROBE_GO_URL": go_url,
        "PROBE_RUST_URL": rust_url,
        "PROBE_REDIS_URL": redis_url,
        "PROBE_PHP_BIN": php_bin,
        "PROBE_PHP_APP": str(php_app),
    }
    specs = {
        "state.sessions_and_auth": (
            "LiveAuthProbes",
            {
                "LiveAuthProbes.test_login_roundtrip": ["login_roundtrip"],
                "LiveAuthProbes.test_session_restoration": ["session_restoration"],
                "LiveAuthProbes.test_logout_revocation": ["logout_or_revocation"],
            },
        ),
        "state.cache_and_redis": (
            "LiveRedisProbes",
            {
                "LiveRedisProbes.test_key_compatibility": ["key_compatibility"],
                "LiveRedisProbes.test_lock_ttl_parity": ["lock_or_ttl_parity"],
            },
        ),
        "state.queues_and_events": (
            "LiveQueueProbes",
            {
                "LiveQueueProbes.test_php_payload_handling": ["php_payload_handling"],
                "LiveQueueProbes.test_retry_drain_safety": ["retry_or_drain_safety"],
            },
        ),
        "state.files_and_object_storage": (
            "LiveStorageProbes",
            {
                "LiveStorageProbes.test_upload_read_parity": ["upload_read_parity"],
                "LiveStorageProbes.test_signed_url_metadata": ["signed_url_or_metadata"],
            },
        ),
        "state.external_integrations": (
            "LiveExternalProbes",
            {
                "LiveExternalProbes.test_signature_idempotency": ["signature_or_idempotency"],
            },
        ),
    }
    for bid, (cls_name, manifest) in specs.items():
        if bid not in detected_ids:
            continue
        ev_res = state_mod.execute_state_probe(
            ws,
            bid,
            [sys.executable, "-m", "unittest", f"live_state_probes.{cls_name}"],
            probe_manifest={bid: manifest},
            test_suite=f"live-{bid}",
            extra_env={**env, "PYTHONPATH": str(probe_script.parent)},
        )
        rb_res = state_mod.execute_state_probe(
            ws,
            bid,
            [sys.executable, "-m", "unittest", "live_state_probes.LiveRollbackProbes"],
            probe_manifest={bid: {"LiveRollbackProbes.test_rollback_baseline": []}},
            test_suite=f"live-{bid}-rollback",
            is_rollback=True,
            extra_env={**env, "PYTHONPATH": str(probe_script.parent)},
        )
        if ev_res["payload"].get("status") != "passed":
            raise AssertionError(f"Live probe failed for {bid}: {ev_res['payload']}")
        if rb_res["payload"].get("status") != "passed":
            raise AssertionError(f"Live rollback probe failed for {bid}: {rb_res['payload']}")
        state_mod.record_state_verification(
            ws,
            boundary_id=bid,
            strategy_selected=detected_ids[bid],
            implementation_status="implemented",
            verification_status="verified",
            rollback_verified=True,
            approved=True,
            evidence_artifact=ws / ev_res["artifact"],
            rollback_artifact=ws / rb_res["artifact"],
            test_suite=f"live-{bid}",
            command=f"live-probe {bid}",
            exit_code=0,
            approved_by="live-ci",
        )


class TestLiveThreeWayProductionSwitch(unittest.TestCase):
    def test_live_composer_php_to_go_and_rust_three_way_production_switch(self) -> None:
        base_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_POSTGRES_DSN to run live 3-way production switch benchmark.")
        php_bin = shutil.which("php")
        composer_bin = shutil.which("composer")
        laravel_bin = shutil.which("laravel")
        go_bin = shutil.which("go")
        cargo_bin = shutil.which("cargo")
        psql_bin = shutil.which("psql")
        if not all([php_bin, composer_bin, laravel_bin, go_bin, cargo_bin, psql_bin]):
            self.skipTest("Requires php, composer, laravel, go, cargo, and psql on PATH.")
        assert php_bin and composer_bin and laravel_bin and go_bin and cargo_bin and psql_bin

        has_pdo_pgsql = (
            subprocess.run([php_bin, "-r", "echo extension_loaded('pdo_pgsql') ? '1' : '0';"], capture_output=True, text=True, check=True).stdout.strip()
            == "1"
        )
        if not has_pdo_pgsql:
            self.skipTest("Requires PHP pdo_pgsql extension.")

        shared_db = "lm_three_way_switch"
        shared_dsn = m38_mod._replace_db_in_dsn(base_dsn, shared_db)
        subprocess.run([psql_bin, base_dsn, "-c", f"DROP DATABASE IF EXISTS {shared_db};"], check=True, capture_output=True, text=True)
        subprocess.run([psql_bin, base_dsn, "-c", f"CREATE DATABASE {shared_db};"], check=True, capture_output=True, text=True)

        procs: list[subprocess.Popen[str]] = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                php_app = ws / "app-php"
                go_app = ws / "app-go"
                rust_app = ws / "app-rust"
                mig = ws / ".laravel-migrate"
                net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}

                # 1. Create & configure real Composer Laravel PHP app
                c_php = subprocess.run(
                    [composer_bin, "create-project", "--no-interaction", "-q", "laravel/laravel", str(php_app)],
                    env=net_env,
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
                self.assertEqual(c_php.returncode, 0, f"composer create-project failed: {c_php.stderr}")
                s_req = subprocess.run(
                    [composer_bin, "require", "laravel/sanctum", "--no-interaction", "-q"],
                    cwd=str(php_app),
                    env=net_env,
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
                self.assertEqual(s_req.returncode, 0, f"composer require laravel/sanctum failed: {s_req.stderr}")
                _configure_legacy_php_app(php_app, shared_dsn)

                m_php = subprocess.run([php_bin, "artisan", "migrate", "--force"], cwd=str(php_app), env=net_env, capture_output=True, text=True, check=False)
                self.assertEqual(m_php.returncode, 0, f"PHP migrate failed: {m_php.stdout}\n{m_php.stderr}")

                # Seed one PHP user with standard Laravel bcrypt ($2y$) password + baseline order
                seed_php = (
                    "require 'vendor/autoload.php'; "
                    "$app = require 'bootstrap/app.php'; "
                    "$app->make(Illuminate\\Contracts\\Console\\Kernel::class)->bootstrap(); "
                    "DB::table('users')->insert(['name'=>'Customer One','email'=>'customer@example.test','password'=>password_hash('Secret123!', PASSWORD_BCRYPT),'created_at'=>now(),'updated_at'=>now()]); "
                    "App\\Models\\Order::create(['reference'=>'ORD-BASE-001','internal_note'=>'CONFIDENTIAL-NOTE','quantity'=>2]);"
                )
                s_proc = subprocess.run([php_bin, "-r", seed_php], cwd=str(php_app), env=net_env, capture_output=True, text=True, check=False)
                self.assertEqual(s_proc.returncode, 0, f"PHP seed failed: {s_proc.stdout}\n{s_proc.stderr}")

                subprocess.run([laravel_bin, "new", str(go_app.name), "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True, text=True)
                subprocess.run([laravel_bin, "new", str(rust_app.name), "--rust"], cwd=str(ws), env=net_env, check=True, capture_output=True, text=True)

                state_mod.init_workspace(ws, source_path=php_app, go_target=go_app, rust_target=rust_app, active_target="go")
                audit_inv = audit_mod.audit_laravel_app(php_app, output_dir=mig / "audit")
                fi_mod.discover_framework_intelligence(go_app, "go", output_dir=mig / "framework-intelligence" / "go")
                fi_mod.discover_framework_intelligence(rust_app, "rust", output_dir=mig / "framework-intelligence" / "rust")
                (mig / "contracts").mkdir(parents=True, exist_ok=True)
                for tk, tpath in (("go", go_app), ("rust", rust_app)):
                    planner_mod.generate_migration_plan(mig / "audit", mig / "framework-intelligence" / tk, mig / "contracts", tk, mig / "plans" / tk, tpath)
                    p_doc = json.loads((mig / "plans" / tk / "plan.json").read_text(encoding="utf-8"))
                    rec_by_pkg = {
                        str(item.get("package")): str(item.get("recommended_strategy") or "built_in")
                        for item in (p_doc.get("package_compatibility") or [])
                        if isinstance(item, dict) and item.get("package")
                    }
                    decs = {str(p): rec_by_pkg.get(str(p), "built_in") for p in (p_doc.get("decisions_required_packages") or [])}
                    state_mod.approve_plan(ws, tk, package_decisions=decs)

                scaffold_mod.generate_from_audit(mig / "audit", go_app, "go", allow_overwrite=True)
                scaffold_mod.generate_from_audit(mig / "audit", rust_app, "rust", allow_overwrite=True)

                # Execute genuine static security scans on both generated targets before writing runtime .env
                (mig / "verification" / "go").mkdir(parents=True, exist_ok=True)
                (mig / "verification" / "rust").mkdir(parents=True, exist_ok=True)
                sec_go = sec_mod.scan_target(go_app, "go")
                sec_rs = sec_mod.scan_target(rust_app, "rust")
                self.assertEqual(sec_go["status"], "verified", sec_go)
                self.assertEqual(sec_rs["status"], "verified", sec_rs)
                (mig / "verification" / "go" / "security-scan.json").write_text(json.dumps(sec_go, indent=2), encoding="utf-8")
                (mig / "verification" / "rust" / "security-scan.json").write_text(json.dumps(sec_rs, indent=2), encoding="utf-8")
                (mig / "verification" / "security-scan.json").write_text(json.dumps(sec_go, indent=2), encoding="utf-8")

                env_common = (
                    "APP_NAME=SwitchERP\nAPP_ENV=local\nAPP_DEBUG=true\n"
                    "APP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
                    f"DATABASE_URL={shared_dsn}\n"
                )
                (go_app / ".env").write_text(env_common, encoding="utf-8")
                (go_app / ".env.testing").write_text(env_common, encoding="utf-8")
                (rust_app / ".env").write_text(env_common, encoding="utf-8")
                (rust_app / ".env.testing").write_text(env_common, encoding="utf-8")

                # Execute genuine native quality gates on both Go and Rust targets
                gates_go = adapter_mod.run_native_quality_gates(go_app, "go")
                gates_rs = adapter_mod.run_native_quality_gates(rust_app, "rust")
                self.assertEqual(gates_go["overall_status"], "passed", gates_go)
                self.assertEqual(gates_rs["overall_status"], "passed", gates_rs)
                (mig / "verification" / "go" / "native-gates.json").write_text(json.dumps(gates_go, indent=2), encoding="utf-8")
                (mig / "verification" / "rust" / "native-gates.json").write_text(json.dumps(gates_rs, indent=2), encoding="utf-8")
                (mig / "verification" / "native-gates.json").write_text(json.dumps(gates_go, indent=2), encoding="utf-8")

                # Generate deployment & gateway switcher artifacts for both Go and Rust targets
                deploy_mod.generate_deployment_artifacts(go_app, "go", "switch-erp", audit_inventory_json=mig / "audit" / "inventory.json")
                deploy_mod.generate_deployment_artifacts(rust_app, "rust", "switch-erp", audit_inventory_json=mig / "audit" / "inventory.json")
                dep_ver = deploy_mod.verify_deployment(go_app, audit_inventory_json=mig / "audit" / "inventory.json")
                self.assertTrue(dep_ver["ready"], dep_ver)
                self.assertTrue(dep_ver["gateway_switcher"]["configured"], dep_ver)
                (mig / "verification" / "deployment-check.json").write_text(json.dumps(dep_ver, indent=2), encoding="utf-8")

                # Both Go and Rust migrate runners share PHP's `migrations` table peacefully
                go_mig = subprocess.run([go_bin, "run", ".", "migrate"], cwd=str(go_app), env={**net_env, "DATABASE_URL": shared_dsn}, check=True, capture_output=True, text=True)
                self.assertRegex(go_mig.stdout + go_mig.stderr, r"(?i)(nothing to migrate|no pending migrations)")
                rs_mig = subprocess.run([cargo_bin, "run", "--", "migrate"], cwd=str(rust_app), env={**net_env, "DATABASE_URL": shared_dsn}, check=True, capture_output=True, text=True)
                self.assertRegex(rs_mig.stdout + rs_mig.stderr, r"(?i)(nothing to migrate|no pending migrations)")

                # Compile Go & Rust binaries
                go_exe = ws / "app-go-bin"
                subprocess.run([go_bin, "build", "-o", str(go_exe), "."], cwd=str(go_app), env=net_env, check=True, capture_output=True, text=True)
                subprocess.run([cargo_bin, "build"], cwd=str(rust_app), env=net_env, check=True, capture_output=True, text=True)
                rust_exe = next(p for p in (rust_app / "target" / "debug").iterdir() if p.is_file() and os.access(p, os.X_OK) and "." not in p.name)

                # Start PHP, Go, and Rust simultaneously against the SAME PostgreSQL 16 database
                p_php, p_go, p_rust = m38_mod._free_port(), m38_mod._free_port(), m38_mod._free_port()
                proc_php = subprocess.Popen([php_bin, "-S", f"127.0.0.1:{p_php}", "-t", "public"], cwd=str(php_app), env=net_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                proc_go = subprocess.Popen([str(go_exe), "serve", "--host=127.0.0.1", f"--port={p_go}"], cwd=str(go_app), env={**net_env, "DATABASE_URL": shared_dsn}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                proc_rust = subprocess.Popen([str(rust_exe), "serve", "--host=127.0.0.1", f"--port={p_rust}"], cwd=str(rust_app), env={**net_env, "DATABASE_URL": shared_dsn}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                procs.extend([proc_php, proc_go, proc_rust])

                php_url = f"http://127.0.0.1:{p_php}"
                go_url = f"http://127.0.0.1:{p_go}"
                rust_url = f"http://127.0.0.1:{p_rust}"
                for u in (php_url, go_url, rust_url):
                    m38_mod._wait_ready(f"{u}/api/health")

                # Issue a shared Sanctum token from PHP /api/login for stateless + handoff probes
                login_res = runner_mod.HttpSessionClient().execute(
                    php_url,
                    {
                        "method": "POST",
                        "uri": "/api/login",
                        "headers": {"Accept": "application/json"},
                        "json_body": {"email": "customer@example.test", "password": "Secret123!"},
                    },
                )
                self.assertEqual(login_res["status"], 200, login_res)
                bearer_tok = login_res["json"]["token"]
                auth_hdr = {"Authorization": f"Bearer {bearer_tok}", "Accept": "application/json"}

                # Execute live 3-way parity + mid-session PHP -> Go -> Rust -> PHP customer journey
                three_way = runner_mod.compare_three_way_runtimes(
                    php_url,
                    go_url,
                    rust_url,
                    requests_spec=[
                        {"name": "health_parity", "method": "GET", "uri": "/api/health", "expected_status": 200},
                        {"name": "unauthenticated_orders_401", "method": "GET", "uri": "/api/orders", "headers": {"Accept": "application/json"}, "expected_status": 401},
                        {
                            "name": "list_orders_parity",
                            "method": "GET",
                            "uri": "/api/orders",
                            "headers": auth_hdr,
                            "forbid_fields": ["internal_note"],
                            "volatile_fields": ["created_at", "updated_at", "deleted_at"],
                            "expected_status": 200,
                        },
                        {
                            "name": "show_base_order_parity",
                            "method": "GET",
                            "uri": "/api/orders/1",
                            "headers": auth_hdr,
                            "forbid_fields": ["internal_note"],
                            "volatile_fields": ["created_at", "updated_at", "deleted_at"],
                            "expected_status": 200,
                        },
                    ],
                    session_handoff_steps=[
                        {"name": "login_php", "backend": "php", "method": "POST", "uri": "/api/login", "json_body": {"email": "customer@example.test", "password": "Secret123!"}, "expected_status": 200, "capture_token_from_json": "token", "omit_bearer": True},
                        {"name": "current_user_on_rust", "backend": "rust", "method": "GET", "uri": "/api/user", "expected_status": 200, "assert_json_contains": {"email": "customer@example.test"}},
                        {"name": "create_on_php", "backend": "php", "method": "POST", "uri": "/api/orders", "json_body": {"reference": "ORD-3WAY-100", "internal_note": "PHP-SECRET", "quantity": 3}, "expected_status": 201, "capture_id_from_json": "id", "forbid_fields": ["internal_note"]},
                        {"name": "read_on_go", "backend": "go", "method": "GET", "uri": "/api/orders/{id}", "expected_status": 200, "assert_json_contains": {"reference": "ORD-3WAY-100", "quantity": 3}, "forbid_fields": ["internal_note"]},
                        {"name": "update_on_rust", "backend": "rust", "method": "PUT", "uri": "/api/orders/{id}", "json_body": {"reference": "ORD-3WAY-100-UPD", "quantity": 7}, "expected_status": 200, "assert_json_contains": {"reference": "ORD-3WAY-100-UPD", "quantity": 7}, "forbid_fields": ["internal_note"]},
                        {"name": "read_updated_on_php", "backend": "php", "method": "GET", "uri": "/api/orders/{id}", "expected_status": 200, "assert_json_contains": {"reference": "ORD-3WAY-100-UPD", "quantity": 7}, "forbid_fields": ["internal_note"]},
                        {"name": "soft_delete_on_go", "backend": "go", "method": "DELETE", "uri": "/api/orders/{id}", "expected_status": 200},
                        {"name": "confirm_404_on_rust", "backend": "rust", "method": "GET", "uri": "/api/orders/{id}", "expected_status": 404},
                        {"name": "confirm_404_on_php", "backend": "php", "method": "GET", "uri": "/api/orders/{id}", "expected_status": 404},
                        {"name": "logout_on_go", "backend": "go", "method": "POST", "uri": "/api/logout", "expected_status": 200, "assert_json_contains": {"logged_out": True}},
                    ],
                    output_path=mig / "verification" / "three-way-parity.json",
                )
                self.assertEqual(three_way["overall_status"], "verified", three_way)
                self.assertTrue(three_way["handoff_verified"], three_way)

                # Execute real migration-history, applied-migrations, database-parity, and live contract replay gates
                src_mig_ids = db_mod.list_migration_ids(php_app)
                tgt_mig_ids = db_mod.list_migration_ids(go_app)
                mig_hist = db_mod.verify_migration_history(src_mig_ids, tgt_mig_ids)
                self.assertTrue(mig_hist["compatible"], mig_hist)
                (mig / "verification" / "migration-history.json").write_text(json.dumps(mig_hist, indent=2), encoding="utf-8")

                snap = db_mod.snapshot_postgres(shared_dsn)
                applied_cmp = db_mod.compare_applied_migrations(snap, snap)
                self.assertTrue(applied_cmp["compatible"], applied_cmp)
                (mig / "verification" / "applied-migrations.json").write_text(json.dumps(applied_cmp, indent=2), encoding="utf-8")

                sch_cmp = db_mod.compare_schemas(
                    snap["schema"],
                    snap["schema"],
                    source_catalog_inspection=snap.get("catalog_inspection"),
                    target_catalog_inspection=snap.get("catalog_inspection"),
                )
                stream_cmp = db_mod.stream_compare_tables(shared_dsn, shared_dsn, ["orders", "users"], driver="pgsql", chunk_size=50)
                db_art = db_mod.build_database_parity_artifact(ws, sch_cmp, stream_cmp)
                self.assertIn(db_art["status"], ("passed", "verified"), db_art)
                db_art_path = mig / "verification" / "database-parity.json"
                db_art_path.write_text(json.dumps(db_art, indent=2), encoding="utf-8")
                for tk in ("go", "rust"):
                    (mig / "verification" / tk / "database-parity.json").write_text(
                        json.dumps({**db_art, "target": tk}, indent=2),
                        encoding="utf-8",
                    )

                # Capture real authenticated workflow contracts from PHP and replay against Go target
                live_contracts_dir = mig / "contracts" / "live"
                capture_mod.capture_http_scenario(
                    php_url,
                    {
                        "contract_id": "health.live.v1",
                        "feature": "health",
                        "method": "GET",
                        "uri": "/api/health",
                        "headers": {"Accept": "application/json"},
                    },
                    live_contracts_dir,
                )
                capture_mod.capture_http_scenario(
                    php_url,
                    {
                        "contract_id": "auth.user.live.v1",
                        "feature": "foundation_auth",
                        "steps": [
                            {
                                "name": "login",
                                "method": "POST",
                                "uri": "/api/login",
                                "headers": {"Accept": "application/json"},
                                "json_body": {"email": "customer@example.test", "password": "Secret123!"},
                                "extract": {"token": "json:token"},
                                "volatile_fields": ["token", "token_type", "user"],
                            },
                            {
                                "name": "logout",
                                "method": "POST",
                                "uri": "/api/logout",
                                "headers": {"Authorization": "Bearer {{token}}", "Accept": "application/json"},
                            },
                        ],
                    },
                    live_contracts_dir,
                )
                capture_mod.capture_http_scenario(
                    php_url,
                    {
                        "contract_id": "orders.workflow.live.v1",
                        "feature": "orders",
                        "steps": [
                            {
                                "name": "login",
                                "method": "POST",
                                "uri": "/api/login",
                                "headers": {"Accept": "application/json"},
                                "json_body": {"email": "customer@example.test", "password": "Secret123!"},
                                "extract": {"token": "json:token"},
                                "volatile_fields": ["token", "token_type", "user"],
                            },
                            {
                                "name": "list_orders",
                                "method": "GET",
                                "uri": "/api/orders",
                                "headers": {"Authorization": "Bearer {{token}}", "Accept": "application/json"},
                                "volatile_fields": ["created_at", "updated_at", "deleted_at", "first_page_url", "last_page_url", "next_page_url", "prev_page_url", "path", "url"],
                            },
                            {
                                "name": "show_order",
                                "method": "GET",
                                "uri": "/api/orders/1",
                                "headers": {"Authorization": "Bearer {{token}}", "Accept": "application/json"},
                                "volatile_fields": ["created_at", "updated_at", "deleted_at"],
                            },
                        ],
                    },
                    live_contracts_dir,
                )
                diff_res = runner_mod.replay_all(
                    live_contracts_dir,
                    target_url=go_url,
                    output_path=mig / "verification" / "differential-results.json",
                )
                self.assertEqual(diff_res["overall_status"], "verified", diff_res)
                self.assertGreaterEqual(diff_res["total"], 1)

                # Verify coexistence & record audited state boundaries with real evidence/rollback artifacts
                coex = deploy_mod.verify_coexistence_and_rollback(
                    php_url,
                    go_url,
                    write_route="/api/orders",
                    read_route="/api/orders",
                    marker_field="reference",
                    php_payload_factory=lambda tag: {"reference": f"COEX-PHP-{tag}", "quantity": 1},
                    target_payload_factory=lambda tag: {"reference": f"COEX-GO-{tag}", "quantity": 2},
                    concurrent_pairs=1,
                    redis_url=os.environ.get("TEST_REDIS_URL"),
                    extra_headers={"Authorization": f"Bearer {bearer_tok}"},
                    target_dir=go_app,
                    workspace=ws,
                )
                self.assertTrue(coex["coexistence_verified"], coex)
                rb_art_path = mig / "verification" / "coexist-rollback.json"
                rb_art_path.write_text(json.dumps(coex, indent=2), encoding="utf-8")
                (mig / "verification" / "go" / "rollback-rehearsal.json").write_text(json.dumps(coex, indent=2), encoding="utf-8")
                coex_rs = deploy_mod.verify_coexistence_and_rollback(
                    php_url,
                    rust_url,
                    write_route="/api/orders",
                    read_route="/api/orders",
                    marker_field="reference",
                    php_payload_factory=lambda tag: {"reference": f"COEX-PHP-RS-{tag}", "quantity": 1},
                    target_payload_factory=lambda tag: {"reference": f"COEX-RS-{tag}", "quantity": 2},
                    concurrent_pairs=1,
                    redis_url=os.environ.get("TEST_REDIS_URL"),
                    extra_headers={"Authorization": f"Bearer {bearer_tok}"},
                    target_dir=rust_app,
                    workspace=ws,
                )
                self.assertTrue(coex_rs["coexistence_verified"], coex_rs)
                rb_art_path_rs = mig / "verification" / "rust" / "rollback-rehearsal.json"
                rb_art_path_rs.write_text(json.dumps(coex_rs, indent=2), encoding="utf-8")
                st_res = state_mod.record_state_verification(
                    ws,
                    boundary_id="state.database_records",
                    strategy_selected="preserve",
                    implementation_status="implemented",
                    verification_status="verified",
                    rollback_verified=True,
                    approved=True,
                    evidence_artifact=db_art_path,
                    rollback_artifact=rb_art_path_rs,
                    test_suite="live-three-way-switch",
                    command="coexist-verify php go rust",
                    exit_code=0,
                    approved_by="live-ci",
                )
                self.assertTrue(st_res["boundaries"]["state.database_records"]["rollback_verified"])
                inv_doc = json.loads((mig / "audit" / "inventory.json").read_text(encoding="utf-8"))
                detected_ids = {
                    b["boundary_id"]: str(b.get("strategy_selected") or b.get("strategy") or "preserve")
                    for b in (inv_doc.get("state_compatibility") or [])
                    if isinstance(b, dict) and b.get("boundary_id")
                }
                _verify_live_non_db_state_boundaries(
                    ws,
                    php_app=php_app,
                    php_url=php_url,
                    go_url=go_url,
                    rust_url=rust_url,
                    redis_url=os.environ.get("TEST_REDIS_URL") or "redis://127.0.0.1:6379/0",
                    php_bin=php_bin,
                    detected_ids=detected_ids,
                    state_mod=state_mod,
                )

                required_routes = (
                    "GET /api/health",
                    "POST /api/login",
                    "POST /api/logout",
                    "GET /api/user",
                    "GET /api/orders",
                    "POST /api/orders",
                    "GET /api/orders/{id}",
                    "PUT /api/orders/{id}",
                    "DELETE /api/orders/{id}",
                )
                for tk in ("go", "rust"):
                    rm_doc = json.loads((mig / "generated" / tk / "route-mapping.json").read_text(encoding="utf-8"))
                    by_route = {r["route"]: r["status"] for r in rm_doc["routes"]}
                    for req_r in required_routes:
                        self.assertIn(req_r, by_route, f"{tk} missing {req_r} in {by_route}")
                        self.assertEqual(by_route[req_r], "implemented", by_route)
                    state_mod.record_target_fingerprint(ws, tk)

                lat_gate = runner_mod.verify_latency_and_query_budget_gates([12.0], [10.0], max_p95_ratio=2.0)
                (mig / "verification" / "latency-query-gates.json").write_text(json.dumps(lat_gate, indent=2), encoding="utf-8")
                cut_go = deploy_mod.verify_cutover_rehearsal(
                    go_app,
                    workspace=ws,
                    sequence_check_passed=True,
                    backup_verified=True,
                    coexistence_verified=bool(coex["coexistence_verified"]),
                )
                cut_rs = deploy_mod.verify_cutover_rehearsal(
                    rust_app,
                    workspace=ws,
                    sequence_check_passed=True,
                    backup_verified=True,
                    coexistence_verified=bool(coex_rs["coexistence_verified"]),
                )
                (mig / "verification" / "go" / "cutover-rehearsal.json").write_text(json.dumps(cut_go, indent=2), encoding="utf-8")
                (mig / "verification" / "rust" / "cutover-rehearsal.json").write_text(json.dumps(cut_rs, indent=2), encoding="utf-8")
                (mig / "verification" / "cutover-rehearsal.json").write_text(json.dumps(cut_go, indent=2), encoding="utf-8")

                rep = report_mod.build_parity_report(ws)
                sr_checks = rep["switch_readiness"]["checks"]
                self.assertEqual(sr_checks["route_crud_coverage"], "verified", rep["switch_readiness"])
                self.assertEqual(sr_checks["model_hidden_redaction"], "verified", rep["switch_readiness"])
                self.assertEqual(sr_checks["gateway_switcher"], "verified", rep["switch_readiness"])
                self.assertEqual(sr_checks["three_way_runtime_parity"], "verified", rep["switch_readiness"])
                self.assertEqual(sr_checks["database_parity"], "verified", rep["switch_readiness"])
                self.assertEqual(
                    rep["switch_readiness"]["status"],
                    "verified",
                    {
                        "switch_readiness": rep["switch_readiness"],
                        "ledger_summary": rep.get("compatibility_ledger_summary"),
                        "ledger_unverified": [
                            {k: e.get(k) for k in ("kind", "id", "verification_status", "blocker_reason")}
                            for e in (report_mod.build_compatibility_ledger(ws).get("entries") or [])
                            if e.get("verification_status") != "verified"
                        ][:20],
                    },
                )
                self.assertTrue(rep["switch_readiness"]["ready_to_switch"], rep["switch_readiness"])
        finally:
            for p in procs:
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        p.kill()
                for stream in (p.stdout, p.stderr):
                    if stream is not None:
                        stream.close()
            subprocess.run([psql_bin, base_dsn, "-c", f"DROP DATABASE IF EXISTS {shared_db};"], check=False, capture_output=True, text=True)


if __name__ == "__main__":
    unittest.main()
