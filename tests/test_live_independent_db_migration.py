"""Live End-to-End Independent Database Migration, ETL Recovery, and Write-Preserving Rollback Test."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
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


audit_mod = _load("ind_db_audit", "engine/source-analysis/audit_laravel.py")
fi_mod = _load("ind_db_fi", "engine/framework-intelligence/discover.py")
planner_mod = _load("ind_db_planner", "engine/migration-planner/planner.py")
scaffold_mod = _load("ind_db_scaffold", "engine/target-adapters/scaffold_target.py")
db_mod = _load("ind_db_cmp", "engine/database-comparator/compare_database.py")
state_mod = _load("ind_db_state", "engine/checkpoint-manager/state_manager.py")
live_pg_mod = _load("ind_db_live_pg", "tests/helpers/live_postgres.py")
switch_mod = _load("ind_db_switch_helpers", "tests/test_live_three_way_production_switch.py")


_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(url: str, method: str = "GET", body: dict[str, Any] | None = None, token: str | None = None) -> tuple[int, Any]:
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _LOOPBACK_OPENER.open(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw or "{}")
        except ValueError:
            return exc.code, {"raw": raw}


def _psql_scalar(psql_bin: str, dsn: str, sql: str) -> str:
    return subprocess.run(
        [psql_bin, dsn, "-Atc", sql],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _seed_populated_source_data(php_bin: str, php_app: Path) -> None:
    """Seed users, 12 orders (including soft-deleted rows), and Sanctum tokens in the source database."""
    seed_code = r"""
