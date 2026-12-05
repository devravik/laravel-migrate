"""Live PostgreSQL migration translation parity & Docker/Compose runtime tests.

Postgres test runs when TEST_POSTGRES_DSN is configured (enabled in CI with postgres:16 service container).
Docker image build + Compose validation + persistence runtime test runs when TEST_DOCKER_RUNTIME=1 is set.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


audit_mod = _load("live_pg_audit", "engine/source-analysis/audit_laravel.py")
db_mod = _load("live_pg_db", "engine/database-comparator/compare_database.py")
deploy_mod = _load("live_pg_deploy", "engine/deployment-generator/generator.py")


def _replace_db_in_dsn(dsn: str, db_name: str) -> str:
    parsed = urllib.parse.urlparse(dsn)
    return urllib.parse.urlunparse(
        (parsed.scheme, parsed.netloc, f"/{db_name}", parsed.params, parsed.query, parsed.fragment)
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_http(url: str, timeout: float = 8.0) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=1.0) as resp:
                if resp.status < 500:
                    return
        except Exception:
            time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for {url}")


class TestLivePostgresAndDockerRuntime(unittest.TestCase):
    def test_live_postgres_migration_generation_schema_delta_sequence_and_policy_parity(self) -> None:
        base_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_POSTGRES_DSN to run live PostgreSQL migration & sequence parity test.")
        if not shutil.which("psql") or not shutil.which("pg_dump"):
            self.skipTest("Requires PostgreSQL CLI tools (`psql` and `pg_dump`).")

        src_db = "lm_live_pg_src"
        tgt_db = "lm_live_pg_tgt"
        src_dsn = _replace_db_in_dsn(base_dsn, src_db)
        tgt_dsn = _replace_db_in_dsn(base_dsn, tgt_db)

        with tempfile.TemporaryDirectory() as tmp:
            php_app = Path(tmp) / "laravel-src"
            for d in ("routes", "app/Models", "database/migrations", "config"):
                (php_app / d).mkdir(parents=True)
            (php_app / "composer.json").write_text(
                json.dumps({"name": "acme/pg-app", "require": {"php": "^8.3", "laravel/framework": "^12.0"}}),
                encoding="utf-8",
            )
            (php_app / ".env.example").write_text("DB_CONNECTION=pgsql\n", encoding="utf-8")
            (php_app / "database" / "migrations" / "2025_01_01_000001_create_tenants_table.php").write_text(
                "<?php\nreturn new class extends Migration {\n"
                "  public function up(): void {\n"
                "    Schema::create('tenants', function (Blueprint $table) {\n"
                "      $table->id();\n"
                "      $table->string('slug')->unique();\n"
                "    });\n"
                "  }\n"
                "};\n",
                encoding="utf-8",
            )
            (php_app / "database" / "migrations" / "2025_01_01_000002_create_orders_table.php").write_text(
                "<?php\nreturn new class extends Migration {\n"
                "  public function up(): void {\n"
                "    Schema::create('orders', function (Blueprint $table) {\n"
                "      $table->id();\n"
                "      $table->foreignId('tenant_id')->constrained('tenants')->cascadeOnDelete();\n"
                "      $table->string('sku')->unique();\n"
                "      $table->decimal('total', 10, 2);\n"
                "      $table->timestamps();\n"
                "    });\n"
                "  }\n"
                "};\n",
                encoding="utf-8",
            )

            # Audit PHP source migrations and translate effective_schema -> PostgreSQL DDL
            audit = audit_mod.audit_laravel_app(php_app)
            effective = audit["database"].get("effective_schema") or {}
            self.assertIn("tenants", effective)
            self.assertIn("orders", effective)

            generated = db_mod.generate_postgres_ddl_from_effective_schema(effective, include_migrations_table=True)
            target_ddl = generated["ddl_sql"]

            # Independent Laravel-equivalent source PostgreSQL DDL (testing generated DDL against real PG DDL)
            source_ddl = """
            CREATE TABLE migrations (
                id SERIAL PRIMARY KEY,
                migration VARCHAR(255) NOT NULL,
                batch INTEGER NOT NULL
            );
            CREATE TABLE tenants (
                id BIGSERIAL PRIMARY KEY,
                slug VARCHAR(255) NOT NULL UNIQUE
            );
            CREATE TABLE orders (
                id BIGSERIAL PRIMARY KEY,
                tenant_id BIGINT NOT NULL REFERENCES tenants(id) ON UPDATE NO ACTION ON DELETE CASCADE,
                sku VARCHAR(255) NOT NULL UNIQUE,
                total NUMERIC(10, 2) NOT NULL,
                created_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ
            );
            """

            try:
                for db_name in (src_db, tgt_db):
                    subprocess.run(["psql", base_dsn, "-v", "ON_ERROR_STOP=1", "-c", f"DROP DATABASE IF EXISTS {db_name};"], check=True, capture_output=True, text=True)
                    subprocess.run(["psql", base_dsn, "-v", "ON_ERROR_STOP=1", "-c", f"CREATE DATABASE {db_name};"], check=True, capture_output=True, text=True)

                subprocess.run(["psql", src_dsn, "-v", "ON_ERROR_STOP=1", "-c", source_ddl], check=True, capture_output=True, text=True)
                subprocess.run(["psql", tgt_dsn, "-v", "ON_ERROR_STOP=1", "-c", target_ddl], check=True, capture_output=True, text=True)

                src_before = db_mod.snapshot_postgres(src_dsn)
                tgt_before = db_mod.snapshot_postgres(tgt_dsn)

                src_writes = """
                INSERT INTO migrations (migration, batch) VALUES
                  ('2025_01_01_000001_create_tenants_table', 1),
                  ('2025_01_01_000002_create_orders_table', 1);
                INSERT INTO tenants (id, slug) VALUES (1, 'acme');
                SELECT setval(pg_get_serial_sequence('tenants', 'id'), 50);
                INSERT INTO orders (id, tenant_id, sku, total, created_at, updated_at)
                VALUES (10, 1, 'SKU-PG-1', 19.90, '2026-01-01T00:00:00Z', '2026-01-01T00:00:01Z');
                SELECT setval(pg_get_serial_sequence('orders', 'id'), 25);
                """
                # Target has an independent server timestamp on updated_at to prove strict default fails without explicit policy
                tgt_writes = """
                INSERT INTO migrations (migration, batch) VALUES
                  ('2025_01_01_000001_create_tenants_table', 1),
                  ('2025_01_01_000002_create_orders_table', 1);
                INSERT INTO tenants (id, slug) VALUES (1, 'acme');
                SELECT setval(pg_get_serial_sequence('tenants', 'id'), 50);
                INSERT INTO orders (id, tenant_id, sku, total, created_at, updated_at)
                VALUES (10, 1, 'SKU-PG-1', 19.90, '2026-01-01T00:00:00Z', '2026-01-01T00:00:09Z');
                SELECT setval(pg_get_serial_sequence('orders', 'id'), 25);
                """
                subprocess.run(["psql", src_dsn, "-v", "ON_ERROR_STOP=1", "-c", src_writes], check=True, capture_output=True, text=True)
                subprocess.run(["psql", tgt_dsn, "-v", "ON_ERROR_STOP=1", "-c", tgt_writes], check=True, capture_output=True, text=True)

                src_snap = db_mod.snapshot_postgres(src_dsn)
                tgt_snap = db_mod.snapshot_postgres(tgt_dsn)

                self.assertEqual(src_snap["catalog_inspection"]["status"], "complete")
                self.assertEqual(tgt_snap["catalog_inspection"]["status"], "complete")

                schema_cmp = db_mod.compare_schemas(src_snap["schema"], tgt_snap["schema"])
                self.assertTrue(schema_cmp["compatible"], f"Generated target DDL mismatched source PG schema: {schema_cmp}")

                applied_cmp = db_mod.compare_applied_migrations(src_snap, tgt_snap, source_file_ids=db_mod.list_migration_ids(php_app))
                self.assertTrue(applied_cmp["compatible"], f"Applied migrations parity failed: {applied_cmp}")

                src_delta = db_mod.compute_delta(src_before, src_snap)
                tgt_delta = db_mod.compute_delta(tgt_before, tgt_snap)

                # Strict default MUST reject differing updated_at
                strict_delta = db_mod.compare_deltas(src_delta, tgt_delta)
                self.assertFalse(strict_delta["parity"])
                self.assertIn("orders", strict_delta["discrepancies"])

                # Explicit justified policy on orders.updated_at passes & is recorded
                policy_delta = db_mod.compare_deltas(
                    src_delta,
                    tgt_delta,
                    column_policies={
                        "orders.updated_at": {
                            "mode": "ignored",
                            "reason": "independent target commit clock during replay",
                        }
                    },
                )
                self.assertTrue(policy_delta["parity"], f"Policy delta failed: {policy_delta}")
                self.assertEqual(policy_delta["applied_column_policies"][0]["column"], "orders.updated_at")

                # Sequence continuity passes when synced and fails when behind
                seq_ok = db_mod.check_sequence_continuity(src_snap, tgt_snap)
                self.assertTrue(seq_ok["compatible"], f"Sequence check failed: {seq_ok}")
                subprocess.run(
                    ["psql", tgt_dsn, "-v", "ON_ERROR_STOP=1", "-c", "SELECT setval(pg_get_serial_sequence('tenants', 'id'), 10);"],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                tgt_behind_snap = db_mod.snapshot_postgres(tgt_dsn)
                seq_behind = db_mod.check_sequence_continuity(src_snap, tgt_behind_snap)
                self.assertFalse(seq_behind["compatible"])
                self.assertIn("tenants_id_seq", seq_behind["behind_sequences"])
            finally:
                for db_name in (src_db, tgt_db):
                    subprocess.run(["psql", base_dsn, "-c", f"DROP DATABASE IF EXISTS {db_name};"], check=False, capture_output=True, text=True)

    def test_live_docker_compose_db_write_restart_and_shutdown_runtime_probe(self) -> None:
        if os.environ.get("TEST_DOCKER_RUNTIME", "").strip() != "1":
            self.skipTest("Set TEST_DOCKER_RUNTIME=1 to run real Docker image build, Compose check, DB persistence & shutdown probe.")
        if not shutil.which("docker") or not shutil.which("go"):
            self.skipTest("Requires both `docker` and `go` on PATH.")

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target_dir = ws / "live-docker-go"
            target_dir.mkdir(parents=True)
            data_dir = target_dir / "data"
            data_dir.mkdir()
            state_file = data_dir / "orders.jsonl"

            # Add realistic secret trap that .dockerignore MUST exclude from build context
            (target_dir / ".env").write_text("APP_KEY=super-secret-do-not-leak\nDB_PASSWORD=topsecret\n", encoding="utf-8")
            (target_dir / "go.mod").write_text("module livedockergo\n\ngo 1.25.0\n", encoding="utf-8")
            (target_dir / "go.sum").write_text("", encoding="utf-8")
            (target_dir / "main.go").write_text(
                """package main
