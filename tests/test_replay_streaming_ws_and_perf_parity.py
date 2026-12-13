"""Tests for multipart/HMAC replay, SSE streaming, Inertia 409, WebSocket handshakes, Livewire, VCR, and latency gates."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import importlib.util
import json
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


contracts_mod = _load_module("contract_store_replay", "engine/contract-store/contracts.py")
capture_mod = _load_module("behaviour_capture_replay", "engine/behaviour-capture/capture.py")
runner_mod = _load_module("diff_runner_replay", "engine/differential-runner/runner.py")
report_mod = _load_module("parity_report_replay", "engine/reporting/parity_report.py")


class _MockParityHandler(BaseHTTPRequestHandler):
    role = "php"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            body = (
                ": keepalive\n"
                "event: update\n"
                "id: 42\n"
                "retry: 3000\n"
                "data: {\"step\":1}\n"
                "data: second line\n\n"
            ).encode("utf-8")
            self.wfile.write(body)
            return

        if self.path == "/inertia/page":
            ver = self.headers.get("X-Inertia-Version", "")
            if ver == "stale-v0":
                self.send_response(409)
                self.send_header("X-Inertia-Location", f"http://{self.headers.get('Host', '127.0.0.1')}/inertia/page")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Inertia", "true")
            self.end_headers()
            self.wfile.write(b'{"component":"Orders/Index","props":{"count":1}}')
            return

        if self.path == "/api/protected-ts":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            ts = "2026-01-01T00:00:00Z" if self.role == "php" else "2026-01-01T05:30:00+05:30"
            payload = {"data": [{"id": 1 if self.role == "php" else 99, "timestamp": ts, "created_at": ts}]}
            self.wfile.write(json.dumps(payload).encode("utf-8"))
            return

        if self.path == "/api/no-content":
            self.send_response(204)
            self.end_headers()
            if self.role == "rust":
                self.wfile.write(b"unexpected")
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        if self.path == "/webhook/stripe":
            sig = self.headers.get("Stripe-Signature", "")
            parts = dict(kv.split("=", 1) for kv in sig.split(",") if "=" in kv)
            signed = f"{parts.get('t', '')}.".encode("utf-8") + raw
            exp = hmac.new(b"whsec_live_123", signed, hashlib.sha256).hexdigest()
            ok = hmac.compare_digest(parts.get("v1", ""), exp)
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"verified": ok}).encode("utf-8"))
            return

        if self.path == "/webhook/slack":
            ts = self.headers.get("X-Slack-Request-Timestamp", "")
            sig = self.headers.get("X-Slack-Signature", "")
            exp = "v0=" + hmac.new(b"slack_sec", f"v0:{ts}:".encode("utf-8") + raw, hashlib.sha256).hexdigest()
            ok = hmac.compare_digest(sig, exp)
            self.send_response(200 if ok else 401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"verified": ok}).encode("utf-8"))
            return

        if self.path == "/webhook/svix":
            mid = self.headers.get("webhook-id", "")
            ts = self.headers.get("webhook-timestamp", "")
            sig = self.headers.get("webhook-signature", "")
            b64 = base64.b64encode(hmac.new(b"svix_sec", f"{mid}.{ts}.".encode("utf-8") + raw, hashlib.sha256).digest()).decode("ascii")
            ok = hmac.compare_digest(sig, f"v1,{b64}")
            self.send_response(200 if ok else 401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"verified": ok}).encode("utf-8"))
            return

        if self.path == "/upload":
            ctype = self.headers.get("Content-Type", "")
            has_boundary = "multipart/form-data; boundary=" in ctype
            has_array_field = raw.count(b'name="tags[]"') == 2
            has_two_files = raw.count(b'name="attachments[]"') == 2
            self.send_response(200 if (has_boundary and has_array_field and has_two_files) else 422)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"uploaded": has_boundary and has_array_field and has_two_files}).encode("utf-8"))
            return

        self.send_response(404)
        self.end_headers()


class _PhpMockHandler(_MockParityHandler):
    role = "php"


class _GoMockHandler(_MockParityHandler):
    role = "go"


class _RustMockHandler(_MockParityHandler):
    role = "rust"


class TestReplayStreamingWsAndPerfParity(unittest.TestCase):
    def setUp(self) -> None:
        self.php_srv = ThreadingHTTPServer(("127.0.0.1", 0), _PhpMockHandler)
        self.go_srv = ThreadingHTTPServer(("127.0.0.1", 0), _GoMockHandler)
        self.rust_srv = ThreadingHTTPServer(("127.0.0.1", 0), _RustMockHandler)
        for srv in (self.php_srv, self.go_srv, self.rust_srv):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.php_url = f"http://127.0.0.1:{self.php_srv.server_port}"
        self.go_url = f"http://127.0.0.1:{self.go_srv.server_port}"
        self.rust_url = f"http://127.0.0.1:{self.rust_srv.server_port}"

    def tearDown(self) -> None:
        for srv in (self.php_srv, self.go_srv, self.rust_srv):
            srv.shutdown()
            srv.server_close()

    def test_multipart_array_fields_multiple_files_and_hmac_schemes(self) -> None:
        client = contracts_mod.HttpSessionClient()

        up_res = client.execute(
            self.php_url,
            {
                "method": "POST",
                "uri": "/upload",
                "form_body": {"tags[]": ["alpha", "beta"]},
                "multipart_files": {
                    "attachments[]": [
                        {"filename": 'a"1.txt', "content": "first", "content_type": "text/plain"},
                        {"filename": "b2.txt", "content": b"second", "content_type": "text/plain"},
                    ]
                },
            },
        )
        self.assertEqual(up_res["status"], 200)
        self.assertTrue(up_res["json"]["uploaded"])
        self.assertIn("elapsed_ms", up_res)

        st_res = client.execute(
            self.php_url,
            {
                "method": "POST",
                "uri": "/webhook/stripe",
                "body": '{"type":"invoice.paid"}',
                "hmac": {"scheme": "stripe", "secret": "whsec_live_123", "timestamp": "1700000000"},
            },
        )
        self.assertEqual(st_res["status"], 200)
        self.assertTrue(st_res["json"]["verified"])

        sl_res = client.execute(
            self.php_url,
            {
                "method": "POST",
                "uri": "/webhook/slack",
                "body": "token=abc&command=%2Fdeploy",
                "hmac": {"scheme": "slack", "secret": "slack_sec", "timestamp": "1700000001"},
            },
        )
        self.assertEqual(sl_res["status"], 200)
        self.assertTrue(sl_res["json"]["verified"])

        sv_res = client.execute(
            self.php_url,
            {
                "method": "POST",
                "uri": "/webhook/svix",
                "json_body": {"event": "user.created"},
                "hmac": {"scheme": "svix", "secret": "svix_sec", "msg_id": "msg_99", "timestamp": "1700000002"},
            },
        )
        self.assertEqual(sv_res["status"], 200)
        self.assertTrue(sv_res["json"]["verified"])

        self.assertEqual(contracts_mod._lookup_dotpath({"items": [{"name": "first"}, {"name": "second"}]}, "items.1.name"), "second")

    def test_capture_broadcast_and_multi_resource_three_way_spec(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="lm_replay_cap_"))
        try:
            audit_dir = tmp / "audit"
            src_dir = tmp / "src"
            contracts_dir = tmp / "contracts"
            audit_dir.mkdir(parents=True, exist_ok=True)
            src_dir.mkdir(parents=True, exist_ok=True)
            contracts_dir.mkdir(parents=True, exist_ok=True)
            (audit_dir / "inventory.json").write_text(
                json.dumps(
                    {
                        "routes": [
                            {"method": "POST", "uri": "/api/orders", "file": "routes/api.php"},
                            {"method": "POST", "uri": "/api/invoices", "file": "routes/api.php"},
                        ],
                        "broadcast_channels": ["presence-room.{roomId}", "orders.{order}"],
                    }
                ),
                encoding="utf-8",
            )
            (audit_dir / "database.json").write_text(
                json.dumps(
                    {
                        "created_tables": ["orders", "invoices"],
                        "effective_schema": {
                            "tables": {
                                "orders": {"columns": {"id": {"type": "bigint"}, "title": {"type": "string"}}},
                                "invoices": {"columns": {"id": {"type": "bigint"}, "code": {"type": "string"}}},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            capture_mod.extract_contracts_from_audit(audit_dir, src_dir, contracts_dir)
            ch_vals = []
            for p in sorted(contracts_dir.glob("broadcasting.auth.*.json")):
                loaded = json.loads(p.read_text(encoding="utf-8"))
                ch_vals.append(loaded["request"]["form_body"]["channel_name"])
            self.assertEqual(sorted(ch_vals), ["presence-room.1", "private-orders.1"])

            spec = capture_mod.generate_three_way_spec_from_audit(audit_dir)
            step_names = [s["name"] for s in spec["handoff_steps"]]
            self.assertIn("create_orders_on_php", step_names)
            self.assertIn("update_orders_on_go", step_names)
            self.assertIn("create_invoices_on_php", step_names)
            self.assertIn("update_invoices_on_go", step_names)
            del_step = next(s for s in spec["handoff_steps"] if s["name"] == "delete_orders_on_go")
            self.assertEqual(del_step["expected_status"], [200, 204])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_wildcard_field_policies_and_protected_volatile_paths_and_three_way_connection_error(self) -> None:
        res_ok = runner_mod.compare_three_way_runtimes(
            self.php_url,
            self.go_url,
            self.rust_url,
            [
                {
                    "name": "protected_wildcard",
                    "method": "GET",
                    "uri": "/api/protected-ts",
                    "field_policies": {
                        "$.data[*].id": {"policy": "format", "pattern": r"^[1-9]\d*$"},
                        "$.data[*].timestamp": {"policy": "datetime_iso8601"},
                    },
                }
            ],
        )
        self.assertTrue(res_ok["passed"], f"Expected parity pass: {res_ok}")

        res_strict = runner_mod.compare_three_way_runtimes(
            self.php_url,
            self.go_url,
            self.rust_url,
            [
                {
                    "name": "strict_protected_ts",
                    "method": "GET",
                    "uri": "/api/protected-ts",
                    "field_policies": {
                        "$.data[*].id": {"policy": "format", "pattern": r"^[1-9]\d*$"},
                        "$.data[*].timestamp": {"policy": "exact"},
                    },
                }
            ],
        )
        self.assertFalse(res_strict["passed"])
        self.assertTrue(any("timestamp" in m for m in res_strict["mismatches"]))

        res_down = runner_mod.compare_three_way_runtimes(
            self.php_url,
            self.go_url,
            "http://127.0.0.1:9",
            [{"name": "root", "method": "GET", "uri": "/"}],
            timeout=1.0,
        )
        self.assertFalse(res_down["passed"])
        self.assertTrue(any("connection blocked" in m for m in res_down["mismatches"]))

    def test_sse_inertia_409_and_websocket_rfc6455_handshake(self) -> None:
        parity = runner_mod.verify_streaming_inertia_proxy_parity(
            self.php_url,
            self.go_url,
            sse_uri="/stream",
            inertia_uri="/inertia/page",
            inertia_mismatch_version="stale-v0",
        )
        self.assertTrue(parity["passed"], f"SSE/Inertia 409 parity failed: {parity}")
        self.assertTrue(parity["checks"]["inertia_version_409"]["passed"])

        # Local mock RFC 6455 WebSocket upgrade responder
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        ws_port = srv_sock.getsockname()[1]

        def _ws_accept() -> None:
            conn, _ = srv_sock.accept()
            with conn:
                data = conn.recv(4096).decode("utf-8", errors="replace")
                key = ""
                for ln in data.splitlines():
                    if ln.lower().startswith("sec-websocket-key:"):
                        key = ln.split(":", 1)[1].strip()
                acc = base64.b64encode(
                    hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
                ).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {acc}\r\n\r\n"
                    ).encode("ascii")
                )

        t = threading.Thread(target=_ws_accept, daemon=True)
        t.start()
        try:
            ws_res = runner_mod.verify_websocket_handshake_and_broadcast_parity(f"ws://127.0.0.1:{ws_port}/app/test-key")
        finally:
            srv_sock.close()
        self.assertTrue(ws_res["passed"])
        self.assertTrue(ws_res["accept_verified"])

    def test_livewire_vcr_and_latency_query_gates(self) -> None:
        lw_ok = runner_mod.verify_livewire_snapshot_parity(
            {"components": [{"snapshot": {"data": {"count": 1}, "checksum": "php-hmac"}}]},
            {"components": [{"snapshot": {"data": {"count": 1}, "checksum": "rust-hmac"}}]},
        )
        self.assertTrue(lw_ok["passed"])

        vcr_bad = runner_mod.verify_outbound_vcr_cassette_parity(
            [{"method": "POST", "url": "https://api.stripe.com/v1/charges"}],
            [{"method": "POST", "url": "https://api.stripe.com/v1/refunds"}],
        )
        self.assertFalse(vcr_bad["passed"])

        gate_fail = runner_mod.verify_latency_and_query_budget_gates(
            [10.0, 12.0, 15.0],
            [11.0, 14.0, 50.0],
            max_p95_ratio=2.0,
            php_query_counts={"GET /api/orders": 3},
            target_query_counts={"GET /api/orders": 12},
            max_query_ratio=1.5,
        )
        self.assertFalse(gate_fail["passed"])
        self.assertEqual(len(gate_fail["violations"]), 2)

    def test_cookie_attributes_har_vcr_proxy_shadow_5xx_and_strict_ledger(self) -> None:
        # Multi-cookie comma split with Expires=Day, DD Mon YYYY + Max-Age/Path/Domain/Partitioned
        parsed_cookies = contracts_mod.parse_set_cookie_attributes(
            [
                "laravel_session=abc; Expires=Wed, 21 Oct 2026 07:28:00 GMT; Max-Age=7200; Path=/; HttpOnly; SameSite=Lax, XSRF-TOKEN=xyz; Path=/; Secure; Partitioned"
            ]
        )
        self.assertEqual(parsed_cookies["laravel_session"]["max_age"], 7200)
        self.assertEqual(parsed_cookies["laravel_session"]["path"], "/")
        self.assertTrue(parsed_cookies["laravel_session"]["httponly"])
        self.assertTrue(parsed_cookies["XSRF-TOKEN"]["partitioned"])
        self.assertEqual(
            contracts_mod.parse_content_disposition_filename("attachment; filename*=UTF-8''invoice%202026.pdf"),
            "invoice 2026.pdf",
        )

        # Template interpolation keeps {{id}} distinct from {id}
        self.assertEqual(runner_mod._resolve_template_vars("/api/orders/{{id}}", {"id": 42}), "/api/orders/42")

        # Outbound VCR proxy records & serves recorded responses
        vcr_url, stop_vcr, recorded = runner_mod.run_outbound_vcr_proxy(
            [{"method": "POST", "path": "/v1/charges", "status": 200, "body": '{"id":"ch_123"}'}]
        )
        try:
            cli = contracts_mod.HttpSessionClient()
            r = cli.execute(vcr_url, {"method": "POST", "uri": "/v1/charges", "json_body": {"amount": 100}})
            self.assertEqual(r["status"], 200)
            self.assertEqual(r["json"]["id"], "ch_123")
            self.assertEqual(len(recorded), 1)
        finally:
            stop_vcr()

        # Shadow replay fails when both backends return 5xx
        class _Err500(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"message":"Server Error"}')

            def log_message(self, *args) -> None:
                return

        srv_a = ThreadingHTTPServer(("127.0.0.1", 0), _Err500)
        srv_b = ThreadingHTTPServer(("127.0.0.1", 0), _Err500)
        ta = threading.Thread(target=srv_a.serve_forever, daemon=True)
        tb = threading.Thread(target=srv_b.serve_forever, daemon=True)
        ta.start()
        tb.start()
        try:
            sh = runner_mod.shadow_replay(
                f"http://127.0.0.1:{srv_a.server_address[1]}",
                f"http://127.0.0.1:{srv_b.server_address[1]}",
                ["/api/broken"],
            )
            self.assertEqual(sh["overall_status"], "failed")
        finally:
            srv_a.shutdown()
            srv_b.shutdown()
            srv_a.server_close()
            srv_b.server_close()
            ta.join(timeout=2)
            tb.join(timeout=2)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # HAR import redacts Authorization, Cookie, and sensitive JSON fields
            har_file = ws / "prod.har"
            har_file.write_text(
                json.dumps(
                    {
                        "log": {
                            "entries": [
                                {
                                    "request": {
                                        "method": "POST",
                                        "url": "https://app.example.com/api/login?api_key=secret123",
                                        "headers": [{"name": "Authorization", "value": "Bearer live_tok"}],
                                        "postData": {"text": '{"email":"a@b.com","password":"RealPass123"}'},
                                    },
                                    "response": {"status": 200},
                                }
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )
            cdir = ws / "contracts"
            imported = capture_mod.import_har_contracts(har_file, cdir)
            self.assertEqual(len(imported), 1)
            saved_c = json.loads((cdir / f"{imported[0]['contract_id']}.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_c["request"]["headers"]["Authorization"], "<redacted>")
            self.assertEqual(saved_c["request"]["query"]["api_key"], "<redacted>")
            self.assertEqual(saved_c["request"]["json_body"]["password"], "<redacted>")

            # Static sibling /api/orders/export must NOT mark /api/orders/{order} verified
            by_route = {("GET", "/api/orders/export"): [{"contract_id": "exp.1", "status": "verified"}]}
            self.assertEqual(report_mod._match_route_contracts(by_route, "GET", "/api/orders/{order}"), [])

            # Empty plan/ledger never reports verified
            (ws / ".laravel-migrate" / "verification").mkdir(parents=True)
            (ws / ".laravel-migrate" / "verification" / "security-scan.json").write_text(
                json.dumps({"framework": "laravel-go", "status": "verified", "passed": True}),
                encoding="utf-8",
            )
            self.assertIsNone(report_mod._resolve_ver_json(ws / ".laravel-migrate", "security-scan.json", "rust"))
            ledger_empty = report_mod.build_compatibility_ledger(ws)
            self.assertEqual(ledger_empty["summary"]["ledger_gate_status"], "unverified")

    def test_exact_spec_synthesis_live_broadcast_livewire_and_strict_vcr_parity(self) -> None:
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            audit_dir = ws / "audit"
            audit_dir.mkdir(parents=True)
            inv = {
                "routes": [
                    {"method": "POST", "uri": "api/auth/login", "controller": "AuthController@login", "middleware": []},
                    {"method": "POST", "uri": "api/auth/logout", "controller": "AuthController@logout", "middleware": ["auth:admin"]},
                    {"method": "GET", "uri": "api/superusers", "controller": "SuperuserController@index", "middleware": ["auth:admin", "verified", "role:root"]},
                    {"method": "POST", "uri": "api/superusers", "controller": "SuperuserController@store", "middleware": ["auth:admin", "role:root"]},
                    {"method": "GET", "uri": "api/superusers/{superuser}", "controller": "SuperuserController@show", "middleware": ["auth:admin"]},
                    {"method": "POST", "uri": "billing/save", "controller": "BillingController@save", "middleware": ["web", "auth"]},
                ],
                "model_details": {
                    "app/Models/User.php": {"class": "User", "table": "users", "hidden": ["password", "user_secret"]},
                    "app/Models/Superuser.php": {
                        "class": "Superuser",
                        "table": "superusers",
                        "primary_key": "uuid",
                        "route_key_name": "slug",
                        "hidden": ["internal_pin"],
                    },
                },
                "request_rules": {
                    "app/Http/Requests/StoreSuperuserRequest.php": {"handle": "required|string", "slug": "required|string"},
                    "app/Http/Requests/StoreUserRequest.php": {"user_extra": "required|string"},
                },
                "policies": [{"class": "SuperuserPolicy", "model": "Superuser"}],
                "filesystems": {"disks": {"public": {"driver": "local"}}},
                "webhooks": {"inbound_routes": [{"uri": "webhooks/stripe", "provider": "stripe"}]},
                "config_policies": {
                    "auth_config": {
                        "default_guard": "admin",
                        "guards": {"admin": {"driver": "sanctum", "provider": "admins"}},
                        "providers": {"admins": {"table": "admins", "model": "App\\Models\\Admin"}},
                    }
                },
                "data_compatibility": {"auth_tokens": {"sanctum_detected": True}},
            }
            db_info = {
                "effective_schema": {
                    "tables": {
                        "admins": {
                            "columns": {
                                "id": {"type": "INTEGER", "pk": 1, "notnull": True},
                                "username": {"type": "VARCHAR", "notnull": True},
                                "password": {"type": "VARCHAR", "notnull": True},
                            },
                            "primary_key": ["id"],
                        },
                        "users": {
                            "columns": {"id": {"type": "INTEGER", "pk": 1, "notnull": True}},
                            "primary_key": ["id"],
                        },
                        "superusers": {
                            "columns": {
                                "uuid": {"type": "VARCHAR", "pk": 1, "notnull": True},
                                "slug": {"type": "VARCHAR", "notnull": True},
                                "handle": {"type": "VARCHAR", "notnull": True},
                            },
                            "primary_key": ["uuid"],
                        },
                    }
                }
            }
            (audit_dir / "inventory.json").write_text(json.dumps(inv, indent=2), encoding="utf-8")
            (audit_dir / "database.json").write_text(json.dumps(db_info, indent=2), encoding="utf-8")

            spec = capture_mod.generate_three_way_spec_from_audit(audit_dir)
            req_by_name = {r["name"]: r for r in spec["requests"]}
            self.assertEqual(spec["auth_profile"]["login_col"], "username")
            self.assertEqual(spec["auth_profile"]["login_uri"], "/api/auth/login")
            self.assertIn("session_csrf_cookie_parity", req_by_name)
            self.assertIn("storage_expired_signature_403", req_by_name)
            self.assertIn("webhook_1_bad_sig_rejected", req_by_name)
            self.assertIn("unverified_superusers_get_403", req_by_name)
            self.assertIn("forbidden_policy_rbac_superusers_get_403", req_by_name)

            # Loose substring bug check: superusers GET must forbid internal_pin, NOT user_secret from users!
            su_auth = req_by_name["auth_superusers_200"]
            self.assertEqual(su_auth["forbid_fields"], ["internal_pin"])
            self.assertNotIn("user_secret", su_auth["forbid_fields"])

            # Handoff check: uses custom username login, /api/auth/login, and custom route key 'slug'
            login_step = next(s for s in spec["handoff_steps"] if s["name"] == "login_on_php")
            self.assertEqual(login_step["uri"], "/api/auth/login")
            self.assertIn("username", login_step["json_body"])
            create_su = next(s for s in spec["handoff_steps"] if s["name"] == "create_superusers_on_php")
            self.assertEqual(create_su["capture_id_from_json"], "slug")
            self.assertNotIn("user_extra", create_su["json_body"])

        # Live WebSocket RFC 6455 subscribe + broadcast delivery + /broadcasting/auth across PHP and Target
        def _recv_ws_client_frame(conn) -> str:
            hdr = conn.recv(2)
            if len(hdr) < 2:
                return "{}"
            plen = hdr[1] & 0x7F
            mask_k = conn.recv(4)
            data = b""
            while len(data) < plen:
                data += conn.recv(plen - len(data))
            return bytes(b ^ mask_k[i % 4] for i, b in enumerate(data)).decode("utf-8")

        def _send_ws_server_frame(conn, text: str) -> None:
            raw = text.encode("utf-8")
            conn.sendall(bytes([0x81, len(raw)]) + raw)

        def _start_ws_pair():
            socks = []
            ports = []
            for _ in range(2):
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.bind(("127.0.0.1", 0))
                s.listen(1)
                socks.append(s)
                ports.append(s.getsockname()[1])

            def _serve(srv):
                conn, _ = srv.accept()
                with conn:
                    req = conn.recv(4096).decode("utf-8", errors="replace")
                    key = next((ln.split(":", 1)[1].strip() for ln in req.splitlines() if ln.lower().startswith("sec-websocket-key:")), "")
                    acc = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()).decode("ascii")
                    conn.sendall((f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n").encode("ascii"))
                    sub_raw = _recv_ws_client_frame(conn)
                    sub_obj = json.loads(sub_raw)
                    ch = sub_obj["data"]["channel"]
                    _send_ws_server_frame(conn, json.dumps({"event": "pusher_internal:subscription_succeeded", "channel": ch}))
                    _send_ws_server_frame(conn, json.dumps({"event": "OrderCreated", "channel": ch, "data": {"order_id": 77}}))

            threads = [threading.Thread(target=_serve, args=(s,), daemon=True) for s in socks]
            for t in threads:
                t.start()
            return socks, ports, threads

        class _LivewireAndAuthHandler(BaseHTTPRequestHandler):
            mode = "php"
            def log_message(self, format: str, *args) -> None:
                return
            def do_GET(self) -> None:
                if self.path == "/counter":
                    snap = html.escape(json.dumps({"data": {"count": 1}, "checksum": f"{self.mode}-sum-1"}))
                    body = f'<html><meta name="csrf-token" content="tok-{self.mode}"><div wire:snapshot="{snap}"></div></html>'
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(body.encode("utf-8"))
                    return
                self.send_response(404)
                self.end_headers()
            def do_POST(self) -> None:
                ln = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(ln).decode("utf-8") if ln else "{}"
                if self.path == "/broadcasting/auth":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"auth": "appkey:validsig"}).encode("utf-8"))
                    return
                if self.path == "/livewire/update":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    req_j = json.loads(raw)
                    step_val = (req_j.get("components") or [{}])[0].get("updates", {}).get("count", 2)
                    self.wfile.write(json.dumps({"components": [{"effects": {"dispatches": [{"name": "updated"}]}, "data": {"count": step_val}}]}).encode("utf-8"))
                    return
                self.send_response(404)
                self.end_headers()

        class _TargetLWHandler(_LivewireAndAuthHandler):
            mode = "rust"

        lw_php = ThreadingHTTPServer(("127.0.0.1", 0), _LivewireAndAuthHandler)
        lw_tgt = ThreadingHTTPServer(("127.0.0.1", 0), _TargetLWHandler)
        t_php = threading.Thread(target=lw_php.serve_forever, daemon=True)
        t_tgt = threading.Thread(target=lw_tgt.serve_forever, daemon=True)
        t_php.start()
        t_tgt.start()
        ws_socks, ws_ports, ws_threads = _start_ws_pair()
        try:
            ws_live = runner_mod.verify_websocket_handshake_and_broadcast_parity(
                f"ws://127.0.0.1:{ws_ports[0]}/app/k",
                target_ws_url=f"ws://127.0.0.1:{ws_ports[1]}/app/k",
                auth_url=f"http://127.0.0.1:{lw_php.server_address[1]}/broadcasting/auth",
                target_auth_url=f"http://127.0.0.1:{lw_tgt.server_address[1]}/broadcasting/auth",
                channel_name="private-orders.77",
                expected_event="OrderCreated",
            )
            self.assertTrue(ws_live["passed"], ws_live)
            self.assertTrue(ws_live["broadcast_auth"]["passed"])
            self.assertTrue(ws_live["pubsub"]["passed"])

            lw_live = runner_mod.verify_livewire_snapshot_parity(
                php_url=f"http://127.0.0.1:{lw_php.server_address[1]}",
                target_url=f"http://127.0.0.1:{lw_tgt.server_address[1]}",
                component_uri="/counter",
                updates={"count": 5},
            )
            self.assertTrue(lw_live["passed"], lw_live)
            self.assertEqual(lw_live["target_payload"]["update_response"]["components"][0]["data"]["count"], 5)
        finally:
            for s in ws_socks:
                s.close()
            for t in ws_threads:
                t.join(timeout=2)
            lw_php.shutdown()
            lw_tgt.shutdown()
            lw_php.server_close()
            lw_tgt.server_close()
            t_php.join(timeout=2)
            t_tgt.join(timeout=2)

        # Outbound VCR cassette proxy + strict query/headers/body/order parity
        vcr_url, stop_vcr, recorded = runner_mod.run_outbound_vcr_proxy(
            [{"method": "POST", "path": "/v1/charges", "status": 200, "body": '{"id":"ch_1"}'}]
        )
        vcr_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            for tag_hdr in ("idem-1", "idem-1"):
                req = urllib.request.Request(
                    f"{vcr_url}/v1/charges?currency=usd&capture=true",
                    data=json.dumps({"amount": 2500, "source": "tok_visa"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Idempotency-Key": tag_hdr},
                    method="POST",
                )
                with vcr_opener.open(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
            vcr_ok = runner_mod.verify_outbound_vcr_cassette_parity([recorded[0]], [recorded[1]])
            self.assertTrue(vcr_ok["passed"], vcr_ok)

            # Query / header / body mismatches MUST fail even when method + path match!
            bad_query = dict(recorded[1], url="/v1/charges?currency=eur&capture=true", query={"currency": ["eur"], "capture": ["true"]})
            self.assertFalse(runner_mod.verify_outbound_vcr_cassette_parity([recorded[0]], [bad_query])["passed"])
            bad_hdr = dict(recorded[1], headers={**recorded[1]["headers"], "x-idempotency-key": "idem-999"})
            self.assertFalse(runner_mod.verify_outbound_vcr_cassette_parity([recorded[0]], [bad_hdr])["passed"])
            bad_body = dict(recorded[1], json_body={"amount": 9999, "source": "tok_visa"}, body='{"amount":9999}')
            self.assertFalse(runner_mod.verify_outbound_vcr_cassette_parity([recorded[0]], [bad_body])["passed"])
        finally:
            stop_vcr()


if __name__ == "__main__":
    unittest.main()
