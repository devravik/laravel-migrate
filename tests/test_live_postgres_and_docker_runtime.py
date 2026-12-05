"""Live PostgreSQL catalog/schema/delta/sequence parity & runtime Docker tests.

Postgres test runs when TEST_POSTGRES_DSN is configured (enabled in CI with postgres:16 service container).
Docker image build + binary runtime test runs when TEST_DOCKER_RUNTIME=1 is set.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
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


db_mod = _load("live_pg_db", "engine/database-comparator/compare_database.py")
deploy_mod = _load("live_pg_deploy", "engine/deployment-generator/generator.py")


def _replace_db_in_dsn(dsn: str, db_name: str) -> str:
    parsed = urllib.parse.urlparse(dsn)
    return urllib.parse.urlunparse(
        (parsed.scheme, parsed.netloc, f"/{db_name}", parsed.params, parsed.query, parsed.fragment)
    )


class TestLivePostgresAndDockerRuntime(unittest.TestCase):
    def test_live_postgres_catalog_schema_delta_and_sequence_parity(self) -> None:
        base_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_POSTGRES_DSN to run live PostgreSQL catalog & sequence parity test.")
        if not shutil.which("psql") or not shutil.which("pg_dump"):
            self.skipTest("Requires PostgreSQL CLI tools (`psql` and `pg_dump`).")

        src_db = "lm_live_pg_src"
        tgt_db = "lm_live_pg_tgt"
        src_dsn = _replace_db_in_dsn(base_dsn, src_db)
        tgt_dsn = _replace_db_in_dsn(base_dsn, tgt_db)

        schema_ddl = """
        CREATE TABLE tenants (
            id BIGSERIAL PRIMARY KEY,
            slug VARCHAR(64) NOT NULL UNIQUE
        );
        CREATE TABLE users (
            id BIGSERIAL PRIMARY KEY,
            tenant_id BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE ON UPDATE RESTRICT,
            email VARCHAR(255) NOT NULL,
            nickname VARCHAR(120) UNIQUE
        );
        CREATE UNIQUE INDEX users_tenant_email_uq ON users (tenant_id, email) WHERE email IS NOT NULL;
        CREATE INDEX users_email_lower_idx ON users ((LOWER(email)));
        CREATE TABLE invoice_lines (
            invoice_id BIGINT NOT NULL,
            line_no INT NOT NULL,
            amount NUMERIC(10, 2) NOT NULL CHECK (amount >= 0),
            payload BYTEA,
            PRIMARY KEY (invoice_id, line_no)
        );
        """

        seed_src = """
        INSERT INTO tenants (id, slug) VALUES (1, 'acme');
        SELECT setval(pg_get_serial_sequence('tenants', 'id'), 50);
        INSERT INTO users (id, tenant_id, email, nickname) VALUES (1, 1, 'Alice@Example.com', NULL);
        SELECT setval(pg_get_serial_sequence('users', 'id'), 25);
        INSERT INTO invoice_lines (invoice_id, line_no, amount, payload)
        VALUES (100, 1, 19.90, decode('DEADBEEF', 'hex'));
        """

        try:
            for db_name in (src_db, tgt_db):
                subprocess.run(["psql", base_dsn, "-v", "ON_ERROR_STOP=1", "-c", f"DROP DATABASE IF EXISTS {db_name};"], check=True, capture_output=True, text=True)
                subprocess.run(["psql", base_dsn, "-v", "ON_ERROR_STOP=1", "-c", f"CREATE DATABASE {db_name};"], check=True, capture_output=True, text=True)

            for dsn in (src_dsn, tgt_dsn):
                subprocess.run(["psql", dsn, "-v", "ON_ERROR_STOP=1", "-c", schema_ddl], check=True, capture_output=True, text=True)

            src_before = db_mod.snapshot_postgres(src_dsn)
            tgt_before = db_mod.snapshot_postgres(tgt_dsn)

            for dsn in (src_dsn, tgt_dsn):
                subprocess.run(["psql", dsn, "-v", "ON_ERROR_STOP=1", "-c", seed_src], check=True, capture_output=True, text=True)

            src_snap = db_mod.snapshot_postgres(src_dsn)
            tgt_snap = db_mod.snapshot_postgres(tgt_dsn)

            self.assertEqual(src_snap["catalog_inspection"]["status"], "complete")
            self.assertEqual(src_snap["catalog_inspection"]["method"], "pg_catalog")
            self.assertEqual(tgt_snap["catalog_inspection"]["status"], "complete")

            schema_cmp = db_mod.compare_schemas(src_snap["schema"], tgt_snap["schema"])
            self.assertTrue(schema_cmp["compatible"], f"Schema parity mismatch: {schema_cmp}")

            src_delta = db_mod.compute_delta(src_before, src_snap)
            tgt_delta = db_mod.compute_delta(tgt_before, tgt_snap)
            delta_cmp = db_mod.compare_deltas(src_delta, tgt_delta)
            self.assertTrue(delta_cmp["parity"], f"Row delta mismatch: {delta_cmp}")

            seq_ok = db_mod.check_sequence_continuity(src_snap, tgt_snap)
            self.assertTrue(seq_ok["compatible"], f"Sequence check failed: {seq_ok}")
            self.assertEqual(seq_ok["status"], "verified")

            # Verify sequence drift detection catches target falling behind source
            subprocess.run(
                ["psql", tgt_dsn, "-v", "ON_ERROR_STOP=1", "-c", "SELECT setval(pg_get_serial_sequence('tenants', 'id'), 10);"],
                check=True,
                capture_output=True,
                text=True,
            )
            tgt_behind_snap = db_mod.snapshot_postgres(tgt_dsn)
            seq_behind = db_mod.check_sequence_continuity(src_snap, tgt_behind_snap)
            self.assertFalse(seq_behind["compatible"])
            self.assertEqual(seq_behind["status"], "failed")
            self.assertIn("tenants_id_seq", seq_behind["behind_sequences"])
        finally:
            for db_name in (src_db, tgt_db):
                subprocess.run(["psql", base_dsn, "-c", f"DROP DATABASE IF EXISTS {db_name};"], check=False, capture_output=True, text=True)

    def test_live_docker_image_build_and_binary_shutdown_runtime_probe(self) -> None:
        if os.environ.get("TEST_DOCKER_RUNTIME", "").strip() != "1":
            self.skipTest("Set TEST_DOCKER_RUNTIME=1 to run real Docker image build + binary shutdown probe.")
        if not shutil.which("docker") or not shutil.which("go"):
            self.skipTest("Requires both `docker` and `go` on PATH.")

        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp) / "live-docker-go"
            target_dir.mkdir(parents=True)
            (target_dir / "go.mod").write_text("module livedockergo\n\ngo 1.25.0\n", encoding="utf-8")
            (target_dir / "cmd").mkdir()
            (target_dir / "main.go").write_text(
                """package main
