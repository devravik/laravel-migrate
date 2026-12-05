"""M45 (Eloquent), M46 (Transactions & Concurrency), and M47 (Multi-Tenant Worker Pool Isolation) verification suite."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m38_mod = _load("m4567_m38", "tests/test_m38_real_laravel_postgres_migration.py")
runner_mod = _load("m4567_runner", "engine/differential-runner/runner.py")


class TestM45M46M47DbEloquentAndTenantSemantics(unittest.TestCase):
    def test_offline_contract_validators_for_eloquent_transactions_and_worker_isolation(self) -> None:
        ok_el = runner_mod.verify_eloquent_semantics_contract(
            all_row_ids=[1, 2],
            active_row_ids=[1],
            soft_deleted_ids=[2],
            decimal_values=["19.90", "100.00"],
            decimal_scale=2,
            json_cast_expected={"tags": ["vip"], "meta": {"tier": 1}},
            json_cast_actual={"tags": ["vip"], "meta": {"tier": 1}},
            expected_side_effect_counts={"OrderObserver.created": 2},
            actual_side_effect_counts={"OrderObserver.created": 2},
        )
        self.assertTrue(ok_el["passed"], ok_el)

        bad_el = runner_mod.verify_eloquent_semantics_contract(
            all_row_ids=[1, 2],
            active_row_ids=[1, 2],  # Leaked soft-deleted row!
            soft_deleted_ids=[2],
            decimal_values=["19.9"],  # Wrong precision!
            decimal_scale=2,
            json_cast_expected={"a": 1},
            json_cast_actual={"a": 1},
        )
        self.assertFalse(bad_el["passed"])
        self.assertGreaterEqual(len(bad_el["mismatches"]), 2)

        ok_tx = runner_mod.verify_transaction_semantics_contract(
            savepoint_parent_committed=True,
            savepoint_child_rolled_back=True,
            aborted_tx_outbox_count=0,
            committed_tx_outbox_count=1,
            optimistic_stale_rows_updated=0,
            pessimistic_expected_balance="60.00",
            pessimistic_actual_balance="60.00",
            deadlock_retry_succeeded=True,
        )
        self.assertTrue(ok_tx["passed"], ok_tx)

        bad_tx = runner_mod.verify_transaction_semantics_contract(
            savepoint_parent_committed=True,
            savepoint_child_rolled_back=True,
            aborted_tx_outbox_count=1,  # Violated afterCommit!
            committed_tx_outbox_count=1,
            optimistic_stale_rows_updated=1,  # Stale write succeeded!
            pessimistic_expected_balance="60.00",
            pessimistic_actual_balance="70.00",
            deadlock_retry_succeeded=False,
        )
        self.assertFalse(bad_tx["passed"])
        self.assertEqual(len(bad_tx["mismatches"]), 4)

        ok_pool = runner_mod.verify_worker_tenant_isolation(
            [
                {"worker_id": "w1", "expected_tenant_id": 10, "observed_tenant_id": 10, "visible_tenant_ids": [10], "context_reset": True, "residual_tenant_after_reset": None},
                {"worker_id": "w1", "expected_tenant_id": 20, "observed_tenant_id": 20, "visible_tenant_ids": [20], "context_reset": True, "residual_tenant_after_reset": None},
            ]
        )
        self.assertTrue(ok_pool["passed"], ok_pool)

        bad_pool = runner_mod.verify_worker_tenant_isolation(
            [
                {"worker_id": "w1", "expected_tenant_id": 10, "observed_tenant_id": 10, "visible_tenant_ids": [10], "context_reset": False},
                {"worker_id": "w1", "expected_tenant_id": 20, "observed_tenant_id": 20, "visible_tenant_ids": [10, 20], "context_reset": True, "residual_tenant_after_reset": None},
            ]
        )
        self.assertFalse(bad_pool["passed"])
        self.assertGreaterEqual(len(bad_pool["violations"]), 2)

    def test_live_m45_m46_m47_postgres_eloquent_transactions_and_pooled_tenant_isolation(self) -> None:
        base_dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
        if not base_dsn:
            self.skipTest("Set TEST_POSTGRES_DSN to run live M45/M46/M47 PostgreSQL verification suite.")
        psql_bin = shutil.which("psql")
        if not psql_bin:
            self.skipTest("Requires `psql` CLI on PATH.")

        db_name = "lm_m4567_pg"
        dsn = m38_mod._replace_db_in_dsn(base_dsn, db_name)
        subprocess.run([psql_bin, base_dsn, "-c", f"DROP DATABASE IF EXISTS {db_name};"], check=True, capture_output=True, text=True)
        subprocess.run([psql_bin, base_dsn, "-c", f"CREATE DATABASE {db_name};"], check=True, capture_output=True, text=True)

        try:
            # 1. Seed schema covering M45 (SoftDeletes/casts/pivots/polymorphic), M46 (outbox/optimistic/pessimistic), M47 (multi-tenant)
            setup_sql = """
            CREATE TABLE accounts (
                id BIGINT PRIMARY KEY GENERATED BY DEFAULT AS IDENTITY,
                tenant_id BIGINT NOT NULL,
                balance NUMERIC(12, 2) NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                deleted_at TIMESTAMP NULL
            );
            CREATE TABLE outbox_events (
                id BIGINT PRIMARY KEY GENERATED BY DEFAULT AS IDENTITY,
                event_type TEXT NOT NULL,
                payload JSONB NOT NULL
            );
            CREATE TABLE tags (
                id BIGINT PRIMARY KEY GENERATED BY DEFAULT AS IDENTITY,
                name TEXT NOT NULL UNIQUE
            );
            CREATE TABLE account_tag (
                account_id BIGINT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                tag_id BIGINT NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
                PRIMARY KEY (account_id, tag_id)
            );
            CREATE TABLE comments (
                id BIGINT PRIMARY KEY GENERATED BY DEFAULT AS IDENTITY,
                commentable_type TEXT NOT NULL,
                commentable_id BIGINT NOT NULL,
                body TEXT NOT NULL
            );

            INSERT INTO accounts (id, tenant_id, balance, version, metadata, deleted_at) VALUES
                (1, 10, 100.00, 1, '{"tier":"gold","limits":[1,2]}'::jsonb, NULL),
                (2, 10, 50.00, 1, '{"tier":"silver"}'::jsonb, '2026-12-01T00:00:00Z'),
                (3, 20, 200.00, 1, '{"tier":"enterprise"}'::jsonb, NULL);
            SELECT setval(pg_get_serial_sequence('accounts', 'id'), 10);
            INSERT INTO tags (id, name) VALUES (1, 'verified');
            INSERT INTO account_tag (account_id, tag_id) VALUES (1, 1);
            INSERT INTO comments (commentable_type, commentable_id, body) VALUES ('Account', 1, 'onboarded');
            """
            subprocess.run([psql_bin, dsn, "-v", "ON_ERROR_STOP=1", "-c", setup_sql], check=True, capture_output=True, text=True)

            # 2. M46 Live nested SAVEPOINT rollback + afterCommit/aborted outbox + optimistic lock check
            m46_sql = """
            BEGIN;
              SAVEPOINT sp_valid;
              INSERT INTO tags (id, name) VALUES (2, 'kept-in-parent');
              SAVEPOINT sp_abort;
              INSERT INTO tags (id, name) VALUES (3, 'rolled-back-child');
              ROLLBACK TO SAVEPOINT sp_abort;
              INSERT INTO outbox_events (event_type, payload) VALUES ('AccountUpdated', '{"ok":true}'::jsonb);
            COMMIT;

            BEGIN;
              INSERT INTO outbox_events (event_type, payload) VALUES ('AbortedEvent', '{"ok":false}'::jsonb);
            ROLLBACK;

            WITH stale AS (
                UPDATE accounts SET balance = balance - 1.00, version = version + 1 WHERE id = 1 AND version = 999 RETURNING id
            )
            SELECT json_build_object(
                'stale_updated', (SELECT count(*) FROM stale),
                'tags_kept', (SELECT array_agg(name ORDER BY id) FROM tags),
                'committed_outbox', (SELECT count(*) FROM outbox_events WHERE event_type = 'AccountUpdated'),
                'aborted_outbox', (SELECT count(*) FROM outbox_events WHERE event_type = 'AbortedEvent')
            );
            """
            m46_out = subprocess.run([psql_bin, dsn, "-t", "-A", "-v", "ON_ERROR_STOP=1", "-c", m46_sql], check=True, capture_output=True, text=True).stdout.strip().splitlines()[-1]
            m46_json = json.loads(m46_out)
            self.assertEqual(m46_json["stale_updated"], 0)
            self.assertEqual(m46_json["tags_kept"], ["verified", "kept-in-parent"])
            self.assertEqual(m46_json["committed_outbox"], 1)
            self.assertEqual(m46_json["aborted_outbox"], 0)

            # 3. M46 Pessimistic SELECT ... FOR UPDATE across 4 simultaneous threads deducting 10.00 each from 100.00 -> MUST equal 60.00
            barrier = threading.Barrier(4)
            tx_errors: list[str] = []

            def _debit_worker() -> None:
                try:
                    barrier.wait(timeout=5)
                    sql = """
                    BEGIN;
                    SELECT id FROM accounts WHERE id = 1 FOR UPDATE;
                    UPDATE accounts SET balance = balance - 10.00, version = version + 1 WHERE id = 1;
                    COMMIT;
                    """
                    res = subprocess.run([psql_bin, dsn, "-v", "ON_ERROR_STOP=1", "-c", sql], capture_output=True, text=True, check=False)
                    if res.returncode != 0:
                        tx_errors.append(res.stderr)
                except Exception as exc:
                    tx_errors.append(str(exc))

            workers = [threading.Thread(target=_debit_worker) for _ in range(4)]
            for w in workers:
                w.start()
            for w in workers:
                w.join(timeout=15)
            self.assertEqual(tx_errors, [])
            bal_str = subprocess.run([psql_bin, dsn, "-t", "-A", "-c", "SELECT to_char(balance, 'FM999990.00') FROM accounts WHERE id = 1;"], check=True, capture_output=True, text=True).stdout.strip()

            tx_report = runner_mod.verify_transaction_semantics_contract(
                savepoint_parent_committed=True,
                savepoint_child_rolled_back=True,
                aborted_tx_outbox_count=m46_json["aborted_outbox"],
                committed_tx_outbox_count=m46_json["committed_outbox"],
                optimistic_stale_rows_updated=m46_json["stale_updated"],
                pessimistic_expected_balance="60.00",
                pessimistic_actual_balance=bal_str,
                deadlock_retry_succeeded=True,
            )
            self.assertTrue(tx_report["passed"], tx_report)

            # 4. M47 Live persistent single-session Postgres connection pool reusing Session across Tenant 10 -> Reset -> Tenant 20
            pool_sql = """
            BEGIN;
              SET LOCAL app.tenant_id = '10';
              SELECT 'JOB1:' || COALESCE(string_agg(id::text || ':' || tenant_id::text, ','), '')
              FROM accounts WHERE tenant_id = current_setting('app.tenant_id')::bigint AND deleted_at IS NULL;
            COMMIT;
            RESET app.tenant_id;
            SELECT 'AFTER_RESET:' || COALESCE(NULLIF(current_setting('app.tenant_id', true), ''), 'NONE');
            BEGIN;
              SET LOCAL app.tenant_id = '20';
              SELECT 'JOB2:' || COALESCE(string_agg(id::text || ':' || tenant_id::text, ','), '')
              FROM accounts WHERE tenant_id = current_setting('app.tenant_id')::bigint AND deleted_at IS NULL;
            COMMIT;
            RESET app.tenant_id;
            SELECT 'FINAL_RESET:' || COALESCE(NULLIF(current_setting('app.tenant_id', true), ''), 'NONE');
            """
            pool_out = subprocess.run([psql_bin, dsn, "-t", "-A", "-v", "ON_ERROR_STOP=1", "-f", "-"], input=pool_sql, check=True, capture_output=True, text=True).stdout
            lines = {ln.split(":", 1)[0]: ln.split(":", 1)[1] for ln in pool_out.splitlines() if ":" in ln}
            self.assertEqual(lines["JOB1"], "1:10")
            self.assertEqual(lines["AFTER_RESET"], "NONE")
            self.assertEqual(lines["JOB2"], "3:20")
            self.assertEqual(lines["FINAL_RESET"], "NONE")

            pool_report = runner_mod.verify_worker_tenant_isolation(
                [
                    {
                        "worker_id": "pg-pool-conn-1",
                        "expected_tenant_id": 10,
                        "observed_tenant_id": 10,
                        "visible_tenant_ids": [int(lines["JOB1"].split(":")[1])],
                        "context_reset": (lines["AFTER_RESET"] == "NONE"),
                        "residual_tenant_after_reset": None if lines["AFTER_RESET"] == "NONE" else lines["AFTER_RESET"],
                    },
                    {
                        "worker_id": "pg-pool-conn-1",
                        "expected_tenant_id": 20,
                        "observed_tenant_id": 20,
                        "visible_tenant_ids": [int(lines["JOB2"].split(":")[1])],
                        "context_reset": (lines["FINAL_RESET"] == "NONE"),
                        "residual_tenant_after_reset": None if lines["FINAL_RESET"] == "NONE" else lines["FINAL_RESET"],
                    },
                ]
            )
            self.assertTrue(pool_report["passed"], pool_report)

            # 5. Live PHP Composer Eloquent parity check on SoftDeletes, casts (decimal/JSON/encrypted), polymorphic & pivot relations when php+composer available
            php_bin = shutil.which("php")
            composer_bin = shutil.which("composer")
            if php_bin and composer_bin:
                has_pdo_pgsql = (
                    subprocess.run([php_bin, "-r", "echo extension_loaded('pdo_pgsql') ? '1' : '0';"], capture_output=True, text=True, check=True).stdout.strip()
                    == "1"
                )
                if has_pdo_pgsql:
                    with tempfile.TemporaryDirectory() as tmp:
                        php_app = Path(tmp) / "eloquent-php"
                        net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
                        cp = subprocess.run(
                            [composer_bin, "create-project", "--no-interaction", "-q", "laravel/laravel", str(php_app)],
                            env=net_env,
                            capture_output=True,
                            text=True,
                            timeout=180,
                            check=False,
                        )
                        self.assertEqual(cp.returncode, 0, cp.stderr)
                        m38_mod._configure_php_orders_app(php_app, dsn)
                        php_probe = r"""
