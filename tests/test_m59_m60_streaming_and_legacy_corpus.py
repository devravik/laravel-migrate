"""M59 & M60: Large-database bounded-memory streaming comparison & realistic legacy multi-feature Laravel corpus benchmark."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
import urllib.parse
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


db_mod = _load("m59_db", "engine/database-comparator/compare_database.py")
audit_mod = _load("m60_audit", "engine/source-analysis/audit_laravel.py")
planner_mod = _load("m60_planner", "engine/migration-planner/planner.py")
state_mod = _load("m60_state", "engine/checkpoint-manager/state_manager.py")
scaffold_mod = _load("m60_scaffold", "engine/target-adapters/scaffold_target.py")
report_mod = _load("m60_report", "engine/reporting/parity_report.py")


class TestM59M60StreamingAndLegacyCorpus(unittest.TestCase):
    def test_m59_streaming_sqlite_bounded_memory_parity_and_mismatch_detection(self) -> None:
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

    def test_m59_streaming_live_postgres_large_table_parity(self) -> None:
        pg_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not pg_dsn or not shutil.which("psql"):
            self.skipTest("Set TEST_POSTGRES_DSN with psql installed to test live PostgreSQL streaming parity.")

        parsed = urllib.parse.urlparse(pg_dsn)
        base_url = f"postgresql://{parsed.username or 'laravel'}:{parsed.password or 'secret'}@{parsed.hostname or '127.0.0.1'}:{parsed.port or 5432}"
        psql = shutil.which("psql")
        for dbn in ("m59_src", "m59_dst"):
            subprocess.run([psql, pg_dsn, "-v", "ON_ERROR_STOP=1", "-c", f'DROP DATABASE IF EXISTS "{dbn}";'], check=True, capture_output=True)
            subprocess.run([psql, pg_dsn, "-v", "ON_ERROR_STOP=1", "-c", f'CREATE DATABASE "{dbn}";'], check=True, capture_output=True)
            dsn = f"{base_url}/{dbn}"
            subprocess.run(
                [
                    psql,
                    dsn,
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    "CREATE TABLE big_events (id BIGINT PRIMARY KEY, payload TEXT NOT NULL);"
                    "INSERT INTO big_events SELECT g, 'evt-' || g FROM generate_series(1, 1200) AS g;",
                ],
                check=True,
                capture_output=True,
            )

        res = db_mod.stream_compare_tables(f"{base_url}/m59_src", f"{base_url}/m59_dst", ["big_events"], driver="pgsql", chunk_size=200)
        self.assertTrue(res["parity"], res)
        self.assertTrue(res["bounded_memory_verified"])
        self.assertEqual(res["peak_chunk_rows"], 200)
        self.assertEqual(res["total_rows_compared"], 1200)
        self.assertEqual(res["chunks_processed"], 6)

    def test_m60_complex_legacy_laravel_corpus_safe_generation_and_compile(self) -> None:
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


if __name__ == "__main__":
    unittest.main()
