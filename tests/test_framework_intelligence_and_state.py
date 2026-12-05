"""Tests for M2 Framework Intelligence, M1 state manager, and safety hooks."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fi_mod = _load_module("framework_intel", "engine/framework-intelligence/discover.py")
state_mod = _load_module("state_manager", "engine/checkpoint-manager/state_manager.py")
guard_mod = _load_module("safety_guard", "hooks/scripts/safety-guard.py")


class TestFrameworkIntelligenceStateAndHooks(unittest.TestCase):
    def test_framework_intelligence_rust_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            rust_app = ws / "orders-rust"
            (rust_app / ".agents" / "skills" / "writing-laravel-rust-apps").mkdir(parents=True)
            (rust_app / ".agents" / "skills" / "database-and-models").mkdir(parents=True)
            (rust_app / "Cargo.toml").write_text(
                '[package]\nname = "orders-rust"\nedition = "2024"\n\n[dependencies]\nlaravel = "0.2.1"\n',
                encoding="utf-8",
            )
            (rust_app / "Cargo.lock").write_text("", encoding="utf-8")
            (rust_app / "AGENTS.md").write_text(
                "# Laravel Rust\nRun `cargo test` and `cargo clippy --all-targets`.\nRead docs/routing.md.\n",
                encoding="utf-8",
            )
            (rust_app / ".agents" / "skills" / "writing-laravel-rust-apps" / "SKILL.md").write_text(
                "---\nname: writing-laravel-rust-apps\ndescription: Build native Laravel Rust apps.\n---\n# Guide\n",
                encoding="utf-8",
            )
            (rust_app / ".agents" / "skills" / "database-and-models" / "SKILL.md").write_text(
                "---\nname: database-and-models\ndescription: Models and SQLx migrations.\n---\n# DB\n",
                encoding="utf-8",
            )

            out = ws / ".laravel-migrate" / "framework-intelligence" / "rust"
            res = fi_mod.discover_framework_intelligence(rust_app, "rust", out)

            self.assertEqual(res["version"]["framework"], "laravel-rust")
            self.assertTrue(res["version"]["has_lockfile"])
            self.assertEqual(res["skills_index"]["count"], 2)
            self.assertIn("writing-laravel-rust-apps", res["skills_index"]["area_mapping"]["application_structure"])
            self.assertTrue((out / "version.json").is_file())
            self.assertTrue((out / "skills-index.json").is_file())
            self.assertTrue((out / "conventions.md").is_file())

    def test_state_manager_and_safety_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_src = ws / "legacy-php"
            go_dst = ws / "legacy-php-go"
            (php_src / "routes").mkdir(parents=True)
            (php_src / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            (php_src / "routes" / "web.php").write_text("<?php\n", encoding="utf-8")
            go_dst.mkdir()

            # Before state.json exists, safety guard permits normal workspace writes
            allowed, _ = guard_mod.evaluate_tool_call(
                "write_file", {"Path": str(php_src / "routes" / "web.php")}, ws
            )
            self.assertTrue(allowed)

            # Initialize state
            state = state_mod.init_workspace(ws, source_path=php_src, go_target=go_dst, active_target="go")
            self.assertEqual(state["active_target"], "go")
            self.assertTrue((ws / ".laravel-migrate" / "source-fingerprint.json").is_file())

            state_mod.update_feature(ws, "orders.create", "implemented", target="go")
            loaded = state_mod.load_state(ws)
            self.assertEqual(loaded["features"]["orders.create"]["status"], "implemented")

            # Now writes inside PHP source must be blocked
            allowed_php, reason = guard_mod.evaluate_tool_call(
                "edit_file", {"Path": str(php_src / "routes" / "web.php")}, ws
            )
            self.assertFalse(allowed_php)
            self.assertIn("read-only", reason)

            # Writes inside Go target must be allowed
            allowed_go, _ = guard_mod.evaluate_tool_call(
                "write_file", {"Path": str(go_dst / "handlers" / "order.go")}, ws
            )
            self.assertTrue(allowed_go)

            # Destructive DB commands must be blocked
            allowed_db, db_reason = guard_mod.evaluate_tool_call(
                "run_command", {"CommandLine": "php artisan migrate:fresh --force"}, ws
            )
            self.assertFalse(allowed_db)
            self.assertIn("destructive database", db_reason)


if __name__ == "__main__":
    unittest.main()