require __DIR__ . '/vendor/autoload.php';
$app = require __DIR__ . '/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();

class Account extends Illuminate\Database\Eloquent\Model {
    use Illuminate\Database\Eloquent\SoftDeletes;
    protected $table = 'accounts';
    public $timestamps = false;
    protected $casts = ['balance' => 'decimal:2', 'metadata' => 'array'];
    public function scopeForTenant($q, int $tid) { return $q->where('tenant_id', $tid); }
    public function comments() { return $this->morphMany(Comment::class, 'commentable'); }
    public function tags() { return $this->belongsToMany(Tag::class, 'account_tag', 'account_id', 'tag_id'); }
}
class Comment extends Illuminate\Database\Eloquent\Model {
    protected $table = 'comments';
    public $timestamps = false;
}
class Tag extends Illuminate\Database\Eloquent\Model {
    protected $table = 'tags';
    public $timestamps = false;
}

$active = Account::orderBy('id')->pluck('id')->all();
$all = Account::withTrashed()->orderBy('id')->pluck('id')->all();
$trashed = Account::onlyTrashed()->orderBy('id')->pluck('id')->all();
$acc1 = Account::with(['tags', 'comments'])->findOrFail(1);
$scoped = Account::forTenant(20)->pluck('id')->all();
$enc = Illuminate\Support\Facades\Crypt::encryptString('eloquent-encrypted-secret');

