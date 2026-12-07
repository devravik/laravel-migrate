"""Live Gateway Traffic Switching, Rollback Continuity, Graceful Shutdown, and Workload Soak Test."""

from __future__ import annotations

import concurrent.futures
import http.client
import http.server
import importlib.util
import json
import os
import shutil
import signal
import socketserver
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


audit_mod = _load("gw_audit", "engine/source-analysis/audit_laravel.py")
fi_mod = _load("gw_fi", "engine/framework-intelligence/discover.py")
planner_mod = _load("gw_planner", "engine/migration-planner/planner.py")
scaffold_mod = _load("gw_scaffold", "engine/target-adapters/scaffold_target.py")
deploy_mod = _load("gw_deploy", "engine/deployment-generator/generator.py")
state_mod = _load("gw_state", "engine/checkpoint-manager/state_manager.py")
live_pg_mod = _load("gw_live_pg", "tests/helpers/live_postgres.py")
switch_mod = _load("gw_switch_helpers", "tests/test_live_three_way_production_switch.py")


class _LiveSwitchableGateway:
    """Thread-safe HTTP reverse proxy gateway with atomic upstream switching."""

    def __init__(self, backends: dict[str, tuple[str, int]], active: str = "php") -> None:
        self.backends = backends
        self._lock = threading.Lock()
        self._active = active
        self.port = live_pg_mod._free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        gw = self

        class _ProxyHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _forward(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length > 0 else None
                host, port = gw.current_upstream()
                conn = http.client.HTTPConnection(host, port, timeout=15)
                try:
                    fwd_headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection")}
                    fwd_headers["Host"] = f"{host}:{port}"
                    conn.request(self.command, self.path, body=body, headers=fwd_headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    self.send_response(resp.status)
                    for hk, hv in resp.getheaders():
                        if hk.lower() not in ("transfer-encoding", "connection", "content-length"):
                            self.send_header(hk, hv)
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("X-Gateway-Backend", gw.active_name())
                    self.end_headers()
                    self.wfile.write(raw)
                finally:
                    conn.close()

            def do_GET(self) -> None:
                self._forward()

            def do_POST(self) -> None:
                self._forward()

            def do_PUT(self) -> None:
                self._forward()

            def do_DELETE(self) -> None:
                self._forward()

        class _ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        self._server = _ThreadedServer(("127.0.0.1", self.port), _ProxyHandler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def current_upstream(self) -> tuple[str, int]:
        with self._lock:
            return self.backends[self._active]

    def active_name(self) -> str:
        with self._lock:
            return self._active

    def switch_to(self, name: str) -> None:
        with self._lock:
            if name not in self.backends:
                raise ValueError(f"Unknown backend: {name}")
            self._active = name

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _gw_req(base_url: str, method: str, path: str, body: dict[str, Any] | None = None, token: str | None = None) -> tuple[int, Any, str]:
    parsed = urllib.parse.urlparse(base_url)
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=15)
    headers: dict[str, str] = {"Accept": "application/json"}
    raw_body: bytes | None = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        raw_body = json.dumps(body).encode("utf-8")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        backend_hdr = resp.getheader("X-Gateway-Backend") or ""
        try:
            parsed_json = json.loads(raw or "{}")
        except ValueError:
            parsed_json = {"raw": raw}
        return resp.status, parsed_json, backend_hdr
    finally:
        conn.close()


class TestLiveGatewaySwitchingAndSoak(unittest.TestCase):
    def test_live_gateway_switch_rollback_inflight_shutdown_and_soak(self) -> None:
        base_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_POSTGRES_DSN to run live gateway switching and soak test.")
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

        shared_db = "lm_gateway_soak"
        subprocess.run([psql_bin, base_dsn, "-c", f"DROP DATABASE IF EXISTS {shared_db};"], check=True, capture_output=True, text=True)
        subprocess.run([psql_bin, base_dsn, "-c", f"CREATE DATABASE {shared_db};"], check=True, capture_output=True, text=True)
        shared_dsn = live_pg_mod._replace_db_in_dsn(base_dsn, shared_db)

        procs: list[subprocess.Popen[str]] = []
        gateway: _LiveSwitchableGateway | None = None
        try:
            with tempfile.TemporaryDirectory() as td:
                ws = Path(td)
                mig = ws / ".laravel-migrate"
                php_app = ws / "app-php"
                go_app = ws / "app-go"
                rust_app = ws / "app-rust"
                net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}

                subprocess.run([composer_bin, "create-project", "--no-interaction", "-q", "laravel/laravel", str(php_app)], env=net_env, check=True, capture_output=True, text=True)
                subprocess.run([composer_bin, "require", "--no-interaction", "-q", "laravel/sanctum"], cwd=str(php_app), env=net_env, check=True, capture_output=True, text=True)
                switch_mod._configure_legacy_php_app(php_app, shared_dsn)
                subprocess.run([php_bin, "artisan", "migrate", "--force"], cwd=str(php_app), env=net_env, check=True, capture_output=True, text=True)
                seed_php = (
                    "require 'vendor/autoload.php'; "
                    "$app = require 'bootstrap/app.php'; "
                    "$app->make(Illuminate\\Contracts\\Console\\Kernel::class)->bootstrap(); "
                    "DB::table('users')->insert(['name'=>'Soak User','email'=>'customer@example.test','password'=>password_hash('Secret123!', PASSWORD_BCRYPT),'created_at'=>now(),'updated_at'=>now()]); "
                    "App\\Models\\Order::create(['reference'=>'ORD-SOAK-BASE','internal_note'=>'SECRET','quantity'=>1]);"
                )
                subprocess.run([php_bin, "-r", seed_php], cwd=str(php_app), env=net_env, check=True, capture_output=True, text=True)

                subprocess.run([laravel_bin, "new", str(go_app.name), "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True, text=True)
                subprocess.run([laravel_bin, "new", str(rust_app.name), "--rust"], cwd=str(ws), env=net_env, check=True, capture_output=True, text=True)

                state_mod.init_workspace(ws, source_path=php_app, go_target=go_app, rust_target=rust_app, active_target="go")
                audit_mod.audit_laravel_app(php_app, output_dir=mig / "audit")
                fi_mod.discover_framework_intelligence(go_app, "go", output_dir=mig / "framework-intelligence" / "go")
                fi_mod.discover_framework_intelligence(rust_app, "rust", output_dir=mig / "framework-intelligence" / "rust")
                (mig / "contracts").mkdir(parents=True, exist_ok=True)
                for tk, tpath in (("go", go_app), ("rust", rust_app)):
                    planner_mod.generate_migration_plan(mig / "audit", mig / "framework-intelligence" / tk, mig / "contracts", tk, mig / "plans" / tk, tpath)
                    p_doc = json.loads((mig / "plans" / tk / "plan.json").read_text(encoding="utf-8"))
                    decs = {
                        str(item.get("package")): str(item.get("recommended_strategy") or "built_in")
                        for item in (p_doc.get("package_compatibility") or [])
                        if isinstance(item, dict) and item.get("package") in (p_doc.get("decisions_required_packages") or [])
                    }
                    state_mod.approve_plan(ws, tk, package_decisions=decs)
                    scaffold_mod.generate_from_audit(mig / "audit", tpath, tk, allow_overwrite=True)

                env_common = (
                    "APP_NAME=GatewayBench\nAPP_ENV=local\nAPP_DEBUG=true\n"
                    "APP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
                    f"DATABASE_URL={shared_dsn}\n"
                )
                for tpath in (go_app, rust_app):
                    (tpath / ".env").write_text(env_common, encoding="utf-8")
                    (tpath / ".env.testing").write_text(env_common, encoding="utf-8")

                deploy_mod.generate_deployment_artifacts(go_app, "go", "gateway-bench", audit_inventory_json=mig / "audit" / "inventory.json")
                go_exe = ws / "app-go-bin"
                subprocess.run([go_bin, "build", "-o", str(go_exe), "."], cwd=str(go_app), env=net_env, check=True, capture_output=True, text=True)
                subprocess.run([cargo_bin, "build"], cwd=str(rust_app), env=net_env, check=True, capture_output=True, text=True)
                rust_exe = next(p for p in (rust_app / "target" / "debug").iterdir() if p.is_file() and os.access(p, os.X_OK) and "." not in p.name)

                p_php, p_go, p_rust = live_pg_mod._free_port(), live_pg_mod._free_port(), live_pg_mod._free_port()
                proc_php = subprocess.Popen([php_bin, "-S", f"127.0.0.1:{p_php}", "-t", "public"], cwd=str(php_app), env=net_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                proc_go = subprocess.Popen([str(go_exe), "serve", "--host=127.0.0.1", f"--port={p_go}"], cwd=str(go_app), env={**net_env, "DATABASE_URL": shared_dsn}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                proc_rust = subprocess.Popen([str(rust_exe), "serve", "--host=127.0.0.1", f"--port={p_rust}"], cwd=str(rust_app), env={**net_env, "DATABASE_URL": shared_dsn}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                procs.extend([proc_php, proc_go, proc_rust])
                for port in (p_php, p_go, p_rust):
                    live_pg_mod._wait_ready(f"http://127.0.0.1:{port}/api/health")

                gateway = _LiveSwitchableGateway({"php": ("127.0.0.1", p_php), "go": ("127.0.0.1", p_go), "rust": ("127.0.0.1", p_rust)}, active="php")

                # 1. PHP active: login & create order through gateway
                st, login_doc, bk = _gw_req(gateway.url, "POST", "/api/login", {"email": "customer@example.test", "password": "Secret123!"})
                self.assertEqual(st, 200, login_doc)
                self.assertEqual(bk, "php")
                tok = login_doc["token"]

                st, php_order, bk = _gw_req(gateway.url, "POST", "/api/orders", {"reference": "ORD-GW-PHP", "quantity": 10}, token=tok)
                self.assertEqual(st, 201, php_order)
                self.assertEqual(bk, "php")

                # 2. Switch gateway PHP -> Go while concurrent reads are in flight
                inflight_errors: list[str] = []
                stop_inflight = threading.Event()

                def _inflight_reader() -> None:
                    while not stop_inflight.is_set():
                        try:
                            s_code, _, _ = _gw_req(gateway.url, "GET", "/api/orders", token=tok)
                            if s_code != 200:
                                inflight_errors.append(f"GET /api/orders returned {s_code}")
                        except Exception as exc:
                            inflight_errors.append(str(exc))

                reader_t = threading.Thread(target=_inflight_reader, daemon=True)
                reader_t.start()
                time.sleep(0.15)
                gateway.switch_to("go")
                time.sleep(0.25)
                st, go_order, bk = _gw_req(gateway.url, "POST", "/api/orders", {"reference": "ORD-GW-GO", "quantity": 20}, token=tok)
                self.assertEqual(st, 201, go_order)
                self.assertEqual(bk, "go")

                # 3. Switch gateway Go -> Rust with active requests in flight
                gateway.switch_to("rust")
                time.sleep(0.25)
                st, rust_order, bk = _gw_req(gateway.url, "POST", "/api/orders", {"reference": "ORD-GW-RUST", "quantity": 30}, token=tok)
                self.assertEqual(st, 201, rust_order)
                self.assertEqual(bk, "rust")
                st, _, bk = _gw_req(gateway.url, "DELETE", f"/api/orders/{php_order['id']}", token=tok)
                self.assertEqual(st, 200)
                self.assertEqual(bk, "rust")

                # 4. Full rollback Rust -> PHP while readers remain active
                gateway.switch_to("php")
                time.sleep(0.25)
                stop_inflight.set()
                reader_t.join(timeout=5)
                self.assertEqual(inflight_errors, [], f"In-flight errors during switching: {inflight_errors}")

                st, php_list, bk = _gw_req(gateway.url, "GET", "/api/orders?per_page=50", token=tok)
                self.assertEqual(st, 200, php_list)
                self.assertEqual(bk, "php")
                refs = {item["reference"] for item in php_list.get("data", [])}
                self.assertIn("ORD-GW-GO", refs)
                self.assertIn("ORD-GW-RUST", refs)
                self.assertNotIn("ORD-GW-PHP", refs)

                # 5. Representative workload soak test across Go and Rust via gateway (100 requests, 4 workers)
                latencies_ms: list[float] = []
                soak_errors: list[str] = []

                def _soak_worker(idx: int) -> None:
                    gateway.switch_to("go" if idx % 2 == 0 else "rust")
                    t0 = time.monotonic()
                    s1, _, _ = _gw_req(gateway.url, "GET", "/api/health")
                    s2, _, _ = _gw_req(gateway.url, "GET", "/api/orders", token=tok)
                    latencies_ms.append((time.monotonic() - t0) * 1000.0)
                    if s1 != 200 or s2 != 200:
                        soak_errors.append(f"idx={idx}: health={s1}, orders={s2}")

                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(_soak_worker, range(50)))
                self.assertEqual(soak_errors, [], soak_errors)
                latencies_ms.sort()
                p95 = latencies_ms[int(len(latencies_ms) * 0.95)]
                self.assertLess(p95, 1000.0, f"Soak p95 latency too high: {p95:.1f}ms")

                # 6. Verify graceful SIGTERM shutdown on Go and Rust processes
                for p in (proc_go, proc_rust):
                    p.send_signal(signal.SIGTERM)
                    rc = p.wait(timeout=10)
                    self.assertIn(rc, (0, -signal.SIGTERM), f"Unexpected SIGTERM exit code: {rc}")
        finally:
            if gateway is not None:
                gateway.close()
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
