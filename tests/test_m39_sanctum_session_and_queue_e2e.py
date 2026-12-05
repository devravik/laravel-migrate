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
import subprocess
import tempfile
import threading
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


m38_mod = _load("m39_m38", "tests/test_m38_real_laravel_postgres_migration.py")
runner_mod = _load("m39_runner", "engine/differential-runner/runner.py")
scaffold_mod = _load("m39_scaffold", "engine/target-adapters/scaffold_target.py")
db_mod = _load("m39_db", "engine/database-comparator/compare_database.py")


class TestM39SanctumSessionAndQueueE2E(unittest.TestCase):
    def test_php_serialize_session_queue_and_sanctum_lifecycle_helpers(self) -> None:
        # 1. PHP session array decode (bridgeable) vs PHP serialized object (flagged non-bridgeable)
        raw_sess = 'a:3:{s:6:"_token";s:8:"csrf1234";s:19:"login_web_59ba36add";i:42;s:4:"cart";a:1:{i:0;s:7:"SKU-101";}}'
        sess_b64 = base64.b64encode(raw_sess.encode("utf-8")).decode("ascii")
        sess_res = runner_mod.inspect_laravel_session_row(sess_b64)
        self.assertTrue(sess_res["bridgeable"], sess_res)
        self.assertEqual(sess_res["authenticated_user_id"], 42)
        self.assertEqual(sess_res["csrf_token"], "csrf1234")
        self.assertEqual(sess_res["data"]["cart"], ["SKU-101"])

        obj_sess_b64 = base64.b64encode(b'a:1:{s:3:"obj";O:8:"stdClass":1:{s:1:"x";i:1;}}').decode("ascii")
        obj_res = runner_mod.inspect_laravel_session_row(obj_sess_b64)
        self.assertFalse(obj_res["bridgeable"], obj_res)

        # 2. Laravel jobs.payload classification (serialized PHP job vs JSON job)
        php_job = {
            "uuid": "uuid-1",
            "displayName": "App\\Jobs\\ProcessInvoice",
            "job": "Illuminate\\Queue\\CallQueuedHandler@call",
            "data": {"commandName": "App\\Jobs\\ProcessInvoice", "command": 'O:23:"App\\Jobs\\ProcessInvoice":0:{}'},
        }
        q_php = runner_mod.inspect_laravel_queue_job_payload(php_job)
        self.assertTrue(q_php["requires_php_worker_drain"])

        json_job = {"uuid": "uuid-2", "displayName": "SyncOrder", "data": {"command": {"order_id": 7}}}
        q_json = runner_mod.inspect_laravel_queue_job_payload(json_job)
        self.assertFalse(q_json["requires_php_worker_drain"])

        # 3. Mock Sanctum lifecycle test (valid 200 -> bad 401 -> revoke -> previously valid 401)
        state = {"revoked": False}
        valid_tok = "1|super_secret_m39_token"
        expected_hash = hashlib.sha256(b"super_secret_m39_token").hexdigest()

        class SanctumHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
                return

            def do_GET(self) -> None:  # noqa: N802
                hdr = self.headers.get("Authorization") or ""
                if (
                    not state["revoked"]
                    and hdr.startswith("Bearer ")
                    and runner_mod.verify_sanctum_token_hash(hdr[7:].strip(), expected_hash)
                ):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"user_id":42}')
                    return
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"message":"Unauthenticated."}')

        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), SanctumHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            life = runner_mod.verify_sanctum_token_lifecycle(
                url, "/api/me", valid_tok, lambda: state.__setitem__("revoked", True)
            )
            self.assertTrue(life["passed"], life)
            self.assertEqual(life["valid_status"], 200)
            self.assertEqual(life["invalid_status"], 401)
            self.assertEqual(life["revoked_status"], 401)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

        # 4. Scaffold generator emits Sanctum middleware for Go & Rust
        with tempfile.TemporaryDirectory() as tmp:
            go_dir = Path(tmp) / "go"
            rust_dir = Path(tmp) / "rust"
            go_dir.mkdir()
            rust_dir.mkdir()
            g_res = scaffold_mod.generate_sanctum_middleware(go_dir, "go")
            r_res = scaffold_mod.generate_sanctum_middleware(rust_dir, "rust")
            self.assertIn("middleware/sanctum.go", g_res["generated_files"])
            self.assertIn("src/http/middleware/sanctum.rs", r_res["generated_files"])
            self.assertIn("RequireSanctumBearer", (go_dir / "middleware" / "sanctum.go").read_text(encoding="utf-8"))
            self.assertIn("require_sanctum_bearer", (rust_dir / "src" / "http" / "middleware" / "sanctum.rs").read_text(encoding="utf-8"))

    def test_live_m39_sanctum_db_session_and_serialized_queue_drain_postgres(self) -> None:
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


if __name__ == "__main__":
    unittest.main()