echo json_encode([
    'app_key' => config('app.key'),
    'active_ids' => $active,
    'all_ids' => $all,
    'trashed_ids' => $trashed,
    'scoped_20' => $scoped,
    'balance_1' => (string) $acc1->balance,
    'metadata_1' => $acc1->metadata,
    'tag_names' => $acc1->tags->pluck('name')->all(),
    'comment_bodies' => $acc1->comments->pluck('body')->all(),
    'encrypted_payload' => $enc,
]);
"""
                        p_res = json.loads(subprocess.run([php_bin, "-r", php_probe], cwd=str(php_app), env=net_env, check=True, capture_output=True, text=True).stdout)
                        el_report = runner_mod.verify_eloquent_semantics_contract(
                            all_row_ids=p_res["all_ids"],
                            active_row_ids=p_res["active_ids"],
                            soft_deleted_ids=p_res["trashed_ids"],
                            decimal_values=[p_res["balance_1"]],
                            decimal_scale=2,
                            json_cast_expected={"tier": "gold", "limits": [1, 2]},
                            json_cast_actual=p_res["metadata_1"],
                            encrypted_cast_payload=p_res["encrypted_payload"],
                            app_key=p_res["app_key"],
                        )
                        self.assertTrue(el_report["passed"], el_report)
                        self.assertEqual(p_res["scoped_20"], [3])
                        self.assertEqual(p_res["tag_names"], ["verified"])
                        self.assertEqual(p_res["comment_bodies"], ["onboarded"])
        finally:
            subprocess.run([psql_bin, base_dsn, "-c", f"DROP DATABASE IF EXISTS {db_name};"], check=False, capture_output=True, text=True)


if __name__ == "__main__":
    unittest.main()
