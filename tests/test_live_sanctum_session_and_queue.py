"""M39 & M31: Real Sanctum persistence/revocation, DB-backed PHP session handoff, and serialize() queue drain E2E."""

from __future__ import annotations

import base64
import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import socketserver
import socket
import subprocess
import sys
import tempfile
import threading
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


m38_mod = _load("live_pg_helpers", "tests/helpers/live_postgres.py")
runner_mod = _load("m39_runner", "engine/differential-runner/runner.py")
scaffold_mod = _load("m39_scaffold", "engine/target-adapters/scaffold_target.py")
db_mod = _load("m39_db", "engine/database-comparator/compare_database.py")
deploy_mod = _load("m56_deploy", "engine/deployment-generator/generator.py")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_ready(url: str, timeout: float = 20.0, proc: subprocess.Popen | None = None) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            out = proc.stdout.read().decode("utf-8", errors="replace") if proc.stdout else ""
            err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            raise RuntimeError(f"Server exited early (rc={proc.returncode}) for {url}:\nSTDOUT:\n{out}\nSTDERR:\n{err}")
        try:
            with opener.open(url, timeout=1.0) as resp:
                if resp.status < 500:
                    return
        except urllib.error.HTTPError as err:
            if err.code < 500:
                return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"Service did not become ready at {url}")



