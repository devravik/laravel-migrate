"""M44: Interrupted migration crash recovery, .laravel-migrate/state.json resume & lock concurrency safety."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


state_mod = _load("m44_state", "engine/checkpoint-manager/state_manager.py")


class TestCrashRecoveryAndLocking(unittest.TestCase):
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

    def test_resume_cleans_all_temp_files_and_reconciles_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php = ws / "php-app"
            php.mkdir()
            (php / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            state_mod.init_workspace(ws, source_path=php, active_target="go")
            mig = ws / ".laravel-migrate"

            # Create orphaned atomic temp files across state, fingerprints, and verification subdirs
            (mig / "verification" / "go").mkdir(parents=True, exist_ok=True)
            orphans = [
                mig / ".state.json.abc123",
                mig / ".source-fingerprint.json.def456",
                mig / ".target-fingerprint.go.json.ghi789",
                mig / "verification" / ".test-manifest.json.tmp1",
                mig / "verification" / "go" / ".state-compatibility.json.tmp2",
            ]
            for op in orphans:
                op.write_text("{partial", encoding="utf-8")

            # Seed state with stale in_progress 'auth', while journal already logged 'auth' complete and 'payments' begin
            state_mod.begin_feature_checkpoint(ws, "auth", "impl_auth", target="go")
            journal = mig / "progress" / "journal.jsonl"
            with journal.open("a", encoding="utf-8") as jf:
                jf.write(json.dumps({"event": "complete", "target": "go", "feature_id": "auth", "step": "impl_auth", "status": "implemented", "ts": "2026-12-07T00:00:00+00:00"}) + "\n")
                jf.write(json.dumps({"event": "begin", "target": "go", "feature_id": "payments", "step": "impl_pay", "ts": "2026-12-07T00:01:00+00:00"}) + "\n")
                jf.write('{"event": "begin", "truncated": \n')

            rec = state_mod.resume_from_crash(ws, target="go")
            self.assertTrue(rec["resumable"], rec)
            for op in orphans:
                self.assertFalse(op.exists(), f"Orphan temp file not cleaned: {op}")
            self.assertIn("verification/go/.state-compatibility.json.tmp2", rec["cleaned_temp_files"])
            self.assertIn(".source-fingerprint.json.def456", rec["cleaned_temp_files"])
            self.assertIn(".target-fingerprint.go.json.ghi789", rec["cleaned_temp_files"])
            self.assertIn("auth", rec["completed_features"])
            self.assertIn("payments", rec["interrupted_features"])
            reconciled_ids = {r["feature_id"] for r in rec["journal_reconciled"]}
            self.assertEqual(reconciled_ids, {"auth", "payments"})

    def test_lock_timeout_configuration_and_fingerprint_outside_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php = ws / "php-app"
            go_dir = ws / "go-app"
            (php / "public" / "build").mkdir(parents=True)
            (php / "storage" / "public").mkdir(parents=True)
            (php / "routes").mkdir(parents=True)
            (go_dir / "routes").mkdir(parents=True)
            (php / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            (php / "routes" / "web.php").write_text("<?php\n", encoding="utf-8")
            (php / "public" / "index.php").write_text("<?php\n", encoding="utf-8")
            (php / "public" / "build" / "app.js").write_text("console.log(1)\n", encoding="utf-8")
            (php / "storage" / "public" / "upload.txt").write_text("secret\n", encoding="utf-8")
            (php / "public" / "storage").symlink_to(php / "storage" / "public")
            (go_dir / "go.mod").write_text("module app\n\ngo 1.25\nrequire go.laravel.com v0.2.0\n", encoding="utf-8")
            (go_dir / "routes" / "api.go").write_text("package routes\n", encoding="utf-8")

            # Verify public/build and public/storage symlinks are excluded from source fingerprint
            fp = state_mod.compute_source_fingerprint(php)
            self.assertIn("public/index.php", fp["files"])
            self.assertNotIn("public/build/app.js", fp["files"])
            self.assertFalse(any(k.startswith("public/storage") for k in fp["files"]))

            # Verify SHA-256 fingerprint computation runs outside workspace_lock
            lock_active = {"held": False}
            orig_lock = state_mod.workspace_lock
            orig_compute_src = state_mod.compute_source_fingerprint
            orig_compute_tgt = state_mod.compute_target_fingerprint
            held_during_hash: list[str] = []

            from contextlib import contextmanager

            @contextmanager
            def _tracked_lock(*args, **kwargs):
                with orig_lock(*args, **kwargs) as ctx:
                    lock_active["held"] = True
                    try:
                        yield ctx
                    finally:
                        lock_active["held"] = False

            def _tracked_src(*args, **kwargs):
                if lock_active["held"]:
                    held_during_hash.append("source")
                return orig_compute_src(*args, **kwargs)

            def _tracked_tgt(*args, **kwargs):
                if lock_active["held"]:
                    held_during_hash.append("target")
                return orig_compute_tgt(*args, **kwargs)

            with (
                mock.patch.object(state_mod, "workspace_lock", side_effect=_tracked_lock),
                mock.patch.object(state_mod, "compute_source_fingerprint", side_effect=_tracked_src),
                mock.patch.object(state_mod, "compute_target_fingerprint", side_effect=_tracked_tgt),
            ):
                state_mod.init_workspace(ws, source_path=php, go_target=go_dir, active_target="go")
                state_mod.begin_feature_checkpoint(ws, "orders", "impl", target="go")
                state_mod.complete_feature_checkpoint(ws, "orders", "impl", target="go")
                state_mod.resume_from_crash(ws, target="go")

            self.assertEqual(held_during_hash, [])

            # Verify LARAVEL_MIGRATE_LOCK_TIMEOUT and CLI --lock-timeout override default
            with mock.patch.dict(os.environ, {"LARAVEL_MIGRATE_LOCK_TIMEOUT": "0.15"}):
                self.assertAlmostEqual(state_mod._default_lock_timeout(), 0.15)
            rc = state_mod.main(["status", "--workspace", str(ws), "--lock-timeout", "2.5"])
            self.assertEqual(rc, 0)

    def test_cross_platform_lock_and_process_termination_fallbacks(self) -> None:
        class _FakeMsvcrt:
            LK_NBLCK = 1
            LK_UNLCK = 2

            def __init__(self) -> None:
                self.calls: list[tuple[int, int]] = []

            def locking(self, fd: int, mode: int, nbytes: int) -> None:
                self.calls.append((mode, nbytes))

        fake_msvcrt = _FakeMsvcrt()
        with tempfile.TemporaryFile() as tf:
            fd = tf.fileno()
            with mock.patch.object(state_mod, "fcntl", None), mock.patch.object(state_mod, "msvcrt", fake_msvcrt):
                state_mod._acquire_file_lock_nb(fd)
                state_mod._release_file_lock(fd)
        self.assertEqual(fake_msvcrt.calls, [(1, 1), (2, 1)])

        fake_proc = mock.MagicMock()
        with mock.patch.object(state_mod.os, "name", "nt"):
            state_mod._terminate_process_tree(fake_proc)
        fake_proc.terminate.assert_called_once()


if __name__ == "__main__":
    unittest.main()
