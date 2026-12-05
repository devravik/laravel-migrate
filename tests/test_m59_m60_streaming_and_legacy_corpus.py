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


class TestM59OfflineStreamingAndM60Corpus(unittest.TestCase):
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

    def test_m66_cross_engine_composite_pk_and_empty_table_rejection(self) -> None:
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


class TestM59M63M66LivePostgres(unittest.TestCase):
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

    def test_m66_cross_engine_sqlite_vs_postgres_repeatable_read_streaming(self) -> None:
        pg_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not pg_dsn or not shutil.which("psql"):
            self.skipTest("Set TEST_POSTGRES_DSN with psql installed to test cross-engine SQLite<->PG streaming parity.")
        parsed = urllib.parse.urlparse(pg_dsn)
        base_url = f"postgresql://{parsed.username or 'laravel'}:{parsed.password or 'secret'}@{parsed.hostname or '127.0.0.1'}:{parsed.port or 5432}"
        psql = shutil.which("psql")
        pg_db = "m66_cross_pg"
        dst_dsn = f"{base_url}/{pg_db}"
        subprocess.run([psql, pg_dsn, "-v", "ON_ERROR_STOP=1", "-c", f'DROP DATABASE IF EXISTS "{pg_db}";'], check=True, capture_output=True)
        subprocess.run([psql, pg_dsn, "-v", "ON_ERROR_STOP=1", "-c", f'CREATE DATABASE "{pg_db}";'], check=True, capture_output=True)
        try:
            subprocess.run(
                [
                    psql,
                    dst_dsn,
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    "CREATE TABLE composite_ledger (tenant_id TEXT NOT NULL, entry_id BIGINT NOT NULL, amount BIGINT NOT NULL, active BOOLEAN NOT NULL, PRIMARY KEY (tenant_id, entry_id));"
                    "INSERT INTO composite_ledger SELECT 't-' || ((g - 1) / 100 + 1), ((g - 1) % 100) + 1, g * 10, (g % 2 = 0) FROM generate_series(1, 300) AS g;",
                ],
                check=True,
                capture_output=True,
            )
            with tempfile.TemporaryDirectory() as tmp:
                src_sqlite = Path(tmp) / "src.sqlite"
                conn = sqlite3.connect(src_sqlite)
                conn.execute("CREATE TABLE composite_ledger (tenant_id TEXT NOT NULL, entry_id INTEGER NOT NULL, amount INTEGER NOT NULL, active INTEGER NOT NULL, PRIMARY KEY (tenant_id, entry_id))")
                conn.executemany(
                    "INSERT INTO composite_ledger VALUES (?, ?, ?, ?)",
                    [(f"t-{(g - 1) // 100 + 1}", ((g - 1) % 100) + 1, g * 10, 1 if g % 2 == 0 else 0) for g in range(1, 301)],
                )
                conn.commit()
                conn.close()

                res = db_mod.stream_compare_tables(
                    src_sqlite,
                    dst_dsn,
                    ["composite_ledger"],
                    source_driver="sqlite",
                    target_driver="pgsql",
                    pk_columns=["tenant_id", "entry_id"],
                    chunk_size=75,
                    boolean_columns={"active"},
                )
                self.assertTrue(res["parity"], res)
                self.assertEqual(res["source_driver"], "sqlite")
                self.assertEqual(res["target_driver"], "pgsql")
                self.assertEqual(res["snapshot_isolation"]["source"], "sqlite_snapshot_tx")
                self.assertEqual(res["snapshot_isolation"]["target"], "pgsql_repeatable_read_read_only")
                self.assertEqual(res["total_rows_compared"], 300)
                self.assertEqual(res["peak_chunk_rows"], 75)
        finally:
            subprocess.run([psql, pg_dsn, "-c", f'DROP DATABASE IF EXISTS "{pg_db}";'], check=False, capture_output=True)

    def test_m63_genuine_legacy_laravel_erp_behavioral_parity(self) -> None:
        base_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_POSTGRES_DSN to run genuine M63 Composer Laravel -> Go behavioral parity benchmark.")
        php_bin = shutil.which("php")
        composer_bin = shutil.which("composer")
        laravel_bin = shutil.which("laravel")
        go_bin = shutil.which("go")
        psql_bin = shutil.which("psql")
        if not all([php_bin, composer_bin, laravel_bin, go_bin, psql_bin]):
            self.skipTest("Requires php, composer, laravel, go, and psql on PATH.")

        parsed = urllib.parse.urlparse(base_dsn)
        base_url = f"postgresql://{parsed.username or 'laravel'}:{parsed.password or 'secret'}@{parsed.hostname or '127.0.0.1'}:{parsed.port or 5432}"
        php_db = "lm_m63_php"
        go_db = "lm_m63_go"
        php_dsn = f"{base_url}/{php_db}"
        go_dsn = f"{base_url}/{go_db}"
        for dbn in (php_db, go_db):
            subprocess.run([psql_bin, base_dsn, "-v", "ON_ERROR_STOP=1", "-c", f'DROP DATABASE IF EXISTS "{dbn}";'], check=True, capture_output=True)
            subprocess.run([psql_bin, base_dsn, "-v", "ON_ERROR_STOP=1", "-c", f'CREATE DATABASE "{dbn}";'], check=True, capture_output=True)

        net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
        procs: list[subprocess.Popen[str]] = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                php_app = ws / "erp-php"
                go_app = ws / "erp-go"
                mig = ws / ".laravel-migrate"

                # 1. Install a genuine Composer Laravel PHP application
                subprocess.run(
                    [composer_bin, "create-project", "--no-interaction", "-q", "laravel/laravel", str(php_app)],
                    env=net_env,
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                db_host = parsed.hostname or "127.0.0.1"
                db_port = parsed.port or 5432
                db_user = parsed.username or "laravel"
                db_pass = parsed.password or "secret"
                env_txt = (
                    "APP_NAME=ErpPhp\nAPP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
                    f"DB_CONNECTION=pgsql\nDB_HOST={db_host}\nDB_PORT={db_port}\nDB_DATABASE={php_db}\nDB_USERNAME={db_user}\nDB_PASSWORD={db_pass}\n"
                    "SESSION_DRIVER=array\nCACHE_STORE=array\nQUEUE_CONNECTION=sync\n"
                )
                (php_app / ".env").write_text(env_txt, encoding="utf-8")
                (php_app / ".env.example").write_text(env_txt, encoding="utf-8")
                for cfg_name, repl in (
                    ("session.php", ("env('SESSION_DRIVER', 'database')", "env('SESSION_DRIVER', 'array')")),
                    ("cache.php", ("env('CACHE_STORE', 'database')", "env('CACHE_STORE', 'array')")),
                    ("queue.php", ("env('QUEUE_CONNECTION', 'database')", "env('QUEUE_CONNECTION', 'sync')")),
                ):
                    cfg_f = php_app / "config" / cfg_name
                    if cfg_f.is_file():
                        cfg_f.write_text(cfg_f.read_text(encoding="utf-8").replace(repl[0], repl[1]), encoding="utf-8")

                # Legacy ERP migrations, models, relationships, FormRequests, controllers, jobs, events, schedule & seeders
                (php_app / "database" / "migrations" / "2026_12_05_000001_create_accounts_table.php").write_text(
                    "<?php\nuse Illuminate\\Database\\Migrations\\Migration;\nuse Illuminate\\Database\\Schema\\Blueprint;\nuse Illuminate\\Support\\Facades\\Schema;\n"
                    "return new class extends Migration {\n"
                    "  public function up(): void {\n"
                    "    Schema::create('accounts', function (Blueprint $table) {\n"
                    "      $table->id(); $table->string('code', 32)->unique(); $table->string('name', 120); $table->integer('balance_cents')->default(0); $table->string('status', 24)->default('open'); $table->timestamps();\n"
                    "    });\n"
                    "  }\n"
                    "  public function down(): void { Schema::dropIfExists('accounts'); }\n"
                    "};\n",
                    encoding="utf-8",
                )
                (php_app / "database" / "migrations" / "2026_12_05_000002_create_ledger_entries_table.php").write_text(
                    "<?php\nuse Illuminate\\Database\\Migrations\\Migration;\nuse Illuminate\\Database\\Schema\\Blueprint;\nuse Illuminate\\Support\\Facades\\Schema;\n"
                    "return new class extends Migration {\n"
                    "  public function up(): void {\n"
                    "    Schema::create('ledger_entries', function (Blueprint $table) {\n"
                    "      $table->id(); $table->foreignId('account_id')->constrained('accounts')->cascadeOnDelete();\n"
                    "      $table->string('sku', 64)->unique(); $table->integer('delta'); $table->string('notes', 500)->nullable(); $table->timestamps();\n"
                    "    });\n"
                    "  }\n"
                    "  public function down(): void { Schema::dropIfExists('ledger_entries'); }\n"
                    "};\n",
                    encoding="utf-8",
                )
                (php_app / "app" / "Models" / "Account.php").write_text(
                    "<?php\nnamespace App\\Models;\nuse Illuminate\\Database\\Eloquent\\Model;\nuse Illuminate\\Database\\Eloquent\\Relations\\HasMany;\n"
                    "class Account extends Model {\n"
                    "  protected $fillable = ['code', 'name', 'balance_cents', 'status'];\n"
                    "  public function entries(): HasMany { return $this->hasMany(LedgerEntry::class); }\n"
                    "}\n",
                    encoding="utf-8",
                )
                (php_app / "app" / "Models" / "LedgerEntry.php").write_text(
                    "<?php\nnamespace App\\Models;\nuse Illuminate\\Database\\Eloquent\\Model;\nuse Illuminate\\Database\\Eloquent\\Relations\\BelongsTo;\n"
                    "class LedgerEntry extends Model {\n"
                    "  protected $fillable = ['account_id', 'sku', 'delta', 'notes'];\n"
                    "  public function account(): BelongsTo { return $this->belongsTo(Account::class); }\n"
                    "}\n",
                    encoding="utf-8",
                )
                (php_app / "app" / "Http" / "Requests").mkdir(parents=True, exist_ok=True)
                (php_app / "app" / "Http" / "Requests" / "StoreAccountRequest.php").write_text(
                    "<?php\nnamespace App\\Http\\Requests;\nuse Illuminate\\Foundation\\Http\\FormRequest;\n"
                    "class StoreAccountRequest extends FormRequest {\n"
                    "  public function authorize(): bool { return true; }\n"
                    "  public function rules(): array {\n"
                    "    return ['code'=>'required|string|max:32|unique:accounts,code','name'=>'required|string|max:120','balance_cents'=>'required|integer|min:0','status'=>'required|string|max:24'];\n"
                    "  }\n}\n",
                    encoding="utf-8",
                )
                (php_app / "app" / "Http" / "Requests" / "StoreLedgerEntryRequest.php").write_text(
                    "<?php\nnamespace App\\Http\\Requests;\nuse Illuminate\\Foundation\\Http\\FormRequest;\n"
                    "class StoreLedgerEntryRequest extends FormRequest {\n"
                    "  public function authorize(): bool { return true; }\n"
                    "  public function rules(): array {\n"
                    "    return ['account_id'=>'required|integer|min:1','sku'=>'required|string|max:64|unique:ledger_entries,sku','delta'=>'required|integer|min:-500','notes'=>'nullable|string|max:500'];\n"
                    "  }\n}\n",
                    encoding="utf-8",
                )
                (php_app / "app" / "Http" / "Controllers" / "AccountController.php").write_text(
                    "<?php\nnamespace App\\Http\\Controllers;\nuse App\\Http\\Requests\\StoreAccountRequest;\nuse App\\Models\\Account;\nuse Illuminate\\Http\\JsonResponse;\nuse Illuminate\\Support\\Facades\\DB;\n"
                    "class AccountController extends Controller {\n"
                    "  public function index(): JsonResponse { return response()->json(['accounts' => Account::query()->orderBy('id')->get()]); }\n"
                    "  public function store(StoreAccountRequest $r): JsonResponse { $a = DB::transaction(fn () => Account::create($r->validated())); return response()->json($a, 201); }\n"
                    "}\n",
                    encoding="utf-8",
                )
                (php_app / "app" / "Http" / "Controllers" / "LedgerEntryController.php").write_text(
                    "<?php\nnamespace App\\Http\\Controllers;\nuse App\\Http\\Requests\\StoreLedgerEntryRequest;\nuse App\\Models\\LedgerEntry;\nuse Illuminate\\Http\\JsonResponse;\nuse Illuminate\\Support\\Facades\\DB;\n"
                    "class LedgerEntryController extends Controller {\n"
                    "  public function index(): JsonResponse { return response()->json(['ledger_entries' => LedgerEntry::query()->orderBy('id')->get()]); }\n"
                    "  public function store(StoreLedgerEntryRequest $r): JsonResponse { $e = DB::transaction(fn () => LedgerEntry::create($r->validated())); return response()->json($e, 201); }\n"
                    "}\n",
                    encoding="utf-8",
                )
                (php_app / "app" / "Jobs").mkdir(parents=True, exist_ok=True)
                (php_app / "app" / "Jobs" / "ReconcileErpJob.php").write_text(
                    "<?php\nnamespace App\\Jobs;\nuse Illuminate\\Contracts\\Queue\\ShouldQueue;\nclass ReconcileErpJob implements ShouldQueue { public function handle(): void {} }\n",
                    encoding="utf-8",
                )
                (php_app / "app" / "Events").mkdir(parents=True, exist_ok=True)
                (php_app / "app" / "Events" / "LedgerRecorded.php").write_text(
                    "<?php\nnamespace App\\Events;\nclass LedgerRecorded {}\n",
                    encoding="utf-8",
                )
                (php_app / "routes" / "console.php").write_text(
                    "<?php\nuse Illuminate\\Support\\Facades\\Schedule;\nSchedule::call(fn () => null)->hourly();\n",
                    encoding="utf-8",
                )
                (php_app / "routes" / "api.php").write_text(
                    "<?php\nuse App\\Http\\Controllers\\AccountController;\nuse App\\Http\\Controllers\\LedgerEntryController;\nuse Illuminate\\Support\\Facades\\Route;\n"
                    "Route::get('/accounts', [AccountController::class, 'index']);\n"
                    "Route::post('/accounts', [AccountController::class, 'store']);\n"
                    "Route::get('/ledger_entries', [LedgerEntryController::class, 'index']);\n"
                    "Route::post('/ledger_entries', [LedgerEntryController::class, 'store']);\n",
                    encoding="utf-8",
                )
                boot_p = php_app / "bootstrap" / "app.php"
                boot_p.write_text(
                    boot_p.read_text(encoding="utf-8").replace(
                        "web: __DIR__.'/../routes/web.php',",
                        "web: __DIR__.'/../routes/web.php',\n        api: __DIR__.'/../routes/api.php',",
                    ),
                    encoding="utf-8",
                )
                (php_app / "database" / "seeders" / "DatabaseSeeder.php").write_text(
                    "<?php\nnamespace Database\\Seeders;\nuse App\\Models\\Account;\nuse App\\Models\\LedgerEntry;\nuse Illuminate\\Database\\Seeder;\n"
                    "class DatabaseSeeder extends Seeder {\n"
                    "  public function run(): void {\n"
                    "    $a = Account::create(['code'=>'ACT-SEED-1','name'=>'Operating','balance_cents'=>5000,'status'=>'open']);\n"
                    "    LedgerEntry::create(['account_id'=>$a->id,'sku'=>'LED-SEED-1','delta'=>500,'notes'=>'seed opening']);\n"
                    "  }\n}\n",
                    encoding="utf-8",
                )
                subprocess.run([php_bin, "artisan", "migrate", "--force"], cwd=str(php_app), env=net_env, check=True, capture_output=True)
                subprocess.run([php_bin, "artisan", "db:seed", "--force"], cwd=str(php_app), env=net_env, check=True, capture_output=True)

                # 2. Scaffold clean official Go target and generate 100% via toolkit (ZERO manual Go handler code!)
                subprocess.run([laravel_bin, "new", go_app.name, "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True)
                state_mod.init_workspace(ws, source_path=php_app, go_target=go_app, active_target="go")
                audit_mod.audit_laravel_app(php_app, output_dir=mig / "audit")
                fi_mod.discover_framework_intelligence(go_app, "go", output_dir=mig / "framework-intelligence" / "go")
                (mig / "contracts").mkdir(parents=True, exist_ok=True)
                planner_mod.generate_migration_plan(
                    mig / "audit", mig / "framework-intelligence" / "go", mig / "contracts", "go", mig / "plans" / "go", go_app
                )
                state_mod.approve_plan(ws, "go", package_decisions={})
                gen = scaffold_mod.generate_from_audit(mig / "audit", go_app, "go", allow_overwrite=True)
                self.assertIn("accounts", gen["tables_migrated"])
                self.assertIn("ledger_entries", gen["tables_migrated"])

                (go_app / ".env").write_text(
                    f"APP_NAME=ErpGo\nAPP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\nDATABASE_URL={go_dsn}\n",
                    encoding="utf-8",
                )
                subprocess.run([go_bin, "run", ".", "migrate"], cwd=str(go_app), env={**net_env, "DATABASE_URL": go_dsn}, check=True, capture_output=True, text=True)
                # Mirror initial seeded DB rows into Go DB before running the shared behavioral test suite on both runtimes
                subprocess.run(
                    [
                        psql_bin,
                        go_dsn,
                        "-v",
                        "ON_ERROR_STOP=1",
                        "-c",
                        "INSERT INTO accounts (id, code, name, balance_cents, status, created_at, updated_at) VALUES (1, 'ACT-SEED-1', 'Operating', 5000, 'open', NOW(), NOW());"
                        "SELECT setval('accounts_id_seq', 1, true);"
                        "INSERT INTO ledger_entries (id, account_id, sku, delta, notes, created_at, updated_at) VALUES (1, 1, 'LED-SEED-1', 500, 'seed opening', NOW(), NOW());"
                        "SELECT setval('ledger_entries_id_seq', 1, true);",
                    ],
                    check=True,
                    capture_output=True,
                )

                go_bin_exe = ws / "erp-go-bin"
                subprocess.run([go_bin, "build", "-o", str(go_bin_exe), "."], cwd=str(go_app), env=net_env, check=True, capture_output=True, text=True)
                p_php, p_go = _free_port(), _free_port()
                proc_php = subprocess.Popen([php_bin, "-S", f"127.0.0.1:{p_php}", "-t", "public"], cwd=str(php_app), env=net_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                proc_go = subprocess.Popen([str(go_bin_exe), "serve", "--host=127.0.0.1", f"--port={p_go}"], cwd=str(go_app), env={**net_env, "DATABASE_URL": go_dsn}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                procs.extend([proc_php, proc_go])
                php_url = f"http://127.0.0.1:{p_php}"
                go_url = f"http://127.0.0.1:{p_go}"
                _wait_ready(f"{php_url}/api/accounts")
                _wait_ready(f"{go_url}/api/accounts")

                # 3. Execute the EXACT same business-level behavioral test suite against BOTH PHP and generated Go!
                def _run_erp_behavioral_suite(base: str, label: str) -> dict[str, Any]:
                    st0, body0 = _http_json(f"{base}/api/accounts")
                    self.assertEqual(st0, 200, f"{label} list accounts failed: {body0}")
                    self.assertEqual(body0["accounts"][0]["code"], "ACT-SEED-1")

                    # Invalid account -> 422
                    st_bad_acc, _ = _http_json(f"{base}/api/accounts", "POST", {"code": "", "name": "Bad", "balance_cents": -1, "status": "open"})
                    self.assertEqual(st_bad_acc, 422, f"{label} invalid account did not 422")

                    # Valid new account -> 201, duplicate -> 422
                    st_acc, acc_res = _http_json(f"{base}/api/accounts", "POST", {"code": "ACT-LIVE-2", "name": "Reserve", "balance_cents": 1000, "status": "open"})
                    self.assertEqual(st_acc, 201, f"{label} create account failed: {acc_res}")
                    st_dup_acc, _ = _http_json(f"{base}/api/accounts", "POST", {"code": "ACT-LIVE-2", "name": "Dup", "balance_cents": 10, "status": "open"})
                    self.assertEqual(st_dup_acc, 422, f"{label} duplicate account did not 422")

                    # Signed negative delta (-250 >= -500) + nullable notes -> 201
                    st_ent, ent_res = _http_json(f"{base}/api/ledger_entries", "POST", {"account_id": 2, "sku": "LED-LIVE-1", "delta": -250, "notes": None})
                    self.assertEqual(st_ent, 201, f"{label} negative delta entry failed: {ent_res}")
                    self.assertEqual(int(ent_res["delta"]), -250)
                    self.assertIsNone(ent_res.get("notes"))

                    # Out-of-range negative delta (-600 < -500) -> 422, duplicate sku -> 422
                    st_bad_d, _ = _http_json(f"{base}/api/ledger_entries", "POST", {"account_id": 2, "sku": "LED-BAD", "delta": -600, "notes": "too low"})
                    self.assertEqual(st_bad_d, 422, f"{label} delta<-500 did not 422")
                    st_dup_sku, _ = _http_json(f"{base}/api/ledger_entries", "POST", {"account_id": 2, "sku": "LED-LIVE-1", "delta": 10, "notes": None})
                    self.assertEqual(st_dup_sku, 422, f"{label} duplicate sku did not 422")

                    st_list, entries_body = _http_json(f"{base}/api/ledger_entries")
                    self.assertEqual(st_list, 200)
                    return {"accounts": len(body0["accounts"]), "entries": entries_body["ledger_entries"]}

                res_php = _run_erp_behavioral_suite(php_url, "PHP")
                res_go = _run_erp_behavioral_suite(go_url, "Go")
                self.assertEqual(len(res_php["entries"]), 2)
                self.assertEqual(len(res_go["entries"]), 2)
                self.assertEqual([e["sku"] for e in res_php["entries"]], [e["sku"] for e in res_go["entries"]])
                self.assertEqual([int(e["delta"]) for e in res_php["entries"]], [int(e["delta"]) for e in res_go["entries"]])

                shadow = runner_mod.shadow_replay(php_url, go_url, [{"method": "GET", "uri": "/api/accounts"}, {"method": "GET", "uri": "/api/ledger_entries"}])
                self.assertEqual(shadow["overall_status"], "verified", shadow)

                # Verify streaming PG parity across both live databases
                stream_res = db_mod.stream_compare_tables(
                    php_dsn,
                    go_dsn,
                    ["accounts", "ledger_entries"],
                    driver="pgsql",
                    chunk_size=10,
                    ignore_columns={"created_at", "updated_at"},
                )
                self.assertTrue(stream_res["parity"], stream_res)
        finally:
            for p in procs:
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        p.kill()
                for s in (p.stdout, p.stderr):
                    if s is not None:
                        s.close()
            for dbn in (php_db, go_db):
                subprocess.run([psql_bin, base_dsn, "-c", f'DROP DATABASE IF EXISTS "{dbn}";'], check=False, capture_output=True)


if __name__ == "__main__":
    unittest.main()