import (
    "context"
    "net/http"
    "os"
    "os/signal"
    "syscall"
    "time"
)
func main() {
    mux := http.NewServeMux()
    mux.HandleFunc("/up", func(w http.ResponseWriter, r *http.Request) {
        w.WriteHeader(200)
        _, _ = w.Write([]byte("ok"))
    })
    addr := os.Getenv("LISTEN_ADDR")
    if addr == "" { addr = "127.0.0.1:8080" }
    srv := &http.Server{Addr: addr, Handler: mux}
    go func() { _ = srv.ListenAndServe() }()
    ch := make(chan os.Signal, 1)
    signal.Notify(ch, syscall.SIGTERM, syscall.SIGINT)
    <-ch
    ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
    defer cancel()
    _ = srv.Shutdown(ctx)
}
""",
                encoding="utf-8",
            )
            (target_dir / "go.sum").write_text("", encoding="utf-8")

            bin_path = target_dir / "server-bin"
            subprocess.run(["go", "build", "-o", str(bin_path), "."], cwd=str(target_dir), check=True, capture_output=True, text=True)

            deploy_mod.generate_deployment_artifacts(
                target_dir,
                "go",
                app_name="live-docker-go",
            )
            ver = deploy_mod.verify_deployment_runtime(
                target_dir,
                binary_path=bin_path,
                docker_build=True,
                db_check_cmd=["true"],
            )
            self.assertTrue(ver["ready"], f"Runtime verification failed: {json.dumps(ver, indent=2)}")
            self.assertEqual(ver["runtime_check_statuses"]["image_build_verified"], "passed")
            self.assertEqual(ver["runtime_check_statuses"]["health_endpoint_verified"], "passed")
            self.assertEqual(ver["runtime_check_statuses"]["graceful_shutdown_verified"], "passed")


if __name__ == "__main__":
    unittest.main()
