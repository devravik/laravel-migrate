"""Live PostgreSQL migration translation parity & Docker/Compose runtime tests.

Postgres test runs when TEST_POSTGRES_DSN is configured (enabled in CI with postgres:16 service container).
Docker image build + Compose validation + persistence runtime test runs when TEST_DOCKER_RUNTIME=1 is set.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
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
    mux.HandleFunc("/slow", func(w http.ResponseWriter, r *http.Request) {
        time.Sleep(350 * time.Millisecond)
        w.WriteHeader(200)
        _, _ = w.Write([]byte("drained"))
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

            # Fail strictly if Compose config fails or misses expected services/healthcheck
            compose_file = target_dir / "deployment" / "docker-compose.yml"
            (target_dir / "deployment" / ".env").write_text("DB_PASSWORD=compose_probe_pw\n", encoding="utf-8")
            compose_cfg = subprocess.run(
                ["docker", "compose", "-f", str(compose_file), "config", "--format", "json"],
                env={**os.environ, "DB_PASSWORD": "compose_probe_pw", "DB_ROOT_PASSWORD": "compose_probe_root_pw"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(compose_cfg.returncode, 0, f"docker compose config failed: {compose_cfg.stderr}\n{compose_cfg.stdout}")
            parsed_compose = json.loads(compose_cfg.stdout)
            self.assertIn("app", parsed_compose.get("services") or {})
            self.assertIn("db", parsed_compose.get("services") or {})
            self.assertIn("healthcheck", parsed_compose["services"]["db"])

            # Verify real DB check command if PostgreSQL is configured, otherwise verify SQLite query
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

            # Test image build + real container start + host binary start + compose config + DB check + graceful shutdown
            ver = deploy_mod.verify_deployment_runtime(
                target_dir,
                binary_path=bin_path,
                business_route="/orders",
                docker_build=True,
                docker_run=True,
                compose_verify=True,
                container_env={"ORDER_STORE": "/tmp/orders.jsonl"},
                db_check_cmd=db_check_cmd,
            )
            self.assertTrue(ver["ready"], f"Runtime verification failed: {json.dumps(ver, indent=2)}")
            for chk_key in (
                "image_build_verified",
                "binary_start_verified",
                "container_start_verified",
                "compose_config_verified",
                "compose_services_verified",
                "health_endpoint_verified",
                "business_endpoint_verified",
                "database_connectivity_verified",
                "graceful_shutdown_verified",
            ):
                self.assertEqual(ver["runtime_check_statuses"][chk_key], "passed", f"{chk_key}: {ver}")
            self.assertEqual(ver["runtime_check_statuses"]["compose_stack_start_verified"], "not_applicable", ver)

            # Verify exported image layers contain zero .env trap secrets + HTTP write persistence across docker restart
            img_tag = "laravel-migrate-stack-probe:test"
            subprocess.run(
                ["docker", "build", "-f", str(target_dir / "deployment" / "Dockerfile"), "-t", img_tag, str(target_dir)],
                check=True,
                capture_output=True,
                text=True,
            )
            img_tar = ws / "image-export.tar"
            c_name = "lm-stack-restart-probe"
            try:
                subprocess.run(["docker", "save", "-o", str(img_tar), img_tag], check=True, capture_output=True)
                tar_bytes = img_tar.read_bytes()
                self.assertNotIn(b"super-secret-do-not-leak", tar_bytes)
                self.assertNotIn(b"topsecret", tar_bytes)
                # Decompress and inspect every image layer tarball + JSON config/Env metadata
                layer_count = 0
                with tarfile.open(img_tar, mode="r:*") as outer_tf:
                    for member in outer_tf.getmembers():
                        if not member.isfile():
                            continue
                        extracted = outer_tf.extractfile(member)
                        if extracted is None:
                            continue
                        member_bytes = extracted.read()
                        if member.name.endswith(".json") or member.name == "manifest.json":
                            self.assertNotIn(b"super-secret-do-not-leak", member_bytes, f"Secret in image metadata {member.name}")
                            self.assertNotIn(b"topsecret", member_bytes, f"Secret in image metadata {member.name}")
                        try:
                            with tarfile.open(fileobj=io.BytesIO(member_bytes), mode="r:*") as layer_tf:
                                layer_count += 1
                                for lm in layer_tf.getmembers():
                                    self.assertNotEqual(Path(lm.name).name, ".env", f".env leaked in image layer {member.name}: {lm.name}")
                                    if lm.isfile() and lm.size < 2_000_000:
                                        lf = layer_tf.extractfile(lm)
                                        if lf is not None:
                                            lbytes = lf.read()
                                            self.assertNotIn(b"super-secret-do-not-leak", lbytes, f"Secret in layer {member.name}:{lm.name}")
                                            self.assertNotIn(b"topsecret", lbytes, f"Secret in layer {member.name}:{lm.name}")
                        except tarfile.TarError:
                            # Skip non-tar blobs (e.g. manifest/config JSON already checked above)
                            pass
                self.assertGreater(layer_count, 0, "Expected at least one inspectable filesystem layer in exported image")

                data_dir.chmod(0o777)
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

                self.assertTrue(state_file.is_file() and "CONT-1" in state_file.read_text(encoding="utf-8"))

                # Restart container cleanly and confirm persisted write remains readable via HTTP GET
                subprocess.run(["docker", "restart", c_name], check=True, capture_output=True, text=True)
                _wait_http(f"http://127.0.0.1:{host_port}/up")
                with opener.open(f"http://127.0.0.1:{host_port}/orders", timeout=5.0) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["count"], 1)

                # Verify active in-flight HTTP request drains cleanly across SIGTERM (`docker stop`)
                slow_result: dict[str, object] = {}

                def _call_slow() -> None:
                    try:
                        with opener.open(f"http://127.0.0.1:{host_port}/slow", timeout=5.0) as s_resp:
                            slow_result["status"] = s_resp.status
                            slow_result["body"] = s_resp.read().decode("utf-8")
                    except Exception as exc:
                        slow_result["error"] = repr(exc)

                t = threading.Thread(target=_call_slow, daemon=True)
                t.start()
                time.sleep(0.1)
                stop_proc = subprocess.run(["docker", "stop", "-t", "5", c_name], check=True, capture_output=True, text=True)
                self.assertEqual(stop_proc.returncode, 0, stop_proc.stderr)
                t.join(timeout=5.0)
                self.assertEqual(slow_result.get("status"), 200, f"In-flight request dropped on SIGTERM: {slow_result}")
                self.assertEqual(slow_result.get("body"), "drained", slow_result)
            finally:
                subprocess.run(["docker", "rm", "-f", c_name], capture_output=True, check=False)
                subprocess.run(["docker", "rmi", "-f", img_tag], capture_output=True, check=False)

    def test_live_postgres_multischema_circular_fk_and_single_tx_snapshot(self) -> None:
        base_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_POSTGRES_DSN to run multi-schema circular FK PostgreSQL test.")
        if not shutil.which("psql") or not shutil.which("pg_dump"):
            self.skipTest("Requires PostgreSQL CLI tools (`psql` and `pg_dump`).")

        src_db = "lm_ms_src"
        tgt_db = "lm_ms_tgt"
        src_dsn = _replace_db_in_dsn(base_dsn, src_db)
        tgt_dsn = _replace_db_in_dsn(base_dsn, tgt_db)

        multi_schema_sql = """
        CREATE SCHEMA billing;
        CREATE SCHEMA hr;
        CREATE TABLE public.invoices (
            id BIGSERIAL PRIMARY KEY,
            code VARCHAR(40) NOT NULL UNIQUE
        );
        CREATE TABLE billing.invoices (
            id BIGSERIAL PRIMARY KEY,
            invoice_no VARCHAR(40) NOT NULL UNIQUE,
            public_invoice_id BIGINT REFERENCES public.invoices(id) ON DELETE SET NULL
        );
        CREATE TABLE hr.departments (
            id BIGSERIAL PRIMARY KEY,
            name VARCHAR(80) NOT NULL,
            lead_emp_id BIGINT
        );
        CREATE TABLE hr.employees (
            id BIGSERIAL PRIMARY KEY,
            dept_id BIGINT NOT NULL REFERENCES hr.departments(id) ON DELETE RESTRICT
        );
        ALTER TABLE hr.departments
            ADD CONSTRAINT departments_lead_fkey FOREIGN KEY (lead_emp_id) REFERENCES hr.employees(id) ON DELETE SET NULL;
        """

        try:
            for db_name in (src_db, tgt_db):
                subprocess.run(["psql", base_dsn, "-v", "ON_ERROR_STOP=1", "-c", f"DROP DATABASE IF EXISTS {db_name};"], check=True, capture_output=True, text=True)
                subprocess.run(["psql", base_dsn, "-v", "ON_ERROR_STOP=1", "-c", f"CREATE DATABASE {db_name};"], check=True, capture_output=True, text=True)

            subprocess.run(["psql", src_dsn, "-v", "ON_ERROR_STOP=1", "-c", multi_schema_sql], check=True, capture_output=True, text=True)
            src_snap = db_mod.snapshot_postgres(src_dsn)

            # Confirm single repeatable-read transaction snapshot & non-collapsed dual schemas
            self.assertTrue(src_snap["catalog_inspection"]["single_transaction_snapshot"])
            self.assertIn("invoices", src_snap["schema"])
            self.assertIn("billing.invoices", src_snap["schema"])
            self.assertIn("hr.departments", src_snap["schema"])
            self.assertIn("hr.employees", src_snap["schema"])

            # Translate captured schema back to DDL with deferred ALTER TABLE FKs -> must handle mutual circular FKs!
            gen = db_mod.generate_postgres_ddl_from_effective_schema(src_snap["schema"], include_migrations_table=False)
            subprocess.run(["psql", tgt_dsn, "-v", "ON_ERROR_STOP=1", "-c", gen["ddl_sql"]], check=True, capture_output=True, text=True)
            tgt_snap = db_mod.snapshot_postgres(tgt_dsn)

            cmp_res = db_mod.compare_schemas(src_snap["schema"], tgt_snap["schema"])
            self.assertTrue(cmp_res["compatible"], f"Multi-schema/circular-FK parity failed: {cmp_res}")
        finally:
            for db_name in (src_db, tgt_db):
                subprocess.run(["psql", base_dsn, "-c", f"DROP DATABASE IF EXISTS {db_name};"], check=False, capture_output=True, text=True)


if __name__ == "__main__":
    unittest.main()
