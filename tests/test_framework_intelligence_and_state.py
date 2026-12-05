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

            # Writes inside Go target must be blocked until plan is explicitly approved
            allowed_go_before, go_reason = guard_mod.evaluate_tool_call(
                "write_file", {"Path": str(go_dst / "handlers" / "order.go")}, ws
            )
            self.assertFalse(allowed_go_before)
            self.assertIn("not approved", go_reason)

            # Create plan requiring a package decision and verify approve_plan enforces it
            plan_dir = ws / ".laravel-migrate" / "plans" / "go"
            plan_dir.mkdir(parents=True, exist_ok=True)
            (plan_dir / "plan.json").write_text(
                json.dumps(
                    {
                        "target": "go",
                        "decisions_required_packages": ["vendor/custom-pkg"],
                        "features": [{"feature": "orders"}],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                state_mod.approve_plan(ws, "go")

            state_mod.approve_plan(
                ws,
                "go",
                package_decisions={"vendor/custom-pkg": "custom_implementation"},
            )
            allowed_go, _ = guard_mod.evaluate_tool_call(
                "write_file", {"Path": str(go_dst / "handlers" / "order.go")}, ws
            )
            self.assertTrue(allowed_go)

            # Out-of-plan scope change must block Go target writes until confirmed
            state_mod.propose_scope_change(
                ws,
                kind="new_package",
                item="github.com/stripe/stripe-go",
                reason="Added webhook verification package outside plan",
                confirm=False,
            )
            allowed_pending, pending_reason = guard_mod.evaluate_tool_call(
                "write_file", {"Path": str(go_dst / "handlers" / "order.go")}, ws
            )
            self.assertFalse(allowed_pending)
            self.assertIn("unconfirmed out-of-plan scope change", pending_reason)

            state_mod.propose_scope_change(
                ws,
                kind="new_package",
                item="github.com/stripe/stripe-go",
                reason="Confirmed by developer",
                confirm=True,
            )
            allowed_after_confirm, _ = guard_mod.evaluate_tool_call(
                "write_file", {"Path": str(go_dst / "handlers" / "order.go")}, ws
            )
            self.assertTrue(allowed_after_confirm)

            # Destructive DB & production DB mutations must be blocked
            allowed_db, db_reason = guard_mod.evaluate_tool_call(
                "run_command", {"CommandLine": "php artisan migrate:fresh --force"}, ws
            )
            self.assertFalse(allowed_db)
            self.assertIn("destructive", db_reason.lower())

            allowed_prod, _ = guard_mod.evaluate_tool_call(
                "run_command", {"CommandLine": 'psql postgres://host/prod_db -c "DELETE FROM users"'}, ws
            )
            self.assertFalse(allowed_prod)

            # Read-only shell commands inspecting PHP source remain allowed
            self.assertTrue(
                guard_mod.evaluate_tool_call(
                    "bash", {"command": f"cat {php_src / 'routes' / 'web.php'}"}, ws
                )[0]
            )

            # Shell bypass attempts against PHP source must all be blocked
            for bypass_cmd in (
                f"echo hacked > {php_src / 'routes' / 'web.php'}",
                f"sed -i 's/php/hack/' {php_src / 'routes' / 'web.php'}",
                f"cp /tmp/evil.php {php_src / 'routes' / 'web.php'}",
                f"python3 -c \"from pathlib import Path; Path('{php_src / 'routes' / 'web.php'}').write_text('x')\"",
            ):
                ok_b, b_reason = guard_mod.evaluate_tool_call("run_command", {"CommandLine": bypass_cmd}, ws)
                self.assertFalse(ok_b, f"Bypass was allowed: {bypass_cmd}")
                self.assertIn("read-only", b_reason)

            # Symlink escape into read-only PHP source must also be blocked
            php_link = ws / "php-symlink"
            php_link.symlink_to(php_src)
            ok_sym, sym_reason = guard_mod.evaluate_tool_call(
                "write_file", {"Path": str(php_link / "routes" / "web.php")}, ws
            )
            self.assertFalse(ok_sym)
            self.assertIn("read-only", sym_reason)

    def test_m14_fail_closed_guard_additional_mutators_and_expanded_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_src = ws / "app-php"
            (php_src / "resources" / "views").mkdir(parents=True)
            (php_src / "bootstrap").mkdir(parents=True)
            (php_src / "lang" / "en").mkdir(parents=True)
            (php_src / "tests" / "Feature").mkdir(parents=True)
            (php_src / "routes").mkdir(parents=True)
            (php_src / "resources" / "views" / "home.blade.php").write_text("<h1>v1</h1>", encoding="utf-8")
            (php_src / "bootstrap" / "app.php").write_text("<?php // v1\n", encoding="utf-8")
            (php_src / "lang" / "en" / "messages.php").write_text("<?php return ['ok' => 'OK'];\n", encoding="utf-8")
            (php_src / "tests" / "Feature" / "HomeTest.php").write_text("<?php\n", encoding="utf-8")

            state_mod.init_workspace(ws, source_path=php_src)
            fp1 = state_mod.compute_source_fingerprint(php_src)
            self.assertIn("resources/views/home.blade.php", fp1["files"])
            self.assertIn("bootstrap/app.php", fp1["files"])
            self.assertIn("lang/en/messages.php", fp1["files"])
            self.assertIn("tests/Feature/HomeTest.php", fp1["files"])

            # Mutating Blade view must trigger drift
            (php_src / "resources" / "views" / "home.blade.php").write_text("<h1>v2</h1>", encoding="utf-8")
            drift = state_mod.check_source_drift(ws)
            self.assertTrue(drift["has_drift"])
            self.assertIn("resources/views/home.blade.php", drift["modified_files"])

            # Additional mutator vectors against PHP source must be denied
            for bypass in (
                f"perl -pi -e 's/v2/v3/' {php_src / 'resources' / 'views' / 'home.blade.php'}",
                f"dd if=/dev/zero of={php_src / 'bootstrap' / 'app.php'} bs=1 count=1",
                f"find {php_src / 'routes'} -exec rm {{}} +",
            ):
                ok_b, _ = guard_mod.evaluate_tool_call("bash", {"command": bypass}, ws)
                self.assertFalse(ok_b, f"Bypass allowed: {bypass}")

            # Corrupt state.json must fail closed
            (ws / ".laravel-migrate" / "state.json").write_text("{corrupt", encoding="utf-8")
            ok_corrupt, corrupt_reason = guard_mod.evaluate_tool_call("write_file", {"Path": str(ws / "foo.go")}, ws)
            self.assertFalse(ok_corrupt)
            self.assertIn("corrupt", corrupt_reason.lower())

        # Empty or malformed JSON stdin to CLI must fail closed
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch

        buf = io.StringIO()
        with patch("sys.stdin", io.StringIO("{bad-json")), redirect_stdout(buf):
            rc = guard_mod.main(["--runtime", "antigravity"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["decision"], "deny")

        with patch("sys.stdin", io.StringIO("")):
            rc_claude = guard_mod.main(["--runtime", "claude"])
        self.assertEqual(rc_claude, 2)


if __name__ == "__main__":
    unittest.main()
