"""M43: Live MySQL 8+ repeatable-read DDL-freeze parity & multi-connection / read-write split verification."""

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


db_mod = _load("m43_db", "engine/database-comparator/compare_database.py")
scaffold_mod = _load("m43_scaffold", "engine/target-adapters/scaffold_target.py")


def _replace_mysql_db(dsn: str, db_name: str) -> str:
    parsed = urllib.parse.urlparse(dsn)
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, f"/{db_name}", parsed.params, parsed.query, parsed.fragment))


class TestM43MySqlDdlFreezeAndRwSplit(unittest.TestCase):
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

    def test_live_m43_mysql8_ddl_freeze_and_multi_connection_rw_split_parity(self) -> None:
        base_dsn = os.environ.get("TEST_MYSQL_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_MYSQL_DSN (e.g. mysql://root:pw@127.0.0.1:3306/mysql) to run live MySQL 8 tests.")
        if not shutil.which("mysql") or not shutil.which("mysqldump"):
            self.skipTest("Requires `mysql` and `mysqldump` CLI tools on PATH.")

        base_flags, _, _, base_env = db_mod._mysql_cli_conn(base_dsn)
        w_db = "lm_m43_writer"
        r_db = "lm_m43_reader"
        w_dsn = _replace_mysql_db(base_dsn, w_db)
        r_dsn = _replace_mysql_db(base_dsn, r_db)

        subprocess.run(["mysql", *base_flags, "-e", f"DROP DATABASE IF EXISTS {w_db}; DROP DATABASE IF EXISTS {r_db}; CREATE DATABASE {w_db}; CREATE DATABASE {r_db};"], env=base_env, check=True, capture_output=True, text=True)
        try:
            ddl_and_seed = """
            CREATE TABLE customers (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                email VARCHAR(128) NOT NULL UNIQUE
            );
            CREATE TABLE invoices (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                customer_id BIGINT NOT NULL,
                sku VARCHAR(64) NOT NULL UNIQUE,
                total DECIMAL(12,2) NOT NULL,
                CONSTRAINT chk_total CHECK (total >= 0),
                CONSTRAINT fk_inv_cust FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE
            );
            CREATE VIEW v_high_value_invoices AS SELECT id, sku, total FROM invoices WHERE total >= 100.00;
            INSERT INTO customers (id, email) VALUES (1, 'buyer@example.test');
            INSERT INTO invoices (id, customer_id, sku, total) VALUES (10, 1, 'MY-SKU-1', 149.95);
            """
            for dsn in (w_dsn, r_dsn):
                cf, _, _, ce = db_mod._mysql_cli_conn(dsn)
                subprocess.run(["mysql", *cf, "-e", ddl_and_seed], env=ce, check=True, capture_output=True, text=True)

            # 1. Verify DDL-freeze honesty difference
            snap_no_freeze = db_mod.snapshot_mysql(w_dsn, ddl_freeze=False)
            self.assertFalse(snap_no_freeze["catalog_inspection"]["single_transaction_snapshot"])
            self.assertFalse(snap_no_freeze["catalog_inspection"]["ddl_freeze_applied"])

            snap_frozen = db_mod.snapshot_mysql(w_dsn, ddl_freeze=True)
            self.assertEqual(snap_frozen["catalog_inspection"]["status"], "complete", snap_frozen["catalog_inspection"])
            self.assertTrue(snap_frozen["catalog_inspection"]["single_transaction_snapshot"], snap_frozen["catalog_inspection"])
            self.assertTrue(snap_frozen["catalog_inspection"]["ddl_freeze_applied"])

            # 2. Verify synced writer <-> reader multi-connection parity
            rw_ok = db_mod.verify_mysql_rw_split_and_ddl_freeze(w_dsn, r_dsn)
            self.assertTrue(rw_ok["passed"], rw_ok)
            self.assertTrue(rw_ok["ddl_freeze_verified"])

            # 3. Introduce replication lag / diverged write on writer only -> MUST fail closed
            wf, _, _, we = db_mod._mysql_cli_conn(w_dsn)
            subprocess.run(["mysql", *wf, "-e", "INSERT INTO invoices (id, customer_id, sku, total) VALUES (11, 1, 'MY-SKU-LAG', 50.00);"], env=we, check=True, capture_output=True, text=True)
            rw_lag = db_mod.verify_mysql_rw_split_and_ddl_freeze(w_dsn, r_dsn)
            self.assertFalse(rw_lag["passed"])
        finally:
            subprocess.run(["mysql", *base_flags, "-e", f"DROP DATABASE IF EXISTS {w_db}; DROP DATABASE IF EXISTS {r_db};"], env=base_env, check=False, capture_output=True, text=True)

    def test_live_m66_mysql8_composite_pk_and_cross_engine_sqlite_streaming(self) -> None:
        base_dsn = os.environ.get("TEST_MYSQL_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_MYSQL_DSN to run live MySQL 8 streaming comparison tests.")
        if not shutil.which("mysql"):
            self.skipTest("Requires `mysql` CLI on PATH.")

        base_flags, _, _, base_env = db_mod._mysql_cli_conn(base_dsn)
        src_db = "lm_m66_src"
        dst_db = "lm_m66_dst"
        src_dsn = _replace_mysql_db(base_dsn, src_db)
        dst_dsn = _replace_mysql_db(base_dsn, dst_db)
        subprocess.run(
            ["mysql", *base_flags, "-e", f"DROP DATABASE IF EXISTS {src_db}; DROP DATABASE IF EXISTS {dst_db}; CREATE DATABASE {src_db}; CREATE DATABASE {dst_db};"],
            env=base_env,
            check=True,
            capture_output=True,
            text=True,
        )
        try:
            ddl = (
                "CREATE TABLE tenant_entries ("
                "tenant_id VARCHAR(32) NOT NULL, "
                "seq BIGINT NOT NULL, "
                "amount BIGINT NOT NULL, "
                "active BOOLEAN NOT NULL, "
                "PRIMARY KEY (tenant_id, seq)"
                ");"
            )
            values = []
            sqlite_rows = []
            for t in range(1, 5):
                for s in range(1, 66):
                    amt = (t * 1000 + s) * 10
                    act = 1 if s % 2 == 0 else 0
                    values.append(f"('t-{t}', {s}, {amt}, {act})")
                    sqlite_rows.append((f"t-{t}", s, amt, act))
            insert_sql = "INSERT INTO tenant_entries (tenant_id, seq, amount, active) VALUES " + ",".join(values) + ";"
            for dsn in (src_dsn, dst_dsn):
                cf, _, _, ce = db_mod._mysql_cli_conn(dsn)
                subprocess.run(["mysql", *cf, "-e", ddl + insert_sql], env=ce, check=True, capture_output=True, text=True)

            # 1. Same-engine MySQL <-> MySQL composite-PK streaming with repeatable-read snapshot
            res_my = db_mod.stream_compare_tables(
                src_dsn,
                dst_dsn,
                ["tenant_entries"],
                source_driver="mysql",
                target_driver="mysql",
                pk_columns=["tenant_id", "seq"],
                chunk_size=60,
                boolean_columns={"active"},
            )
            self.assertTrue(res_my["parity"], res_my)
            self.assertEqual(res_my["snapshot_isolation"]["source"], "mysql_repeatable_read_consistent_snapshot")
            self.assertEqual(res_my["snapshot_isolation"]["target"], "mysql_repeatable_read_consistent_snapshot")
            self.assertEqual(res_my["total_rows_compared"], 260)
            self.assertEqual(res_my["peak_chunk_rows"], 60)

            # 2. Cross-engine SQLite <-> MySQL composite-PK streaming
            with tempfile.TemporaryDirectory() as tmp:
                sq_path = Path(tmp) / "src.sqlite"
                conn = sqlite3.connect(sq_path)
                conn.execute("CREATE TABLE tenant_entries (tenant_id TEXT NOT NULL, seq INTEGER NOT NULL, amount INTEGER NOT NULL, active INTEGER NOT NULL, PRIMARY KEY (tenant_id, seq))")
                conn.executemany("INSERT INTO tenant_entries VALUES (?, ?, ?, ?)", sqlite_rows)
                conn.commit()
                conn.close()

                res_cross = db_mod.stream_compare_tables(
                    sq_path,
                    dst_dsn,
                    ["tenant_entries"],
                    source_driver="sqlite",
                    target_driver="mysql",
                    pk_columns=["tenant_id", "seq"],
                    chunk_size=75,
                    boolean_columns={"active"},
                )
                self.assertTrue(res_cross["parity"], res_cross)
                self.assertEqual(res_cross["snapshot_isolation"]["source"], "sqlite_snapshot_tx")
                self.assertEqual(res_cross["snapshot_isolation"]["target"], "mysql_repeatable_read_consistent_snapshot")

            # 3. Mutate 1 composite-PK row on target -> detects exact keyset mismatch
            df, _, _, de = db_mod._mysql_cli_conn(dst_dsn)
            subprocess.run(["mysql", *df, "-e", "UPDATE tenant_entries SET amount = -999 WHERE tenant_id = 't-3' AND seq = 17;"], env=de, check=True, capture_output=True, text=True)
            res_bad = db_mod.stream_compare_tables(
                src_dsn,
                dst_dsn,
                ["tenant_entries"],
                source_driver="mysql",
                target_driver="mysql",
                pk_columns=["tenant_id", "seq"],
                chunk_size=60,
                boolean_columns={"active"},
            )
            self.assertFalse(res_bad["parity"])
            self.assertEqual(res_bad["mismatches"][0]["pk"], ["t-3", 17])
        finally:
            subprocess.run(["mysql", *base_flags, "-e", f"DROP DATABASE IF EXISTS {src_db}; DROP DATABASE IF EXISTS {dst_db};"], env=base_env, check=False, capture_output=True, text=True)

    def test_live_m65_mysql8_generated_schema_execution_constraints_and_rollback(self) -> None:
        base_dsn = os.environ.get("TEST_MYSQL_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_MYSQL_DSN to run live MySQL 8 M65 schema execution test.")
        for tool in ("mysql", "laravel", "go"):
            if not shutil.which(tool):
                self.skipTest(f"Requires `{tool}` on PATH.")

        base_flags, _, _, base_env = db_mod._mysql_cli_conn(base_dsn)
        go_db = "lm_m65_mysql"
        go_dsn = _replace_mysql_db(base_dsn, go_db)
        subprocess.run(["mysql", *base_flags, "-e", f"DROP DATABASE IF EXISTS {go_db}; CREATE DATABASE {go_db};"], env=base_env, check=True, capture_output=True, text=True)
        net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                audit_dir = ws / ".laravel-migrate" / "audit"
                audit_dir.mkdir(parents=True, exist_ok=True)
                (audit_dir / "inventory.json").write_text(
                    json.dumps(
                        {
                            "routes": [
                                {"method": "GET", "uri": "/api/adjustments", "controller": "AdjustmentController@index"},
                                {"method": "POST", "uri": "/api/adjustments", "controller": "AdjustmentController@store"},
                            ],
                            "request_rules": {
                                "StoreAdjustmentRequest": {
                                    "tenant_id": "required|uuid",
                                    "account_id": "required|integer|min:1",
                                    "delta": "required|integer|min:-500",
                                    "kind": "required|string|max:32",
                                }
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                (audit_dir / "database.json").write_text(
                    json.dumps(
                        {
                            "effective_schema": {
                                "tenants": {
                                    "primary_key": ["id"],
                                    "columns": {
                                        "id": {"type": "UUID", "notnull": True},
                                        "slug": {"type": "VARCHAR(64)", "notnull": True},
                                        "created_at": {"type": "TIMESTAMP", "notnull": False},
                                        "updated_at": {"type": "TIMESTAMP", "notnull": False},
                                    },
                                    "indexes": [{"columns": ["slug"], "unique": True}],
                                    "foreign_keys": [],
                                },
                                "accounts": {
                                    "primary_key": ["tenant_id", "account_id"],
                                    "columns": {
                                        "tenant_id": {"type": "UUID", "notnull": True},
                                        "account_id": {"type": "BIGINT", "notnull": True},
                                        "code": {"type": "VARCHAR(32)", "notnull": True},
                                        "status": {"type": "VARCHAR(24)", "notnull": True, "default": "'open'"},
                                    },
                                    "indexes": [{"columns": ["code"], "unique": True}],
                                    "foreign_keys": [
                                        {"columns": ["tenant_id"], "table": "tenants", "references": ["id"], "on_delete": "CASCADE"}
                                    ],
                                },
                                "adjustments": {
                                    "primary_key": ["id"],
                                    "columns": {
                                        "id": {"type": "UUID", "notnull": True},
                                        "tenant_id": {"type": "UUID", "notnull": True},
                                        "account_id": {"type": "BIGINT", "notnull": True},
                                        "delta": {"type": "INTEGER", "notnull": True},
                                        "abs_delta": {"type": "INTEGER", "notnull": False, "stored_as": "ABS(delta)"},
                                        "kind": {"type": "VARCHAR(32)", "notnull": True},
                                    },
                                    "indexes": [{"columns": ["tenant_id", "kind"], "unique": False}],
                                    "foreign_keys": [
                                        {
                                            "columns": ["tenant_id", "account_id"],
                                            "table": "accounts",
                                            "references": ["tenant_id", "account_id"],
                                            "on_delete": "CASCADE",
                                            "on_update": "RESTRICT",
                                        }
                                    ],
                                    "checks": [{"name": "adjustments_delta_nonzero", "condition": "delta <> 0"}],
                                },
                            }
                        }
                    ),
                    encoding="utf-8",
                )

                go_dir = ws / "schema-mysql-go"
                subprocess.run(["laravel", "new", "schema-mysql-go", "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True)
                scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)

                # Switch Go starter app driver from postgres.Driver to mysql.Driver
                app_go = go_dir / "bootstrap" / "app.go"
                app_src = app_go.read_text(encoding="utf-8")
                app_src = app_src.replace("go.laravel.com/db/postgres", "go.laravel.com/db/mysql").replace("postgres.Driver", "mysql.Driver")
                app_go.write_text(app_src, encoding="utf-8")
                subprocess.run(["go", "mod", "tidy"], cwd=str(go_dir), env=net_env, check=True, capture_output=True, text=True)

                (go_dir / ".env").write_text(
                    f"APP_ENV=local\nAPP_DEBUG=true\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\nDATABASE_URL={go_dsn}\n",
                    encoding="utf-8",
                )

                mig = subprocess.run(["go", "run", ".", "migrate"], cwd=str(go_dir), env={**net_env, "DATABASE_URL": go_dsn}, capture_output=True, text=True, check=False)
                self.assertEqual(mig.returncode, 0, f"M65 MySQL Go migrate failed:\n{mig.stdout}\n{mig.stderr}")

                snap = db_mod.snapshot_mysql(go_dsn, ddl_freeze=True)
                for tbl in ("tenants", "accounts", "adjustments"):
                    self.assertIn(tbl, snap["schema"], snap["schema"].keys())

                tid = "11111111-1111-4111-8111-111111111111"
                aid = "22222222-2222-4222-8222-222222222222"
                gf, _, _, ge = db_mod._mysql_cli_conn(go_dsn)
                subprocess.run(
                    [
                        "mysql",
                        *gf,
                        "-e",
                        f"INSERT INTO tenants (id, slug) VALUES ('{tid}', 'acme');"
                        f"INSERT INTO accounts (tenant_id, account_id, code) VALUES ('{tid}', 10, 'ACT-10');"
                        f"INSERT INTO adjustments (id, tenant_id, account_id, delta, kind) VALUES ('{aid}', '{tid}', 10, -25, 'credit');",
                    ],
                    env=ge,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                abs_out = subprocess.run(
                    ["mysql", *gf, "-N", "-s", "-e", f"SELECT abs_delta FROM adjustments WHERE id = '{aid}';"],
                    env=ge,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                self.assertEqual(abs_out, "25")

                # CHECK constraint rejects delta = 0 in MySQL 8
                bad_chk = subprocess.run(
                    ["mysql", *gf, "-e", f"INSERT INTO adjustments (id, tenant_id, account_id, delta, kind) VALUES ('66666666-6666-4666-8666-666666666666', '{tid}', 10, 0, 'bad');"],
                    env=ge,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(bad_chk.returncode, 0, "Expected MySQL 8 CHECK constraint violation for delta=0")

                # Composite FK rejects missing (tenant_id, account_id)
                bad_fk = subprocess.run(
                    ["mysql", *gf, "-e", f"INSERT INTO adjustments (id, tenant_id, account_id, delta, kind) VALUES ('77777777-7777-4777-8777-777777777777', '{tid}', 999, 5, 'bad');"],
                    env=ge,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(bad_fk.returncode, 0, "Expected MySQL 8 composite FK violation")

                # Rollback teardown + clean re-migrate via Go
                subprocess.run(
                    ["mysql", *gf, "-e", "SET FOREIGN_KEY_CHECKS=0; DROP TABLE adjustments, accounts, tenants; SET FOREIGN_KEY_CHECKS=1; DELETE FROM migrations WHERE migration LIKE '2026_12_05_%' OR migration LIKE '9999_12_31_%';"],
                    env=ge,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                remig = subprocess.run(["go", "run", ".", "migrate"], cwd=str(go_dir), env={**net_env, "DATABASE_URL": go_dsn}, capture_output=True, text=True, check=False)
                self.assertEqual(remig.returncode, 0, f"M65 MySQL re-migrate failed:\n{remig.stdout}\n{remig.stderr}")
        finally:
            subprocess.run(["mysql", *base_flags, "-e", f"DROP DATABASE IF EXISTS {go_db};"], env=base_env, check=False, capture_output=True, text=True)


if __name__ == "__main__":
    unittest.main()
