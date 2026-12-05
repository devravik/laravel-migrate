"""M41 Live PHP/target dual-traffic coexistence sharing PostgreSQL/Redis & post-target-write rollback tests."""

from __future__ import annotations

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


m38_mod = _load("m41_m38_helpers", "tests/test_m38_real_laravel_postgres_migration.py")
discover_mod = _load("m41_discover", "engine/project-discovery/discover.py")
fi_mod = _load("m41_fi", "engine/framework-intelligence/discover.py")
state_mod = _load("m41_state", "engine/checkpoint-manager/state_manager.py")
audit_mod = _load("m41_audit", "engine/source-analysis/audit_laravel.py")
planner_mod = _load("m41_planner", "engine/migration-planner/planner.py")
scaffold_mod = _load("m41_scaffold", "engine/target-adapters/scaffold_target.py")
db_mod = _load("m41_db", "engine/database-comparator/compare_database.py")
deploy_mod = _load("m41_deploy", "engine/deployment-generator/generator.py")


class _SharedStoreState:
    def __init__(self, *, hide_target_rows_from_php: bool = False, regress_php_seq: bool = False) -> None:
        self.lock = threading.Lock()
        self.next_id = 1
        self.rows: list[dict[str, Any]] = []
        self.hide_target_rows_from_php = hide_target_rows_from_php
        self.regress_php_seq = regress_php_seq


