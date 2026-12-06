"""M44: Interrupted migration crash recovery, .laravel-migrate/state.json resume & lock concurrency safety."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


state_mod = _load("m44_state", "engine/checkpoint-manager/state_manager.py")


class TestM44CrashRecoveryAndLocking(unittest.TestCase):
    def test_cross_process_flock_blocks_concurrent_writer_and_detects_active_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php = ws / "php-app"
            php.mkdir()
            (php / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            state_mod.init_workspace(ws, source_path=php, active_target="go")

            holder_py = ws / "hold_lock.py"
            holder_py.write_text(
                f"import sys, time; sys.path.insert(0, {str(REPO_ROOT / 'engine' / 'checkpoint-manager')!r})\n"
                "import state_manager as sm\n"
                "from pathlib import Path\n"
                f"with sm.workspace_lock(Path({str(ws)!r}), holder='proc-1', timeout_seconds=2.0):\n"
                "    print('LOCKED', flush=True)\n"
                "    time.sleep(0.8)\n",
                encoding="utf-8",
            )
            proc = subprocess.Popen([sys.executable, str(holder_py)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                assert proc.stdout is not None
                line = proc.stdout.readline().strip()
                self.assertEqual(line, "LOCKED")
                info = state_mod.inspect_workspace_lock(ws)
                self.assertTrue(info["locked"])
                with self.assertRaises(state_mod.StateLockError):
                    with state_mod.workspace_lock(ws, holder="proc-2", timeout_seconds=0.1):
                        pass
                proc.wait(timeout=5)
                self.assertEqual(proc.returncode, 0)
                info_after = state_mod.inspect_workspace_lock(ws)
                self.assertFalse(info_after["locked"])
            finally:
                if proc.poll() is None:
                    proc.kill()
                for s in (proc.stdout, proc.stderr):
                    if s is not None:
                        s.close()

    def test_crash_recovery_cleans_orphans_clears_stale_lock_and_resumes_interrupted_feature(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php = ws / "php-app"
            php.mkdir()
            (php / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            state_mod.init_workspace(ws, source_path=php, active_target="go")

            mig = ws / ".laravel-migrate"
            (mig / "plans" / "go").mkdir(parents=True, exist_ok=True)
            (mig / "plans" / "go" / "plan.json").write_text(
                json.dumps(
                    {
                        "features": [
                            {"feature_id": "orders"},
                            {"feature_id": "billing"},
                            {"feature_id": "reports"},
                        ]
                    }
                ),
                encoding="utf-8",
            )

            state_mod.begin_feature_checkpoint(ws, "orders", "implement_handlers")
            state_mod.complete_feature_checkpoint(ws, "orders", "implement_handlers", status="verified")
            state_mod.begin_feature_checkpoint(ws, "billing", "migrate_webhooks")

            # Simulate mid-crash leftover temp file + stale dead-PID lock metadata
            orphan = mig / ".state.json.crashed_tmp"
            orphan.write_text("{corrupt partial", encoding="utf-8")
            stale_lock = mig / "progress" / "lock.json"
            stale_lock.write_text(json.dumps({"pid": 99999999, "holder": "dead-proc"}), encoding="utf-8")

            rec = state_mod.resume_from_crash(ws)
            self.assertTrue(rec["resumable"], rec)
            self.assertIn(".state.json.crashed_tmp", rec["cleaned_temp_files"])
            self.assertFalse(orphan.exists())
            self.assertTrue(rec["stale_lock_cleared"])
            self.assertFalse(stale_lock.exists())
            self.assertEqual(rec["completed_features"], ["orders"])
            self.assertEqual(rec["interrupted_features"], ["billing"])
            self.assertEqual(rec["pending_features"], ["reports"])
            self.assertEqual(rec["next_feature_to_resume"], "billing")

            # Finish interrupted feature cleanly
            st_done = state_mod.complete_feature_checkpoint(ws, "billing", "migrate_webhooks", status="implemented")
            self.assertIsNone(st_done.get("in_flight_checkpoint"))
            journal_lines = (mig / "progress" / "journal.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(journal_lines), 4)

    def test_concurrent_save_state_locked_preserves_all_revisions_without_lost_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php = ws / "php-app"
            php.mkdir()
            (php / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            state_mod.init_workspace(ws, source_path=php, active_target="go")
            base_rev = int(state_mod.load_state(ws).get("state_revision") or 0)

            errors: list[Exception] = []

            def _worker(idx: int) -> None:
                try:
                    def _mut(st: dict[str, object]) -> None:
                        feats = st.setdefault("features", {})  # type: ignore[assignment]
                        assert isinstance(feats, dict)
                        feats[f"f_{idx}"] = {"status": "implemented"}

                    state_mod.save_state_locked(ws, _mut, holder=f"t-{idx}", timeout_seconds=5.0)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

            self.assertEqual(errors, [])
            final = state_mod.load_state(ws)
            self.assertEqual(final["state_revision"], base_rev + 10)
            self.assertEqual(len(final["features"]), 10)


if __name__ == "__main__":
    unittest.main()
