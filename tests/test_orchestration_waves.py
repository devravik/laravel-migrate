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


class TestOrchestrationWaves(unittest.TestCase):
    def test_dependency_aware_orchestration_waves_and_upstream_block_propagation(self) -> None:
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

    def test_wave_cli_honors_persisted_verified_state_preserves_implemented_and_logs_journal(self) -> None:
        import sys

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
                    {"feature": "orders", "depends_on": ["catalog"]},
                    {"feature": "catalog", "depends_on": ["core_auth"]},
                    {"feature": "core_auth", "depends_on": []},
                ],
            }
            (plan_dir / "plan.json").write_text(json.dumps(plan_payload, indent=2), encoding="utf-8")

            # Dry-run CLI prints dependency waves without mutating state
            rc_dry = planner_mod.main(
                ["orchestrate", "--workspace", str(ws), "--target", "go", "--dry-run"]
            )
            self.assertEqual(rc_dry, 0)
            self.assertFalse((ws / ".laravel-migrate" / "verification" / "go" / "wave-orchestration.json").exists())

            # Implementation wave records passing slices as "implemented" (never "verified")
            impl_script = ws / "impl_ok.py"
            impl_script.write_text(
                "import os, pathlib; "
                "log = pathlib.Path(os.environ['LARAVEL_MIGRATE_WORKSPACE']) / 'ran.log'; "
                "log.open('a', encoding='utf-8').write(os.environ['LARAVEL_MIGRATE_FEATURE'] + ':' + os.environ['LARAVEL_MIGRATE_PHASE'] + '\\n')",
                encoding="utf-8",
            )
            rc_impl = planner_mod.main(
                [
                    "--orchestrate",
                    "--workspace",
                    str(ws),
                    "--target",
                    "go",
                    "--phase",
                    "implement",
                    "--verify-cmd",
                    f"{sys.executable} {impl_script}",
                ]
            )
            self.assertEqual(rc_impl, 0)
            st_impl = state_mod.load_state(ws)
            self.assertEqual(st_impl["features_by_target"]["go"]["core_auth"]["status"], "implemented")
            self.assertEqual(st_impl["features_by_target"]["go"]["catalog"]["status"], "implemented")
            self.assertEqual(st_impl["features_by_target"]["go"]["orders"]["status"], "implemented")

            impl_out = json.loads(
                (ws / ".laravel-migrate" / "verification" / "go" / "wave-orchestration.json").read_text(encoding="utf-8")
            )
            self.assertEqual(impl_out["status"], "implemented")
            self.assertEqual(impl_out["implemented_features"], ["core_auth", "catalog", "orders"])
            self.assertEqual(impl_out["failed_features"], [])

            # Verification wave must block downstream when upstream is only "implemented" and filtered out or unverified
            state_mod.update_feature(ws, "core_auth", "verified", target="go", notes="pre-verified")
            # Run verify only on orders with --skip-verified; catalog is still only "implemented" so orders must block
            rc_block = planner_mod.main(
                [
                    "--orchestrate",
                    "--workspace",
                    str(ws),
                    "--target",
                    "go",
                    "--phase",
                    "verify",
                    "--skip-verified",
                    "--feature",
                    "orders",
                    "--verify-cmd",
                    f"{sys.executable} {impl_script}",
                ]
            )
            self.assertEqual(rc_block, 1)
            block_out = json.loads(
                (ws / ".laravel-migrate" / "verification" / "go" / "wave-orchestration.json").read_text(encoding="utf-8")
            )
            self.assertEqual(block_out["blocked_features"], ["orders"])
            self.assertEqual(state_mod.load_state(ws)["features_by_target"]["go"]["orders"]["status"], "blocked")

            # Run full verify with --skip-verified: core_auth is skipped via persisted state.json, catalog & orders execute and verify
            (ws / "ran.log").unlink()
            rc_ver = planner_mod.main(
                [
                    "--orchestrate",
                    "--workspace",
                    str(ws),
                    "--target",
                    "go",
                    "--phase",
                    "verify",
                    "--skip-verified",
                    "--verify-cmd",
                    f"{sys.executable} {impl_script}",
                ]
            )
            self.assertEqual(rc_ver, 0)
            ran_lines = (ws / "ran.log").read_text(encoding="utf-8").splitlines()
            self.assertEqual(ran_lines, ["catalog:verify", "orders:verify"])
            ver_out = json.loads(
                (ws / ".laravel-migrate" / "verification" / "go" / "wave-orchestration.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ver_out["status"], "verified")
            self.assertTrue(ver_out["results"]["core_auth"]["skipped_already_verified"])

            journal_lines = [
                json.loads(ln)
                for ln in (ws / ".laravel-migrate" / "progress" / "journal.jsonl").read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            events = {(e.get("feature_id"), e.get("event"), e.get("status")) for e in journal_lines}
            self.assertIn(("core_auth", "orchestrate_skip", "verified"), events)
            self.assertIn(("orders", "complete", "blocked"), events)
            self.assertIn(("orders", "complete", "verified"), events)


if __name__ == "__main__":
    unittest.main()