def _start_mock_runtime(store: _SharedStoreState, role: str) -> tuple[socketserver.ThreadingTCPServer, threading.Thread, str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

        def do_GET(self) -> None:  # noqa: N802
            with store.lock:
                visible = [
                    r
                    for r in store.rows
                    if not (role == "php" and store.hide_target_rows_from_php and r.get("_writer") == "target")
                ]
            body = json.dumps({"orders": visible}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length).decode("utf-8")
            data = json.loads(raw)
            with store.lock:
                if role == "php" and store.regress_php_seq and any(r.get("_writer") == "target" for r in store.rows):
                    rid = 1
                else:
                    rid = store.next_id
                    store.next_id += 1
                rec = {
                    "id": rid,
                    "sku": data["sku"],
                    "quantity": data["quantity"],
                    "unit_price": data["unit_price"],
                    "_writer": role,
                }
                store.rows.append(rec)
            out = json.dumps(rec).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(out)

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    port = int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t, f"http://127.0.0.1:{port}"


class TestM41DualTrafficCoexistenceAndRollback(unittest.TestCase):
    def test_coexistence_and_rollback_passes_on_healthy_shared_store_and_binds_state(self) -> None:
        store = _SharedStoreState()
        php_srv, php_t, php_url = _start_mock_runtime(store, "php")
        tgt_srv, tgt_t, tgt_url = _start_mock_runtime(store, "target")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                mig = ws / ".laravel-migrate"
                php_app = ws / "php-app"
                go_app = ws / "go-app"
                for d in ("routes", "app/Models", "database/migrations", "config"):
                    (php_app / d).mkdir(parents=True)
                (php_app / "composer.json").write_text('{"require":{"php":"^8.3","laravel/framework":"^12.0"}}', encoding="utf-8")
                for d in ("bootstrap", "database/migrations", ".agents/skills"):
                    (go_app / d).mkdir(parents=True)
                (go_app / "go.mod").write_text("module app\n\ngo 1.26\n\nrequire go.laravel.com v0.2.0\n", encoding="utf-8")
                (go_app / "AGENTS.md").write_text("- `go test ./...`\n", encoding="utf-8")

                state_mod.init_workspace(ws, source_path=php_app, go_target=go_app, active_target="go")
                audit_mod.audit_laravel_app(php_app, output_dir=mig / "audit")
                fi_mod.discover_framework_intelligence(go_app, "go", output_dir=mig / "framework-intelligence" / "go")
                (mig / "contracts").mkdir(parents=True, exist_ok=True)
                planner_mod.generate_migration_plan(
                    mig / "audit", mig / "framework-intelligence" / "go", mig / "contracts", "go", mig / "plans" / "go", go_app
                )
                state_mod.approve_plan(ws, "go", package_decisions={})

                rb_out = mig / "verification" / "coexist-rollback.json"
                rc = deploy_mod.main(
                    [
                        "coexist-verify",
                        "--php-url",
                        php_url,
                        "--target-url",
                        tgt_url,
                        "--workspace",
                        str(ws),
                        "--target",
                        str(go_app),
                        "--output",
                        str(rb_out),
                    ]
                )
                self.assertEqual(rc, 0)
                art = json.loads(rb_out.read_text(encoding="utf-8"))
                self.assertTrue(art["coexistence_verified"], art)
                self.assertTrue(art["rollback_tested"], art)
                self.assertTrue(art["target_write_read_by_php"], art)
                self.assertTrue(art["php_post_rollback_write_ok"], art)
                self.assertTrue(art["sequence_monotonic"], art)
                self.assertEqual(art["producer"], "laravel-migrate-deployment")

                # Verify coexistence rollback artifact binds cleanly into state_manager
                ev_path = mig / "verification" / "database-parity.json"
                db_art = db_mod.build_database_parity_artifact(
                    ws,
                    {"compatible": True, "catalog_inspection": {"status": "complete"}},
                    {"parity": True, "tables_compared": ["orders"]},
                )
                ev_path.write_text(json.dumps(db_art, indent=2), encoding="utf-8")
                state_mod.record_state_verification(
                    ws,
                    boundary_id="state.database_records",
                    strategy_selected="preserve",
                    implementation_status="implemented",
                    verification_status="verified",
                    rollback_verified=True,
                    approved=True,
                    evidence_artifact=ev_path,
                    rollback_artifact=rb_out,
                    test_suite="m41-coexist-unit",
                    command="coexist-verify",
                    exit_code=0,
                    approved_by="m41-unit",
                )

                deploy_mod.generate_deployment_artifacts(go_app, "go", "coex-go")
                cut_ok = deploy_mod.verify_cutover_rehearsal(go_app, coexistence_verified=True, workspace=ws)
                self.assertTrue(cut_ok["cutover_ready"])
                self.assertIn("coexistence_rollback", cut_ok["checks_verified"])
        finally:
            php_srv.shutdown()
            tgt_srv.shutdown()
            php_srv.server_close()
            tgt_srv.server_close()
            php_t.join(timeout=2)
            tgt_t.join(timeout=2)

    def test_coexistence_and_rollback_fails_closed_on_hidden_writes_and_sequence_regression(self) -> None:
        # Case 1: Target writes invisible to PHP after rollback
        store1 = _SharedStoreState(hide_target_rows_from_php=True)
        p1, pt1, pu1 = _start_mock_runtime(store1, "php")
        t1, tt1, tu1 = _start_mock_runtime(store1, "target")
        try:
            res1 = deploy_mod.verify_coexistence_and_rollback(pu1, tu1)
            self.assertFalse(res1["coexistence_verified"])
            self.assertFalse(res1["target_write_read_by_php"])
            self.assertFalse(res1["rollback_tested"])
        finally:
            p1.shutdown()
            t1.shutdown()
            p1.server_close()
            t1.server_close()
            pt1.join(timeout=2)
            tt1.join(timeout=2)

        # Case 2: Post-rollback PHP write suffers sequence ID collision/regression
        store2 = _SharedStoreState(regress_php_seq=True)
        p2, pt2, pu2 = _start_mock_runtime(store2, "php")
        t2, tt2, tu2 = _start_mock_runtime(store2, "target")
        try:
            res2 = deploy_mod.verify_coexistence_and_rollback(pu2, tu2)
            self.assertFalse(res2["coexistence_verified"])
            self.assertFalse(res2["sequence_monotonic"])
            self.assertTrue(any("sequence regression" in e for e in res2["errors"]))
        finally:
            p2.shutdown()
            t2.shutdown()
            p2.server_close()
            t2.server_close()
            pt2.join(timeout=2)
            tt2.join(timeout=2)

        # Cutover rehearsal must block if coexistence_verified=False
        with tempfile.TemporaryDirectory() as tmp:
            go_app = Path(tmp) / "go-app"
            go_app.mkdir()
            deploy_mod.generate_deployment_artifacts(go_app, "go", "blocked-go")
            cut_fail = deploy_mod.verify_cutover_rehearsal(go_app, coexistence_verified=False)
            self.assertFalse(cut_fail["cutover_ready"])
            self.assertFalse(cut_fail["rollback_tested"])

    def test_live_m41_php_go_rust_shared_postgres_redis_coexistence_and_rollback(self) -> None:
        base_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_POSTGRES_DSN to run live M41 shared PostgreSQL coexistence & rollback test.")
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

        shared_db = "lm_m41_shared"
        shared_dsn = m38_mod._replace_db_in_dsn(base_dsn, shared_db)
        redis_url = os.environ.get("TEST_REDIS_URL", "").strip() or None

        subprocess.run([psql_bin, base_dsn, "-c", f"DROP DATABASE IF EXISTS {shared_db};"], check=True, capture_output=True, text=True)
        subprocess.run([psql_bin, base_dsn, "-c", f"CREATE DATABASE {shared_db};"], check=True, capture_output=True, text=True)

        procs: list[subprocess.Popen[str]] = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                php_app = ws / "orders-php"
                go_app = ws / "orders-go"
                rust_app = ws / "orders-rust"
                mig = ws / ".laravel-migrate"
                net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}

                # 1. Boot Composer Laravel PHP app connected to shared Postgres (+ optional Redis)
                create_php = subprocess.run(
                    [composer_bin, "create-project", "--no-interaction", "-q", "laravel/laravel", str(php_app)],
                    env=net_env,
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
                self.assertEqual(create_php.returncode, 0, f"composer create-project failed: {create_php.stderr}")
                m38_mod._configure_php_orders_app(php_app, shared_dsn)

                mig_php = subprocess.run([php_bin, "artisan", "migrate", "--force"], cwd=str(php_app), env=net_env, capture_output=True, text=True, check=False)
                self.assertEqual(mig_php.returncode, 0, f"PHP migrate failed: {mig_php.stdout}\n{mig_php.stderr}")

                # 2. Scaffold sibling Go & Rust targets pointing at the EXACT SAME shared PostgreSQL database
                subprocess.run([laravel_bin, "new", str(go_app.name), "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True, text=True)
                subprocess.run([laravel_bin, "new", str(rust_app.name), "--rust"], cwd=str(ws), env=net_env, check=True, capture_output=True, text=True)

                state_mod.init_workspace(ws, source_path=php_app, go_target=go_app, rust_target=rust_app, active_target="go")
                audit_mod.audit_laravel_app(php_app, output_dir=mig / "audit")
                fi_mod.discover_framework_intelligence(go_app, "go", output_dir=mig / "framework-intelligence" / "go")
                scaffold_mod.generate_from_audit(mig / "audit", go_app, "go", allow_overwrite=True)
                scaffold_mod.generate_from_audit(mig / "audit", rust_app, "rust", allow_overwrite=True)

                (go_app / ".env").write_text(
                    f"APP_NAME=OrdersGo\nAPP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\nDATABASE_URL={shared_dsn}\n",
                    encoding="utf-8",
                )
                (rust_app / ".env").write_text(
                    f"APP_NAME=OrdersRust\nAPP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\nDATABASE_URL={shared_dsn}\n",
                    encoding="utf-8",
                )

                # Both Go and Rust migrate runners MUST peacefully coexist with PHP's already-applied `migrations` table!
                go_mig = subprocess.run([go_bin, "run", ".", "migrate"], cwd=str(go_app), env={**net_env, "DATABASE_URL": shared_dsn}, check=True, capture_output=True, text=True)
                self.assertRegex(go_mig.stdout + go_mig.stderr, r"(?i)(nothing to migrate|no pending migrations)")
                rust_mig = subprocess.run([cargo_bin, "run", "--", "migrate"], cwd=str(rust_app), env={**net_env, "DATABASE_URL": shared_dsn}, check=True, capture_output=True, text=True)
                self.assertRegex(rust_mig.stdout + rust_mig.stderr, r"(?i)(nothing to migrate|no pending migrations)")

                # 3. Compile Go & Rust binaries and run PHP, Go, and Rust SIMULTANEOUSLY on `lm_m41_shared`
                go_bin_exe = ws / "orders-go-bin"
                subprocess.run([go_bin, "build", "-o", str(go_bin_exe), "."], cwd=str(go_app), env=net_env, check=True, capture_output=True, text=True)
                subprocess.run([cargo_bin, "build"], cwd=str(rust_app), env=net_env, check=True, capture_output=True, text=True)
                rust_bin_exe = next(
                    p for p in (rust_app / "target" / "debug").iterdir() if p.is_file() and os.access(p, os.X_OK) and "." not in p.name
                )

                p_php, p_go, p_rust = m38_mod._free_port(), m38_mod._free_port(), m38_mod._free_port()
                proc_php = subprocess.Popen(
                    [php_bin, "-S", f"127.0.0.1:{p_php}", "-t", "public"],
                    cwd=str(php_app),
                    env=net_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                proc_go = subprocess.Popen(
                    [str(go_bin_exe), "serve", "--host=127.0.0.1", f"--port={p_go}"],
                    cwd=str(go_app),
                    env={**net_env, "DATABASE_URL": shared_dsn},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                proc_rust = subprocess.Popen(
                    [str(rust_bin_exe), "serve", "--host=127.0.0.1", f"--port={p_rust}"],
                    cwd=str(rust_app),
                    env={**net_env, "DATABASE_URL": shared_dsn},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                procs.extend([proc_php, proc_go, proc_rust])

                php_url = f"http://127.0.0.1:{p_php}"
                go_url = f"http://127.0.0.1:{p_go}"
                rust_url = f"http://127.0.0.1:{p_rust}"
                for u in (php_url, go_url, rust_url):
                    m38_mod._wait_ready(f"{u}/api/orders")

                # 4. Run live PHP<->Go AND PHP<->Rust dual-traffic coexistence & rollback verifiers against shared Postgres (+ optional Redis)
                coex_go = deploy_mod.verify_coexistence_and_rollback(
                    php_url,
                    go_url,
                    write_route="/api/orders",
                    read_route="/api/orders",
                    marker_field="sku",
                    php_payload_factory=lambda tag: {"sku": f"M41-GO-PHP-{tag}", "quantity": 1, "unit_price": "19.90"},
                    target_payload_factory=lambda tag: {"sku": f"M41-GO-TGT-{tag}", "quantity": 2, "unit_price": "29.90"},
                    concurrent_pairs=2,
                    redis_url=redis_url,
                    target_dir=go_app,
                    workspace=ws,
                )
                self.assertTrue(coex_go["coexistence_verified"], coex_go)
                self.assertTrue(coex_go["target_write_read_by_php"], coex_go)
                self.assertTrue(coex_go["php_post_rollback_write_ok"], coex_go)
                self.assertTrue(coex_go["sequence_monotonic"], coex_go)
                if redis_url:
                    self.assertTrue(coex_go["shared_redis"]["passed"], coex_go)

                coex_rust = deploy_mod.verify_coexistence_and_rollback(
                    php_url,
                    rust_url,
                    write_route="/api/orders",
                    read_route="/api/orders",
                    marker_field="sku",
                    php_payload_factory=lambda tag: {"sku": f"M41-RS-PHP-{tag}", "quantity": 1, "unit_price": "12.50"},
                    target_payload_factory=lambda tag: {"sku": f"M41-RS-TGT-{tag}", "quantity": 4, "unit_price": "44.00"},
                    concurrent_pairs=2,
                    redis_url=redis_url,
                    target_dir=rust_app,
                    workspace=ws,
                )
                self.assertTrue(coex_rust["coexistence_verified"], coex_rust)
                self.assertTrue(coex_rust["target_write_read_by_php"], coex_rust)
                self.assertTrue(coex_rust["php_post_rollback_write_ok"], coex_rust)
                self.assertTrue(coex_rust["sequence_monotonic"], coex_rust)

                # Confirm shared Postgres `orders` contains every PHP, Go, and Rust row with unique monotonic IDs
                snap = db_mod.snapshot_postgres(shared_dsn)
                rows = snap["data"]["orders"]
                skus = {r["sku"] for r in rows}
                self.assertIn("M41-GO-TGT-cutover", skus)
                self.assertIn("M41-RS-TGT-cutover", skus)
                self.assertIn("M41-GO-PHP-rollback", skus)
                self.assertIn("M41-RS-PHP-rollback", skus)
                self.assertGreaterEqual(len(rows), 14)

                # Confirm rollback_verification artifact plugs into plan + state_manager cleanly
                (mig / "contracts").mkdir(parents=True, exist_ok=True)
                planner_mod.generate_migration_plan(
                    mig / "audit", mig / "framework-intelligence" / "go", mig / "contracts", "go", mig / "plans" / "go", go_app
                )
                state_mod.approve_plan(ws, "go", package_decisions={})
                coex_go_final = deploy_mod.verify_coexistence_and_rollback(
                    php_url,
                    go_url,
                    php_payload_factory=lambda tag: {"sku": f"M41-FINAL-PHP-{tag}", "quantity": 1, "unit_price": "5.00"},
                    target_payload_factory=lambda tag: {"sku": f"M41-FINAL-TGT-{tag}", "quantity": 1, "unit_price": "6.00"},
                    concurrent_pairs=1,
                    redis_url=redis_url,
                    target_dir=go_app,
                    workspace=ws,
                )
                self.assertTrue(coex_go_final["coexistence_verified"], coex_go_final)
                rb_art_path = mig / "verification" / "coexist-rollback.json"
                rb_art_path.parent.mkdir(parents=True, exist_ok=True)
                rb_art_path.write_text(json.dumps(coex_go_final, indent=2), encoding="utf-8")

                db_art = db_mod.build_database_parity_artifact(
                    ws,
                    {"compatible": True, "catalog_inspection": snap["catalog_inspection"]},
                    {"parity": True, "tables_compared": ["orders"]},
                )
                db_art_path = mig / "verification" / "database-parity.json"
                db_art_path.write_text(json.dumps(db_art, indent=2), encoding="utf-8")

                st_res = state_mod.record_state_verification(
                    ws,
                    boundary_id="state.database_records",
                    strategy_selected="preserve",
                    implementation_status="implemented",
                    verification_status="verified",
                    rollback_verified=True,
                    approved=True,
                    evidence_artifact=db_art_path,
                    rollback_artifact=rb_art_path,
                    test_suite="m41-live-coexistence-e2e",
                    command="coexist-verify php go rust",
                    exit_code=0,
                    approved_by="m41-e2e",
                )
                self.assertTrue(st_res["boundaries"]["state.database_records"]["rollback_verified"])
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
            subprocess.run([psql_bin, base_dsn, "-c", f"DROP DATABASE IF EXISTS {shared_db};"], check=False, capture_output=True, text=True)


if __name__ == "__main__":
    unittest.main()
