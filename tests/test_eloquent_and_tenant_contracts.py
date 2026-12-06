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


m38_mod = _load("live_pg_helpers", "tests/helpers/live_postgres.py")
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


if __name__ == "__main__":
    unittest.main()
