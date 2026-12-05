"""M51 & M52: Fail-closed drift detection, locked state mutators, crash recovery & tamper-resistant test-manifest evidence."""

from __future__ import annotations

import importlib.util
import inspect
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


state_mod = _load("m51_state", "engine/checkpoint-manager/state_manager.py")


class TestM51AndM52(unittest.TestCase):
    def _init_project(self, ws: Path) -> tuple[Path, Path]:
        php = ws / "php-app"
        go_tgt = ws / "php-app-go"
        (php / "app" / "Http").mkdir(parents=True)
        (php / "routes").mkdir(parents=True)
        (go_tgt / "routes").mkdir(parents=True)
        (php / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
        (php / "composer.lock").write_text('{"content-hash":"lock-v1"}', encoding="utf-8")
        (php / "routes" / "api.php").write_text("<?php // v1\n", encoding="utf-8")
        (php / "app" / "Http" / "Ctrl.php").write_text("<?php class Ctrl {}\n", encoding="utf-8")
        (go_tgt / "go.mod").write_text("module appgo\n\ngo 1.25\n", encoding="utf-8")
        (go_tgt / "routes" / "api.go").write_text("package routes\n", encoding="utf-8")
        state_mod.init_workspace(ws, source_path=php, go_target=go_tgt, active_target="go")
        return php, go_tgt

    def test_m51_fail_closed_drift_scenarios_and_target_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php, go_tgt = self._init_project(ws)
            state_mod.begin_feature_checkpoint(ws, "orders", "handlers")

            # Baseline resume with no drift
            rec_ok = state_mod.resume_from_crash(ws)
            self.assertTrue(rec_ok["resumable"], rec_ok)
            self.assertFalse(rec_ok["source_drift"]["has_drift"])
            self.assertFalse(rec_ok["target_drift"]["has_drift"])

            # 1) Modified PHP source -> resumable=False
            (php / "app" / "Http" / "Ctrl.php").write_text("<?php class Ctrl { /* edited */ }\n", encoding="utf-8")
            rec_mod = state_mod.resume_from_crash(ws)
            self.assertTrue(rec_mod["source_drift"]["has_drift"])
            self.assertFalse(rec_mod["resumable"])
            (php / "app" / "Http" / "Ctrl.php").write_text("<?php class Ctrl {}\n", encoding="utf-8")

            # 2) Added PHP file -> resumable=False
            extra_php = php / "app" / "Http" / "Extra.php"
            extra_php.write_text("<?php class Extra {}\n", encoding="utf-8")
            rec_add = state_mod.resume_from_crash(ws)
            self.assertTrue(rec_add["source_drift"]["has_drift"])
            self.assertIn("app/Http/Extra.php", rec_add["source_drift"]["added_files"])
            self.assertFalse(rec_add["resumable"])
            extra_php.unlink()

            # 3) Deleted PHP file -> resumable=False
            (php / "routes" / "api.php").unlink()
            rec_del = state_mod.resume_from_crash(ws)
            self.assertTrue(rec_del["source_drift"]["has_drift"])
            self.assertIn("routes/api.php", rec_del["source_drift"]["removed_files"])
            self.assertFalse(rec_del["resumable"])
            (php / "routes" / "api.php").write_text("<?php // v1\n", encoding="utf-8")

            # 4) Changed composer.lock -> resumable=False
            (php / "composer.lock").write_text('{"content-hash":"lock-v2"}', encoding="utf-8")
            rec_lock = state_mod.resume_from_crash(ws)
            self.assertTrue(rec_lock["source_drift"]["has_drift"])
            self.assertIn("composer.lock", rec_lock["source_drift"]["modified_files"])
            self.assertFalse(rec_lock["resumable"])
            (php / "composer.lock").write_text('{"content-hash":"lock-v1"}', encoding="utf-8")

            # 5) Changed target code while PHP source unchanged -> target_drift=True, resumable=False
            (go_tgt / "routes" / "api.go").write_text("package routes\n// manual target edit\n", encoding="utf-8")
            rec_tgt = state_mod.resume_from_crash(ws)
            self.assertFalse(rec_tgt["source_drift"]["has_drift"])
            self.assertTrue(rec_tgt["target_drift"]["has_drift"])
            self.assertFalse(rec_tgt["resumable"])
            (go_tgt / "routes" / "api.go").write_text("package routes\n", encoding="utf-8")

            # 6) Corrupt fingerprint -> fail closed (resumable=False)
            fp_file = ws / ".laravel-migrate" / "source-fingerprint.json"
            saved_fp = json.loads(fp_file.read_text(encoding="utf-8"))
            tampered = dict(saved_fp, aggregate_sha256="f" * 64)
            fp_file.write_text(json.dumps(tampered), encoding="utf-8")
            rec_corrupt = state_mod.resume_from_crash(ws)
            self.assertTrue(rec_corrupt["source_drift"]["has_drift"])
            self.assertTrue(rec_corrupt["source_drift"].get("fingerprint_corrupt"))
            self.assertFalse(rec_corrupt["resumable"])
            fp_file.write_text(json.dumps(saved_fp), encoding="utf-8")

            # 7) Missing source directory -> fail closed (resumable=False)
            bad_fp = dict(saved_fp, source_path=str(ws / "missing-php-dir"))
            fp_file.write_text(json.dumps(bad_fp), encoding="utf-8")
            rec_missing = state_mod.resume_from_crash(ws)
            self.assertTrue(rec_missing["source_drift"]["has_drift"])
            self.assertFalse(rec_missing["resumable"])

    def test_m51_public_state_mutators_are_locked_under_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self._init_project(ws)
            plan_dir = ws / ".laravel-migrate" / "plans" / "go"
            plan_dir.mkdir(parents=True, exist_ok=True)
            (plan_dir / "plan.json").write_text(
                json.dumps({"features": [{"feature_id": "orders"}], "decisions_required_packages": []}),
                encoding="utf-8",
            )
            base_rev = int(state_mod.load_state(ws).get("state_revision") or 0)
            errors: list[Exception] = []

            def _worker(idx: int) -> None:
                try:
                    state_mod.update_feature(ws, f"feat_{idx}", "implemented", target="go")
                    state_mod.update_milestone(ws, f"M_{idx}", "completed")
                    state_mod.propose_scope_change(ws, "new_feature", f"item_{idx}", "test", confirm=True)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)

            self.assertEqual(errors, [])
            st = state_mod.load_state(ws)
            self.assertEqual(len(st["features"]), 6)
            for i in range(6):
                self.assertIn(f"M_{i}", st["milestones"])
            self.assertEqual(len(st["scope_changes"]), 6)
            self.assertEqual(int(st["state_revision"]), base_rev + 18)

            approved = state_mod.approve_plan(ws, "go")
            self.assertEqual(approved["plan_approval"]["status"], "approved")
            self.assertEqual(int(approved["state_revision"]), base_rev + 19)

    def test_m52_no_caller_checks_param_and_fake_stdout_fails(self) -> None:
        sig = inspect.signature(state_mod.execute_state_probe)
        self.assertNotIn("checks_verified", sig.parameters)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self._init_project(ws)
            mig = ws / ".laravel-migrate"
            (mig / "audit").mkdir(parents=True, exist_ok=True)
            (mig / "audit" / "inventory.json").write_text(
                json.dumps({"state_compatibility": [{"boundary_id": "state.files_and_object_storage"}]}),
                encoding="utf-8",
            )

            # Fabricated unittest/pytest/JSON stdout commands must fail verification
            for cmd in (
                [sys.executable, "-c", "print('Ran 2 tests in 0.001s\\n\\nOK')"],
                [sys.executable, "-c", "print('2 passed in 0.01s')"],
                [sys.executable, "-c", 'print("LARAVEL_MIGRATE_PROBE_RESULT={\\"assertions_total\\":2,\\"assertions_passed\\":2,\\"checks_verified\\":[\\"upload_read_parity\\",\\"signed_url_or_metadata\\"]}")'],
            ):
                res = state_mod.execute_state_probe(ws, "state.files_and_object_storage", cmd)
                self.assertEqual(res["payload"]["status"], "unverified")
                self.assertEqual(res["payload"]["checks_verified"], [])
                with self.assertRaises(ValueError):
                    state_mod._validate_evidence_artifact(
                        ws,
                        Path(res["artifact"]),
                        expected_boundary_id="state.files_and_object_storage",
                    )

    def test_m67_configurable_inventory_fingerprints_and_nonsecret_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php, go_tgt = self._init_project(ws)
            mig = ws / ".laravel-migrate"
            (php / "Modules" / "Billing").mkdir(parents=True)
            (php / "Modules" / "Billing" / "Invoice.php").write_text("<?php class Invoice {}\n", encoding="utf-8")
            (php / "CustomDomain").mkdir(parents=True)
            (php / "CustomDomain" / "Rule.php").write_text("<?php class Rule {}\n", encoding="utf-8")
            (mig / "audit").mkdir(parents=True, exist_ok=True)
            (mig / "audit" / "inventory.json").write_text(
                json.dumps({"custom_source_dirs": ["CustomDomain"]}),
                encoding="utf-8",
            )
            (mig / "fingerprint-config.json").write_text(
                json.dumps({"target_patterns_go": ["infra/**/*.hcl"]}),
                encoding="utf-8",
            )

            (go_tgt / "deployment").mkdir(parents=True)
            (go_tgt / "deployment" / "schema.sql").write_text("SELECT 1;\n", encoding="utf-8")
            (go_tgt / "infra").mkdir(parents=True)
            (go_tgt / "infra" / "main.hcl").write_text('region = "us-east-1"\n', encoding="utf-8")
            (go_tgt / ".env").write_text("APP_ENV=staging\nDB_PASSWORD=super_secret_pw_123\n", encoding="utf-8")

            # Refresh fingerprints with inventory + config extensions
            src_fp = state_mod.compute_source_fingerprint(php, workspace=ws)
            state_mod.atomic_write_json(mig / "source-fingerprint.json", src_fp)
            tgt_fp = state_mod.record_target_fingerprint(ws, "go")

            self.assertIn("Modules/Billing/Invoice.php", src_fp["files"])
            self.assertIn("CustomDomain/Rule.php", src_fp["files"])
            self.assertIn("deployment/schema.sql", tgt_fp["files"])
            self.assertIn("infra/main.hcl", tgt_fp["files"])
            # Secret values MUST NEVER be stored in target-fingerprint.json!
            fp_raw = (mig / "target-fingerprint.json").read_text(encoding="utf-8")
            self.assertNotIn("super_secret_pw_123", fp_raw)

            # Mutating CustomDomain PHP triggers source drift
            (php / "CustomDomain" / "Rule.php").write_text("<?php class Rule { /* v2 */ }\n", encoding="utf-8")
            self.assertTrue(state_mod.check_source_drift(ws)["has_drift"])
            (php / "CustomDomain" / "Rule.php").write_text("<?php class Rule {}\n", encoding="utf-8")
            self.assertFalse(state_mod.check_source_drift(ws)["has_drift"])

            # Mutating SQL, HCL, or non-secret .env config triggers target drift
            (go_tgt / "deployment" / "schema.sql").write_text("SELECT 2;\n", encoding="utf-8")
            self.assertTrue(state_mod.check_target_drift(ws)["has_drift"])
            (go_tgt / "deployment" / "schema.sql").write_text("SELECT 1;\n", encoding="utf-8")

            (go_tgt / ".env").write_text("APP_ENV=production\nDB_PASSWORD=super_secret_pw_123\n", encoding="utf-8")
            td_cfg = state_mod.check_target_drift(ws)
            self.assertTrue(td_cfg["has_drift"])
            self.assertTrue(td_cfg["config_drifted"])


if __name__ == "__main__":
    unittest.main()
