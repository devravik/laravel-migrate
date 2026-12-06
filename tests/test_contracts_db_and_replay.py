"""Tests for M3 behaviour capture, database continuity/deltas, and differential replay."""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import sqlite3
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
    spec.loader.exec_module(mod)
    return mod


capture_mod = _load_module("behaviour_capture", "engine/behaviour-capture/capture.py")
db_mod = _load_module("db_comparator", "engine/database-comparator/compare_database.py")
runner_mod = _load_module("diff_runner", "engine/differential-runner/runner.py")


class _MockServerHandler(BaseHTTPRequestHandler):
    mode = "source"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/webhooks/stripe":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b""
            sig = self.headers.get("X-Webhook-Signature", "")
            expected = "sha256=" + hmac.new(b"whsec_test_key", raw, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expected):
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Dispatched-Mails", "OrderReceipt")
            self.send_header("X-Dispatched-Notifications", "PaidNotice")
            if self.mode == "source":
                self.send_header("X-Dispatched-Webhooks", "BillingSync")
            self.end_headers()
            self.wfile.write(b'{"accepted":true}')
            return

        if self.path == "/api/orders":
            payload = {
                "data": [{"id": 1 if self.mode == "source" else 99, "total": 42, "created_at": "2026-01-01"}],
                "count": 1,
            }
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", "laravel_session=TOP_SECRET_COOKIE")
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/old-home":
            self.send_response(302)
            self.send_header("Location", "/dashboard")
            self.end_headers()
            return

        if self.path == "/api/me":
            auth_hdr = self.headers.get("Authorization", "")
            cookie_hdr = self.headers.get("Cookie", "")
            if "Bearer " not in auth_hdr or "session=ok" not in cookie_hdr:
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"message":"Unauthenticated."}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Dispatched-Jobs", "AuditProfileRead")
            self.end_headers()
            self.wfile.write(b'{"user":"ada","role":"admin"}')
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/api/login":
            token = "src-tok" if self.mode == "source" else "tgt-tok"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", "session=ok; Path=/; HttpOnly")
            self.send_header("X-Dispatched-Jobs", "RecordLogin")
            self.end_headers()
            self.wfile.write(json.dumps({"token": token}).encode("utf-8"))
            return

        if self.path == "/api/logout":
            self.send_response(204)
            self.end_headers()
            return

        if self.path == "/webhooks/stripe":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b""
            sig = self.headers.get("X-Webhook-Signature", "")
            expected = "sha256=" + hmac.new(b"whsec_test_key", raw, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expected):
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Dispatched-Mails", "OrderReceipt")
            self.send_header("X-Dispatched-Notifications", "PaidNotice")
            if self.mode == "source":
                self.send_header("X-Dispatched-Webhooks", "BillingSync")
            self.end_headers()
            self.wfile.write(b'{"accepted":true}')
            return

        if self.path == "/api/orders":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            req_json = json.loads(raw.decode("utf-8"))
            if not req_json.get("sku"):
                err = {"message": "Validation error", "errors": {"sku": ["required"], "qty": ["min"]}}
                body = json.dumps(err).encode("utf-8")
                self.send_response(422)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
        self.send_response(201)
        self.end_headers()


def _init_sqlite_db(path: Path, extra_col: bool = False) -> None:
    conn = sqlite3.connect(path)
    try:
        cols = "id INTEGER PRIMARY KEY, sku TEXT NOT NULL, qty INTEGER NOT NULL, updated_at TEXT"
        if extra_col:
            cols += ", note TEXT"
        conn.execute(f"CREATE TABLE orders ({cols})")
        conn.execute("INSERT INTO orders (id, sku, qty, updated_at) VALUES (1, 'SKU-1', 2, '2026-01-01')")
        conn.commit()
    finally:
        conn.close()


