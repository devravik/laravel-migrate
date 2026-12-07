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
        self.assertIn("CHECK (\"status\" IN ('open', 'closed'))", ddl)
        self.assertIn('"amount" BIGINT NOT NULL DEFAULT 0', ddl)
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
            self.assertIn("php-fpm", coex.lower()) if "php-fpm" in coex.lower() else self.assertIn("artisan", coex)
            self.assertIn("healthcheck:", coex)
            self.assertIn("--auto-rollback", sw_sh)
            self.assertRegex(df, r"COPY --from=builder(?:\s+--chown=\S+)?\s+/app/resources\s+\./resources")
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

    def test_ddl_parser_stream_resync_snapshot_script_and_gateway_upgrade_parity(self) -> None:
        ddl_sql = """
        CREATE TABLE `parent_orgs` (`id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT, PRIMARY KEY (`id`));
        CREATE TABLE `events` (
            `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
            `org_id` BIGINT UNSIGNED NOT NULL,
            `kind` ENUM('a)b', 'c') NOT NULL,
            `meta` JSON NULL,
            PRIMARY KEY (`id`)
        );
        ALTER TABLE `events` ADD CONSTRAINT `fk_events_org` FOREIGN KEY (`org_id`) REFERENCES `parent_orgs` (`id`) ON DELETE CASCADE;
        CREATE INDEX CONCURRENTLY `events_meta_gin` ON `events` USING gin (`meta`) INCLUDE (`kind`);
        /*!50001 CREATE VIEW `active_events` AS SELECT `id` FROM `events` */;
        """
        parsed = db_mod.parse_sql_ddl_schema(ddl_sql, dialect="mysql")
        self.assertIn("events", parsed)
        self.assertEqual(len(parsed["events"]["foreign_keys"]), 1)
        self.assertEqual(parsed["events"]["foreign_keys"][0]["table"], "parent_orgs")
        self.assertIn("ENUM('a)b','c')", parsed["events"]["columns"]["kind"]["type"].replace(", ", ","))
        self.assertTrue(any("events_meta_gin" in str(ix.get("name") or "") for ix in parsed["events"]["indexes"]))
        self.assertIn("active_events", (parsed.get("__objects__") or {}).get("views", {}))

        # Stream comparison cursor resync when left/right have missing rows
        lit_json = db_mod._stream_sql_literal({"ok": True, "n": 2})
        self.assertIn('"ok": true', lit_json)
        self.assertIn('"n": 2', lit_json)
        self.assertNotIn("True", lit_json)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            s_db = ws / "src.sqlite"
            t_db = ws / "tgt.sqlite"
            import sqlite3

            for db_p, rows in (
                (s_db, [(1, "a"), (2, "b"), (3, "c")]),
                (t_db, [(1, "a"), (3, "c")]),
            ):
                con = sqlite3.connect(db_p)
                con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
                con.executemany("INSERT INTO items (id, name) VALUES (?, ?)", rows)
                con.commit()
                con.close()

            s_res = db_mod.stream_compare_tables(s_db, t_db, ["items"], driver="sqlite", chunk_size=1)
            self.assertTrue(s_res["bounded_memory_verified"])
            self.assertEqual(len(s_res["mismatches"]), 1)
            self.assertEqual(s_res["mismatches"][0]["pk"], 2)
            self.assertFalse(s_res["parity"])
            self.assertFalse(s_res["tables"]["items"]["parity"])

            # capture-database.py exposes etl-sync
            repo_root = Path(__file__).resolve().parent.parent
            cap_help = subprocess.run(
                [sys.executable, str(repo_root / "scripts" / "capture-database.py"), "etl-sync", "--help"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cap_help.returncode, 0, cap_help.stderr)

            # snapshot-database.sh supports mariadb:// + ?ssl-mode= + --routines --events
            fake_bin = ws / "bin"
            fake_bin.mkdir()
            args_log = ws / "dump_args.txt"
            fake_dump = fake_bin / "mariadb-dump"
            fake_dump.write_text(f'#!/usr/bin/env bash\nif [ "${{1:-}}" = "--help" ]; then echo "--ssl-mode"; exit 0; fi\nprintf "%s\\n" "$@" > "{args_log}"\necho "SELECT 1;"\n', encoding="utf-8")
            fake_dump.chmod(0o755)
            import os
            env = dict(os.environ)
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            snap_out = ws / "dump.sql"
            snap_proc = subprocess.run(
                [
                    "bash",
                    str(repo_root / "scripts" / "snapshot-database.sh"),
                    "mysql",
                    "mariadb://dbuser:secret@127.0.0.1:3307/appdb?ssl-mode=REQUIRED",
                    str(snap_out),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(snap_proc.returncode, 0, snap_proc.stderr)
            dumped_args = args_log.read_text(encoding="utf-8")
            self.assertIn("--routines", dumped_args)
            self.assertIn("--events", dumped_args)
            self.assertIn("--ssl-mode=REQUIRED", dumped_args)

            # generator.py WebSocket connection_upgrade + dynamic Rust binary name
            rs_app = ws / "custom-rust"
            rs_app.mkdir()
            (rs_app / "Cargo.toml").write_text(
                '[package]\nname = "custom_pkg"\nversion = "0.1.0"\n\n[[bin]]\nname = "custom_server"\npath = "src/main.rs"\n',
                encoding="utf-8",
            )
            deploy_mod.generate_deployment_artifacts(rs_app, "rust", "custom-rust")
            rs_df = (rs_app / "deployment" / "Dockerfile").read_text(encoding="utf-8")
            rs_nginx = (rs_app / "deployment" / "gateway" / "nginx.conf").read_text(encoding="utf-8")
            rs_sw = (rs_app / "deployment" / "gateway" / "switch-backend.sh").read_text(encoding="utf-8")
            self.assertIn("/app/target/release/custom_server", rs_df)
            self.assertIn("connection_upgrade", rs_nginx)
            self.assertIn("nginx -s reload", rs_sw)


if __name__ == "__main__":
    unittest.main()
