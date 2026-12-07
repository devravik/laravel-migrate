"""Tests for MySQL-to-PostgreSQL DDL normalization, chunked ETL backfill, and strangler cutover safety."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


db_mod = _load("etl_db", "engine/database-comparator/compare_database.py")
deploy_mod = _load("etl_deploy", "engine/deployment-generator/generator.py")


class TestMysqlPostgresEtlAndStranglerCutover(unittest.TestCase):
    def test_mysql_to_postgres_ddl_normalization_and_sql_parser_hardening(self) -> None:
        eff_schema = {
            "invoices": {
                "primary_key": ["id"],
                "columns": {
                    "id": {"type": "BIGINT(20) UNSIGNED", "notnull": True, "autoincrement": True},
                    "is_paid": {"type": "TINYINT(1) UNSIGNED", "notnull": True, "default": "0"},
                    "status": {"type": "ENUM('open','closed')", "notnull": True, "default": "'open'"},
                    "amount": {"type": "INT(11) UNSIGNED", "notnull": True, "default": "0"},
                    "payload": {"type": "LONGBLOB", "notnull": False},
                    "notes": {"type": "LONGTEXT", "notnull": False},
                    "issued_at": {"type": "DATETIME(6)", "notnull": False, "default": "'0000-00-00 00:00:00'"},
                    "label": {"type": "VARCHAR(40)", "notnull": True, "default": "'a::b'"},
                },
                "indexes": [],
                "foreign_keys": [],
            },
            "settings": {
                "primary_key": ["key"],
                "columns": {
                    "key": {"type": "VARCHAR(100)", "notnull": True},
                    "val": {"type": "TEXT", "notnull": False},
                },
                "indexes": [],
                "foreign_keys": [],
            },
        }
        res = db_mod.generate_postgres_ddl_from_effective_schema(eff_schema, include_migrations_table=False)
        ddl = res["ddl_sql"]
        self.assertIn('"id" BIGSERIAL NOT NULL', ddl)
        self.assertIn('"is_paid" BOOLEAN NOT NULL DEFAULT false', ddl)
        self.assertIn("CHECK (\"status\" IN ('open','closed'))", ddl)
        self.assertIn('"amount" INTEGER NOT NULL DEFAULT 0', ddl)
        self.assertIn('CHECK ("amount" >= 0)', ddl)
        self.assertIn('"payload" BYTEA', ddl)
        self.assertIn('"notes" TEXT', ddl)
        self.assertIn('"issued_at" TIMESTAMPTZ', ddl)
        self.assertNotIn("0000-00-00", ddl)
        self.assertTrue(any("zero-date" in w for w in res["unsupported_constructs"]))
        self.assertIn("DEFAULT 'a::b'", ddl)
        self.assertEqual(db_mod._normalize_default("'a::b'::character varying"), "'a::b'")

        # Sequence sync SQL only targets owned integer serial PKs cleanly with IS NOT NULL guard
        seq_sql = db_mod.generate_postgres_sequence_sync_sql({"tables": eff_schema})
        self.assertIn("WHERE pg_get_serial_sequence('\"invoices\"', 'id') IS NOT NULL;", seq_sql)
        self.assertNotIn("settings", seq_sql)

        # Hardened DDL parser: escaped quotes in COMMENT, keyword columns quoted, pg_dump SET DEFAULT nextval
        mysql_dump = """
CREATE TABLE `items` (
  `id` bigint(20) unsigned NOT NULL AUTO_INCREMENT,
  `key` varchar(64) NOT NULL COMMENT 'don\\'t treat DEFAULT \\'fake\\' or NOT NULL as constraint',
  `flag` tinyint(1) DEFAULT 1,
  PRIMARY KEY (`id`)
);
"""
        parsed_my = db_mod.parse_sql_ddl_schema(mysql_dump, dialect="mysql")
        self.assertIn("key", parsed_my["items"]["columns"])
        self.assertIsNone(parsed_my["items"]["columns"]["key"]["default"])
        self.assertEqual(parsed_my["items"]["columns"]["flag"]["type"], "BOOLEAN")

        pg_dump_sql = """
