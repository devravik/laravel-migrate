"""M50 (Dependency-Aware Feature Verification Orchestration) & M35 (Laravel Semantic Regression Suite)."""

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
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


planner_mod = _load("m5035_planner", "engine/migration-planner/planner.py")
state_mod = _load("m5035_state", "engine/checkpoint-manager/state_manager.py")
deploy_mod = _load("m5035_deploy", "engine/deployment-generator/generator.py")


class TestM50AndM35OrchestrationAndSemantics(unittest.TestCase):
    def test_m50_dependency_aware_orchestration_waves_and_upstream_block_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php = ws / "php-app"
            go = ws / "go-app"
            php.mkdir()
            go.mkdir()
            (php / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            (go / "go.mod").write_text("module app\n\ngo 1.26\n\nrequire go.laravel.com v0.2.0\n", encoding="utf-8")
            state_mod.init_workspace(ws, source_path=php, go_target=go, active_target="go")

            plan_dir = ws / ".laravel-migrate" / "plans" / "go"
            plan_dir.mkdir(parents=True, exist_ok=True)
            plan_payload = {
                "target": "go",
                "features": [
                    {"feature": "billing", "depends_on": ["orders"]},
                    {"feature": "orders", "depends_on": ["catalog"]},
                    {"feature": "catalog", "depends_on": ["core_auth"]},
                    {"feature": "core_auth", "depends_on": []},
                ],
            }
            (plan_dir / "plan.json").write_text(json.dumps(plan_payload, indent=2), encoding="utf-8")

            seen_ok: list[str] = []

            def _verify_all_ok(entry: dict[str, Any]) -> dict[str, Any]:
                seen_ok.append(str(entry["feature"]))
                return {"status": "verified"}

            res_ok = planner_mod.orchestrate_dependency_verified_features(ws, _verify_all_ok)
            self.assertEqual(res_ok["status"], "verified", res_ok)
            self.assertEqual(seen_ok, ["core_auth", "catalog", "orders", "billing"])
            self.assertEqual(res_ok["waves"], [["core_auth"], ["catalog"], ["orders"], ["billing"]])

            # Upstream failure at `catalog` MUST block downstream `orders` & `billing` without executing them
            seen_fail: list[str] = []

            def _verify_catalog_fail(entry: dict[str, Any]) -> dict[str, Any]:
                fn = str(entry["feature"])
                seen_fail.append(fn)
                if fn == "catalog":
                    return {"status": "failed", "notes": "catalog SKU uniqueness check failed"}
                return {"status": "verified"}

            res_fail = planner_mod.orchestrate_dependency_verified_features(ws, _verify_catalog_fail)
            self.assertEqual(res_fail["status"], "failed", res_fail)
            self.assertEqual(seen_fail, ["core_auth", "catalog"])
            self.assertEqual(res_fail["failed_features"], ["catalog"])
            self.assertEqual(res_fail["blocked_features"], ["orders", "billing"])
            self.assertFalse(res_fail["results"]["orders"]["executed"])
            self.assertEqual(res_fail["results"]["orders"]["blocked_by"], ["catalog"])
            st = state_mod.load_state(ws)
            self.assertEqual(st["features"]["orders"]["status"], "blocked")
            self.assertEqual(st["features"]["billing"]["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