class TestLiveSanctumSessionAndQueueE2E(unittest.TestCase):
    def test_live_sanctum_db_session_and_serialized_queue_drain_postgres(self) -> None:
        base_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_POSTGRES_DSN to run live M39 Sanctum/session/queue E2E test.")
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
            self.skipTest("Requires PHP `pdo_pgsql` extension.")

        pg_db = "lm_m39_pg"
        pg_dsn = m38_mod._replace_db_in_dsn(base_dsn, pg_db)
        subprocess.run([psql_bin, base_dsn, "-c", f"DROP DATABASE IF EXISTS {pg_db};"], check=True, capture_output=True, text=True)
        subprocess.run([psql_bin, base_dsn, "-c", f"CREATE DATABASE {pg_db};"], check=True, capture_output=True, text=True)

        procs: list[subprocess.Popen[str]] = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                php_app = ws / "auth-php"
                go_app = ws / "auth-go"
                rust_app = ws / "auth-rust"
                net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}

                create_php = subprocess.run(
                    [composer_bin, "create-project", "--no-interaction", "-q", "laravel/laravel", str(php_app)],
                    env=net_env,
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
                self.assertEqual(create_php.returncode, 0, f"composer create-project failed: {create_php.stderr}")
                m38_mod._configure_php_orders_app(php_app, pg_dsn)

                # Configure database sessions & database queues cleanly + add personal_access_tokens & processed_invoices tables
                env_txt = (php_app / ".env").read_text(encoding="utf-8")
                env_txt = env_txt.replace("SESSION_DRIVER=array", "SESSION_DRIVER=database").replace("QUEUE_CONNECTION=sync", "QUEUE_CONNECTION=database")
                (php_app / ".env").write_text(env_txt, encoding="utf-8")

                (php_app / "database" / "migrations" / "2026_12_05_000010_create_sanctum_and_invoices_tables.php").write_text(
                    "<?php\n\n"
                    "use Illuminate\\Database\\Migrations\\Migration;\n"
                    "use Illuminate\\Database\\Schema\\Blueprint;\n"
                    "use Illuminate\\Support\\Facades\\Schema;\n\n"
                    "return new class extends Migration {\n"
                    "    public function up(): void\n"
                    "    {\n"
                    "        Schema::create('personal_access_tokens', function (Blueprint $table) {\n"
                    "            $table->id();\n"
                    "            $table->morphs('tokenable');\n"
                    "            $table->text('name');\n"
                    "            $table->string('token', 64)->unique();\n"
                    "            $table->text('abilities')->nullable();\n"
                    "            $table->timestamp('last_used_at')->nullable();\n"
                    "            $table->timestamp('expires_at')->nullable();\n"
                    "            $table->timestamps();\n"
                    "        });\n"
                    "        Schema::create('processed_invoices', function (Blueprint $table) {\n"
                    "            $table->id();\n"
                    "            $table->string('code', 64)->unique();\n"
                    "            $table->timestamps();\n"
                    "        });\n"
                    "    }\n"
                    "};\n",
                    encoding="utf-8",
                )

                # Real ShouldQueue PHP Job serializing an instance cleanly into Postgres `jobs`
                (php_app / "app" / "Jobs").mkdir(parents=True, exist_ok=True)
                (php_app / "app" / "Jobs" / "ProcessInvoiceJob.php").write_text(
                    "<?php\n\n"
                    "namespace App\\Jobs;\n\n"
                    "use Illuminate\\Contracts\\Queue\\ShouldQueue;\n"
                    "use Illuminate\\Foundation\\Queue\\Queueable;\n"
                    "use Illuminate\\Support\\Facades\\DB;\n\n"
                    "class ProcessInvoiceJob implements ShouldQueue\n"
                    "{\n"
                    "    use Queueable;\n"
                    "    public string $invoiceCode;\n"
                    "    public function __construct(string $invoiceCode)\n"
                    "    {\n"
                    "        $this->invoiceCode = $invoiceCode;\n"
                    "    }\n"
                    "    public function handle(): void\n"
                    "    {\n"
                    "        DB::table('processed_invoices')->insert(['code' => $this->invoiceCode, 'created_at' => now(), 'updated_at' => now()]);\n"
                    "    }\n"
                    "}\n",
                    encoding="utf-8",
                )

                mig_php = subprocess.run([php_bin, "artisan", "migrate", "--force"], cwd=str(php_app), env=net_env, capture_output=True, text=True, check=False)
                self.assertEqual(mig_php.returncode, 0, f"PHP migrate failed: {mig_php.stdout}\n{mig_php.stderr}")

                # 1. Mint real Sanctum-compatible DB token + real DB session + dispatch serialized ShouldQueue PHP job via bootstrapped Laravel kernel
                seed_php = r"""
require __DIR__ . '/vendor/autoload.php';
$app = require __DIR__ . '/bootstrap/app.php';
$kernel = $app->make(Illuminate\Contracts\Console\Kernel::class);
$kernel->bootstrap();

$uid = Illuminate\Support\Facades\DB::table('users')->insertGetId([
    'name' => 'M39 Tester',
    'email' => 'm39@example.test',
    'password' => Illuminate\Support\Facades\Hash::make('SecretM39#1'),
    'created_at' => now(),
    'updated_at' => now(),
]);

$plainSecret = 'm39_live_sanctum_secret_abc123';
$tokenId = Illuminate\Support\Facades\DB::table('personal_access_tokens')->insertGetId([
    'tokenable_type' => 'App\\Models\\User',
    'tokenable_id' => $uid,
    'name' => 'api',
    'token' => hash('sha256', $plainSecret),
    'abilities' => json_encode(['*']),
    'created_at' => now(),
    'updated_at' => now(),
]);

$sessPayload = base64_encode(serialize([
    '_token' => 'csrf_m39_abc',
    'login_web_59ba36addc2b2f9401580f014c7f58ea4e30989d' => $uid,
    'tenant' => 'acme-m39',
]));
Illuminate\Support\Facades\DB::table('sessions')->insert([
    'id' => 'sess_m39_001',
    'user_id' => $uid,
    'ip_address' => '127.0.0.1',
    'user_agent' => 'M39Probe',
    'payload' => $sessPayload,
    'last_activity' => time(),
]);

dispatch(new App\Jobs\ProcessInvoiceJob('INV-M39-100'));

echo json_encode([
    'user_id' => $uid,
    'token_id' => $tokenId,
    'plain_token' => $tokenId . '|' . $plainSecret,
]);
"""
                seed_proc = subprocess.run([php_bin, "-r", seed_php], cwd=str(php_app), env=net_env, capture_output=True, text=True, check=True)
                seeded = json.loads(seed_proc.stdout)

                # Inspect real DB `sessions.payload` and real DB `jobs.payload` from Python!
                snap_before_drain = db_mod.snapshot_postgres(pg_dsn)
                sess_row = snap_before_drain["data"]["sessions"][0]
                sess_info = runner_mod.inspect_laravel_session_row(sess_row["payload"])
                self.assertTrue(sess_info["bridgeable"], sess_info)
                self.assertEqual(sess_info["authenticated_user_id"], seeded["user_id"])
                self.assertEqual(sess_info["data"]["tenant"], "acme-m39")

                job_rows = snap_before_drain["data"]["jobs"]
                self.assertEqual(len(job_rows), 1)
                job_info = runner_mod.inspect_laravel_queue_job_payload(job_rows[0]["payload"])
                self.assertEqual(job_info["display_name"], "App\\Jobs\\ProcessInvoiceJob")
                self.assertTrue(job_info["requires_php_worker_drain"], job_info)

                # Drain serialized PHP job via real `php artisan queue:work --once --tries=1`
                q_drain = subprocess.run(
                    [php_bin, "artisan", "queue:work", "--once", "--tries=1"],
                    cwd=str(php_app),
                    env=net_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(q_drain.returncode, 0, f"queue:work failed: {q_drain.stdout}\n{q_drain.stderr}")
                snap_after_drain = db_mod.snapshot_postgres(pg_dsn)
                self.assertEqual(len(snap_after_drain["data"]["jobs"]), 0)
                self.assertEqual([r["code"] for r in snap_after_drain["data"]["processed_invoices"]], ["INV-M39-100"])

                # 2. Scaffold Go & Rust apps with generated Sanctum middleware wired on `/api/me` against Postgres
                subprocess.run([laravel_bin, "new", str(go_app.name), "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True, text=True)
                subprocess.run([laravel_bin, "new", str(rust_app.name), "--rust"], cwd=str(ws), env=net_env, check=True, capture_output=True, text=True)

                scaffold_mod.generate_sanctum_middleware(go_app, "go")
                scaffold_mod.generate_sanctum_middleware(rust_app, "rust")

                # Register GET /api/me protected by generated Sanctum middleware in Go and Rust
                (go_app / "routes" / "api.go").write_text(
                    'package routes\n\nimport (\n\tlaravel "go.laravel.com"\n\t"go.laravel.com/config"\n\t"go.laravel.com/routing"\n\t"go.laravel.com/web"\n\n\t"app/middleware"\n)\n\n'
                    'func API(route *routing.Router, cfg *config.Config) {\n'
                    '\troute.Get("/version", func(*web.Request) *web.Response { return web.JSON(map[string]string{"laravel": laravel.Version}) })\n'
                    '\troute.Middleware(middleware.RequireSanctumBearer()).Get("/me", func(r *web.Request) *web.Response {\n'
                    '\t\treturn web.JSON(map[string]any{"authenticated": true})\n'
                    '\t})\n'
                    '}\n',
                    encoding="utf-8",
                )
                (go_app / ".env").write_text(
                    f"APP_NAME=AuthGo\nAPP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\nDATABASE_URL={pg_dsn}\n",
                    encoding="utf-8",
                )

                (rust_app / "src" / "http" / "mod.rs").write_text("pub mod handlers;\npub mod middleware;\n", encoding="utf-8")
                (rust_app / "src" / "routes" / "api.rs").write_text(
                    "use laravel::prelude::*;\nuse serde_json::json;\nuse crate::http::middleware::sanctum::require_sanctum_bearer;\n\n"
                    "pub fn routes(route: &mut Router) {\n"
                    '    route.get("/version", async || Json(json!({ "laravel": laravel::VERSION })));\n'
                    "    route.middleware(require_sanctum_bearer).group(|route| {\n"
                    '        route.get("/me", async || Json(json!({ "authenticated": true })));\n'
                    "    });\n"
                    "    route.fallback(async || laravel::abort(404));\n"
                    "}\n",
                    encoding="utf-8",
                )
                (rust_app / ".env").write_text(
                    f"APP_NAME=AuthRust\nAPP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\nDATABASE_URL={pg_dsn}\n",
                    encoding="utf-8",
                )

                go_bin_exe = ws / "auth-go-bin"
                subprocess.run([go_bin, "build", "-o", str(go_bin_exe), "."], cwd=str(go_app), env=net_env, check=True, capture_output=True, text=True)
                subprocess.run([cargo_bin, "build"], cwd=str(rust_app), env=net_env, check=True, capture_output=True, text=True)
                rust_bin_exe = next(
                    p for p in (rust_app / "target" / "debug").iterdir() if p.is_file() and os.access(p, os.X_OK) and "." not in p.name
                )

                p_go, p_rust = m38_mod._free_port(), m38_mod._free_port()
                proc_go = subprocess.Popen([str(go_bin_exe), "serve", "--host=127.0.0.1", f"--port={p_go}"], cwd=str(go_app), env={**net_env, "DATABASE_URL": pg_dsn}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                proc_rust = subprocess.Popen([str(rust_bin_exe), "serve", "--host=127.0.0.1", f"--port={p_rust}"], cwd=str(rust_app), env={**net_env, "DATABASE_URL": pg_dsn}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                procs.extend([proc_go, proc_rust])

                go_url = f"http://127.0.0.1:{p_go}"
                rust_url = f"http://127.0.0.1:{p_rust}"
                m38_mod._wait_ready(f"{go_url}/api/version")
                m38_mod._wait_ready(f"{rust_url}/api/version")

                # Test Go with PHP-issued Sanctum token first (200 valid -> 401 bad), keep valid until after Rust valid check, then revoke in DB & verify 401 on BOTH!
                client = runner_mod.HttpSessionClient()
                for tgt_u in (go_url, rust_url):
                    r_ok = client.execute(tgt_u, {"method": "GET", "uri": "/api/me", "headers": {"Authorization": f"Bearer {seeded['plain_token']}", "Accept": "application/json"}})
                    r_bad = client.execute(tgt_u, {"method": "GET", "uri": "/api/me", "headers": {"Authorization": "Bearer 9999|wrong", "Accept": "application/json"}})
                    self.assertEqual(r_ok["status"], 200, f"{tgt_u} valid Sanctum failed: {r_ok}")
                    self.assertEqual(r_bad["status"], 401, f"{tgt_u} bogus Sanctum failed: {r_bad}")

                # Mint 2nd token specifically to run runner.verify_sanctum_token_lifecycle() end-to-end on Rust + verify revocation on Go
                tok2 = "2|m39_rust_revoke_secret_xyz"
                subprocess.run(
                    [psql_bin, pg_dsn, "-v", "ON_ERROR_STOP=1", "-c", f"INSERT INTO personal_access_tokens (id, tokenable_type, tokenable_id, name, token) VALUES (2, 'App\\\\Models\\\\User', {seeded['user_id']}, 'api2', '{hashlib.sha256(b'm39_rust_revoke_secret_xyz').hexdigest()}');"],
                    check=True,
                    capture_output=True,
                    text=True,
                )

                def _revoke_in_pg(tid: int) -> None:
                    subprocess.run([psql_bin, pg_dsn, "-v", "ON_ERROR_STOP=1", "-c", f"DELETE FROM personal_access_tokens WHERE id = {tid};"], check=True, capture_output=True, text=True)

                life_go = runner_mod.verify_sanctum_token_lifecycle(go_url, "/api/me", seeded["plain_token"], lambda: _revoke_in_pg(seeded["token_id"]))
                self.assertTrue(life_go["passed"], life_go)
                life_rust = runner_mod.verify_sanctum_token_lifecycle(rust_url, "/api/me", tok2, lambda: _revoke_in_pg(2))
                self.assertTrue(life_rust["passed"], life_rust)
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
            subprocess.run([psql_bin, base_dsn, "-c", f"DROP DATABASE IF EXISTS {pg_db};"], check=False, capture_output=True, text=True)



    def test_live_sanctum_abilities_session_queue_and_full_rollback(self) -> None:
        pg_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        redis_url = os.environ.get("TEST_REDIS_URL", "").strip()
        if not pg_dsn or not redis_url:
            self.skipTest("Set TEST_POSTGRES_DSN and TEST_REDIS_URL to run live M56/M57 verification.")
        for tool in ("php", "composer", "go", "psql"):
            if not shutil.which(tool):
                self.skipTest(f"Missing required toolchain: {tool}")
        psql_bin = shutil.which("psql")
        assert psql_bin is not None

        net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "shop-php"
            subprocess.run(
                ["composer", "create-project", "laravel/laravel", "shop-php", "--no-interaction", "--prefer-dist", "-q"],
                cwd=str(ws),
                env=net_env,
                check=True,
                capture_output=True,
                text=True,
            )

            parsed = urllib.parse.urlparse(pg_dsn)
            db_host = parsed.hostname or "127.0.0.1"
            db_port = parsed.port or 5432
            db_user = parsed.username or "laravel"
            db_pass = parsed.password or "secret"
            schema_name = "m56_m57_db"
            subprocess.run([psql_bin, pg_dsn, "-v", "ON_ERROR_STOP=1", "-c", f'DROP DATABASE IF EXISTS "{schema_name}";'], check=True, capture_output=True)
            subprocess.run([psql_bin, pg_dsn, "-v", "ON_ERROR_STOP=1", "-c", f'CREATE DATABASE "{schema_name}";'], check=True, capture_output=True)
            app_dsn = f"postgresql://{db_user}:{db_pass}@{db_host}:{db_port}/{schema_name}"

            env_txt = (
                "APP_NAME=M56M57\nAPP_ENV=local\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
                f"APP_DEBUG=true\nDB_CONNECTION=pgsql\nDB_HOST={db_host}\nDB_PORT={db_port}\n"
                f"DB_DATABASE={schema_name}\nDB_USERNAME={db_user}\nDB_PASSWORD={db_pass}\n"
                "SESSION_DRIVER=database\nQUEUE_CONNECTION=database\nCACHE_STORE=array\n"
            )
            (php_app / ".env").write_text(env_txt, encoding="utf-8")

            (php_app / "database" / "migrations" / "2026_12_06_000001_create_orders_and_sanctum.php").write_text(
                "<?php\n"
                "use Illuminate\\Database\\Migrations\\Migration;\n"
                "use Illuminate\\Database\\Schema\\Blueprint;\n"
                "use Illuminate\\Support\\Facades\\Schema;\n\n"
                "return new class extends Migration {\n"
                "    public function up(): void\n"
                "    {\n"
                "        Schema::create('orders', function (Blueprint $t) {\n"
                "            $t->id();\n"
                "            $t->string('sku')->unique();\n"
                "            $t->string('status')->default('pending');\n"
                "            $t->timestamps();\n"
                "        });\n"
                "        Schema::create('personal_access_tokens', function (Blueprint $t) {\n"
                "            $t->id();\n"
                "            $t->string('tokenable_type');\n"
                "            $t->unsignedBigInteger('tokenable_id');\n"
                "            $t->string('name');\n"
                "            $t->string('token', 64)->unique();\n"
                "            $t->text('abilities')->nullable();\n"
                "            $t->timestamp('last_used_at')->nullable();\n"
                "            $t->timestamp('expires_at')->nullable();\n"
                "            $t->timestamps();\n"
                "        });\n"
                "        Schema::create('outbox_events', function (Blueprint $t) {\n"
                "            $t->id();\n"
                "            $t->string('event_type');\n"
                "            $t->text('payload');\n"
                "            $t->boolean('processed')->default(false);\n"
                "            $t->timestamps();\n"
                "        });\n"
                "    }\n"
                "};\n",
                encoding="utf-8",
            )

            # Delayed & failing job test script
            (php_app / "app" / "Jobs").mkdir(parents=True, exist_ok=True)
            (php_app / "app" / "Jobs" / "FailingOutboxJob.php").write_text(
                "<?php\nnamespace App\\Jobs;\n"
                "use Illuminate\\Contracts\\Queue\\ShouldQueue;\n"
                "use Illuminate\\Foundation\\Queue\\Queueable;\n"
                "class FailingOutboxJob implements ShouldQueue {\n"
                "    use Queueable;\n"
                "    public function handle(): void { throw new \\RuntimeException('simulated job failure'); }\n"
                "}\n",
                encoding="utf-8",
            )
            (php_app / "routes" / "api.php").write_text(
                "<?php\n"
                "use Illuminate\\Http\\Request;\n"
                "use Illuminate\\Support\\Facades\\DB;\n"
                "use Illuminate\\Support\\Facades\\Route;\n\n"
                "Route::get('/up', fn () => response()->json(['ok' => true]));\n"
                "Route::get('/orders', fn () => response()->json(['orders' => DB::table('orders')->orderBy('id')->get()]));\n"
                "Route::post('/orders', function (Request $r) {\n"
                "    $id = DB::table('orders')->insertGetId([\n"
                "        'sku' => $r->input('sku'),\n"
                "        'status' => $r->input('status', 'php_created'),\n"
                "        'created_at' => now(), 'updated_at' => now(),\n"
                "    ]);\n"
                "    return response()->json(['id' => $id, 'sku' => $r->input('sku')], 201);\n"
                "});\n"
                "Route::get('/session-check/{sid}', function (string $sid) {\n"
                "    $row = DB::table('sessions')->where('id', $sid)->first();\n"
                "    if (!$row) return response()->json(['found' => false], 404);\n"
                "    $decoded = unserialize(base64_decode($row->payload));\n"
                "    return response()->json(['found' => true, 'data' => $decoded]);\n"
                "});\n",
                encoding="utf-8",
            )
            boot_p = php_app / "bootstrap" / "app.php"
            boot_p.write_text(
                boot_p.read_text(encoding="utf-8").replace(
                    "web: __DIR__.'/../routes/web.php',",
                    "web: __DIR__.'/../routes/web.php',\n        api: __DIR__.'/../routes/api.php',",
                ),
                encoding="utf-8",
            )

            subprocess.run(["php", "artisan", "migrate", "--force"], cwd=str(php_app), env=net_env, check=True, capture_output=True)

            # Create user + Sanctum tokens with abilities (read-only, write, expired) via PHP
            uid_out = subprocess.run(
                [
                    "php",
                    "-r",
                    "require 'vendor/autoload.php'; $app = require 'bootstrap/app.php'; "
                    "$app->make(Illuminate\\Contracts\\Console\\Kernel::class)->bootstrap(); "
                    "$uid = Illuminate\\Support\\Facades\\DB::table('users')->insertGetId(["
                    "  'name'=>'Sanctum User','email'=>'s@example.test','password'=>password_hash('x', PASSWORD_BCRYPT),"
                    "  'created_at'=>now(),'updated_at'=>now()]); "
                    "$t1 = Illuminate\\Support\\Facades\\DB::table('personal_access_tokens')->insertGetId(["
                    "  'tokenable_type'=>'App\\\\Models\\\\User','tokenable_id'=>$uid,'name'=>'read',"
                    "  'token'=>hash('sha256','read_secret'),'abilities'=>json_encode(['orders:read']),"
                    "  'created_at'=>now(),'updated_at'=>now()]); "
                    "$t2 = Illuminate\\Support\\Facades\\DB::table('personal_access_tokens')->insertGetId(["
                    "  'tokenable_type'=>'App\\\\Models\\\\User','tokenable_id'=>$uid,'name'=>'write',"
                    "  'token'=>hash('sha256','write_secret'),'abilities'=>json_encode(['orders:read','orders:write']),"
                    "  'created_at'=>now(),'updated_at'=>now()]); "
                    "$t3 = Illuminate\\Support\\Facades\\DB::table('personal_access_tokens')->insertGetId(["
                    "  'tokenable_type'=>'App\\\\Models\\\\User','tokenable_id'=>$uid,'name'=>'expired',"
                    "  'token'=>hash('sha256','exp_secret'),'abilities'=>json_encode(['*']),"
                    "  'expires_at'=>now()->subMinutes(5),'created_at'=>now(),'updated_at'=>now()]); "
                    "App\\Jobs\\FailingOutboxJob::dispatch(); "
                    "echo json_encode(['uid'=>$uid,'t1'=>\"$t1|read_secret\",'t2'=>\"$t2|write_secret\",'t3'=>\"$t3|exp_secret\"]);",
                ],
                cwd=str(php_app),
                env=net_env,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            toks = json.loads(uid_out)

            # Drain the failing job once (`--tries=1`) -> must record into `failed_jobs`
            subprocess.run(["php", "artisan", "queue:work", "--once", "--tries=1"], cwd=str(php_app), env=net_env, check=False, capture_output=True)
            failed_cnt = int(subprocess.run([psql_bin, app_dsn, "-At", "-c", "SELECT COUNT(*) FROM failed_jobs;"], check=True, capture_output=True, text=True).stdout.strip())
            self.assertEqual(failed_cnt, 1)

            # Cross-runtime session handoff: Go/Python writes PHP-serialized session -> PHP unserialize() reads user_id & CSRF
            sid = "sess_m56_interop_01"
            sess_b64 = runner_mod.build_laravel_session_payload({"_token": "csrf_m56", "login_web_test": int(toks["uid"])})
            subprocess.run(
                [
                    psql_bin,
                    app_dsn,
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    f"INSERT INTO sessions (id, user_id, payload, last_activity) VALUES ('{sid}', {int(toks['uid'])}, '{sess_b64}', {int(time.time())});",
                ],
                check=True,
                capture_output=True,
            )

            # Build real `laravel new --go` server with generated `RequireSanctumBearer(abilities...)` middleware + shared Postgres!
            go_app = ws / "shop-go"
            subprocess.run(["laravel", "new", "shop-go", "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True)
            scaffold_mod.generate_sanctum_middleware(go_app, "go")
            go_mod = scaffold_mod._read_go_module_name(go_app)
            (go_app / "routes" / "api.go").write_text(
                "\n".join(
                    [
                        "package routes",
                        "",
                        "import (",
                        '\t"encoding/json"',
                        f'\t"{go_mod}/middleware"',
                        '\t"go.laravel.com/config"',
                        '\t"go.laravel.com/db"',
                        '\t"go.laravel.com/routing"',
                        '\t"go.laravel.com/web"',
                        ")",
                        "",
                        "type orderRow struct {",
                        '\tID     int64  `db:"id" json:"id"`',
                        '\tSKU    string `db:"sku" json:"sku"`',
                        '\tStatus string `db:"status" json:"status"`',
                        "}",
                        "",
                        "type insertedID struct {",
                        '\tID int64 `db:"id"`',
                        "}",
                        "",
                        "func API(route *routing.Router, cfg *config.Config) {",
                        '\troute.Get("/up", func(r *web.Request) *web.Response { return web.JSON(map[string]bool{"ok": true}) })',
                        '\troute.Middleware(middleware.RequireSanctumBearer("orders:read")).Get("/sanctum/read", func(r *web.Request) *web.Response {',
                        '\t\treturn web.JSON(map[string]string{"access": "read"})',
                        "\t})",
                        '\troute.Middleware(middleware.RequireSanctumBearer("orders:write")).Post("/sanctum/write", func(r *web.Request) *web.Response {',
                        '\t\treturn web.JSON(map[string]string{"access": "write"})',
                        "\t})",
                        '\troute.Get("/orders", func(r *web.Request) *web.Response {',
                        '\t\trows, err := db.Select[orderRow](r, "SELECT id, sku, status FROM orders ORDER BY id")',
                        "\t\tif err != nil { return web.Fail(err) }",
                        '\t\treturn web.JSON(map[string]any{"orders": rows})',
                        "\t})",
                        '\troute.Post("/orders", func(r *web.Request) *web.Response {',
                        "\t\tvar body struct { SKU string `json:\"sku\"` }",
                        "\t\tif err := json.NewDecoder(r.Body).Decode(&body); err != nil { return web.Fail(err) }",
                        '\t\tins, err := db.SelectOne[insertedID](r, "INSERT INTO orders (sku, status, created_at, updated_at) VALUES (?, \'go_created\', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) RETURNING id", body.SKU)',
                        "\t\tif err != nil { return web.Fail(err) }",
                        '\t\t_, _ = db.Exec(r, "INSERT INTO outbox_events (event_type, payload, processed, created_at, updated_at) VALUES (\'order.created\', ?, false, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)", body.SKU)',
                        '\t\treturn web.Created(map[string]any{"id": ins.ID, "sku": body.SKU})',
                        "\t})",
                        "}",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (go_app / ".env").write_text(
                f"APP_NAME=GoM56\nAPP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\nDATABASE_URL={app_dsn}\n",
                encoding="utf-8",
            )
            go_bin = ws / "shop-go-bin"
            bld_go = subprocess.run(["go", "build", "-o", str(go_bin), "."], cwd=str(go_app), env=net_env, capture_output=True, text=True, check=False)
            self.assertEqual(bld_go.returncode, 0, f"Go build failed:\n{bld_go.stderr}\n{bld_go.stdout}")

            p_php, p_go = _free_port(), _free_port()
            proc_php = subprocess.Popen(["php", "-S", f"127.0.0.1:{p_php}", "-t", "public"], cwd=str(php_app), env=net_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            proc_go = subprocess.Popen([str(go_bin), "serve", "--host=127.0.0.1", f"--port={p_go}"], cwd=str(go_app), env={**net_env, "DATABASE_URL": app_dsn}, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                php_url = f"http://127.0.0.1:{p_php}"
                go_url = f"http://127.0.0.1:{p_go}"
                _wait_ready(f"{php_url}/api/up", proc=proc_php)
                _wait_ready(f"{go_url}/api/up", proc=proc_go)

                # Verify PHP reads Go-written DB session!
                client = runner_mod.HttpSessionClient()
                s_res = client.execute(php_url, {"method": "GET", "uri": f"/api/session-check/{sid}"})
                self.assertEqual(s_res["status"], 200, s_res)
                s_chk = s_res["json"]
                self.assertTrue(s_chk["found"], s_chk)
                self.assertEqual(s_chk["data"]["login_web_test"], int(toks["uid"]))

                # Verify Sanctum abilities + expired token + deleted user on Go server!
                self.assertEqual(client.execute(go_url, {"method": "GET", "uri": "/api/sanctum/read", "headers": {"Authorization": f"Bearer {toks['t1']}"}})["status"], 200)
                self.assertEqual(client.execute(go_url, {"method": "POST", "uri": "/api/sanctum/write", "headers": {"Authorization": f"Bearer {toks['t1']}"}})["status"], 403)
                self.assertEqual(client.execute(go_url, {"method": "POST", "uri": "/api/sanctum/write", "headers": {"Authorization": f"Bearer {toks['t2']}"}})["status"], 200)
                self.assertEqual(client.execute(go_url, {"method": "GET", "uri": "/api/sanctum/read", "headers": {"Authorization": f"Bearer {toks['t3']}"}})["status"], 401)
                # User deletion must invalidate all user tokens immediately
                subprocess.run([psql_bin, app_dsn, "-c", f"DELETE FROM users WHERE id = {int(toks['uid'])};"], check=True, capture_output=True)
                self.assertEqual(client.execute(go_url, {"method": "GET", "uri": "/api/sanctum/read", "headers": {"Authorization": f"Bearer {toks['t2']}"}})["status"], 401)

                # M57: Full production rollback rehearsal (routing cutover -> target write + outbox -> stop Go -> restore PHP routing -> drain outbox -> PHP mutate Go row -> post-rollback PHP write)
                routing_state = {"backend": "php"}

                def _switch_routing(target_name: str) -> bool:
                    routing_state["backend"] = target_name
                    return True

                def _stop_go() -> bool:
                    proc_go.terminate()
                    proc_go.wait(timeout=5)
                    return proc_go.returncode is not None

                def _reprocess_outbox() -> bool:
                    cnt = subprocess.run(
                        [psql_bin, app_dsn, "-At", "-c", "UPDATE outbox_events SET processed = true WHERE processed = false RETURNING id;"],
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout.strip()
                    return bool(cnt)

                def _php_verify_session() -> bool:
                    chk = client.execute(php_url, {"method": "GET", "uri": f"/api/session-check/{sid}"})
                    return chk["status"] == 200 and bool((chk.get("json") or {}).get("found"))

                def _php_update_row(row_id: int | None, marker: str) -> bool:
                    # Execute real Laravel PHP Eloquent/DB update against the Go-created row!
                    res = subprocess.run(
                        [
                            "php",
                            "-r",
                            "require 'vendor/autoload.php'; $app = require 'bootstrap/app.php'; "
                            "$app->make(Illuminate\\Contracts\\Console\\Kernel::class)->bootstrap(); "
                            f"$n = Illuminate\\Support\\Facades\\DB::table('orders')->where('sku', {marker!r})->update(['status'=>'php_reconciled','updated_at'=>now()]); "
                            "echo $n;",
                        ],
                        cwd=str(php_app),
                        env=net_env,
                        capture_output=True,
                        text=True,
                        check=True,
                    ).stdout.strip()
                    return res == "1"

                def _verify_schema_compat() -> bool:
                    mig_st = subprocess.run(
                        ["php", "artisan", "migrate:status"],
                        cwd=str(php_app),
                        env=net_env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    cols = subprocess.run(
                        [
                            psql_bin,
                            app_dsn,
                            "-At",
                            "-c",
                            "SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_name IN ('orders','sessions','personal_access_tokens','outbox_events') ORDER BY table_name;",
                        ],
                        capture_output=True,
                        text=True,
                        check=True,
                    ).stdout.splitlines()
                    return mig_st.returncode == 0 and cols == ["orders", "outbox_events", "personal_access_tokens", "sessions"]

                rb = deploy_mod.rehearse_full_production_rollback(
                    php_url=php_url,
                    target_url=go_url,
                    read_route="/api/orders",
                    write_route="/api/orders",
                    target_write_payload={"sku": "M57-GO-CUTOVER"},
                    php_rollback_write_payload={"sku": "M57-PHP-AFTER-RB"},
                    stop_target_fn=_stop_go,
                    switch_routing_fn=_switch_routing,
                    php_update_target_row_fn=_php_update_row,
                    reprocess_queue_fn=_reprocess_outbox,
                    verify_session_fn=_php_verify_session,
                    verify_schema_revert_fn=_verify_schema_compat,
                    redis_url=redis_url,
                )
                self.assertEqual(rb["status"], "verified", rb)
                self.assertEqual(routing_state["backend"], "php")
                self.assertTrue(rb["steps"]["php_reads_and_mutates_target_row"])
                self.assertTrue(rb["steps"]["queue_jobs_reconciled_in_php"])
                self.assertGreater(rb["php_rollback_row_id"], rb["target_row_id"])
            finally:
                for p in (proc_php, proc_go):
                    if p.poll() is None:
                        p.terminate()
                        p.wait(timeout=5)
                    for s in (p.stdout, p.stderr):
                        if s:
                            s.close()


if __name__ == "__main__":
    unittest.main()