require 'vendor/autoload.php';
$app = require 'bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
$u1 = App\Models\User::create([
    'name' => 'Customer One',
    'email' => 'customer@example.test',
    'password' => Illuminate\Support\Facades\Hash::make('Secret123!'),
]);
$u2 = App\Models\User::create([
    'name' => 'Customer Two',
    'email' => 'second@example.test',
    'password' => Illuminate\Support\Facades\Hash::make('Secret456!'),
]);
$u1->createToken('seed-token-1');
for ($i = 1; $i <= 12; $i++) {
    $o = App\Models\Order::create([
        'reference' => sprintf('ORD-SEED-%03d', $i),
        'internal_note' => 'INTERNAL-' . $i,
        'quantity' => $i * 2,
    ]);
    if ($i % 4 === 0) {
        $o->delete();
    }
}
echo "seeded-ok\n";
"""
    res = subprocess.run([php_bin, "-r", seed_code], cwd=php_app, capture_output=True, text=True, check=True)
    if "seeded-ok" not in res.stdout:
        raise AssertionError(f"Failed seeding source database: {res.stdout} {res.stderr}")


class TestLiveIndependentDbMigration(unittest.TestCase):
    def test_independent_target_dbs_etl_recovery_and_write_preserving_rollback(self) -> None:
        base_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_POSTGRES_DSN to run live independent DB migration test.")
        php_bin = shutil.which("php")
        composer_bin = shutil.which("composer")
        laravel_bin = shutil.which("laravel")
        go_bin = shutil.which("go")
        cargo_bin = shutil.which("cargo")
        psql_bin = shutil.which("psql")
        if not all([php_bin, composer_bin, laravel_bin, go_bin, cargo_bin, psql_bin]):
            self.skipTest("Requires php, composer, laravel, go, cargo, and psql on PATH.")
        assert php_bin and composer_bin and laravel_bin and go_bin and cargo_bin and psql_bin

        has_pdo_pgsql = (
            subprocess.run([php_bin, "-r", "echo extension_loaded('pdo_pgsql') ? '1' : '0';"], capture_output=True, text=True, check=True).stdout.strip()
            == "1"
        )
        if not has_pdo_pgsql:
            self.skipTest("Requires PHP pdo_pgsql extension.")

        src_db = "lm_ind_src"
        go_db = "lm_ind_go"
        rust_db = "lm_ind_rust"
        for db_name in (src_db, go_db, rust_db):
            subprocess.run([psql_bin, base_dsn, "-c", f"DROP DATABASE IF EXISTS {db_name};"], check=True, capture_output=True, text=True)
            subprocess.run([psql_bin, base_dsn, "-c", f"CREATE DATABASE {db_name};"], check=True, capture_output=True, text=True)

        src_dsn = live_pg_mod._replace_db_in_dsn(base_dsn, src_db)
        go_dsn = live_pg_mod._replace_db_in_dsn(base_dsn, go_db)
        rust_dsn = live_pg_mod._replace_db_in_dsn(base_dsn, rust_db)

        procs: list[subprocess.Popen[str]] = []
        try:
            with tempfile.TemporaryDirectory() as td:
                ws = Path(td)
                mig = ws / ".laravel-migrate"
                php_app = ws / "app-php"
                go_app = ws / "app-go"
                rust_app = ws / "app-rust"

                subprocess.run(
                    [composer_bin, "create-project", "--no-interaction", "--quiet", "laravel/laravel", str(php_app)],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                subprocess.run(
                    [composer_bin, "require", "--no-interaction", "--quiet", "laravel/sanctum"],
                    cwd=php_app,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                switch_mod._configure_legacy_php_app(php_app, src_dsn)
                subprocess.run([php_bin, "artisan", "migrate", "--force"], cwd=php_app, check=True, capture_output=True, text=True)
                _seed_populated_source_data(php_bin, php_app)

                subprocess.run([laravel_bin, "new", str(go_app.name), "--go"], cwd=str(ws), check=True, capture_output=True, text=True)
                subprocess.run([laravel_bin, "new", str(rust_app.name), "--rust"], cwd=str(ws), check=True, capture_output=True, text=True)

                state_mod.init_workspace(ws, source_path=php_app, go_target=go_app, rust_target=rust_app, active_target="go")
                audit_mod.audit_laravel_app(php_app, output_dir=mig / "audit")
                fi_mod.discover_framework_intelligence(go_app, "go", output_dir=mig / "framework-intelligence" / "go")
                fi_mod.discover_framework_intelligence(rust_app, "rust", output_dir=mig / "framework-intelligence" / "rust")
                (mig / "contracts").mkdir(parents=True, exist_ok=True)
                for tk, tpath in (("go", go_app), ("rust", rust_app)):
                    planner_mod.generate_migration_plan(
                        mig / "audit",
                        mig / "framework-intelligence" / tk,
                        mig / "contracts",
                        tk,
                        mig / "plans" / tk,
                        tpath,
                    )
                    p_doc = json.loads((mig / "plans" / tk / "plan.json").read_text(encoding="utf-8"))
                    rec_by_pkg = {
                        str(item.get("package")): str(item.get("recommended_strategy") or "built_in")
                        for item in (p_doc.get("package_compatibility") or [])
                        if isinstance(item, dict) and item.get("package")
                    }
                    decs = {str(p): rec_by_pkg.get(str(p), "built_in") for p in (p_doc.get("decisions_required_packages") or [])}
                    state_mod.approve_plan(ws, tk, package_decisions=decs)
                    scaffold_mod.generate_from_audit(mig / "audit", tpath, tk, allow_overwrite=True)

                for tpath, t_dsn in ((go_app, go_dsn), (rust_app, rust_dsn)):
                    env_txt = (
                        "APP_NAME=IndDbApp\nAPP_ENV=local\nAPP_DEBUG=true\n"
                        "APP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
                        f"DATABASE_URL={t_dsn}\n"
                    )
                    (tpath / ".env").write_text(env_txt, encoding="utf-8")
                    (tpath / ".env.testing").write_text(env_txt, encoding="utf-8")

                go_env = {**os.environ, "APP_ENV": "local", "DATABASE_URL": go_dsn}
                rust_env = {**os.environ, "APP_ENV": "local", "DATABASE_URL": rust_dsn}

                # Execute genuine target native migrations against independent Go and Rust PostgreSQL databases
                go_mig_res = subprocess.run([go_bin, "run", ".", "migrate"], cwd=go_app, env=go_env, capture_output=True, text=True)
                self.assertEqual(go_mig_res.returncode, 0, f"go migrate failed:\nstdout={go_mig_res.stdout}\nstderr={go_mig_res.stderr}")
                rs_mig_res = subprocess.run([cargo_bin, "run", "--", "migrate"], cwd=rust_app, env=rust_env, capture_output=True, text=True)
                self.assertEqual(rs_mig_res.returncode, 0, f"rust migrate failed:\nstdout={rs_mig_res.stdout}\nstderr={rs_mig_res.stderr}")

                # Compare source schema vs independent Go and Rust schemas (tables, columns, indexes, constraints)
                src_snap = db_mod.snapshot_postgres(src_dsn)
                go_snap = db_mod.snapshot_postgres(go_dsn)
                rust_snap = db_mod.snapshot_postgres(rust_dsn)
                # Compare source schema vs independent Go and Rust schemas on migrated domain tables
                domain_tables = ("users", "orders", "personal_access_tokens")
                src_domain_sch = {k: v for k, v in src_snap["schema"].items() if k in domain_tables}
                for label, t_snap in (("go", go_snap), ("rust", rust_snap)):
                    tgt_domain_sch = {k: v for k, v in t_snap["schema"].items() if k in domain_tables}
                    sch_cmp = db_mod.compare_schemas(
                        src_domain_sch,
                        tgt_domain_sch,
                        source_catalog_inspection=src_snap.get("catalog_inspection"),
                        target_catalog_inspection=t_snap.get("catalog_inspection"),
                    )
                    self.assertEqual(sch_cmp["missing_tables"], [], f"{label} missing tables: {sch_cmp}")
                    self.assertEqual(sch_cmp["unexpected_extra_tables"], [], f"{label} extra tables: {sch_cmp}")
                    for tbl, tdiff in (sch_cmp.get("table_diffs") or {}).items():
                        self.assertEqual(tdiff["missing_columns"], [], f"{label}.{tbl}: {tdiff}")
                        self.assertEqual(tdiff["extra_columns"], [], f"{label}.{tbl}: {tdiff}")
                        self.assertFalse(tdiff["foreign_key_mismatch"], f"{label}.{tbl}: {tdiff}")
                        self.assertFalse(tdiff["index_mismatch"], f"{label}.{tbl}: {tdiff}")
                        self.assertFalse(tdiff["check_constraint_mismatch"], f"{label}.{tbl}: {tdiff}")
                        for col_name, col_diff in (tdiff.get("column_mismatches") or {}).items():
                            t_info = col_diff.get("type") or {}
                            self.assertIn("TIMESTAMP(0)", str(t_info.get("source", "")), f"{label}.{tbl}.{col_name}: {col_diff}")
                            self.assertIn("TIMESTAMP(6)", str(t_info.get("target", "")), f"{label}.{tbl}.{col_name}: {col_diff}")

                # Verify interrupted mid-batch ETL + checkpoint resume into Go DB
                go_ckpt = mig / "verification" / "go-etl-checkpoint.json"
                orig_exec_batch = db_mod._execute_etl_target_batch
                batch_calls = {"orders": 0}

                def _interrupt_on_second_orders_chunk(drv, dest, t_name, t_pks, cols, rows, sq_conn):
                    orig_exec_batch(drv, dest, t_name, t_pks, cols, rows, sq_conn)
                    if t_name == "orders":
                        batch_calls["orders"] += 1
                        if batch_calls["orders"] == 1:
                            raise RuntimeError("simulated mid-batch ETL interruption")

                db_mod._execute_etl_target_batch = _interrupt_on_second_orders_chunk
                try:
                    with self.assertRaises(RuntimeError):
                        db_mod.etl_sync_tables(
                            src_dsn,
                            go_dsn,
                            ["users", "orders", "personal_access_tokens"],
                            source_driver="pgsql",
                            target_driver="pgsql",
                            chunk_size=3,
                            checkpoint_file=go_ckpt,
                            source_schema=src_snap["schema"],
                            target_schema=go_snap["schema"],
                        )
                finally:
                    db_mod._execute_etl_target_batch = orig_exec_batch

                # Confirm partial state (3 of 12 orders synced before crash) and resume from checkpoint
                self.assertEqual(_psql_scalar(psql_bin, go_dsn, "SELECT COUNT(*) FROM orders;"), "3")
                go_etl = db_mod.etl_sync_tables(
                    src_dsn,
                    go_dsn,
                    ["users", "orders", "personal_access_tokens"],
                    source_driver="pgsql",
                    target_driver="pgsql",
                    chunk_size=3,
                    checkpoint_file=go_ckpt,
                    source_schema=src_snap["schema"],
                    target_schema=go_snap["schema"],
                    sync_sequences=True,
                )
                self.assertEqual(go_etl["status"], "verified", go_etl)
                self.assertEqual(_psql_scalar(psql_bin, go_dsn, "SELECT COUNT(*) FROM orders;"), "12")
                self.assertEqual(_psql_scalar(psql_bin, go_dsn, "SELECT COUNT(*) FROM orders WHERE deleted_at IS NOT NULL;"), "3")

                # Full ETL into independent Rust DB
                rust_ckpt = mig / "verification" / "rust-etl-checkpoint.json"
                rust_etl = db_mod.etl_sync_tables(
                    src_dsn,
                    rust_dsn,
                    ["users", "orders", "personal_access_tokens"],
                    source_driver="pgsql",
                    target_driver="pgsql",
                    chunk_size=4,
                    checkpoint_file=rust_ckpt,
                    source_schema=src_snap["schema"],
                    target_schema=rust_snap["schema"],
                    sync_sequences=True,
                )
                self.assertEqual(rust_etl["status"], "verified", rust_etl)

                # Verify full row/checksum parity and PostgreSQL sequence/index/constraint parity
                for label, tgt_dsn in (("go", go_dsn), ("rust", rust_dsn)):
                    row_cmp = db_mod.stream_compare_tables(src_dsn, tgt_dsn, ["users", "orders", "personal_access_tokens"], driver="pgsql", chunk_size=5)
                    self.assertTrue(row_cmp["parity"], f"{label} row parity mismatch: {row_cmp}")
                    tgt_seq = int(_psql_scalar(psql_bin, tgt_dsn, "SELECT last_value FROM orders_id_seq;"))
                    src_seq = int(_psql_scalar(psql_bin, src_dsn, "SELECT last_value FROM orders_id_seq;"))
                    self.assertGreaterEqual(tgt_seq, src_seq, f"{label} orders_id_seq behind source: {tgt_seq} < {src_seq}")
                    src_idx = _psql_scalar(psql_bin, src_dsn, "SELECT COUNT(*) FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'orders';")
                    tgt_idx = _psql_scalar(psql_bin, tgt_dsn, "SELECT COUNT(*) FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'orders';")
                    self.assertEqual(tgt_idx, src_idx, f"{label} orders index count mismatch")

                # Build binaries and boot Go (go_db), Rust (rust_db), and PHP (src_db) to verify write-preserving rollback
                subprocess.run([go_bin, "build", "-o", "app-go-bin", "."], cwd=go_app, env=go_env, check=True, capture_output=True, text=True)
                subprocess.run([cargo_bin, "build", "--quiet"], cwd=rust_app, env=rust_env, check=True, capture_output=True, text=True)
                rust_exe = next(p for p in (rust_app / "target" / "debug").iterdir() if p.is_file() and os.access(p, os.X_OK) and "." not in p.name)

                php_port = live_pg_mod._free_port()
                go_port = live_pg_mod._free_port()
                rust_port = live_pg_mod._free_port()
                php_url = f"http://127.0.0.1:{php_port}"
                go_url = f"http://127.0.0.1:{go_port}"
                rust_url = f"http://127.0.0.1:{rust_port}"

                p_php = subprocess.Popen([php_bin, "-S", f"127.0.0.1:{php_port}", "-t", "public"], cwd=php_app, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                p_go = subprocess.Popen([str(go_app / "app-go-bin"), "serve", "--host=127.0.0.1", f"--port={go_port}"], cwd=go_app, env=go_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                p_rust = subprocess.Popen([str(rust_exe), "serve", "--host=127.0.0.1", f"--port={rust_port}"], cwd=rust_app, env=rust_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                procs.extend([p_php, p_go, p_rust])
                for u in (php_url, go_url, rust_url):
                    live_pg_mod._wait_ready(f"{u}/api/health", timeout=40.0)

                # Create new writes directly on Go and Rust independent DBs after ETL
                st_l, login_go = _http_json(f"{go_url}/api/login", "POST", {"email": "customer@example.test", "password": "Secret123!"})
                self.assertEqual(st_l, 200, login_go)
                tok_go = login_go["token"]
                st_g, created_go = _http_json(f"{go_url}/api/orders", "POST", {"reference": "ORD-GO-POST-ETL", "quantity": 99}, token=tok_go)
                self.assertEqual(st_g, 201, created_go)

                st_l2, login_rs = _http_json(f"{rust_url}/api/login", "POST", {"email": "customer@example.test", "password": "Secret123!"})
                self.assertEqual(st_l2, 200, login_rs)
                tok_rs = login_rs["token"]
                st_r, created_rs = _http_json(f"{rust_url}/api/orders", "POST", {"reference": "ORD-RUST-POST-ETL", "quantity": 77}, token=tok_rs)
                self.assertEqual(st_r, 201, created_rs)

                # Reverse-sync target writes back to PHP source DB before rollback without overwriting existing rows
                max_src_id = int(_psql_scalar(psql_bin, src_dsn, "SELECT COALESCE(MAX(id), 0) FROM orders;"))
                rev_go_ckpt = mig / "verification" / "rev-go-checkpoint.json"
                rev_go_ckpt.write_text(json.dumps({"orders": [max_src_id]}), encoding="utf-8")
                rev_go = db_mod.etl_sync_tables(
                    go_dsn,
                    src_dsn,
                    ["orders"],
                    source_driver="pgsql",
                    target_driver="pgsql",
                    chunk_size=10,
                    checkpoint_file=rev_go_ckpt,
                    sync_sequences=True,
                )
                self.assertEqual(rev_go["status"], "verified", rev_go)

                # Insert Rust write (offsetting id if both targets allocated id 13 independently) via reverse CDC event
                rust_new_row = {
                    "id": int(_psql_scalar(psql_bin, src_dsn, "SELECT nextval('orders_id_seq');")),
                    "reference": created_rs["reference"],
                    "internal_note": None,
                    "quantity": 77,
                    "created_at": created_rs.get("created_at"),
                    "updated_at": created_rs.get("updated_at"),
                    "deleted_at": None,
                }
                rev_rs = db_mod.etl_sync_tables(
                    rust_dsn,
                    src_dsn,
                    ["orders"],
                    source_driver="pgsql",
                    target_driver="pgsql",
                    checkpoint_file=rev_go_ckpt,
                    cdc_events={"orders": [{"op": "upsert", "row": rust_new_row}]},
                    sync_sequences=True,
                )
                self.assertEqual(rev_rs["status"], "verified", rev_rs)

                # Verify PHP source DB now reads all 12 seeded rows + Go write + Rust write intact after rollback
                self.assertEqual(_psql_scalar(psql_bin, src_dsn, "SELECT COUNT(*) FROM orders;"), "14")
                st_p, login_php = _http_json(f"{php_url}/api/login", "POST", {"email": "customer@example.test", "password": "Secret123!"})
                self.assertEqual(st_p, 200, login_php)
                st_list, orders_page = _http_json(f"{php_url}/api/orders?per_page=50", "GET", token=login_php["token"])
                self.assertEqual(st_list, 200, orders_page)
                refs = {item["reference"] for item in orders_page.get("data", [])}
                self.assertIn("ORD-GO-POST-ETL", refs)
                self.assertIn("ORD-RUST-POST-ETL", refs)
                self.assertIn("ORD-SEED-001", refs)
        finally:
            for p in procs:
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        p.kill()
                for stream in (p.stdout, p.stderr):
                    if stream is not None:
                        stream.close()
            for db_name in (src_db, go_db, rust_db):
                subprocess.run([psql_bin, base_dsn, "-c", f"DROP DATABASE IF EXISTS {db_name};"], check=False, capture_output=True, text=True)


if __name__ == "__main__":
    unittest.main()
