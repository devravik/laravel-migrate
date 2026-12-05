"""M26-M30 Compatibility Corpus, Auth/Crypt Interop, Tenant Isolation, Soak & Cutover Rehearsal Tests."""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
CORPUS_PATH = REPO_ROOT / "tests" / "fixtures" / "corpus" / "corpus.json"


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


audit_mod = _load("corpus_audit", "engine/source-analysis/audit_laravel.py")
planner_mod = _load("corpus_planner", "engine/migration-planner/planner.py")
state_mod = _load("corpus_state", "engine/checkpoint-manager/state_manager.py")
report_mod = _load("corpus_report", "engine/reporting/parity_report.py")
runner_mod = _load("corpus_runner", "engine/differential-runner/runner.py")
db_mod = _load("corpus_db", "engine/database-comparator/compare_database.py")
deploy_mod = _load("corpus_deploy", "engine/deployment-generator/generator.py")


class TestCompatibilityCorpusAndDeepParity(unittest.TestCase):
    def test_m30_six_archetype_laravel_compatibility_corpus(self) -> None:
        corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
        fixtures = corpus["fixtures"]
        self.assertEqual(len(fixtures), 6)

        for fx in fixtures:
            with self.subTest(fixture=fx["id"]):
                with tempfile.TemporaryDirectory() as tmp:
                    ws = Path(tmp)
                    php_src = ws / fx["id"]
                    (php_src / "routes").mkdir(parents=True)
                    (php_src / "database" / "migrations").mkdir(parents=True)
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
                    for rel, body in (fx.get("migrations") or {}).items():
                        p = php_src / "database" / "migrations" / rel
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text(body, encoding="utf-8")
                    for rel, body in (fx.get("files") or {}).items():
                        p = php_src / rel
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text(body, encoding="utf-8")

                    mig = ws / ".laravel-migrate"
                    state_mod.init_workspace(ws, source_path=php_src, active_target="go")
                    audit_res = audit_mod.audit_laravel_app(php_src, output_dir=mig / "audit")
                    inv = audit_res["inventory"]
                    exp = fx["expected"]

                    self.assertEqual(audit_res["database"]["created_tables"], exp["tables"])
                    if "min_routes" in exp:
                        self.assertGreaterEqual(len(inv["routes"]), exp["min_routes"])
                    if exp.get("multi_tenancy_detected"):
                        self.assertTrue(inv["tenancy_and_databases"]["multi_tenancy"]["detected"])
                    if "primary_frontend" in exp:
                        self.assertEqual(inv["frontend_stack"]["primary_stack"], exp["primary_frontend"])
                    if "raw_sql_min" in exp:
                        self.assertGreaterEqual(len(inv["raw_sql_and_db_objects"]), exp["raw_sql_min"])
                    if "integration_categories" in exp:
                        got_cats = {i["category"] for i in inv["external_integrations"]}
                        for c in exp["integration_categories"]:
                            self.assertIn(c, got_cats)

                    plan = planner_mod.generate_migration_plan(
                        mig / "audit",
                        mig / "framework-intelligence" / "go",
                        mig / "contracts",
                        "go",
                        mig / "plans" / "go",
                    )
                    plan_feats = {f["feature"] for f in plan["features"]}
                    for f_name in exp.get("plan_features_include") or []:
                        self.assertIn(f_name, plan_feats)

                    ledger = report_mod.build_compatibility_ledger(ws)
                    self.assertGreaterEqual(ledger["summary"]["total_entries"], 1)

                    state_bounds = inv.get("state_compatibility") or []
                    self.assertTrue(any(b["category"] == "database_records" for b in state_bounds))
                    for b in state_bounds:
                        for req_key in (
                            "boundary_id",
                            "source_format",
                            "target_format",
                            "target_reads_old",
                            "old_reads_new",
                            "strategy",
                            "rollback_implication",
                            "verification_test",
                            "cutover_requirement",
                        ):
                            self.assertIn(req_key, b)
                    rep = report_mod.build_parity_report(ws)
                    self.assertEqual(len(rep["state_compatibility"]), len(state_bounds))

    def test_m26_crypt_key_rotation_gcm_signed_url_and_php_serialize(self) -> None:
        old_raw = b"oldkey01234567890123456789012345"
        new_raw = b"newkey01234567890123456789012345"
        old_key = "base64:" + base64.b64encode(old_raw).decode("ascii")
        new_key = "base64:" + base64.b64encode(new_raw).decode("ascii")

        iv_b64 = base64.b64encode(b"1234567890abcdef").decode("ascii")
        val_b64 = base64.b64encode(b"secret").decode("ascii")
        mac = hmac.new(old_raw, (iv_b64 + val_b64).encode("utf-8"), hashlib.sha256).hexdigest()
        payload = base64.b64encode(json.dumps({"iv": iv_b64, "value": val_b64, "mac": mac}).encode("utf-8")).decode("ascii")

        # Must fail with only new_key, succeed when APP_PREVIOUS_KEYS includes old_key
        self.assertFalse(runner_mod.verify_laravel_crypt_envelope(payload, new_key)["valid"])
        rot = runner_mod.verify_laravel_crypt_envelope(payload, new_key, previous_keys=[old_key])
        self.assertTrue(rot["valid"])
        self.assertEqual(rot["matched_key_role"], "previous")

        # AES-GCM envelope (tag instead of mac)
        gcm_payload = base64.b64encode(
            json.dumps({"iv": iv_b64, "value": val_b64, "tag": base64.b64encode(b"1234567890123456").decode("ascii")}).encode("utf-8")
        ).decode("ascii")
        gcm_res = runner_mod.verify_laravel_crypt_envelope(gcm_payload, new_key)
        self.assertTrue(gcm_res["valid"])
        self.assertEqual(gcm_res["cipher_mode"], "aead_gcm")

        # Signed URL valid, tampered, and expired
        base_u = "https://example.test/download/42?expires=2000000000"
        sig = hmac.new(new_raw, base_u.encode("utf-8"), hashlib.sha256).hexdigest()
        signed_u = f"{base_u}&signature={sig}"
        self.assertTrue(runner_mod.verify_laravel_signed_url(signed_u, new_key, now_ts=1900000000)["valid"])
        self.assertFalse(runner_mod.verify_laravel_signed_url(signed_u, new_key, now_ts=2100000000)["valid"])
        self.assertFalse(runner_mod.verify_laravel_signed_url(signed_u.replace("/42", "/43"), new_key, now_ts=1900000000)["valid"])

        # PHP serialize() classifier
        obj_info = runner_mod.inspect_php_serialized_payload('O:18:"App\\Jobs\\SyncJob":1:{s:2:"id";i:5;}')
        self.assertEqual(obj_info["kind"], "object")
        self.assertTrue(obj_info["requires_drain_or_php_bridge"])
        arr_info = runner_mod.inspect_php_serialized_payload('a:1:{s:4:"role";s:5:"admin";}')
        self.assertTrue(arr_info["json_convertible"])

    def test_m27_m28_m29_db_sequences_tenant_negative_probe_soak_and_cutover_rehearsal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            s_db = t / "src.sqlite"
            t_db = t / "tgt.sqlite"
            for p, rows in ((s_db, [(10, "a@x.com"), (11, None), (12, None)]), (t_db, [(10, "a@x.com"), (11, None)])):
                c = sqlite3.connect(p)
                c.execute("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE)")
                for uid, em in rows:
                    c.execute("INSERT INTO users (id, email) VALUES (?, ?)", (uid, em))
                # Rolled back transaction leaves no drift
                c.execute("SAVEPOINT sp1")
                c.execute("INSERT INTO users (id, email) VALUES (99, 'tmp@x.com')")
                c.execute("ROLLBACK TO sp1")
                c.execute("RELEASE sp1")
                c.commit()
                c.close()

            s_snap = db_mod.snapshot_sqlite(s_db)
            t_snap = db_mod.snapshot_sqlite(t_db)
            seq_cmp = db_mod.check_sequence_continuity(s_snap, t_snap)
            self.assertFalse(seq_cmp["compatible"])
            self.assertEqual(seq_cmp["behind_sequences"]["users"], {"source": 12, "target": 11})

            # M28 Cross-tenant negative HTTP probe
            class TenantHandler(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass
                def do_GET(self):
                    tenant = self.headers.get("X-Tenant", "")
                    if self.path == "/tenants/2/orders" and tenant == "tenant-1":
                        self.send_response(403)
                        self.end_headers()
                        self.wfile.write(b'{"error":"forbidden"}')
                    elif self.path == "/tenants/2/leak" and tenant == "tenant-1":
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(b'{"secret":"TENANT_2_DATA"}')
                    else:
                        self.send_response(404)
                        self.end_headers()

            srv = HTTPServer(("127.0.0.1", 0), TenantHandler)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                ok_probe = runner_mod.run_cross_tenant_negative_probe(
                    f"http://127.0.0.1:{port}",
                    [{"name": "t1_cannot_read_t2", "request": {"method": "GET", "uri": "/tenants/2/orders", "headers": {"X-Tenant": "tenant-1"}}}],
                )
                self.assertEqual(ok_probe["overall_status"], "verified")

                leak_probe = runner_mod.run_cross_tenant_negative_probe(
                    f"http://127.0.0.1:{port}",
                    [
                        {
                            "name": "t1_leak",
                            "request": {"method": "GET", "uri": "/tenants/2/leak", "headers": {"X-Tenant": "tenant-1"}},
                            "forbidden_body_tokens": ["TENANT_2_DATA"],
                        }
                    ],
                )
                self.assertEqual(leak_probe["overall_status"], "failed")
                self.assertFalse(leak_probe["isolated"])
            finally:
                srv.shutdown()
                srv.server_close()

            # M28 Worker soak probe
            soak = runner_mod.run_worker_soak_probe([sys.executable, "-c", "x = 1 + 1"], iterations=5)
            self.assertEqual(soak["status"], "verified")
            self.assertEqual(soak["iterations_completed"], 5)

            # M29 Cutover rehearsal gate
            tgt_dir = t / "cutover-go"
            tgt_dir.mkdir()
            (tgt_dir / "go.mod").write_text("module cgo\n\ngo 1.25\n", encoding="utf-8")
            deploy_mod.generate_deployment_artifacts(tgt_dir, "go", "cgo")
            blocked_cut = deploy_mod.verify_cutover_rehearsal(tgt_dir, pending_php_jobs=12, sequence_check_passed=False)
            self.assertFalse(blocked_cut["cutover_ready"])
            self.assertEqual(blocked_cut["status"], "blocked")
            self.assertEqual(len(blocked_cut["blockers"]), 2)

            ok_cut = deploy_mod.verify_cutover_rehearsal(tgt_dir, pending_php_jobs=0, sequence_check_passed=True, backup_verified=True)
            self.assertTrue(ok_cut["cutover_ready"])
            self.assertEqual(ok_cut["status"], "verified")


if __name__ == "__main__":
    unittest.main()
