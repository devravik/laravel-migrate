"""M36/M42 (Executable 6-Archetype Corpus), M48 (Streaming/SSE/Inertia/Proxy/i18n), and M49 (Ops/Observability)."""

from __future__ import annotations

import base64
import hashlib
import hmac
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
CORPUS_PATH = REPO_ROOT / "tests" / "fixtures" / "corpus" / "corpus.json"


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


audit_mod = _load("m4289_audit", "engine/source-analysis/audit_laravel.py")
planner_mod = _load("m4289_planner", "engine/migration-planner/planner.py")
state_mod = _load("m4289_state", "engine/checkpoint-manager/state_manager.py")
scaffold_mod = _load("m4289_scaffold", "engine/target-adapters/scaffold_target.py")
runner_mod = _load("m4289_runner", "engine/differential-runner/runner.py")
deploy_mod = _load("m4289_deploy", "engine/deployment-generator/generator.py")
report_mod = _load("m4289_report", "engine/reporting/parity_report.py")


class TestM42M48M49CorpusFrontendAndOps(unittest.TestCase):
    def test_m36_m42_executable_six_archetype_corpus_benchmark(self) -> None:
        corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
        fixtures = corpus["fixtures"]
        self.assertEqual(len(fixtures), 6)

        has_live_toolchains = all(shutil.which(t) for t in ("php", "laravel", "go"))
        scorecard: list[dict[str, Any]] = []

        for fx in fixtures:
            with self.subTest(archetype=fx["id"]):
                with tempfile.TemporaryDirectory() as tmp:
                    ws = Path(tmp)
                    php_src = ws / fx["id"]
                    for d in ("routes", "database/migrations", "app/Models", "config"):
                        (php_src / d).mkdir(parents=True, exist_ok=True)
                    (php_src / "composer.json").write_text(
                        json.dumps({"name": f"corpus/{fx['id']}", "require": fx["composer"]}),
                        encoding="utf-8",
                    )
                    if fx.get("package_json"):
                        (php_src / "package.json").write_text(json.dumps(fx["package_json"]), encoding="utf-8")
                    (php_src / ".env.example").write_text(fx["env"], encoding="utf-8")
                    for rel, body in (fx.get("routes") or {}).items():
                        p = php_src / rel
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text(body, encoding="utf-8")
                    for name, body in (fx.get("migrations") or {}).items():
                        (php_src / "database" / "migrations" / name).write_text(body, encoding="utf-8")
                    for rel, body in (fx.get("files") or {}).items():
                        p = php_src / rel
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text(body, encoding="utf-8")

                    go_tgt = ws / f"{fx['id']}-go"
                    rust_tgt = ws / f"{fx['id']}-rust"
                    if has_live_toolchains:
                        net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
                        subprocess.run(["laravel", "new", go_tgt.name, "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True, text=True)
                    else:
                        (go_tgt / "database" / "migrations").mkdir(parents=True)
                        (go_tgt / "go.mod").write_text(f"module {fx['id'].replace('-', '')}go\n\ngo 1.25.0\n", encoding="utf-8")
                        (go_tgt / "database" / "migrations" / "migrations.go").write_text("package migrations\nvar All = []db.Migration{}\n", encoding="utf-8")
                    (rust_tgt / "src").mkdir(parents=True)
                    (rust_tgt / "Cargo.toml").write_text(f'[package]\nname = "{fx["id"]}-rust"\nversion = "0.1.0"\n', encoding="utf-8")

                    mig = ws / ".laravel-migrate"
                    state_mod.init_workspace(ws, source_path=php_src, go_target=go_tgt, rust_target=rust_tgt, active_target="go")
                    audit_res = audit_mod.audit_laravel_app(php_src, output_dir=mig / "audit")
                    (mig / "contracts").mkdir(parents=True, exist_ok=True)
                    (mig / "framework-intelligence" / "go").mkdir(parents=True, exist_ok=True)
                    plan = planner_mod.generate_migration_plan(
                        mig / "audit", mig / "framework-intelligence" / "go", mig / "contracts", "go", mig / "plans" / "go", go_tgt
                    )
                    gen_go = scaffold_mod.generate_from_audit(mig / "audit", go_tgt, "go")
                    gen_rust = scaffold_mod.generate_from_audit(mig / "audit", rust_tgt, "rust")
                    deploy_res = deploy_mod.generate_deployment_artifacts(
                        go_tgt, "go", fx["id"], audit_database_json=mig / "audit" / "database.json", audit_inventory_json=mig / "audit" / "inventory.json"
                    )
                    expected_app_tables = [t for t in fx["expected"]["tables"] if t not in scaffold_mod.FRAMEWORK_MANAGED_TABLES]
                    self.assertTrue(set(expected_app_tables).issubset(set(gen_go["tables_migrated"])), gen_go)
                    self.assertEqual(gen_go["tables_migrated"], gen_rust["tables_migrated"])
                    self.assertIn("Dockerfile", deploy_res["written"])

                    go_compiled = False
                    if has_live_toolchains and go_tgt.joinpath("go.mod").is_file():
                        bld = subprocess.run(["go", "build", "./..."], cwd=str(go_tgt), env=net_env, capture_output=True, text=True, check=False)
                        self.assertEqual(bld.returncode, 0, f"{fx['id']} Go compile failed: {bld.stderr}\n{bld.stdout}")
                        go_compiled = True

                    ledger = report_mod.build_compatibility_ledger(ws)
                    self.assertGreater(len(ledger["entries"]), 0)
                    scorecard.append(
                        {
                            "archetype": fx["id"],
                            "tables_migrated": len(gen_go["tables_migrated"]),
                            "features_planned": len(plan["features"]),
                            "go_compiled": go_compiled,
                            "ledger_entries": len(ledger["entries"]),
                        }
                    )

        self.assertEqual(len(scorecard), 6)

    def test_m48_streaming_sse_inertia_trusted_proxy_and_localization_parity(self) -> None:
        def _start_server(mode: str) -> tuple[socketserver.ThreadingTCPServer, threading.Thread, str]:
            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
                    return

                def do_GET(self) -> None:  # noqa: N802
                    if self.path == "/stream/events":
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                        self.end_headers()
                        if mode == "bad_sse":
                            self.wfile.write(b"data: wrong\n\n")
                        else:
                            self.wfile.write(b"data: {\"step\":1}\n\ndata: {\"step\":2}\n\n")
                        return
                    if self.path == "/dashboard":
                        is_inertia = (self.headers.get("X-Inertia") or "").lower() == "true"
                        self.send_response(200)
                        if is_inertia:
                            self.send_header("Content-Type", "application/json")
                            self.send_header("X-Inertia", "true")
                            self.end_headers()
                            self.wfile.write(json.dumps({"component": "Orders/Index", "props": {"count": 3}}).encode("utf-8"))
                        else:
                            self.send_header("Content-Type", "text/html")
                            self.end_headers()
                            self.wfile.write(b"<div id=\"app\"></div>")
                        return
                    if self.path == "/proxy-url":
                        proto = self.headers.get("X-Forwarded-Proto") or "http"
                        host = self.headers.get("X-Forwarded-Host") or "127.0.0.1"
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(json.dumps({"url": f"{proto}://{host}/orders"}).encode("utf-8"))
                        return
                    if self.path == "/localized":
                        lang = (self.headers.get("Accept-Language") or "en").lower()
                        msg = "Pedido creado" if lang.startswith("es") else "Order created"
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(json.dumps({"message": msg, "locale": lang}).encode("utf-8"))
                        return
                    self.send_response(404)
                    self.end_headers()

            srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            return srv, t, f"http://127.0.0.1:{srv.server_address[1]}"

        p_srv, p_t, p_url = _start_server("ok")
        t_srv, t_t, t_url = _start_server("ok")
        bad_srv, bad_t, bad_url = _start_server("bad_sse")
        try:
            ok_res = runner_mod.verify_streaming_inertia_proxy_parity(
                p_url,
                t_url,
                sse_uri="/stream/events",
                inertia_uri="/dashboard",
                proxy_uri="/proxy-url",
                localized_uri="/localized",
                locale_header="es",
            )
            self.assertTrue(ok_res["passed"], ok_res)
            for k in ("sse_streaming", "inertia_json", "trusted_proxy", "localization"):
                self.assertTrue(ok_res["checks"][k]["passed"], k)

            bad_res = runner_mod.verify_streaming_inertia_proxy_parity(p_url, bad_url, sse_uri="/stream/events")
            self.assertFalse(bad_res["passed"])
        finally:
            for s in (p_srv, t_srv, bad_srv):
                s.shutdown()
                s.server_close()
            for th in (p_t, t_t, bad_t):
                th.join(timeout=2)

    def test_m49_production_ops_trace_degradation_backpressure_rotation_and_clock(self) -> None:
        # Prepare a Laravel-format CBC envelope signed with previous APP_KEY
        prev_bytes = os.urandom(32)
        primary_bytes = os.urandom(32)
        prev_key = "base64:" + base64.b64encode(prev_bytes).decode("ascii")
        primary_key = "base64:" + base64.b64encode(primary_bytes).decode("ascii")
        iv_b64 = base64.b64encode(os.urandom(16)).decode("ascii")
        val_b64 = base64.b64encode(b"rotated-secret-ciphertext").decode("ascii")
        mac = hmac.new(prev_bytes, (iv_b64 + val_b64).encode("utf-8"), hashlib.sha256).hexdigest()
        env_b64 = base64.b64encode(json.dumps({"iv": iv_b64, "value": val_b64, "mac": mac, "tag": ""}).encode("utf-8")).decode("ascii")

        def _start_ops_srv(*, drop_trace: bool = False) -> tuple[socketserver.ThreadingTCPServer, threading.Thread, str]:
            class OpsHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
                    return

                def do_GET(self) -> None:  # noqa: N802
                    if self.path == "/up":
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        if not drop_trace and self.headers.get("X-Request-Id"):
                            self.send_header("X-Request-Id", self.headers["X-Request-Id"])
                        self.end_headers()
                        self.wfile.write(b'{"status":"ok"}')
                        return
                    if self.path == "/outage":
                        self.send_response(503)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Retry-After", "10")
                        self.end_headers()
                        self.wfile.write(b'{"message":"Dependency unavailable"}')
                        return
                    if self.path == "/pool-busy":
                        self.send_response(429)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Retry-After", "2")
                        self.end_headers()
                        self.wfile.write(b'{"message":"Pool busy"}')
                        return
                    self.send_response(404)
                    self.end_headers()

            srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), OpsHandler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            return srv, t, f"http://127.0.0.1:{srv.server_address[1]}"

        ok_srv, ok_t, ok_url = _start_ops_srv(drop_trace=False)
        bad_srv, bad_t, bad_url = _start_ops_srv(drop_trace=True)
        try:
            ops_ok = deploy_mod.verify_ops_and_observability_continuity(
                ok_url,
                health_route="/up",
                outage_route="/outage",
                backpressure_route="/pool-busy",
                crypt_rotation_check=(env_b64, primary_key, prev_key),
            )
            self.assertTrue(ops_ok["passed"], ops_ok)
            for ck in ("trace_correlation", "clock_sync", "dependency_degradation", "pool_backpressure", "secret_rotation"):
                self.assertTrue(ops_ok["checks"][ck]["passed"], ck)

            ops_bad = deploy_mod.verify_ops_and_observability_continuity(bad_url, health_route="/up")
            self.assertFalse(ops_bad["passed"])
        finally:
            ok_srv.shutdown()
            bad_srv.shutdown()
            ok_srv.server_close()
            bad_srv.server_close()
            ok_t.join(timeout=2)
            bad_t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
