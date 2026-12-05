"""M56 & M57: Strict PHP serialize(), Sanctum abilities/expiry/user-deletion, cross-runtime DB session handoff, queue failures, and full production rollback rehearsal."""

from __future__ import annotations

import base64
import hashlib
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


runner_mod = _load("m56_runner", "engine/differential-runner/runner.py")
scaffold_mod = _load("m56_scaffold", "engine/target-adapters/scaffold_target.py")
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


class TestM56M57SessionQueueSanctumAndRollback(unittest.TestCase):
    def test_m56_strict_php_serialize_and_fail_closed_queue_classification(self) -> None:
        # 1. Binary bytes in PHP serialize() must not be silently replaced or marked bridgeable
        raw_bin = b'a:1:{s:3:"bin";s:3:"\xff\xfe\x00";}'
        val, bridgeable = runner_mod.parse_php_serialized_value(raw_bin)
        self.assertFalse(bridgeable)
        self.assertEqual(val["bin"]["byte_len"], 3)
        self.assertEqual(base64.b64decode(val["bin"]["__php_binary__"]), b"\xff\xfe\x00")

        # 2. Trailing unconsumed bytes must fail strictly
        with self.assertRaises(ValueError):
            runner_mod.parse_php_serialized_value('a:1:{s:1:"a";i:1;}TRAILING')

        # 3. Encode/decode roundtrip for PHP-compatible DB session writes
        b64 = runner_mod.build_laravel_session_payload({"_token": "csrf_m56", "login_web_abc": 99, "role": "admin"})
        inspected = runner_mod.inspect_laravel_session_row(b64)
        self.assertTrue(inspected["bridgeable"])
        self.assertEqual(inspected["authenticated_user_id"], 99)
        self.assertEqual(inspected["csrf_token"], "csrf_m56")

        # 4. Queue payload with missing or None data.command must fail closed (unverified, requires drain)
        for bad_payload in (
            {"uuid": "q-missing", "displayName": "MysteryJob", "data": {}},
            {"uuid": "q-null", "displayName": "NullJob", "data": {"command": None}},
            {"uuid": "q-num", "displayName": "BadTypeJob", "data": {"command": 123}},
        ):
            q = runner_mod.inspect_laravel_queue_job_payload(bad_payload)
            self.assertEqual(q["status"], "unverified", q)
            self.assertFalse(q["command_analysis"]["json_convertible"])
            self.assertTrue(q["requires_php_worker_drain"])

    def test_m62_rehearse_rollback_fails_closed_when_callbacks_missing(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        rows: list[dict[str, Any]] = []

        class _H(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                body = json.dumps({"orders": rows}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(n).decode("utf-8"))
                row = {"id": len(rows) + 1, **data}
                rows.append(row)
                body = json.dumps(row).encode("utf-8")
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        php_srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        tgt_srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=php_srv.serve_forever, daemon=True).start()
        threading.Thread(target=tgt_srv.serve_forever, daemon=True).start()
        try:
            php_u = f"http://127.0.0.1:{php_srv.server_address[1]}"
            tgt_u = f"http://127.0.0.1:{tgt_srv.server_address[1]}"
            base_kw = dict(
                php_url=php_u,
                target_url=tgt_u,
                read_route="/api/orders",
                write_route="/api/orders",
                target_write_payload={"sku": "M62-TGT-1"},
                php_rollback_write_payload={"sku": "M62-PHP-2"},
                stop_target_fn=lambda: (tgt_srv.shutdown(), True)[1],
                switch_routing_fn=lambda _: True,
                php_update_target_row_fn=lambda _id, _m: True,
            )
            res_none = deploy_mod.rehearse_full_production_rollback(**base_kw)
            self.assertEqual(res_none["status"], "unverified", res_none)
            self.assertFalse(res_none["rollback_tested"])
            self.assertEqual(res_none["exit_code"], 1)
            self.assertEqual(
                set(res_none["missing_callbacks"]),
                {"reprocess_queue_fn", "verify_session_fn", "verify_schema_revert_fn"},
            )
            self.assertFalse(res_none["steps"]["queue_jobs_reconciled_in_php"])
            self.assertFalse(res_none["steps"]["session_state_preserved"])
            self.assertFalse(res_none["steps"]["schema_compatibility_verified"])
        finally:
            php_srv.shutdown()
            php_srv.server_close()
            tgt_srv.server_close()

    def test_m56_m57_live_sanctum_abilities_session_queue_and_full_rollback(self) -> None:
        pg_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        redis_url = os.environ.get("TEST_REDIS_URL", "").strip()
        if not pg_dsn or not redis_url:
            self.skipTest("Set TEST_POSTGRES_DSN and TEST_REDIS_URL to run live M56/M57 verification.")
        for tool in ("php", "composer", "go", "psql"):
            if not shutil.which(tool):
                self.skipTest(f"Missing required toolchain: {tool}")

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
            subprocess.run([shutil.which("psql"), pg_dsn, "-v", "ON_ERROR_STOP=1", "-c", f'DROP DATABASE IF EXISTS "{schema_name}";'], check=True, capture_output=True)
            subprocess.run([shutil.which("psql"), pg_dsn, "-v", "ON_ERROR_STOP=1", "-c", f'CREATE DATABASE "{schema_name}";'], check=True, capture_output=True)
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
            failed_cnt = int(subprocess.run([shutil.which("psql"), app_dsn, "-At", "-c", "SELECT COUNT(*) FROM failed_jobs;"], check=True, capture_output=True, text=True).stdout.strip())
            self.assertEqual(failed_cnt, 1)

            # Cross-runtime session handoff: Go/Python writes PHP-serialized session -> PHP unserialize() reads user_id & CSRF
            sid = "sess_m56_interop_01"
            sess_b64 = runner_mod.build_laravel_session_payload({"_token": "csrf_m56", "login_web_test": int(toks["uid"])})
            subprocess.run(
                [
                    shutil.which("psql"),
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
                subprocess.run([shutil.which("psql"), app_dsn, "-c", f"DELETE FROM users WHERE id = {int(toks['uid'])};"], check=True, capture_output=True)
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
                        [shutil.which("psql"), app_dsn, "-At", "-c", "UPDATE outbox_events SET processed = true WHERE processed = false RETURNING id;"],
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
                            shutil.which("psql"),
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
