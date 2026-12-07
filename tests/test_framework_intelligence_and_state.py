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
adapter_mod = _load_module("target_adapter", "engine/target-adapters/adapter.py")
reg_mod = _load_module("target_registry", "engine/target-adapters/target_registry.py")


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

    def test_fail_closed_guard_additional_mutators_and_expanded_fingerprint(self) -> None:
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

    def test_framework_intelligence_areas_body_headings_and_multi_doc_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            go_app = ws / "orders-go"
            for skill_name in (
                "console-commands",
                "scheduler",
                "mail",
                "storage",
                "broadcasting",
                "cache",
                "routing",
            ):
                sdir = go_app / ".agents" / "skills" / skill_name
                sdir.mkdir(parents=True)
                (sdir / "SKILL.md").write_text(
                    f"---\nname: {skill_name}\ndescription: Guide for {skill_name}.\n---\n"
                    f"# {skill_name.title()} Overview\n"
                    f"## Patterns\n"
                    f"Use native {skill_name} primitives.\n",
                    encoding="utf-8",
                )
            (go_app / "go.mod").write_text("module ordersgo\n\ngo 1.25\nrequire go.laravel.com v0.2.0\n", encoding="utf-8")
            (go_app / "AGENTS.md").write_text(
                "# Go App\n- go build ./...\n",
                encoding="utf-8",
            )
            (go_app / "CLAUDE.md").write_text(
                "```bash\n$ golangci-lint run\npnpm run check\n```\n",
                encoding="utf-8",
            )
            (go_app / "GEMINI.md").write_text(
                "- make test\n",
                encoding="utf-8",
            )

            res = fi_mod.discover_framework_intelligence(go_app, "go")
            area_map = res["skills_index"]["area_mapping"]
            for area in ("console", "scheduler", "mail", "storage", "broadcasting", "cache", "routing"):
                self.assertTrue(area_map.get(area), f"Missing area_mapping for {area}: {area_map}")

            routing_skill = next(s for s in res["skills_index"]["skills"] if s["name"] == "routing")
            self.assertEqual(routing_skill["headings"], ["Routing Overview", "Patterns"])
            self.assertIn("Use native routing primitives.", routing_skill["summary"])

            cmds = res["api_capabilities"]["detected_commands"]
            self.assertIn("go build ./...", cmds)
            self.assertIn("golangci-lint run", cmds)
            self.assertIn("pnpm run check", cmds)
            self.assertIn("make test", cmds)

    def test_target_registry_precision_and_adapter_quality_gates_hardening(self) -> None:
        import re
        from unittest import mock

        go_prof = reg_mod.get_target_profile("go")
        rust_prof = reg_mod.get_target_profile("rust")
        assert go_prof is not None and rust_prof is not None

        # Non-mutating validation defaults and no --all-features on Rust clippy
        self.assertIn("gofmt -l .", go_prof["default_validation_commands"])
        self.assertNotIn("gofmt -w .", go_prof["default_validation_commands"])
        self.assertIn("cargo fmt --check", rust_prof["default_validation_commands"])
        self.assertNotIn("cargo fmt", rust_prof["default_validation_commands"])
        clippy_gate = next(g for g in rust_prof["quality_gates"] if g["command"][:2] == ["cargo", "clippy"])
        self.assertNotIn("--all-features", clippy_gate["command"])

        # Expanded Rust layout_globs
        for key in ("services", "observers", "listeners", "notifications", "views", "seeders", "config"):
            self.assertIn(key, rust_prof["layout_globs"])

        # Tightened framework_marker_regex avoids unrelated bare 'laravel' references
        self.assertIsNone(re.search(go_prof["framework_marker_regex"], "module github.com/acme/laravel-helper\n", re.IGNORECASE))
        self.assertIsNotNone(re.search(go_prof["framework_marker_regex"], "require go.laravel.com v0.2.0\n", re.IGNORECASE))
        self.assertIsNone(
            re.search(rust_prof["framework_marker_regex"], '[package]\nname = "laravel-helper"\n[dependencies]\nserde = "1.0"\n', re.IGNORECASE)
        )
        self.assertIsNotNone(
            re.search(rust_prof["framework_marker_regex"], '[dependencies]\nlaravel_core = "0.2"\n', re.IGNORECASE)
        )

        # Additive list merging in _merge_profile
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / ".laravel-migrate" / "targets").mkdir(parents=True)
            (ws / ".laravel-migrate" / "targets" / "go.json").write_text(
                json.dumps({"kind": "go", "command_prefixes": ["staticcheck"], "layout_globs": {"routes": ["custom_routes/**/*.go"]}}),
                encoding="utf-8",
            )
            merged_go = reg_mod.get_target_profile("go", workspace=ws)
            assert merged_go is not None
            self.assertIn("go test", merged_go["command_prefixes"])
            self.assertIn("staticcheck", merged_go["command_prefixes"])
            self.assertIn("routes/**/*.go", merged_go["layout_globs"]["routes"])
            self.assertIn("custom_routes/**/*.go", merged_go["layout_globs"]["routes"])

            # Partial AGENTS.md commands do NOT skip mandatory profile gates, clean_stdout is honored,
            # and package.json scripts without node_modules are blocked without execution
            go_tgt = ws / "app-go"
            go_tgt.mkdir()
            (go_tgt / "package.json").write_text(json.dumps({"scripts": {"build": "vite build"}}), encoding="utf-8")
            intel_file = ws / "api-capabilities.json"
            intel_file.write_text(json.dumps({"detected_commands": ["go test ./..."]}), encoding="utf-8")

            invoked: list[list[str]] = []

            class _FakeRes:
                def __init__(self, rc: int, stdout: str = "", stderr: str = "") -> None:
                    self.returncode = rc
                    self.stdout = stdout
                    self.stderr = stderr

            def _fake_run(cmd, cwd=None, capture_output=True, text=True, check=False, timeout=180):
                invoked.append(list(cmd))
                if cmd[:2] == ["gofmt", "-l"]:
                    return _FakeRes(0, stdout="main.go\n")
                return _FakeRes(0, stdout="ok")

            with (
                mock.patch.object(adapter_mod.shutil, "which", return_value="/usr/bin/fake"),
                mock.patch.object(adapter_mod.subprocess, "run", side_effect=_fake_run),
            ):
                gates = adapter_mod.run_native_quality_gates(go_tgt, "go", framework_intel_json=intel_file)

            by_cmd = {g["command"]: g for g in gates["gates"]}
            self.assertIn("go test ./...", by_cmd)
            self.assertIn("gofmt -l .", by_cmd)
            self.assertIn("go vet ./...", by_cmd)
            self.assertEqual(by_cmd["gofmt -l ."]["status"], "failed")
            self.assertEqual(by_cmd["npm run build"]["status"], "blocked")
            self.assertFalse(any(c[0] == "npm" for c in invoked))
            self.assertEqual(gates["overall_status"], "failed")

            # Hardened PHP_RUNTIME_DEP_RE and expanded config/env/Dockerfile file scanning
            (go_tgt / ".env.staging").write_text("DEV_SERVER=php -S 0.0.0.0:8000\n", encoding="utf-8")
            (go_tgt / "Dockerfile.prod").write_text("FROM php8.3-fpm\nRUN composer require foo/bar\n", encoding="utf-8")
            (go_tgt / "nginx.conf").write_text("fastcgi_pass php:9000;\n", encoding="utf-8")
            (go_tgt / "boot.sh").write_text("/usr/local/bin/php -r 'echo 1;'\n# vendor/laravel\n", encoding="utf-8")
            php_ind = adapter_mod.check_php_independence(go_tgt)
            self.assertFalse(php_ind["independent"])
            matched_files = {f["file"] for f in php_ind["findings"]}
            self.assertTrue({".env.staging", "Dockerfile.prod", "nginx.conf", "boot.sh"}.issubset(matched_files))


if __name__ == "__main__":
    unittest.main()
