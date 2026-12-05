"""M43: Live MySQL 8+ repeatable-read DDL-freeze parity & multi-connection / read-write split verification."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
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


if __name__ == "__main__":
    unittest.main()
