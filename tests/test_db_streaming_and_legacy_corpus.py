"""M59 & M60: Large-database bounded-memory streaming comparison & realistic legacy multi-feature Laravel corpus benchmark."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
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


db_mod = _load("m59_db", "engine/database-comparator/compare_database.py")
audit_mod = _load("m60_audit", "engine/source-analysis/audit_laravel.py")
fi_mod = _load("m63_fi", "engine/framework-intelligence/discover.py")
planner_mod = _load("m60_planner", "engine/migration-planner/planner.py")
state_mod = _load("m60_state", "engine/checkpoint-manager/state_manager.py")
scaffold_mod = _load("m60_scaffold", "engine/target-adapters/scaffold_target.py")
runner_mod = _load("m63_runner", "engine/differential-runner/runner.py")
report_mod = _load("m60_report", "engine/reporting/parity_report.py")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_json(url: str, method: str = "GET", payload: dict[str, Any] | None = None) -> tuple[int, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with opener.open(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed
        finally:
            exc.close()


def _wait_ready(url: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            code, _ = _http_json(url)
            if code < 500:
                return
        except Exception:
            time.sleep(0.1)
    raise TimeoutError(f"Server at {url} did not become ready within {timeout}s")


class TestOfflineStreamingAndLegacyCorpus(unittest.TestCase):
    def test_streaming_sqlite_bounded_memory_parity_and_mismatch_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            src_db = ws / "src.sqlite"
            dst_db = ws / "dst.sqlite"
            for dbp in (src_db, dst_db):
                conn = sqlite3.connect(dbp)
                conn.execute("CREATE TABLE ledger_entries (id INTEGER PRIMARY KEY, account TEXT NOT NULL, amount_cents INTEGER NOT NULL)")
                conn.executemany(
                    "INSERT INTO ledger_entries (id, account, amount_cents) VALUES (?, ?, ?)",
                    [(i, f"acct-{i % 10}", i * 100) for i in range(1, 1051)],
                )
                conn.commit()
                conn.close()

            res_ok = db_mod.stream_compare_tables(src_db, dst_db, ["ledger_entries"], driver="sqlite", chunk_size=128)
            self.assertTrue(res_ok["parity"], res_ok)
            self.assertTrue(res_ok["bounded_memory_verified"])
            self.assertEqual(res_ok["peak_chunk_rows"], 128)
            self.assertEqual(res_ok["total_rows_compared"], 1050)
            self.assertEqual(res_ok["chunks_processed"], 9)

            # Mutate single row mid-table (row #640) -> streaming comparator detects exact PK without loading full table
            conn = sqlite3.connect(dst_db)
            conn.execute("UPDATE ledger_entries SET amount_cents = 999999 WHERE id = 640")
            conn.commit()
            conn.close()
            res_bad = db_mod.stream_compare_tables(src_db, dst_db, ["ledger_entries"], driver="sqlite", chunk_size=128)
            self.assertFalse(res_bad["parity"])
            self.assertEqual(res_bad["mismatches"][0]["pk"], 640)

    def test_complex_legacy_laravel_corpus_safe_generation_and_compile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php = ws / "legacy-erp"
            for d in ("app/Models", "app/Http/Controllers", "app/Http/Requests", "app/Jobs", "routes", "database/migrations", "config"):
                (php / d).mkdir(parents=True)
            (php / "composer.json").write_text(
                json.dumps({"name": "legacy/erp", "require": {"php": "^8.3", "laravel/framework": "^12.0", "laravel/sanctum": "^4.0"}}),
                encoding="utf-8",
            )
            (php / ".env.example").write_text("DB_CONNECTION=pgsql\nQUEUE_CONNECTION=redis\nSESSION_DRIVER=database\nCACHE_STORE=redis\n", encoding="utf-8")
            (php / "database" / "migrations" / "2024_01_01_000001_extend_users_table.php").write_text(
                "<?php\nuse Illuminate\\Database\\Schema\\Blueprint;\nuse Illuminate\\Support\\Facades\\Schema;\n"
                "Schema::table('users', function (Blueprint $table) {\n"
                "  $table->uuid('tenant_id')->nullable();\n"
                "  $table->string('account_type');\n"
                "  $table->boolean('is_active')->default(true);\n"
                "  $table->unique(['tenant_id', 'email']);\n"
                "});\n",
                encoding="utf-8",
            )
            (php / "database" / "migrations" / "2024_01_02_000001_create_tenants_and_adjustments.php").write_text(
                "<?php\nuse Illuminate\\Database\\Schema\\Blueprint;\nuse Illuminate\\Support\\Facades\\Schema;\n"
                "Schema::create('tenants', function (Blueprint $table) { $table->uuid('id')->primary(); $table->string('slug')->unique(); $table->timestamps(); });\n"
                "Schema::create('adjustments', function (Blueprint $table) { $table->id(); $table->uuid('tenant_id'); $table->foreign('tenant_id')->references('id')->on('tenants')->cascadeOnDelete(); $table->integer('delta'); $table->text('notes')->nullable(); $table->json('metadata')->nullable(); $table->timestamps(); });\n",
                encoding="utf-8",
            )
            (php / "app" / "Http" / "Requests" / "StoreAdjustmentRequest.php").write_text(
                "<?php\nnamespace App\\Http\\Requests;\nuse Illuminate\\Foundation\\Http\\FormRequest;\n"
                "class StoreAdjustmentRequest extends FormRequest {\n"
                "  public function rules(): array {\n"
                "    return ['tenant_id'=>'required|uuid','delta'=>'required|integer|min:-500','notes'=>'nullable|string|max:1000','metadata'=>'sometimes|json'];\n"
                "  }\n}\n",
                encoding="utf-8",
            )
            (php / "app" / "Jobs" / "ReconcileTenantJob.php").write_text("<?php class ReconcileTenantJob implements ShouldQueue {}", encoding="utf-8")
            (php / "routes" / "api.php").write_text(
                "<?php\nRoute::middleware('auth:sanctum')->group(function () {\n"
                "  Route::get('/adjustments', [AdjustmentController::class, 'index']);\n"
                "  Route::post('/adjustments', [AdjustmentController::class, 'store']);\n"
                "  Route::post('/webhooks/stripe', [WebhookController::class, 'handle']);\n"
                "});\n",
                encoding="utf-8",
            )

            go_tgt = ws / "legacy-erp-go"
            if shutil.which("laravel") and shutil.which("go"):
                net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
                subprocess.run(["laravel", "new", go_tgt.name, "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True)
            else:
                (go_tgt / "database" / "migrations").mkdir(parents=True)
                (go_tgt / "go.mod").write_text("module legacyerpgo\n\ngo 1.25.0\n", encoding="utf-8")
                (go_tgt / "database" / "migrations" / "migrations.go").write_text("package migrations\nimport \"go.laravel.com/db\"\nvar All = []db.Migration{}\n", encoding="utf-8")

            mig = ws / ".laravel-migrate"
            state_mod.init_workspace(ws, source_path=php, go_target=go_tgt, active_target="go")
            audit_mod.audit_laravel_app(php, output_dir=mig / "audit")
            (mig / "contracts").mkdir(parents=True, exist_ok=True)
            (mig / "framework-intelligence" / "go").mkdir(parents=True, exist_ok=True)
            planner_mod.generate_migration_plan(
                mig / "audit", mig / "framework-intelligence" / "go", mig / "contracts", "go", mig / "plans" / "go", go_tgt
            )
            gen = scaffold_mod.generate_from_audit(mig / "audit", go_tgt, "go", allow_overwrite=True)
            self.assertIn("tenants", gen["tables_migrated"])
            self.assertIn("adjustments", gen["tables_migrated"])
            adj_h = (go_tgt / "handlers" / "adjustments" / "adjustments.go").read_text(encoding="utf-8")
            self.assertIn("rule.Min(-500)", adj_h)
            self.assertNotIn("rule.Field(&f.Notes, rule.Required)", adj_h)
            if shutil.which("laravel") and shutil.which("go"):
                bld = subprocess.run(["go", "build", "./..."], cwd=str(go_tgt), env=net_env, capture_output=True, text=True, check=False)
                self.assertEqual(bld.returncode, 0, f"M60 Go compile failed: {bld.stderr}\n{bld.stdout}")
            ledger = report_mod.build_compatibility_ledger(ws)
            self.assertGreater(len(ledger["entries"]), 0)

    def test_cross_engine_composite_pk_and_empty_table_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            src_db = ws / "src.sqlite"
            dst_db = ws / "dst.sqlite"
            for dbp in (src_db, dst_db):
                conn = sqlite3.connect(dbp)
                conn.execute(
                    "CREATE TABLE tenant_items (tenant_id TEXT NOT NULL, item_seq INTEGER NOT NULL, label TEXT NOT NULL, is_active INTEGER NOT NULL, PRIMARY KEY (tenant_id, item_seq))"
                )
                rows = [(f"t-{t}", s, f"lbl-{t}-{s}", s % 2) for t in range(1, 5) for s in range(1, 61)]
                conn.executemany("INSERT INTO tenant_items VALUES (?, ?, ?, ?)", rows)
                conn.commit()
                conn.close()

            # Empty tables MUST fail closed (ValueError), never return parity=True
            with self.assertRaises(ValueError):
                db_mod.stream_compare_tables(src_db, dst_db, [], driver="sqlite")

            # Composite PK keyset pagination works across chunks
            res_ok = db_mod.stream_compare_tables(
                src_db,
                dst_db,
                ["tenant_items"],
                source_driver="sqlite",
                target_driver="sqlite",
                pk_columns=["tenant_id", "item_seq"],
                chunk_size=35,
            )
            self.assertTrue(res_ok["parity"], res_ok)
            self.assertEqual(res_ok["total_rows_compared"], 240)
            self.assertEqual(res_ok["tables"]["tenant_items"]["pk_columns"], ["tenant_id", "item_seq"])

            # Mutate composite PK row ('t-3', 42) -> detected precisely
            conn = sqlite3.connect(dst_db)
            conn.execute("UPDATE tenant_items SET label = 'MUTATED' WHERE tenant_id = 't-3' AND item_seq = 42")
            conn.commit()
            conn.close()
            res_bad = db_mod.stream_compare_tables(
                src_db,
                dst_db,
                ["tenant_items"],
                driver="sqlite",
                pk_columns=["tenant_id", "item_seq"],
                chunk_size=35,
            )
            self.assertFalse(res_bad["parity"])
            self.assertEqual(res_bad["mismatches"][0]["pk"], ["t-3", 42])

    def test_postgres_copy_mysql_packet_chunked_etl_write_freeze_and_squashed_schema_parity(self) -> None:
        from unittest import mock

        captured_pg_inputs: list[str] = []
        captured_mysql_inputs: list[str] = []

        def fake_which(cmd: str) -> str | None:
            if cmd in ("psql", "mysql"):
                return f"/usr/bin/{cmd}"
            return None

        def fake_sub_run(cmd, **kwargs):
            inp = str(kwargs.get("input") or "")
            if cmd and Path(cmd[0]).name == "psql":
                captured_pg_inputs.append(inp)
            elif cmd and Path(cmd[0]).name == "mysql" and "--help" not in cmd:
                captured_mysql_inputs.append(inp)
            return mock.MagicMock(returncode=0, stdout="", stderr="")

        rows = [
            {
                "id": 1,
                "payload": {"k": "v\\path", "n": 1},
                "raw_blob": {"__blob_base64__": "AQID/w=="},
                "status": "active",
                "note": "line1\nquote\"here",
                "optional_tag": None,
            },
            {
                "id": 2,
                "payload": {"k": "second", "n": 2},
                "raw_blob": b"\xde\xad\xbe\xef" * 1200,
                "status": "pending",
                "note": "plain",
                "optional_tag": "ok",
            },
        ]
        cols = ["id", "payload", "raw_blob", "status", "note", "optional_tag"]

        with mock.patch.object(db_mod.shutil, "which", side_effect=fake_which), mock.patch.object(db_mod.subprocess, "run", side_effect=fake_sub_run):
            pg_res = db_mod._execute_etl_target_batch(
                "pgsql",
                "postgres://localhost/db",
                "audit_blobs",
                ["id"],
                cols,
                rows,
                None,
                use_pg_copy=True,
                disable_triggers=True,
            )
            self.assertEqual(pg_res["mode"], "pgsql_copy")
            self.assertEqual(len(captured_pg_inputs), 1)
            pg_sql = captured_pg_inputs[0]
            self.assertIn("SET LOCAL session_replication_role = replica;", pg_sql)
            self.assertIn("FROM STDIN WITH (FORMAT csv, NULL '__LM_SQL_NULL__'", pg_sql)
            self.assertIn("ON CONFLICT (\"id\") DO UPDATE SET", pg_sql)
            self.assertIn("__LM_SQL_NULL__", pg_sql)
            self.assertIn('"\\\\x010203ff"', pg_sql)

            my_res = db_mod._execute_etl_target_batch(
                "mysql",
                "mysql://root@localhost/db",
                "audit_blobs",
                ["id"],
                cols,
                rows,
                None,
                max_packet_bytes=4096,
                disable_triggers=True,
            )
            self.assertEqual(my_res["mode"], "mysql_packet_chunked")
            self.assertGreaterEqual(my_res["sub_batches"], 2)
            self.assertGreaterEqual(len(captured_mysql_inputs), 2)
            self.assertIn("SET FOREIGN_KEY_CHECKS = 0;", captured_mysql_inputs[0])
            self.assertIn("SET FOREIGN_KEY_CHECKS = 1;", captured_mysql_inputs[0])
            self.assertIn("X'010203ff'", captured_mysql_inputs[0])
            self.assertIn("ON DUPLICATE KEY UPDATE", captured_mysql_inputs[0])

        # Verify coordinated write-freeze barrier hooks + watermarks on stream_compare_tables & etl_sync_tables
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            src_db = ws / "src.sqlite"
            dst_db = ws / "dst.sqlite"
            c_src = sqlite3.connect(src_db)
            c_src.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, code TEXT NOT NULL)")
            c_src.executemany("INSERT INTO items VALUES (?, ?)", [(1, "A"), (2, "B")])
            c_src.commit()
            c_src.close()

            c_dst = sqlite3.connect(dst_db)
            c_dst.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, code TEXT NOT NULL)")
            c_dst.commit()
            c_dst.close()

            phases: list[str] = []
            barrier_calls: list[dict] = []

            def freeze_hook(phase: str, info: dict) -> str:
                phases.append(f"{phase}:{info['operation']}")
                return "frozen_ok"

            def barrier_hook(payload: dict) -> str:
                barrier_calls.append(payload)
                return "lsn_checked"

            sync_res = db_mod.etl_sync_tables(
                src_db,
                dst_db,
                ["items"],
                source_driver="sqlite",
                target_driver="sqlite",
                write_freeze_hook=freeze_hook,
                cutover_barrier_hook=barrier_hook,
            )
            self.assertEqual(sync_res["status"], "verified")
            self.assertTrue(sync_res["write_freeze"]["acquired"])
            self.assertTrue(sync_res["write_freeze"]["released"])
            self.assertEqual(sync_res["write_freeze"]["cutover_barrier_result"], "lsn_checked")
            self.assertIn("acquire:etl_sync_tables", phases)
            self.assertIn("release:etl_sync_tables", phases)
            self.assertEqual(barrier_calls[-1]["snapshot_watermarks"]["source"]["driver"], "sqlite")

            cmp_res = db_mod.stream_compare_tables(
                src_db,
                dst_db,
                ["items"],
                driver="sqlite",
                write_freeze_hook=freeze_hook,
                cutover_barrier_hook=barrier_hook,
            )
            self.assertTrue(cmp_res["parity"])
            self.assertTrue(cmp_res["write_freeze"]["acquired"])
            self.assertTrue(cmp_res["write_freeze"]["released"])
            self.assertIn("data_version", cmp_res["snapshot_watermarks"]["source"])
            self.assertIn("data_version", cmp_res["snapshot_watermarks"]["target"])

            # Verify squashed schema dump parsing and schema parity for pgsql & mysql DDL
            squashed_pg = db_mod.parse_sql_ddl_schema(
                'CREATE TABLE "ledgers" ("id" bigint PRIMARY KEY, "meta" jsonb NOT NULL, "state" varchar(32) NOT NULL);\n'
                'CREATE TABLE "migrations" ("id" integer PRIMARY KEY, "migration" varchar(255) NOT NULL, "batch" integer NOT NULL);\n',
                dialect="pgsql",
            )
            target_pg = db_mod.parse_sql_ddl_schema(
                'CREATE TABLE "ledgers" ("id" bigint PRIMARY KEY, "meta" jsonb NOT NULL, "state" varchar(32) NOT NULL);\n'
                'CREATE TABLE "migrations" ("id" integer PRIMARY KEY, "migration" varchar(255) NOT NULL, "batch" integer NOT NULL);\n',
                dialect="pgsql",
            )
            self.assertIn("ledgers", squashed_pg)
            self.assertIn("migrations", squashed_pg)
            self.assertEqual(squashed_pg["ledgers"]["columns"]["meta"]["type"], "JSONB")
            sch_cmp = db_mod.compare_schemas(squashed_pg, target_pg)
            self.assertTrue(sch_cmp["compatible"], sch_cmp)

            squashed_my = db_mod.parse_sql_ddl_schema(
                "CREATE TABLE `ledgers` (`id` bigint PRIMARY KEY, `meta` json NOT NULL, `state` enum('open','closed') NOT NULL);",
                dialect="mysql",
            )
            self.assertIn("ledgers", squashed_my)
            self.assertIn("ENUM", squashed_my["ledgers"]["columns"]["state"]["type"])

    def test_mysql_stream_session_exposes_send_helper_and_safe_watermark(self) -> None:
        import io
        from unittest.mock import patch

        sess = db_mod._StreamSession("mysql://root:root@127.0.0.1:3306/app", "mysql")
        self.assertTrue(callable(getattr(sess, "_mysql_send_until", None)))
        self.assertTrue(callable(getattr(sess, "capture_sync_watermark", None)))

        class _FakeProc:
            def __init__(self) -> None:
                self.stdin = io.StringIO()
                self.stdout = io.StringIO("|42\n__LM_WM_END__\n")
                self.stderr = io.StringIO("")

        fake_proc = _FakeProc()
        sess._proc = fake_proc
        sess.isolation_mode = "mysql_repeatable_read_consistent_snapshot"
        with patch.object(
            db_mod.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["mysql"], 1, stdout="", stderr="disabled"),
        ):
            wm = sess.capture_sync_watermark()
        self.assertEqual(wm["driver"], "mysql")
        self.assertEqual(wm["connection_id"], 42)
        sent_sql = fake_proc.stdin.getvalue()
        self.assertNotIn("SHOW BINARY LOG STATUS", sent_sql)
        self.assertNotIn("SHOW MASTER STATUS", sent_sql)


if __name__ == "__main__":
    unittest.main()