CREATE TABLE public.orders (id bigint NOT NULL);
ALTER TABLE ONLY public.orders ALTER COLUMN id SET DEFAULT nextval('public.orders_id_seq'::regclass);
"""
        parsed_pg = db_mod.parse_sql_ddl_schema(pg_dump_sql, dialect="pgsql")
        self.assertTrue(parsed_pg["orders"]["columns"]["id"]["autoincrement"])

        # Catalog safety: partitioned child exclusion & MySQL 5.7 legacy catalog query without s.EXPRESSION
        self.assertIn("pg_inherits", db_mod.POSTGRES_CATALOG_SQL)
        self.assertNotIn("s.EXPRESSION", db_mod.MYSQL_CATALOG_SQL_LEGACY)

    def test_chunked_resumable_etl_sync_cli_and_zero_date_sanitization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            src_db = ws / "src.sqlite"
            dst_db = ws / "dst.sqlite"
            cp_file = ws / "etl-checkpoint.json"

            s_conn = sqlite3.connect(src_db)
            s_conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, title TEXT, happened_at TEXT, active INTEGER)")
            s_conn.executemany(
                "INSERT INTO events VALUES (?, ?, ?, ?)",
                [
                    (1, "first", "0000-00-00 00:00:00", 1),
                    (2, "second", "2026-01-02 03:04:05", 0),
                    (3, "third", "0000-00-00", 1),
                    (4, "fourth", "2026-02-02 00:00:00", 1),
                ],
            )
            s_conn.commit()
            s_conn.close()

            d_conn = sqlite3.connect(dst_db)
            d_conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, title TEXT, happened_at TEXT, active INTEGER)")
            d_conn.commit()
            d_conn.close()

            # Pre-seed checkpoint after id=2 so ETL resumes strictly from id > 2
            cp_file.write_text(json.dumps({"events": [2]}), encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "engine/database-comparator/compare_database.py"),
                    "etl-sync",
                    "--source",
                    str(src_db),
                    "--target",
                    str(dst_db),
                    "--source-driver",
                    "sqlite",
                    "--target-driver",
                    "sqlite",
                    "--table",
                    "events",
                    "--chunk-size",
                    "1",
                    "--checkpoint-file",
                    str(cp_file),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            res = json.loads(proc.stdout)
            self.assertEqual(res["total_rows_synced"], 2)
            self.assertGreaterEqual(res["zero_dates_sanitized"], 1)
            self.assertEqual(res["tables"]["events"]["last_cursor"], [4])

            chk = sqlite3.connect(dst_db).execute("SELECT id, happened_at FROM events ORDER BY id").fetchall()
            self.assertEqual(chk, [(3, None), (4, "2026-02-02 00:00:00")])

    def test_cutover_security_strangler_directory_mount_and_health_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            go_app = ws / "cutover-go"
            for d in ("resources", "database"):
                (go_app / d).mkdir(parents=True)
            (go_app / "go.mod").write_text("module cutovergo\n\ngo 1.25.0\n", encoding="utf-8")

            deploy_mod.generate_deployment_artifacts(go_app, "go", "cutovergo")
            dep = go_app / "deployment"
            nginx_conf = (dep / "gateway" / "nginx.conf").read_text(encoding="utf-8")
            coex = (dep / "docker-compose.coexistence.yml").read_text(encoding="utf-8")
            sw_sh = (dep / "gateway" / "switch-backend.sh").read_text(encoding="utf-8")
            df = (dep / "Dockerfile").read_text(encoding="utf-8")
            svc = (dep / "service" / "cutovergo.service").read_text(encoding="utf-8")
            env_ex = (dep / "production.env.example").read_text(encoding="utf-8")

            self.assertIn("geo $lm_trusted_override", nginx_conf)
            self.assertIn("/etc/nginx/conf.d/gateway/strangler-routes.conf", nginx_conf)
            self.assertTrue((dep / "gateway" / "strangler-routes.conf").is_file())
            self.assertIn("./gateway:/etc/nginx/conf.d/gateway:ro", coex)
            self.assertIn('"php", "-S"', coex)
            self.assertIn("healthcheck:", coex)
            self.assertIn("--auto-rollback", sw_sh)
            self.assertIn("COPY --from=builder /app/resources ./resources", df)
            self.assertIn("User=appuser", svc)
            self.assertIn("NoNewPrivileges=true", svc)
            self.assertNotIn("TRUSTED_PROXIES=*", env_ex)
            self.assertIn("REDIS_PREFIX=", env_ex)
            self.assertIn("APP_PREVIOUS_KEYS=", env_ex)

            ver = deploy_mod.verify_deployment(go_app)
            self.assertFalse(ver["insecure_trusted_proxies"])
            env_p = dep / "production.env.example"
            env_p.write_text(env_ex.replace("TRUSTED_PROXIES=127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16", "TRUSTED_PROXIES=*"), encoding="utf-8")
            ver_bad = deploy_mod.verify_deployment(go_app)
            self.assertTrue(ver_bad["insecure_trusted_proxies"])


if __name__ == "__main__":
    unittest.main()
