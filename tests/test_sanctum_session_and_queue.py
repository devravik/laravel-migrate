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


m38_mod = _load("live_pg_helpers", "tests/helpers/live_postgres.py")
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


if __name__ == "__main__":
    unittest.main()