class TestM3ContractsDbAndReplay(unittest.TestCase):
    def test_live_http_capture_and_differential_replay(self) -> None:
        class SourceHandler(_MockServerHandler):
            mode = "source"

        class TargetHandler(_MockServerHandler):
            mode = "target"

        src_srv = ThreadingHTTPServer(("127.0.0.1", 0), SourceHandler)
        tgt_srv = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
        src_thread = threading.Thread(target=src_srv.serve_forever, daemon=True)
        tgt_thread = threading.Thread(target=tgt_srv.serve_forever, daemon=True)
        src_thread.start()
        tgt_thread.start()

        try:
            src_url = f"http://127.0.0.1:{src_srv.server_port}"
            tgt_url = f"http://127.0.0.1:{tgt_srv.server_port}"
            with tempfile.TemporaryDirectory() as tmp:
                contracts_dir = Path(tmp) / "contracts"

                c1 = capture_mod.capture_http_scenario(
                    src_url,
                    {
                        "contract_id": "orders.index.v1",
                        "method": "GET",
                        "uri": "/api/orders",
                        "field_policies": {
                            "$.data[0].id": {"policy": "format", "pattern": r"^\d+$"},
                        },
                    },
                    contracts_dir,
                )
                c2 = capture_mod.capture_http_scenario(
                    src_url,
                    {"contract_id": "home.redirect.v1", "method": "GET", "uri": "/old-home"},
                    contracts_dir,
                )
                c3 = capture_mod.capture_http_scenario(
                    src_url,
                    {
                        "contract_id": "orders.invalid.v1",
                        "method": "POST",
                        "uri": "/api/orders",
                        "json_body": {},
                    },
                    contracts_dir,
                )
                self.assertEqual([c1["status"], c2["status"], c3["status"]], [200, 302, 422])

                # Verify Set-Cookie secret was redacted in stored contract
                saved_text = (contracts_dir / "orders.index.v1.json").read_text(encoding="utf-8")
                self.assertNotIn("TOP_SECRET_COOKIE", saved_text)

                diff_out = Path(tmp) / "verification" / "differential-results.json"
                summary = runner_mod.replay_all(contracts_dir, tgt_url, diff_out)
                self.assertEqual(summary["overall_status"], "verified", summary)
                self.assertEqual(summary["total"], 3)
                self.assertTrue(diff_out.is_file())
        finally:
            src_srv.shutdown()
            tgt_srv.shutdown()
            src_srv.server_close()
            tgt_srv.server_close()

    def test_sqlite_schema_continuity_and_delta_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            src_db = ws / "src.sqlite"
            tgt_db = ws / "tgt.sqlite"
            _init_sqlite_db(src_db)
            _init_sqlite_db(tgt_db)

            src_before = db_mod.snapshot_sqlite(src_db)
            tgt_before = db_mod.snapshot_sqlite(tgt_db)
            self.assertTrue(db_mod.compare_schemas(src_before["schema"], tgt_before["schema"])["compatible"])

            # Apply identical logical insert with different updated_at timestamp
            for db_file, ts in ((src_db, "2026-02-01"), (tgt_db, "2026-02-02")):
                conn = sqlite3.connect(db_file)
                conn.execute(
                    "INSERT INTO orders (id, sku, qty, updated_at) VALUES (2, 'SKU-2', 5, ?)",
                    (ts,),
                )
                conn.commit()
                conn.close()

            src_after = db_mod.snapshot_sqlite(src_db)
            tgt_after = db_mod.snapshot_sqlite(tgt_db)
            src_delta = db_mod.compute_delta(src_before, src_after)
            tgt_delta = db_mod.compute_delta(tgt_before, tgt_after)

            # By default, updated_at difference MUST fail parity (zero silent column ignores)
            strict_cmp = db_mod.compare_deltas(src_delta, tgt_delta)
            self.assertFalse(strict_cmp["parity"])
            self.assertIn("orders", strict_cmp["discrepancies"])

            # Ignored policy without an explicit reason must also fail
            bad_policy_cmp = db_mod.compare_deltas(
                src_delta, tgt_delta, column_policies={"orders.updated_at": {"mode": "ignored"}}
            )
            self.assertFalse(bad_policy_cmp["parity"])
            self.assertTrue(bad_policy_cmp["policy_errors"])

            # Explicit per-table/per-column policy with reason succeeds & records audit trail
            delta_cmp = db_mod.compare_deltas(
                src_delta,
                tgt_delta,
                column_policies={
                    "orders.updated_at": {
                        "mode": "ignored",
                        "reason": "server wall-clock write time normalized for parity test",
                    }
                },
            )
            self.assertTrue(delta_cmp["parity"])
            self.assertEqual(delta_cmp["applied_column_policies"][0]["column"], "orders.updated_at")
            self.assertEqual(delta_cmp["applied_column_policies"][0]["affected_row_count"], 1)

            # Protected columns (PK/FK/tenant/financial) cannot be ignored or tolerance-smoothed without explicit override + approver
            prot_src = {"orders": {"inserted": [{"id": 1, "tenant_id": 100, "total": "10.00", "updated_at": "2026-01-01T00:00:00Z"}], "updated": [], "deleted": []}}
            prot_tgt = {"orders": {"inserted": [{"id": 1, "tenant_id": 200, "total": "10.00", "updated_at": "2026-01-01T00:00:00Z"}], "updated": [], "deleted": []}}
            prot_fail = db_mod.compare_deltas(
                prot_src, prot_tgt, column_policies={"orders.tenant_id": {"mode": "ignored", "reason": "trying to hide mismatch"}}
            )
            self.assertFalse(prot_fail["parity"])
            self.assertTrue(prot_fail["policy_errors"])

            prot_tol_fail = db_mod.compare_deltas(
                {"orders": {"inserted": [{"id": 1, "total": "10.00"}], "updated": [], "deleted": []}},
                {"orders": {"inserted": [{"id": 1, "total": "10.01"}], "updated": [], "deleted": []}},
                column_policies={"orders.total": {"mode": "tolerance", "max_delta": "0.02", "reason": "trying to hide cent drift"}},
            )
            self.assertFalse(prot_tol_fail["parity"])
            self.assertTrue(prot_tol_fail["policy_errors"])

            # Decimal monetary tolerance works ONLY with full immutable approval_record (expires_at, migration_run, currency, max_affected_rows)
            prot_tol_ok = db_mod.compare_deltas(
                {"orders": {"inserted": [{"id": 1, "total": "10.00"}], "updated": [], "deleted": []}},
                {"orders": {"inserted": [{"id": 1, "total": "10.01"}], "updated": [], "deleted": []}},
                allow_protected_overrides=True,
                column_policies={
                    "orders.total": {
                        "mode": "tolerance",
                        "max_delta": "0.02",
                        "approval_record": {
                            "approved_by": "finance-lead",
                            "reason": "fx rounding explicitly approved",
                            "column": "orders.total",
                            "migration_run": "mig-2026-12-05",
                            "expires_at": "2099-01-01T00:00:00Z",
                            "currency": "USD",
                            "max_affected_rows": 5,
                        },
                    }
                },
            )
            self.assertTrue(prot_tol_ok["parity"], prot_tol_ok)
            self.assertEqual(prot_tol_ok["applied_column_policies"][0]["suppressed_mismatches_count"], 1)
            self.assertEqual(len(prot_tol_ok["applied_column_policies"][0]["suppressed_sample_diffs"]), 1)

            # Expired approval_record, missing currency on financial column, and max_affected_rows exceeded must all fail!
            expired_fail = db_mod.compare_deltas(
                {"orders": {"inserted": [{"id": 1, "total": "10.00"}], "updated": [], "deleted": []}},
                {"orders": {"inserted": [{"id": 1, "total": "10.01"}], "updated": [], "deleted": []}},
                allow_protected_overrides=True,
                column_policies={
                    "orders.total": {
                        "mode": "tolerance",
                        "max_delta": "0.02",
                        "approval_record": {
                            "approved_by": "finance-lead",
                            "reason": "old approval",
                            "column": "orders.total",
                            "migration_run": "mig-1",
                            "expires_at": "2020-01-01T00:00:00Z",
                            "currency": "USD",
                            "max_affected_rows": 5,
                        },
                    }
                },
            )
            self.assertFalse(expired_fail["parity"])
            self.assertTrue(any("expired" in e for e in expired_fail["policy_errors"]), expired_fail["policy_errors"])

            max_rows_fail = db_mod.compare_deltas(
                {"orders": {"inserted": [{"id": 1, "total": "10.00"}, {"id": 2, "total": "20.00"}], "updated": [], "deleted": []}},
                {"orders": {"inserted": [{"id": 1, "total": "10.01"}, {"id": 2, "total": "20.01"}], "updated": [], "deleted": []}},
                allow_protected_overrides=True,
                column_policies={
                    "orders.total": {
                        "mode": "tolerance",
                        "max_delta": "0.02",
                        "approval_record": {
                            "approved_by": "finance-lead",
                            "reason": "limit 1 row",
                            "column": "orders.total",
                            "migration_run": "mig-2",
                            "expires_at": "2099-01-01T00:00:00Z",
                            "currency": "USD",
                            "max_affected_rows": 1,
                        },
                    }
                },
            )
            self.assertFalse(max_rows_fail["parity"])
            self.assertTrue(any("max_affected_rows" in e for e in max_rows_fail["policy_errors"]), max_rows_fail["policy_errors"])

            # Patternless deterministic policy & negative/NaN tolerance must also fail
            bad_det = db_mod.compare_deltas(
                prot_src, prot_tgt, column_policies={"orders.updated_at": {"mode": "deterministic"}}
            )
            self.assertFalse(bad_det["parity"])
            self.assertTrue(bad_det["policy_errors"])
            bad_tol = db_mod.compare_deltas(
                prot_src, prot_tgt, column_policies={"orders.updated_at": {"mode": "tolerance", "max_delta": -1}}
            )
            self.assertFalse(bad_tol["parity"])
            self.assertTrue(bad_tol["policy_errors"])

            # Transform/regex deterministic policy uses fullmatch + 1-to-1 bijection across rows
            det_ok = db_mod.compare_deltas(
                src_delta,
                {"orders": {"inserted": [{"id": 2, "sku": "SKU-2", "qty": 5, "updated_at": "2026-02-09"}], "updated": [], "deleted": []}},
                column_policies={"orders.updated_at": {"mode": "deterministic", "pattern": r"^\d{4}-\d{2}-\d{2}$", "reason": "date stamp"}},
            )
            self.assertTrue(det_ok["parity"], det_ok)
            self.assertEqual(det_ok["applied_column_policies"][0]["suppressed_mismatches_count"], 1)

            # Many-to-one mapping in deterministic policy must fail bijection check
            det_non_bijective = db_mod.compare_deltas(
                {
                    "orders": {
                        "inserted": [
                            {"id": 1, "display_code": "A1"},
                            {"id": 2, "display_code": "A2"},
                        ],
                        "updated": [],
                        "deleted": [],
                    }
                },
                {
                    "orders": {
                        "inserted": [
                            {"id": 1, "display_code": "B1"},
                            {"id": 2, "display_code": "B1"},
                        ],
                        "updated": [],
                        "deleted": [],
                    }
                },
                column_policies={"orders.display_code": {"mode": "deterministic", "pattern": r"^[A-Z]\d+$", "reason": "re-indexed display code"}},
            )
            self.assertFalse(det_non_bijective["parity"])

            # Semantic protected columns (merchant_reference, billing_value, account_owner) must be blocked without override
            for p_col in ("merchant_reference", "billing_value", "account_owner"):
                sem_fail = db_mod.compare_deltas(
                    {"orders": {"inserted": [{"id": 1, p_col: "X1"}], "updated": [], "deleted": []}},
                    {"orders": {"inserted": [{"id": 1, p_col: "Y1"}], "updated": [], "deleted": []}},
                    column_policies={f"orders.{p_col}": {"mode": "ignored", "reason": "hide"}},
                )
                self.assertFalse(sem_fail["parity"], p_col)
                self.assertTrue(sem_fail["policy_errors"], p_col)

            # Currency mismatch (10.00 USD vs 10.01 INR) must fail tolerance even if currency column were masked, and approved currency must match rows
            curr_fail = db_mod.compare_deltas(
                {"orders": {"inserted": [{"id": 1, "total": "10.00", "currency": "USD"}], "updated": [], "deleted": []}},
                {"orders": {"inserted": [{"id": 1, "total": "10.01", "currency": "INR"}], "updated": [], "deleted": []}},
                allow_protected_overrides=True,
                column_policies={
                    "orders.currency": {
                        "mode": "ignored",
                        "approval_record": {
                            "approved_by": "cfo",
                            "reason": "attempt to mask currency",
                            "column": "orders.currency",
                            "migration_run": "mig-3",
                            "expires_at": "2099-01-01T00:00:00Z",
                            "max_affected_rows": 5,
                        },
                    },
                    "orders.total": {
                        "mode": "tolerance",
                        "max_delta": "0.02",
                        "approval_record": {
                            "approved_by": "cfo",
                            "reason": "rounding",
                            "column": "orders.total",
                            "migration_run": "mig-3",
                            "expires_at": "2099-01-01T00:00:00Z",
                            "currency": "USD",
                            "max_affected_rows": 5,
                        },
                    },
                },
            )
            self.assertFalse(curr_fail["parity"])
            self.assertTrue(any("currency/unit mismatch" in e for e in curr_fail["policy_errors"]), curr_fail["policy_errors"])

            # Explicit mapping_manifest validates exact deterministic transformations
            manifest_ok = db_mod.compare_deltas(
                {"orders": {"inserted": [{"id": 1, "display_code": "OLD-1"}], "updated": [], "deleted": []}},
                {"orders": {"inserted": [{"id": 1, "display_code": "NEW-9"}], "updated": [], "deleted": []}},
                column_policies={
                    "orders.display_code": {
                        "mode": "deterministic",
                        "pattern": r"^(OLD|NEW)-\d+$",
                        "mapping_manifest": {"OLD-1": "NEW-9"},
                        "reason": "explicit code table mapping",
                    }
                },
            )
            self.assertTrue(manifest_ok["parity"], manifest_ok)
            self.assertEqual(manifest_ok["applied_column_policies"][0]["mapping_verification_mode"], "manifest")

            # Introduce schema drift on another DB and confirm detection
            drifted_db = ws / "drifted.sqlite"
            _init_sqlite_db(drifted_db, extra_col=True)
            drifted_snap = db_mod.snapshot_sqlite(drifted_db)
            schema_cmp = db_mod.compare_schemas(src_before["schema"], drifted_snap["schema"])
            self.assertFalse(schema_cmp["compatible"])
            self.assertIn("orders", schema_cmp["table_diffs"])

    def test_postgres_and_mysql_ddl_parsing_and_output_flag(self) -> None:
        pg_ddl = """
        CREATE TABLE public.users (
            id bigint NOT NULL,
            email character varying(255) NOT NULL
        );
        ALTER TABLE ONLY public.users
            ADD CONSTRAINT users_pkey PRIMARY KEY (id);

        CREATE TABLE public.orders (
            id bigint NOT NULL,
            user_id bigint NOT NULL,
            total numeric(10,2) NOT NULL
        );
        ALTER TABLE ONLY public.orders
            ADD CONSTRAINT orders_pkey PRIMARY KEY (id);
        ALTER TABLE ONLY public.orders
            ADD CONSTRAINT orders_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id);
        """
        mysql_ddl = """
        CREATE TABLE `users` (
          `id` bigint NOT NULL,
          `email` varchar(255) NOT NULL,
          PRIMARY KEY (`id`)
        );
        CREATE TABLE `orders` (
          `id` bigint NOT NULL,
          `user_id` bigint NOT NULL,
          `total` numeric(10,2) NOT NULL,
          PRIMARY KEY (`id`),
          CONSTRAINT `orders_user_id_fkey` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`)
        );
        """
        pg_schema = db_mod.parse_sql_ddl_schema(pg_ddl, dialect="pgsql")
        my_schema = db_mod.parse_sql_ddl_schema(mysql_ddl, dialect="mysql")
        self.assertEqual(pg_schema["orders"]["primary_key"], ["id"])
        self.assertEqual(pg_schema["orders"]["foreign_keys"][0]["table"], "users")
        self.assertTrue(db_mod.compare_schemas(pg_schema, my_schema)["compatible"])

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            pg_file = ws / "pg.sql"
            pg_json = ws / "pg.json"
            out_file = ws / "schema-parity.json"
            pg_file.write_text(pg_ddl, encoding="utf-8")

            rc_parse = db_mod.main(
                ["parse-ddl", "--sql", str(pg_file), "--dialect", "pgsql", "--output", str(pg_json)]
            )
            self.assertEqual(rc_parse, 0)
            rc_cmp = db_mod.main(
                ["compare-schemas", "--source", str(pg_json), "--target", str(pg_json), "--output", str(out_file)]
            )
            self.assertEqual(rc_cmp, 0)
            self.assertTrue(json.loads(out_file.read_text(encoding="utf-8"))["compatible"])

    def test_authenticated_workflow_side_effects_and_cli_parity(self) -> None:
        class SourceHandler(_MockServerHandler):
            mode = "source"

        class TargetHandler(_MockServerHandler):
            mode = "target"

        src_srv = ThreadingHTTPServer(("127.0.0.1", 0), SourceHandler)
        tgt_srv = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
        threading.Thread(target=src_srv.serve_forever, daemon=True).start()
        threading.Thread(target=tgt_srv.serve_forever, daemon=True).start()

        try:
            src_url = f"http://127.0.0.1:{src_srv.server_port}"
            tgt_url = f"http://127.0.0.1:{tgt_srv.server_port}"
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                contracts_dir = ws / "contracts"

                workflow = {
                    "contract_id": "auth.session.workflow.v1",
                    "feature": "auth",
                    "steps": [
                        {"name": "unauth_blocked", "method": "GET", "uri": "/api/me"},
                        {
                            "name": "login",
                            "method": "POST",
                            "uri": "/api/login",
                            "json_body": {"email": "ada@example.com"},
                            "extract": {"api_token": "json:token"},
                            "field_policies": {
                                "$.token": {"policy": "format", "pattern": r"^(src|tgt)-tok$"},
                            },
                        },
                        {
                            "name": "me_authenticated",
                            "method": "GET",
                            "uri": "/api/me",
                            "headers": {"Authorization": "Bearer {{api_token}}"},
                        },
                        {"name": "logout", "method": "POST", "uri": "/api/logout"},
                    ],
                }
                cap = capture_mod.capture_http_scenario(src_url, workflow, contracts_dir)
                self.assertEqual(cap["kind"], "workflow")
                self.assertEqual(cap["steps"], 4)
                wf_data = json.loads((contracts_dir / "auth.session.workflow.v1.json").read_text(encoding="utf-8"))
                self.assertEqual(
                    [s["expected_response"]["status"] for s in wf_data["steps"]],
                    [401, 200, 200, 204],
                )

                # CLI contract parity
                capture_mod.capture_cli_scenario(
                    [sys.executable, "-c", 'import json; print(json.dumps({"ok": True, "count": 3}))'],
                    cwd=ws,
                    contracts_dir=contracts_dir,
                    contract_id="console.status.v1",
                    feature="console",
                    target_command=[
                        sys.executable,
                        "-c",
                        'import json; print(json.dumps({"ok": True, "count": 99}))',
                    ],
                )

                summary = runner_mod.replay_all(contracts_dir, target_url=tgt_url, target_cwd=ws)
                self.assertEqual(summary["overall_status"], "verified", summary)
                self.assertEqual(summary["total"], 2)
        finally:
            src_srv.shutdown()
            tgt_srv.shutdown()
            src_srv.server_close()
            tgt_srv.server_close()

    def test_hmac_webhook_mail_side_effects_and_from_audit_cli_contracts(self) -> None:
        class SourceHandler(_MockServerHandler):
            mode = "source"

        class TargetMissingWebhookHandler(_MockServerHandler):
            mode = "target"

        src_srv = ThreadingHTTPServer(("127.0.0.1", 0), SourceHandler)
        tgt_srv = ThreadingHTTPServer(("127.0.0.1", 0), TargetMissingWebhookHandler)
        threading.Thread(target=src_srv.serve_forever, daemon=True).start()
        threading.Thread(target=tgt_srv.serve_forever, daemon=True).start()

        prev_env = os.environ.get("TEST_WH_SECRET")
        os.environ["TEST_WH_SECRET"] = "whsec_test_key"
        try:
            src_url = f"http://127.0.0.1:{src_srv.server_port}"
            tgt_url = f"http://127.0.0.1:{tgt_srv.server_port}"
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                contracts_dir = ws / "contracts"

                cap = capture_mod.capture_http_scenario(
                    src_url,
                    {
                        "contract_id": "webhooks.stripe.v1",
                        "feature": "webhooks",
                        "method": "POST",
                        "uri": "/webhooks/stripe",
                        "json_body": {"event": "invoice.paid"},
                        "hmac": {
                            "header": "X-Webhook-Signature",
                            "secret_env": "TEST_WH_SECRET",
                            "prefix": "sha256=",
                        },
                    },
                    contracts_dir,
                )
                self.assertEqual(cap["status"], 200)
                stored = json.loads((contracts_dir / "webhooks.stripe.v1.json").read_text(encoding="utf-8"))
                self.assertNotIn("whsec_test_key", json.dumps(stored))
                self.assertIn("BillingSync", stored["expected_response"]["side_effects"])
                self.assertIn("OrderReceipt", stored["expected_response"]["side_effects"])

                # Source server passes all side effects
                ok_res = runner_mod.replay_all(contracts_dir, target_url=src_url)
                self.assertEqual(ok_res["overall_status"], "verified", ok_res)

                # Target server missing X-Dispatched-Webhooks: BillingSync must fail
                fail_res = runner_mod.replay_all(contracts_dir, target_url=tgt_url)
                self.assertEqual(fail_res["overall_status"], "failed", fail_res)
                self.assertIn("BillingSync", fail_res["results"][0]["mismatches"][0])

                # from-audit auto-synthesizes CLI contracts from command_details
                audit_dir = ws / "audit"
                src_dir = ws / "php-src"
                audit_dir.mkdir()
                src_dir.mkdir()
                (audit_dir / "inventory.json").write_text(
                    json.dumps(
                        {
                            "routes": [],
                            "requests": [],
                            "command_details": [
                                {"file": "app/Console/Commands/Sync.php", "name": "orders:sync", "signature": "orders:sync"}
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                (audit_dir / "database.json").write_text(json.dumps({"created_tables": []}), encoding="utf-8")
                synthesized = capture_mod.extract_contracts_from_audit(audit_dir, src_dir, ws / "audit_contracts")
                self.assertEqual(len(synthesized), 1)
                self.assertEqual(synthesized[0]["method"], "CLI")
                self.assertEqual(synthesized[0]["uri"], "orders:sync")
        finally:
            if prev_env is None:
                os.environ.pop("TEST_WH_SECRET", None)
            else:
                os.environ["TEST_WH_SECRET"] = prev_env
            src_srv.shutdown()
            tgt_srv.shutdown()
            src_srv.server_close()
            tgt_srv.server_close()

    def test_migration_history_replication_and_order_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_migs = ws / "php" / "database" / "migrations"
            go_migs = ws / "go" / "database" / "migrations"
            php_migs.mkdir(parents=True)
            go_migs.mkdir(parents=True)

            (php_migs / "2021_01_01_000000_create_users_table.php").write_text("<?php\n", encoding="utf-8")
            (php_migs / "2022_05_10_000000_add_role_to_users.php").write_text("<?php\n", encoding="utf-8")

            # Target replicates both in exact order + adds migrations.go registry + new future migration
            (go_migs / "migrations.go").write_text("package migrations\n", encoding="utf-8")
            (go_migs / "2021_01_01_000000_create_users_table.go").write_text("package migrations\n", encoding="utf-8")
            (go_migs / "2022_05_10_000000_add_role_to_users.go").write_text("package migrations\n", encoding="utf-8")
            (go_migs / "2026_12_05_000000_add_go_feature_flag.go").write_text("package migrations\n", encoding="utf-8")

            out_ok = ws / "mig-ok.json"
            rc_ok = db_mod.main(
                [
                    "compare-migrations",
                    "--source-dir",
                    str(ws / "php"),
                    "--target-dir",
                    str(ws / "go"),
                    "--output",
                    str(out_ok),
                ]
            )
            self.assertEqual(rc_ok, 0)
            ok_data = json.loads(out_ok.read_text(encoding="utf-8"))
            self.assertTrue(ok_data["compatible"])
            self.assertEqual(ok_data["extra_in_target"], ["2026_12_05_000000_add_go_feature_flag"])

            # Missing historical migration must fail
            (go_migs / "2022_05_10_000000_add_role_to_users.go").unlink()
            rc_miss = db_mod.main(
                ["compare-migrations", "--source-dir", str(ws / "php"), "--target-dir", str(ws / "go")]
            )
            self.assertEqual(rc_miss, 1)

            # Out-of-order / new migration inserted before historical migration must fail
            bad_order = db_mod.verify_migration_history(
                ["2021_01_01_000000_a", "2022_05_10_000000_b"],
                ["2022_05_10_000000_b", "2021_01_01_000000_a"],
            )
            self.assertFalse(bad_order["compatible"])
            self.assertFalse(bad_order["order_preserved"])

    def test_strict_laravel_json_pagination_decimal_and_header_parity(self) -> None:
        src_port_holder = {}

        class StrictHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/api/invoices":
                    body = json.dumps(
                        {
                            "data": [{"id": 1, "amount": "19.90", "tags": []}],
                            "links": {"first": "/api/invoices?page=1"},
                            "meta": {"current_page": 1, "total": 1},
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Access-Control-Allow-Origin", "https://app.example.com")
                    self.send_header("Set-Cookie", "laravel_session=xyz; HttpOnly; SameSite=Lax")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), StrictHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}"
            with tempfile.TemporaryDirectory() as tmp:
                contracts_dir = Path(tmp) / "contracts"
                cap = capture_mod.capture_http_scenario(
                    url,
                    {
                        "contract_id": "invoices.index.v1",
                        "feature": "invoices",
                        "method": "GET",
                        "uri": "/api/invoices",
                        "required_headers": ["Access-Control-Allow-Origin"],
                    },
                    contracts_dir,
                )
                self.assertEqual(cap["status"], 200)
                contract = json.loads((contracts_dir / "invoices.index.v1.json").read_text(encoding="utf-8"))
                self.assertEqual(contract["expected_response"]["pagination_keys"], ["data", "links", "meta"])
                self.assertEqual(
                    contract["expected_response"]["expected_headers"]["access-control-allow-origin"],
                    "https://app.example.com",
                )
                self.assertTrue(contract["expected_response"]["expected_cookie_attributes"]["laravel_session"]["httponly"])

                # Exact replay passes
                ok = runner_mod.replay_all(contracts_dir, target_url=url)
                self.assertEqual(ok["overall_status"], "verified", ok)

                # Simulate Go nil-slice, float precision loss, missing CORS header, and wrong SameSite cookie
                bad_body = json.dumps(
                    {
                        "data": [{"id": 9, "amount": 19.9, "tags": None}],
                        "links": {"first": "/api/invoices?page=1"},
                        "meta": {"current_page": 1, "total": 1},
                    }
                )
                bad_eval = runner_mod.evaluate_response(
                    contract,
                    200,
                    {"content-type": "application/json", "cache-control": "no-store"},
                    bad_body,
                    actual_set_cookies=["laravel_session=new; SameSite=None"],
                )
                self.assertEqual(bad_eval["status"], "failed")
                joined = "\n".join(bad_eval["mismatches"])
                self.assertIn("nil slice", joined)
                self.assertIn("decimal formatting mismatch", joined)
                self.assertIn("access-control-allow-origin", joined)
                self.assertIn("cookie 'laravel_session' flag 'httponly' mismatch", joined)

                # 422 envelope requires message + errors
                eval_422 = runner_mod.evaluate_response(
                    {
                        "contract_id": "v422",
                        "feature": "invoices",
                        "method": "POST",
                        "uri": "/api/invoices",
                        "expected_response": {
                            "status": 422,
                            "require_validation_envelope": True,
                            "validation_error_keys": ["email"],
                        },
                    },
                    422,
                    {"content-type": "application/json"},
                    json.dumps({"errors": {"email": ["required"]}}),
                )
                self.assertEqual(eval_422["status"], "failed")
                self.assertIn("{message, errors}", eval_422["mismatches"][0])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_applied_migrations_table_reconciliation_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            src_db = ws / "src.sqlite"
            tgt_db = ws / "tgt.sqlite"
            php_dir = ws / "php"
            go_dir = ws / "go"
            (php_dir / "database" / "migrations").mkdir(parents=True)
            (go_dir / "database" / "migrations").mkdir(parents=True)
            (php_dir / "database" / "migrations" / "2021_01_01_000000_create_users_table.php").write_text("<?php\n", encoding="utf-8")
            (php_dir / "database" / "migrations" / "2022_05_10_000000_add_role_to_users.php").write_text("<?php\n", encoding="utf-8")
            (go_dir / "database" / "migrations" / "2021_01_01_000000_create_users_table.go").write_text("package m\n", encoding="utf-8")
            (go_dir / "database" / "migrations" / "2022_05_10_000000_add_role_to_users.go").write_text("package m\n", encoding="utf-8")

            for db_path, include_second in ((src_db, True), (tgt_db, True)):
                conn = sqlite3.connect(db_path)
                conn.execute("CREATE TABLE migrations (id INTEGER PRIMARY KEY, migration TEXT, batch INTEGER)")
                conn.execute("INSERT INTO migrations (migration, batch) VALUES ('2021_01_01_000000_create_users_table', 1)")
                if include_second:
                    conn.execute("INSERT INTO migrations (migration, batch) VALUES ('2022_05_10_000000_add_role_to_users', 1)")
                conn.commit()
                conn.close()

            src_snap = ws / "src-snap.json"
            tgt_snap = ws / "tgt-snap.json"
            db_mod.snapshot_sqlite(src_db, src_snap)
            db_mod.snapshot_sqlite(tgt_db, tgt_snap)

            out_ok = ws / "applied-ok.json"
            rc_ok = db_mod.main(
                [
                    "compare-applied-migrations",
                    "--source",
                    str(src_snap),
                    "--target",
                    str(tgt_snap),
                    "--source-dir",
                    str(php_dir),
                    "--output",
                    str(out_ok),
                ]
            )
            self.assertEqual(rc_ok, 0)
            ok_data = json.loads(out_ok.read_text(encoding="utf-8"))
            self.assertTrue(ok_data["compatible"])
            self.assertEqual(ok_data["missing_in_target_db"], [])

            # Remove second row in target DB -> must fail both compare-applied-migrations and compare-migrations with snapshots
            conn = sqlite3.connect(tgt_db)
            conn.execute("DELETE FROM migrations WHERE migration = '2022_05_10_000000_add_role_to_users'")
            conn.commit()
            conn.close()
            db_mod.snapshot_sqlite(tgt_db, tgt_snap)

            out_bad = ws / "applied-bad.json"
            rc_bad = db_mod.main(
                [
                    "compare-applied-migrations",
                    "--source",
                    str(src_snap),
                    "--target",
                    str(tgt_snap),
                    "--output",
                    str(out_bad),
                ]
            )
            self.assertEqual(rc_bad, 1)
            bad_data = json.loads(out_bad.read_text(encoding="utf-8"))
            self.assertFalse(bad_data["compatible"])
            self.assertEqual(bad_data["missing_in_target_db"], ["2022_05_10_000000_add_role_to_users"])

            rc_mig_bad = db_mod.main(
                [
                    "compare-migrations",
                    "--source-dir",
                    str(php_dir),
                    "--target-dir",
                    str(go_dir),
                    "--source-snapshot",
                    str(src_snap),
                    "--target-snapshot",
                    str(tgt_snap),
                ]
            )
            self.assertEqual(rc_mig_bad, 1)

    def test_multipart_upload_binary_csv_download_and_broadcast_auth_contracts(self) -> None:
        class MediaHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                ctype = self.headers.get("Content-Type", "")
                if self.path == "/api/upload" and "multipart/form-data" in ctype and b'filename="avatar.png"' in raw and b"PNGDATA" in raw:
                    body = json.dumps({"uploaded": True, "file": "avatar.png"}).encode("utf-8")
                    self.send_response(201)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/broadcasting/auth" and b"private-orders" in raw:
                    body = json.dumps({"auth": "appkey:sig"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(400)
                self.end_headers()

            def do_GET(self):
                if self.path == "/exports/orders.csv":
                    csv_bytes = b"id,total\n1,19.90\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/csv")
                    self.send_header("Content-Disposition", 'attachment; filename="orders.csv"')
                    self.send_header("Content-Length", str(len(csv_bytes)))
                    self.end_headers()
                    self.wfile.write(csv_bytes)
                    return
                self.send_response(404)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MediaHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}"
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                contracts_dir = ws / "contracts"
                cap_up = capture_mod.capture_http_scenario(
                    url,
                    {
                        "contract_id": "media.upload.v1",
                        "feature": "media",
                        "method": "POST",
                        "uri": "/api/upload",
                        "form_body": {"title": "profile"},
                        "multipart_files": {
                            "avatar": {"filename": "avatar.png", "content": "PNGDATA", "content_type": "image/png"}
                        },
                    },
                    contracts_dir,
                )
                self.assertEqual(cap_up["status"], 201)

                cap_csv = capture_mod.capture_http_scenario(
                    url,
                    {
                        "contract_id": "exports.csv.v1",
                        "feature": "exports",
                        "method": "GET",
                        "uri": "/exports/orders.csv",
                        "verify_exact_bytes": True,
                    },
                    contracts_dir,
                )
                self.assertEqual(cap_csv["status"], 200)
                csv_contract = json.loads((contracts_dir / "exports.csv.v1.json").read_text(encoding="utf-8"))
                self.assertEqual(csv_contract["expected_response"]["expected_download"]["csv_headers"], ["id", "total"])

                ok = runner_mod.replay_all(contracts_dir, target_url=url)
                self.assertEqual(ok["overall_status"], "verified", ok)

                # Bad CSV columns & wrong Content-Disposition must fail
                bad_csv = runner_mod.evaluate_response(
                    csv_contract,
                    200,
                    {"content-type": "text/csv", "content-disposition": 'attachment; filename="wrong.csv"'},
                    "id,wrong_col\n1,19.90\n",
                    actual_byte_length=20,
                    actual_sha256="deadbeef",
                )
                self.assertEqual(bad_csv["status"], "failed")
                joined = "\n".join(bad_csv["mismatches"])
                self.assertIn("content-disposition mismatch", joined)
                self.assertIn("CSV headers mismatch", joined)
                self.assertIn("sha256 mismatch", joined)

                # from-audit auto-synthesizes /broadcasting/auth contracts and replays against server
                audit_dir = ws / "audit"
                src_dir = ws / "php-src"
                audit_dir.mkdir()
                src_dir.mkdir()
                (audit_dir / "inventory.json").write_text(
                    json.dumps({"routes": [], "requests": [], "broadcast_channels": ["orders.{orderId}"]}),
                    encoding="utf-8",
                )
                (audit_dir / "database.json").write_text(json.dumps({"created_tables": []}), encoding="utf-8")
                bc_contracts = ws / "bc_contracts"
                syn = capture_mod.extract_contracts_from_audit(audit_dir, src_dir, bc_contracts)
                self.assertEqual(syn[0]["uri"], "/broadcasting/auth")
                bc_res = runner_mod.replay_all(bc_contracts, target_url=url)
                self.assertEqual(bc_res["overall_status"], "partially_verified")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_shadow_read_only_replay_compares_source_and_target(self) -> None:
        class ShadowSourceHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/api/catalog":
                    b = json.dumps({"items": ["a", "b"], "total": "10.00"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                    return
                self.send_response(404)
                self.end_headers()

        class ShadowTargetHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/api/catalog":
                    b = json.dumps({"items": ["a", "b"], "total": "10.00"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                    return
                self.send_response(404)
                self.end_headers()

        s_srv = ThreadingHTTPServer(("127.0.0.1", 0), ShadowSourceHandler)
        t_srv = ThreadingHTTPServer(("127.0.0.1", 0), ShadowTargetHandler)
        threading.Thread(target=s_srv.serve_forever, daemon=True).start()
        threading.Thread(target=t_srv.serve_forever, daemon=True).start()
        try:
            s_url = f"http://127.0.0.1:{s_srv.server_port}"
            t_url = f"http://127.0.0.1:{t_srv.server_port}"
            with tempfile.TemporaryDirectory() as tmp:
                routes_file = Path(tmp) / "routes.json"
                out_file = Path(tmp) / "shadow.json"
                routes_file.write_text(
                    json.dumps(
                        {
                            "routes": [
                                {"method": "GET", "uri": "/api/catalog"},
                                {"method": "POST", "uri": "/api/mutate-skipped"},
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                rc = runner_mod.main(
                    [
                        "--shadow-source-url",
                        s_url,
                        "--target-url",
                        t_url,
                        "--routes-file",
                        str(routes_file),
                        "--output",
                        str(out_file),
                    ]
                )
                self.assertEqual(rc, 0)
                rep = json.loads(out_file.read_text(encoding="utf-8"))
                self.assertEqual(rep["mode"], "shadow_replay")
                self.assertEqual(rep["total"], 1)
                self.assertEqual(rep["overall_status"], "verified")
                self.assertIn("latency_ratio", rep["results"][0])
        finally:
            s_srv.shutdown()
            t_srv.shutdown()
            s_srv.server_close()
            t_srv.server_close()

    def test_strict_schema_indexes_defaults_views_unverified_and_field_policies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            db1 = ws / "db1.sqlite"
            db2 = ws / "db2.sqlite"
            for db_p, default_val, unique_idx in ((db1, "'pending'", True), (db2, "'active'", False)):
                conn = sqlite3.connect(db_p)
                conn.execute(
                    f"CREATE TABLE items (id INTEGER PRIMARY KEY, code TEXT NOT NULL, status TEXT NOT NULL DEFAULT {default_val}, CHECK (id > 0))"
                )
                if unique_idx:
                    conn.execute("CREATE UNIQUE INDEX idx_items_code ON items (code)")
                else:
                    conn.execute("CREATE INDEX idx_items_code ON items (code)")
                conn.execute("CREATE VIEW active_items AS SELECT id, code FROM items")
                conn.commit()
                conn.close()

            s1 = db_mod.snapshot_sqlite(db1)
            s2 = db_mod.snapshot_sqlite(db2)
            cmp_res = db_mod.compare_schemas(s1["schema"], s2["schema"])
            self.assertFalse(cmp_res["compatible"])
            self.assertEqual(cmp_res["status"], "failed")
            self.assertEqual(cmp_res["table_diffs"]["items"]["column_mismatches"]["status"]["default"], {"source": "'pending'", "target": "'active'"})
            self.assertTrue(cmp_res["table_diffs"]["items"]["index_mismatch"])

            # Unsupported DDL objects (procedures/extensions) must report unverified instead of silent compatible=True
            pg_with_proc = db_mod.parse_sql_ddl_schema(
                "CREATE TABLE t (id bigint NOT NULL); CREATE PROCEDURE p_sync() LANGUAGE SQL AS $$ SELECT 1; $$;",
                dialect="pgsql",
            )
            proc_cmp = db_mod.compare_schemas(pg_with_proc, pg_with_proc)
            self.assertFalse(proc_cmp["compatible"])
            self.assertEqual(proc_cmp["status"], "unverified")
            self.assertTrue(any(o["name"] == "p_sync" for o in proc_cmp["unverified_objects"]))

        # Field policies: no silent ignoring of id/token when policies are absent, reason required for ignored
        strict_contract = {
            "contract_id": "strict.tok.v1",
            "feature": "auth",
            "method": "POST",
            "uri": "/api/token",
            "expected_response": {
                "status": 200,
                "json_body": {"id": 1, "token": "abc"},
                "field_policies": {},
            },
        }
        fail_implicit = runner_mod.evaluate_response(
            strict_contract, 200, {"content-type": "application/json"}, json.dumps({"id": 2, "token": "xyz"})
        )
        self.assertEqual(fail_implicit["status"], "failed")
        self.assertEqual(fail_implicit["evidence_tier"], "static_discovery")

        empty_reason = {
            **strict_contract,
            "capture_mode": "live_http",
            "expected_response": {
                "status": 200,
                "json_body": {"id": 1},
                "field_policies": {"$.id": {"policy": "ignored", "reason": ""}},
            },
        }
        fail_reason = runner_mod.evaluate_response(
            empty_reason, 200, {"content-type": "application/json"}, json.dumps({"id": 2})
        )
        self.assertEqual(fail_reason["status"], "failed")
        self.assertIn("non-empty 'reason'", fail_reason["mismatches"][0])

        valid_policy = {
            **strict_contract,
            "capture_mode": "live_http",
            "expected_response": {
                "status": 200,
                "json_body": {"id": 1, "token": "tok_src"},
                "field_policies": {
                    "$.id": {"policy": "ignored", "reason": "autoincrement primary key"},
                    "$.token": {"policy": "format", "pattern": r"^tok_[a-z]+$"},
                },
            },
        }
        pass_policy = runner_mod.evaluate_response(
            valid_policy, 200, {"content-type": "application/json"}, json.dumps({"id": 99, "token": "tok_tgt"})
        )
        self.assertEqual(pass_policy["status"], "verified")
        self.assertEqual(pass_policy["evidence_tier"], "target_replay")

    def test_m12_extra_tables_applied_batches_fk_actions_and_runner_strictness(self) -> None:
        # 1. Extra tables must fail compare_schemas unless explicitly allowlisted
        base_schema = {
            "users": {
                "columns": {"id": {"type": "INTEGER", "notnull": True, "default": None, "pk": 1}},
                "primary_key": ["id"],
                "foreign_keys": [],
                "indexes": [],
                "check_constraints": [],
            }
        }
        tgt_extra = {
            **base_schema,
            "shadow_cache": base_schema["users"],
        }
        extra_fail = db_mod.compare_schemas(base_schema, tgt_extra)
        self.assertFalse(extra_fail["compatible"])
        self.assertEqual(extra_fail["status"], "failed")
        self.assertEqual(extra_fail["unexpected_extra_tables"], ["shadow_cache"])

        extra_allowed = db_mod.compare_schemas(base_schema, tgt_extra, allowed_extra_tables=["shadow_cache"])
        self.assertTrue(extra_allowed["compatible"])
        self.assertEqual(extra_allowed["allowed_extra_tables"], ["shadow_cache"])

        # 2. compare_applied_migrations must fail on extra_in_target_db and batch mismatch
        src_snap = {
            "data": {
                "migrations": [
                    {"id": 1, "migration": "2021_01_01_000000_create_users_table", "batch": 1},
                    {"id": 2, "migration": "2021_01_02_000000_create_orders_table", "batch": 2},
                ]
            }
        }
        tgt_extra_row = {
            "data": {
                "migrations": [
                    {"id": 1, "migration": "2021_01_01_000000_create_users_table", "batch": 1},
                    {"id": 2, "migration": "2021_01_02_000000_create_orders_table", "batch": 2},
                    {"id": 3, "migration": "2026_01_01_000000_extra_target_only", "batch": 3},
                ]
            }
        }
        res_extra_row = db_mod.compare_applied_migrations(src_snap, tgt_extra_row)
        self.assertFalse(res_extra_row["compatible"])
        self.assertEqual(res_extra_row["extra_in_target_db"], ["2026_01_01_000000_extra_target_only"])

        tgt_bad_batch = {
            "data": {
                "migrations": [
                    {"id": 1, "migration": "2021_01_01_000000_create_users_table", "batch": 1},
                    {"id": 2, "migration": "2021_01_02_000000_create_orders_table", "batch": 1},
                ]
            }
        }
        res_bad_batch = db_mod.compare_applied_migrations(src_snap, tgt_bad_batch)
        self.assertFalse(res_bad_batch["compatible"])
        self.assertEqual(len(res_bad_batch["batch_mismatches"]), 1)
        self.assertTrue(db_mod.compare_applied_migrations(src_snap, tgt_bad_batch, ignore_batch=True)["compatible"])

        # 3. parse_sql_ddl_schema preserves ON DELETE / ON UPDATE FK actions
        ddl = """
        CREATE TABLE users (id BIGINT PRIMARY KEY);
        CREATE TABLE orders (
            id BIGINT PRIMARY KEY,
            user_id BIGINT NOT NULL,
            CONSTRAINT fk_orders_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE ON UPDATE SET NULL
        );
        CREATE TABLE items (
            id BIGINT PRIMARY KEY,
            order_id BIGINT NOT NULL
        );
        ALTER TABLE items ADD CONSTRAINT fk_items_order FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE RESTRICT ON UPDATE CASCADE;
        """
        parsed = db_mod.parse_sql_ddl_schema(ddl, dialect="pgsql")
        self.assertEqual(parsed["orders"]["foreign_keys"][0]["on_delete"], "CASCADE")
        self.assertEqual(parsed["orders"]["foreign_keys"][0]["on_update"], "SET NULL")
        self.assertEqual(parsed["items"]["foreign_keys"][0]["on_delete"], "RESTRICT")
        self.assertEqual(parsed["items"]["foreign_keys"][0]["on_update"], "CASCADE")

        # 4. Native DB catalog parsers (PostgreSQL + MySQL) & SQLite table_xinfo generated column capture
        pg_schema = db_mod.parse_postgres_catalog(
            {
                "tables": {
                    "invoices": {
                        "columns": {
                            "id": {"type": "bigint", "notnull": True, "default": None, "pk": 1, "generated": False},
                            "gross": {"type": "numeric(10,2)", "notnull": True, "default": None, "pk": 0, "generated": True},
                        },
                        "foreign_keys": [{"from": "user_id", "table": "users", "to": "id", "on_update": "NO ACTION", "on_delete": "CASCADE"}],
                        "indexes": [{"name": "idx_invoices_user", "columns": ["user_id"], "unique": False}],
                        "check_constraints": ["gross >= 0"],
                    }
                },
                "extensions": ["uuid-ossp"],
            }
        )
        self.assertTrue(pg_schema["invoices"]["columns"]["gross"]["generated"])
        self.assertEqual(pg_schema["invoices"]["foreign_keys"][0]["on_delete"], "CASCADE")
        self.assertEqual(pg_schema["__objects__"]["unsupported"], [{"kind": "extension", "name": "uuid-ossp"}])

        my_schema = db_mod.parse_mysql_catalog(
            {
                "tables": {
                    "invoices": {
                        "columns": {
                            "id": {"type": "bigint", "notnull": True, "default": None, "pk": 1, "generated": False},
                            "gross": {"type": "decimal(10,2)", "notnull": True, "default": None, "pk": 0, "generated": True},
                        }
                    }
                }
            }
        )
        self.assertTrue(my_schema["invoices"]["columns"]["gross"]["generated"])

        with tempfile.TemporaryDirectory() as tmp:
            sq = Path(tmp) / "gen.sqlite"
            conn = sqlite3.connect(sq)
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, price INTEGER NOT NULL, total INTEGER GENERATED ALWAYS AS (price * 2) VIRTUAL)")
            conn.commit()
            conn.close()
            sq_snap = db_mod.snapshot_sqlite(sq)
            self.assertIn("total", sq_snap["schema"]["items"]["columns"])
            self.assertTrue(sq_snap["schema"]["items"]["columns"]["total"]["generated"])

        # 5. evaluate_response catches missing Content-Type, download byte_length drift & M15 semantic invariants
        missing_ct = runner_mod.evaluate_response(
            {
                "contract_id": "ct.v1",
                "feature": "api",
                "method": "GET",
                "uri": "/api/ping",
                "capture_mode": "live_http",
                "expected_response": {"status": 200, "content_type_prefix": "application/json"},
            },
            200,
            {},
            "{}",
        )
        self.assertEqual(missing_ct["status"], "failed")
        self.assertIn("missing Content-Type", missing_ct["mismatches"][0])

        bad_dl_size = runner_mod.evaluate_response(
            {
                "contract_id": "dl.v1",
                "feature": "exports",
                "method": "GET",
                "uri": "/export.csv",
                "capture_mode": "live_http",
                "expected_response": {"status": 200, "expected_download": {"byte_length": 16}},
            },
            200,
            {"content-type": "text/csv"},
            "short",
            actual_byte_length=5,
        )
        self.assertEqual(bad_dl_size["status"], "failed")
        self.assertIn("byte_length mismatch", bad_dl_size["mismatches"][0])

        semantic_fail = runner_mod.evaluate_response(
            {
                "contract_id": "sem.v1",
                "feature": "orders",
                "method": "GET",
                "uri": "/api/orders",
                "capture_mode": "live_http",
                "expected_response": {
                    "allowed_statuses": [401, 403],
                    "middleware_order": ["auth", "throttle"],
                    "sorted_by": {"path": "data", "key": "id", "direction": "asc"},
                    "json_schema": {"data": [{"id": "integer"}]},
                },
            },
            200,
            {"content-type": "application/json", "x-middleware-order": "throttle,auth"},
            json.dumps({"data": [{"id": 5}, {"id": 2}]}),
        )
        self.assertEqual(semantic_fail["status"], "failed")
        joined_sem = "\n".join(semantic_fail["mismatches"])
        self.assertIn("expected one of [401, 403]", joined_sem)
        self.assertIn("middleware order mismatch", joined_sem)
        self.assertIn("sort order mismatch", joined_sem)

    def test_m19_composite_fk_partial_expr_index_blob_sequences_multiset_and_catalog_fallback(self) -> None:
        from unittest.mock import patch

        # 1. Composite FK grouping mismatch
        pg_src = db_mod.parse_postgres_catalog(
            {
                "tables": {
                    "items": {
                        "columns": {
                            "tenant_id": {"type": "bigint", "notnull": True, "pk": 1},
                            "order_id": {"type": "bigint", "notnull": True, "pk": 2},
                        },
                        "foreign_keys": [
                            {
                                "constraint": "fk_items_order",
                                "columns": ["tenant_id", "order_id"],
                                "table": "orders",
                                "referenced_columns": ["tenant_id", "id"],
                                "on_update": "NO ACTION",
                                "on_delete": "CASCADE",
                            }
                        ],
                    }
                },
                "sequences": {"items_id_seq": 10},
            }
        )
        pg_split_fk = db_mod.parse_postgres_catalog(
            {
                "tables": {
                    "items": {
                        "columns": {
                            "tenant_id": {"type": "bigint", "notnull": True, "pk": 1},
                            "order_id": {"type": "bigint", "notnull": True, "pk": 2},
                        },
                        "foreign_keys": [
                            {"from": "tenant_id", "table": "orders", "to": "tenant_id", "on_delete": "CASCADE"},
                            {"from": "order_id", "table": "orders", "to": "id", "on_delete": "CASCADE"},
                        ],
                    }
                },
                "sequences": {"items_id_seq": 10},
            }
        )
        cmp_fk = db_mod.compare_schemas(pg_src, pg_split_fk)
        self.assertFalse(cmp_fk["compatible"])
        self.assertTrue(cmp_fk["table_diffs"]["items"]["foreign_key_mismatch"])

        # Sequence drift detection
        pg_seq_drift = json.loads(json.dumps(pg_src))
        pg_seq_drift["__sequences__"]["items_id_seq"] = 42
        cmp_seq = db_mod.compare_schemas(pg_src, pg_seq_drift)
        self.assertFalse(cmp_seq["compatible"])
        self.assertIn("items_id_seq", cmp_seq["sequence_diffs"])

        # 2. SQLite partial index WHERE, expression index, sqlite_sequence, BLOB & PK-less multiset
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db1 = t / "s1.sqlite"
            db2 = t / "s2.sqlite"
            for idx_db, partial in ((db1, ""), (db2, " WHERE deleted_at IS NULL")):
                c = sqlite3.connect(idx_db)
                c.execute("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT, deleted_at TEXT, payload BLOB)")
                c.execute(f"CREATE UNIQUE INDEX idx_email ON users(email){partial}")
                c.execute("CREATE INDEX idx_lower_email ON users(LOWER(email))")
                c.execute("CREATE TABLE audit_logs (msg TEXT)")
                c.execute("INSERT INTO users (email, deleted_at, payload) VALUES ('A@example.com', NULL, X'deadbeef')")
                c.execute("INSERT INTO audit_logs (msg) VALUES ('boot'), ('login')")
                c.commit()
                c.close()

            snap1_before = db_mod.snapshot_sqlite(db1)
            snap2_before = db_mod.snapshot_sqlite(db2)
            # JSON round-trip succeeds even with BLOB column
            json.dumps(snap1_before)
            self.assertEqual(snap1_before["schema"]["__sequences__"]["users"], 1)
            cmp_partial = db_mod.compare_schemas(snap1_before["schema"], snap2_before["schema"])
            self.assertFalse(cmp_partial["compatible"])
            self.assertTrue(cmp_partial["table_diffs"]["users"]["index_mismatch"])

            # Verify expression index mismatch when dropped
            c2 = sqlite3.connect(db2)
            c2.execute("DROP INDEX idx_lower_email")
            c2.execute("DROP INDEX idx_email")
            c2.execute("CREATE UNIQUE INDEX idx_email ON users(email)")
            c2.commit()
            c2.close()
            snap2_no_expr = db_mod.snapshot_sqlite(db2)
            self.assertFalse(db_mod.compare_schemas(snap1_before["schema"], snap2_no_expr["schema"])["compatible"])

            # Verify PK-less multiset row diff ignores row order and catches duplicate insert/delete cleanly
            c1 = sqlite3.connect(db1)
            c1.execute("INSERT INTO audit_logs (msg) VALUES ('login')")
            c1.commit()
            c1.close()
            snap1_after = db_mod.snapshot_sqlite(db1)
            delta_logs = db_mod.compute_delta(snap1_before, snap1_after)
            self.assertEqual(delta_logs["audit_logs"]["inserted"], [{"msg": "login"}])
            self.assertEqual(delta_logs["audit_logs"]["deleted"], [])

            # Reordered identical rows on PK-less table -> zero delta
            swapped = {
                **snap1_before,
                "data": {**snap1_before["data"], "audit_logs": [{"msg": "login"}, {"msg": "boot"}]},
            }
            self.assertEqual(db_mod.compute_delta(snap1_before, swapped), {})

        # 3. Simulated Postgres catalog failure & MySQL malformed JSON fallback must prevent verified
        fake_ddl = "CREATE TABLE users (id INTEGER PRIMARY KEY);"
        with patch("shutil.which", return_value="/usr/bin/mock"):
            def fake_pg(cmd, **_kw):
                class R:
                    def __init__(self, rc, out, err=""):
                        self.returncode, self.stdout, self.stderr = rc, out, err
                if "pg_catalog" in " ".join(cmd) or "information_schema" in " ".join(cmd):
                    return R(1, "", "permission denied for schema custom")
                if cmd[0] == "pg_dump":
                    return R(0, fake_ddl)
                return R(0, "__LARAVEL_MIGRATE_TBL__:users\n{\"id\":1}\n")

            with patch("subprocess.run", side_effect=fake_pg):
                pg_fb = db_mod.snapshot_postgres("postgres://mock/db")
            self.assertEqual(pg_fb["catalog_inspection"]["status"], "fallback")
            cmp_pg_fb = db_mod.compare_schemas(
                pg_fb["schema"],
                pg_fb["schema"],
                source_catalog_inspection=pg_fb["catalog_inspection"],
                target_catalog_inspection={"status": "complete"},
            )
            self.assertFalse(cmp_pg_fb["compatible"])
            self.assertEqual(cmp_pg_fb["status"], "unverified")

            def fake_my(cmd, **_kw):
                class R:
                    def __init__(self, rc, out, err=""):
                        self.returncode, self.stdout, self.stderr = rc, out, err
                if "JSON_OBJECT" in " ".join(cmd) and "information_schema" in " ".join(cmd):
                    return R(0, "{malformed-json")
                if cmd[0] == "mysqldump":
                    return R(0, fake_ddl)
                return R(0, "__LARAVEL_MIGRATE_TBL__:users\n{\"id\":1}\n")

            with patch("subprocess.run", side_effect=fake_my):
                my_fb = db_mod.snapshot_mysql("mock_db")
            self.assertEqual(my_fb["catalog_inspection"]["status"], "fallback")
            self.assertTrue(my_fb["catalog_inspection"]["inspection_errors"])

    def test_mysql_cli_conn_masks_password_into_env(self) -> None:
        m_args, d_args, label, env = db_mod._mysql_cli_conn("mysql://writer_u:s3cr3t%21@127.0.0.1:3307/orders_rw")
        self.assertEqual(label, "orders_rw")
        self.assertEqual(env["MYSQL_PWD"], "s3cr3t!")
        joined = " ".join(m_args)
        self.assertNotIn("s3cr3t", joined)
        self.assertIn("--host=127.0.0.1", m_args)
        self.assertIn("--port=3307", m_args)
        self.assertIn("--user=writer_u", m_args)
        self.assertEqual(d_args[-1], "orders_rw")


if __name__ == "__main__":
    unittest.main()
