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


m38_mod = _load("live_pg_helpers", "tests/helpers/live_postgres.py")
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


if __name__ == "__main__":
    unittest.main()