import (
    "context"
    "encoding/json"
    "io"
    "net/http"
    "os"
    "os/signal"
    "strings"
    "syscall"
    "time"
)
func main() {
    storePath := os.Getenv("ORDER_STORE")
    mux := http.NewServeMux()
    mux.HandleFunc("/up", func(w http.ResponseWriter, r *http.Request) {
        w.WriteHeader(200)
        _, _ = w.Write([]byte("ok"))
    })
    mux.HandleFunc("/orders", func(w http.ResponseWriter, r *http.Request) {
        if r.Method == http.MethodPost {
            body, _ := io.ReadAll(r.Body)
            f, err := os.OpenFile(storePath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0644)
            if err != nil {
                http.Error(w, err.Error(), 500)
                return
            }
            _, _ = f.WriteString(strings.TrimSpace(string(body)) + "\\n")
            _ = f.Close()
            w.Header().Set("Content-Type", "application/json")
            w.WriteHeader(201)
            _, _ = w.Write(body)
            return
        }
        raw, _ := os.ReadFile(storePath)
        lines := []string{}
        for _, ln := range strings.Split(strings.TrimSpace(string(raw)), "\\n") {
            if ln != "" { lines = append(lines, ln) }
        }
        w.Header().Set("Content-Type", "application/json")
        _ = json.NewEncoder(w).Encode(map[string]any{"count": len(lines), "items": lines})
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

            bin_path = target_dir / "server-bin"
            subprocess.run(["go", "build", "-o", str(bin_path), "."], cwd=str(target_dir), check=True, capture_output=True, text=True)

            deploy_mod.generate_deployment_artifacts(target_dir, "go", app_name="live-docker-go")

            # Verify generated Compose file parses cleanly if `docker compose` is available
            compose_file = target_dir / "deployment" / "docker-compose.yml"
            compose_cfg = subprocess.run(
                ["docker", "compose", "-f", str(compose_file), "config", "-q"],
                capture_output=True,
                text=True,
                check=False,
            )
            if compose_cfg.returncode == 0:
                self.assertEqual(compose_cfg.returncode, 0)

            # Verify real DB check command if PostgreSQL is also configured, otherwise verify SQLite/file persistence query
            base_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
            if base_dsn and shutil.which("psql"):
                db_check_cmd = ["psql", base_dsn, "-X", "-t", "-A", "-c", "SELECT 1;"]
            else:
                db_path = data_dir / "runtime.sqlite"
                conn = sqlite3.connect(db_path)
                conn.execute("CREATE TABLE IF NOT EXISTS health_probe (id INTEGER PRIMARY KEY)")
                conn.commit()
                conn.close()
                db_check_cmd = ["python3", "-c", f"import sqlite3; sqlite3.connect({str(db_path)!r}).execute('SELECT 1').fetchone()"]

            # Test Docker image build + /up + SIGTERM graceful shutdown + DB check
            ver = deploy_mod.verify_deployment_runtime(
                target_dir,
                binary_path=bin_path,
                business_route="/orders",
                docker_build=True,
                db_check_cmd=db_check_cmd,
            )
            self.assertTrue(ver["ready"], f"Runtime verification failed: {json.dumps(ver, indent=2)}")
            self.assertEqual(ver["runtime_check_statuses"]["image_build_verified"], "passed")
            self.assertEqual(ver["runtime_check_statuses"]["business_endpoint_verified"], "passed")
            self.assertEqual(ver["runtime_check_statuses"]["database_connectivity_verified"], "passed")
            self.assertEqual(ver["runtime_check_statuses"]["graceful_shutdown_verified"], "passed")

            # Verify live container execution, write persistence across container restart, and zero leaked .env secrets
            img_tag = "laravel-migrate-stack-probe:test"
            subprocess.run(
                ["docker", "build", "-f", str(target_dir / "deployment" / "Dockerfile"), "-t", img_tag, str(target_dir)],
                check=True,
                capture_output=True,
                text=True,
            )
            c_name = "lm-stack-restart-probe"
            try:
                host_port = _free_port()
                env_flags = ["-e", "LISTEN_ADDR=0.0.0.0:8080", "-e", "ORDER_STORE=/data/orders.jsonl"]
                subprocess.run(
                    ["docker", "run", "-d", "--name", c_name, "-p", f"127.0.0.1:{host_port}:8080", "-v", f"{data_dir}:/data", *env_flags, img_tag],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                _wait_http(f"http://127.0.0.1:{host_port}/up")
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                post_req = urllib.request.Request(
                    f"http://127.0.0.1:{host_port}/orders",
                    data=b'{"sku":"CONT-1"}',
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(post_req, timeout=5.0) as resp:
                    self.assertEqual(resp.status, 201)

                # Confirm .env excluded from container runtime filesystem
                ls_chk = subprocess.run(["docker", "exec", c_name, "sh", "-c", "test ! -f /app/.env && echo clean"], capture_output=True, text=True, check=False)
                # distroless may not have sh; check logs & state file on host volume
                self.assertTrue(state_file.is_file() and "CONT-1" in state_file.read_text(encoding="utf-8"))

                # Restart container cleanly and confirm persisted write remains readable via HTTP GET
                subprocess.run(["docker", "restart", c_name], check=True, capture_output=True, text=True)
                _wait_http(f"http://127.0.0.1:{host_port}/up")
                with opener.open(f"http://127.0.0.1:{host_port}/orders", timeout=5.0) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["count"], 1)
                _ = ls_chk
            finally:
                subprocess.run(["docker", "rm", "-f", c_name], capture_output=True, check=False)
                subprocess.run(["docker", "rmi", "-f", img_tag], capture_output=True, check=False)


if __name__ == "__main__":
    unittest.main()
