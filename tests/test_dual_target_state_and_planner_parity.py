"""Tests for dual-target state isolation, safety guard rules, planner DAG accuracy, and CLI scripts."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


state_mod = _load("dt_state", "engine/checkpoint-manager/state_manager.py")
guard_mod = _load("dt_guard", "hooks/scripts/safety-guard.py")
fi_mod = _load("dt_fi", "engine/framework-intelligence/discover.py")
adapter_mod = _load("dt_adapter", "engine/target-adapters/adapter.py")
report_mod = _load("dt_report", "engine/reporting/parity_report.py")
planner_mod = _load("dt_planner", "engine/migration-planner/planner.py")
proj_mod = _load("dt_proj", "engine/project-discovery/discover.py")
advisor_mod = _load("dt_advisor", "engine/source-analysis/package_advisor.py")


class TestDualTargetStateAndPlannerParity(unittest.TestCase):
    def test_dual_target_approval_fingerprints_and_guard_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php = ws / "app-php"
            go_dir = ws / "app-go"
            rust_dir = ws / "app-rust"
            (php / "routes").mkdir(parents=True)
            (go_dir / "handlers").mkdir(parents=True)
            (rust_dir / "src").mkdir(parents=True)
            (php / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            (go_dir / "go.mod").write_text("module appgo\n\ngo 1.25\nrequire go.laravel.com v0.2.0\n", encoding="utf-8")
            (rust_dir / "Cargo.toml").write_text('[package]\nname="apprs"\nedition="2024"\n[dependencies]\nlaravel="0.2"\n', encoding="utf-8")

            state_mod.init_workspace(ws, source_path=php, go_target=go_dir, rust_target=rust_dir, active_target="go")
            for tk, reqs in (("go", ["acme/pkg-a"]), ("rust", ["acme/pkg-b"])):
                pdir = ws / ".laravel-migrate" / "plans" / tk
                pdir.mkdir(parents=True, exist_ok=True)
                (pdir / "plan.json").write_text(
                    json.dumps({"target": tk, "decisions_required_packages": reqs, "features": [{"feature": "orders"}]}),
                    encoding="utf-8",
                )

            # Approving Go must NOT leak decisions to Rust or unlock Rust writes
            state_mod.approve_plan(ws, "go", package_decisions={"acme/pkg-a": "native_go"})
            ok_go, _ = guard_mod.evaluate_tool_call("write_to_file", {"TargetFile": str(go_dir / "handlers" / "o.go")}, ws)
            self.assertTrue(ok_go)
            ok_rust_unapproved, rust_reason = guard_mod.evaluate_tool_call(
                "replace_file_content", {"TargetFile": str(rust_dir / "src" / "main.rs")}, ws
            )
            self.assertFalse(ok_rust_unapproved)
            self.assertIn("rust", rust_reason)

            # Rust cannot reuse Go decisions; once Rust is approved, Go stays approved too!
            with self.assertRaises(ValueError):
                state_mod.approve_plan(ws, "rust")
            state_mod.approve_plan(ws, "rust", package_decisions={"acme/pkg-b": "native_rust"})
            self.assertTrue(state_mod.check_plan_gate(ws, "go")["allowed"])
            self.assertTrue(state_mod.check_plan_gate(ws, "rust")["allowed"])

            # Protected .laravel-migrate state/plan edits directly via write tool are blocked
            ok_state_tamper, _ = guard_mod.evaluate_tool_call(
                "write_file", {"Path": str(ws / ".laravel-migrate" / "state.json")}, ws
            )
            self.assertFalse(ok_state_tamper)

            # Per-target feature tracking & crash recovery (`feature` key)
            state_mod.begin_feature_checkpoint(ws, "orders", "impl_go", target="go")
            state_mod.complete_feature_checkpoint(ws, "orders", "impl_go", status="verified", target="go")
            state_mod.begin_feature_checkpoint(ws, "orders", "impl_rs", target="rust")
            resumed_rs = state_mod.resume_from_crash(ws, target="rust")
            self.assertEqual(resumed_rs["interrupted_features"], ["orders"])
            st_loaded = state_mod.load_state(ws)
            self.assertEqual(st_loaded["features_by_target"]["go"]["orders"]["status"], "verified")
            self.assertEqual(st_loaded["features_by_target"]["rust"]["orders"]["status"], "in_progress")

            # Read-only grep on production string allowed; 1> redirect into PHP blocked
            ok_grep, _ = guard_mod.evaluate_tool_call("run_command", {"CommandLine": f"grep APP_ENV=production {php / 'composer.json'}"}, ws)
            self.assertTrue(ok_grep)
            ok_redir, _ = guard_mod.evaluate_tool_call(
                "run_command", {"CommandLine": f"cd /tmp && cd {php} && echo x 1>routes/web.php"}, ws
            )
            self.assertFalse(ok_redir)

    def test_framework_intelligence_and_parity_report_fixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            go_app = ws / "app-go"
            (go_app / ".claude" / "skills" / "testing-laravel-go-apps").mkdir(parents=True)
            (go_app / "docs").mkdir(parents=True)
            (go_app / "docs" / "extra.md").write_text("# Extra\n", encoding="utf-8")
            (go_app / "go.mod").write_text(
                "module example.com/app\n\ngo 1.25.0\ntoolchain go1.25.1\n\nrequire go.laravel.com v0.3.0\nreplace go.laravel.com => ../local\n",
                encoding="utf-8",
            )
            (go_app / "AGENTS.md").write_text(
                "Run `go test ./...`.\nAvoid `gofmt -w .` in CI.\nPlaceholder `laravel make:model <Name>`.\n",
                encoding="utf-8",
            )
            (go_app / ".claude" / "skills" / "testing-laravel-go-apps" / "SKILL.md").write_text(
                "---\r\nname: testing-laravel-go-apps\r\ndescription:\r\n  - Write Go tests.\r\n---\r\n",
                encoding="utf-8",
            )
            fi = fi_mod.discover_framework_intelligence(go_app, "go", ws / ".laravel-migrate" / "framework-intelligence" / "go")
            self.assertEqual(fi["version"]["toolchain_version"], "1.25.1")
            self.assertEqual(len(fi["version"]["framework_packages"]), 1)
            self.assertNotIn("gofmt -w .", fi["api_capabilities"]["detected_commands"])
            self.assertIn("go test ./...", fi["api_capabilities"]["detected_commands"])
            self.assertIn("docs/extra.md", fi["documentation_index"]["referenced_docs"])
            self.assertEqual(fi["skills_index"]["skills"][0]["description"], "Write Go tests.")

            # Parity report matches concrete /api/orders/42 to /api/orders/{order} & #[laravel::test]
            rust_app = ws / "app-rust"
            (rust_app / "tests").mkdir(parents=True)
            (rust_app / "Cargo.toml").write_text('[package]\nname="app"\nedition="2024"\n[dependencies]\nlaravel="0.2"\n', encoding="utf-8")
            (rust_app / "tests" / "orders_test.rs").write_text("#[laravel::test]\nasync fn test_orders_list() {}\n", encoding="utf-8")
            state_mod.init_workspace(ws, rust_target=rust_app, active_target="rust")
            mig = ws / ".laravel-migrate"
            (mig / "audit").mkdir(exist_ok=True)
            (mig / "audit" / "inventory.json").write_text(
                json.dumps({
                    "routes": [{"method": "GET", "uri": "/api/orders/{order}", "file": "routes/api.php"}],
                    "tests": {"cases": [{"name": "test_orders_list", "file": "tests/Feature/OrderTest.php"}]},
                }),
                encoding="utf-8",
            )
            (mig / "verification" / "rust").mkdir(parents=True, exist_ok=True)
            (mig / "verification" / "rust" / "differential-results.json").write_text(
                json.dumps({
                    "overall_status": "verified",
                    "results": [{"contract_id": "orders.show", "feature": "orders", "method": "GET", "uri": "/api/orders/42", "status": "verified", "evidence_tier": "target_replay"}],
                }),
                encoding="utf-8",
            )
            rep = report_mod.build_parity_report(ws, target_kind="rust")
            self.assertEqual(rep["test_translation_coverage"]["matched_count"], 1)
            ledger = report_mod.build_compatibility_ledger(ws, target_kind="rust")
            route_entry = next(e for e in ledger["entries"] if e["kind"] == "route")
            self.assertEqual(route_entry["verification_status"], "verified")

    def test_planner_discovery_and_package_advisor_accuracy(self) -> None:
        self.assertEqual(planner_mod._slug_from_uri("/api/v1/orders/{id}"), "orders")
        self.assertEqual(planner_mod._slug_from_uri("/api/v1/users"), "users")

        # (1, 25) vs (1, 25, 0) compat, composite SPDX, // indirect, primary ecosystem isolation
        compat = advisor_mod.check_toolchain_compatibility(
            "go", {"lookup_status": "verified_online", "required_toolchain": "1.25.0"}, "1.25"
        )
        self.assertEqual(compat["status"], "compatible")
        self.assertEqual(
            advisor_mod.verify_license("go", "example.com/x", {"license": "MIT AND GPL-3.0"}, {})["category"],
            "copyleft",
        )
        from discovery.go_ecosystem import parse_go_mod_directive  # type: ignore[import-not-found]
        mod_parsed = parse_go_mod_directive("go 1.25\nrequire (\n\tgithub.com/a/b v1.0.0\n\tgithub.com/c/d v1.1.0 // indirect\n)\n")
        self.assertEqual(mod_parsed["dependency_count"], 1)

        # Primary ecosystem Rust must not inherit Go verification
        res = advisor_mod.assess_packages(
            {"composer": {"require": {"laravel/framework": "^12.0", "acme/custom": "^1.0"}}},
            check_versions=True,
            candidate_specs={"acme/custom": {"go": [{"package": "github.com/acme/custom-go"}]}},
            version_fetcher=lambda reg, pkg: {
                "latest_version": "v1.0.0",
                "published_at": "2026-11-01T00:00:00Z",
                "docs_verified": True,
                "repository_url": "https://github.com/acme/custom-go",
            } if reg == "go" else {"latest_version": None},
            query_extended_apis=False,
            primary_ecosystem="rust",
        )
        item = next(p for p in res["packages"] if p["package"] == "acme/custom")
        self.assertEqual(item["verification_status"], "unverified")

    def test_hermes_scripts_and_app_root_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php = ws / "shop-php"
            go_sib = ws / "shop-php-go"
            (php / "routes").mkdir(parents=True)
            (go_sib / "bootstrap").mkdir(parents=True)
            (php / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            (go_sib / "go.mod").write_text("module shop\n\ngo 1.25\nrequire go.laravel.com v0.2.0\n", encoding="utf-8")
            (go_sib / "bootstrap" / "app.go").write_text("package bootstrap\n", encoding="utf-8")

            # Calling discover_workspace from inside app-root still discovers sibling go target!
            found = proj_mod.discover_workspace(php)
            self.assertEqual(found["execution_mode"], "app-root")
            self.assertEqual(len(found["go_targets"]), 1)

        sys.path.insert(0, str(REPO_ROOT))
        import hermes  # noqa: E402
        registered = []
        class _Ctx:
            def register_tool(self, name, schema, handler):
                registered.append(name)
        hermes.register(_Ctx())
        self.assertGreaterEqual(len(registered), 8)
        self.assertIn("laravel_migrate_safety_check", registered)

    def test_per_target_checkpoints_evidence_probes_and_drift_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php = ws / "app-php"
            go_dir = ws / "app-go"
            rust_dir = ws / "app-rust"
            (php / "routes").mkdir(parents=True)
            (go_dir / "routes").mkdir(parents=True)
            (rust_dir / "src").mkdir(parents=True)
            (php / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            (php / "routes" / "web.php").write_text("<?php\n", encoding="utf-8")
            (go_dir / "go.mod").write_text("module appgo\n\ngo 1.25\nrequire go.laravel.com v0.2.0\n", encoding="utf-8")
            (go_dir / "routes" / "api.go").write_text("package routes\n", encoding="utf-8")
            (rust_dir / "Cargo.toml").write_text('[package]\nname="apprs"\nedition="2024"\n[dependencies]\nlaravel="0.2"\n', encoding="utf-8")
            (rust_dir / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")

            state_mod.init_workspace(ws, source_path=php, go_target=go_dir, rust_target=rust_dir, active_target="go")
            mig = ws / ".laravel-migrate"
            self.assertTrue((mig / "target-fingerprint.go.json").is_file())
            self.assertTrue((mig / "target-fingerprint.rust.json").is_file())
            active_fp = json.loads((mig / "target-fingerprint.json").read_text(encoding="utf-8"))
            self.assertEqual(active_fp["target_kind"], "go")

            # record-framework-evidence followed by begin-feature must preserve framework_evidence
            state_mod.record_framework_evidence(
                ws, "billing", "laravel-go", "v0.2.0", ["AGENTS.md"], implementation_reviewed=True, target="go"
            )
            st_after_begin = state_mod.begin_feature_checkpoint(ws, "billing", "impl_go", target="go")
            self.assertIn("framework_evidence", st_after_begin["features_by_target"]["go"]["billing"])

            # Concurrent in-flight checkpoints across targets stay isolated and match target on complete
            state_mod.begin_feature_checkpoint(ws, "billing", "impl_rust", target="rust")
            st_both = state_mod.load_state(ws)
            self.assertIn("go", st_both["in_flight_checkpoints"])
            self.assertIn("rust", st_both["in_flight_checkpoints"])

            st_go_done = state_mod.complete_feature_checkpoint(ws, "billing", "impl_go", target="go")
            self.assertNotIn("go", st_go_done["in_flight_checkpoints"])
            self.assertIn("rust", st_go_done["in_flight_checkpoints"])
            self.assertEqual((st_go_done.get("in_flight_checkpoint") or {}).get("target"), "rust")
            resumed_go = state_mod.resume_from_crash(ws, target="go")
            self.assertIsNone(resumed_go["in_flight_checkpoint"])

            st_all_done = state_mod.complete_feature_checkpoint(ws, "billing", "impl_rust", target="rust")
            self.assertIsNone(st_all_done.get("in_flight_checkpoint"))

            # execute_state_probe stores under verification/<active_target>/ when target is omitted
            probe_py = ws / "ok_probe.py"
            probe_py.write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            probe_res = state_mod.execute_state_probe(ws, "state.external_integrations", [sys.executable, str(probe_py)])
            self.assertTrue(probe_res["artifact"].startswith(".laravel-migrate/verification/go/"))

            # Pest recognition, .exe stripping, and PHP source.path cwd
            cmd_pest, rk_pest, rep_pest, _ = state_mod._detect_and_prepare_probe_command(["vendor/bin/pest.exe", "--filter=Order"])
            if rep_pest and rep_pest.exists():
                rep_pest.unlink()
            self.assertEqual(rk_pest, "pest")
            self.assertTrue(any(arg.startswith("--log-junit=") for arg in cmd_pest))

            cmd_php_pest, rk_php_pest, rep_php_pest, _ = state_mod._detect_and_prepare_probe_command(["php.exe", "vendor/bin/pest"])
            if rep_php_pest and rep_php_pest.exists():
                rep_php_pest.unlink()
            self.assertEqual(rk_php_pest, "pest")
            self.assertTrue(any(arg.startswith("--log-junit=") for arg in cmd_php_pest))

            # PHP probe sets cwd to source.path
            from unittest import mock

            captured_cwd: list[str] = []

            class _FakeProc:
                returncode = 0

                def communicate(self, timeout=None):
                    return "", ""

            def _fake_popen(*args, **kwargs):
                captured_cwd.append(kwargs.get("cwd", ""))
                return _FakeProc()

            with mock.patch.object(state_mod.subprocess, "Popen", side_effect=_fake_popen):
                state_mod.execute_state_probe(ws, "state.external_integrations", ["vendor/bin/pest"])
            self.assertEqual(captured_cwd, [str(php.resolve())])

            # check-drift --fail-closed CLI handles corrupt/missing fingerprint without crashing
            (mig / "source-fingerprint.json").write_text("{corrupt", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "engine" / "checkpoint-manager" / "state_manager.py"), "check-drift", "--workspace", str(ws), "--fail-closed"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            drift_out = json.loads(proc.stdout)
            self.assertTrue(drift_out["has_drift"])
            self.assertTrue(drift_out["fingerprint_corrupt"])

    def test_monorepo_reverse_sibling_rust_workspace_and_toolchains(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # Depth-2 monorepo folders: backend/, api/, legacy/, web/
            (ws / "backend" / "orders-php" / "routes").mkdir(parents=True)
            (ws / "backend" / "orders-php" / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            (ws / "api" / "orders-go" / "bootstrap").mkdir(parents=True)
            (ws / "api" / "orders-go" / "go.mod").write_text("module ordersgo\n\ngo 1.25\nrequire go.laravel.com v0.2.0\n", encoding="utf-8")
            (ws / "api" / "orders-go" / "bootstrap" / "app.go").write_text("package bootstrap\n", encoding="utf-8")

            # Rust Cargo workspace with member crate using underscore laravel_* crate
            rust_ws = ws / "web" / "orders-rust"
            (rust_ws / "crates" / "app" / "src").mkdir(parents=True)
            (rust_ws / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/*"]\nresolver = "2"\n', encoding="utf-8")
            (rust_ws / "crates" / "app" / "Cargo.toml").write_text(
                '[package]\nname = "orders-app"\nedition = "2024"\n[dependencies]\nlaravel_core = "0.2"\n',
                encoding="utf-8",
            )
            (rust_ws / "crates" / "app" / "src" / "app.rs").write_text("pub struct Application;\n", encoding="utf-8")

            found = proj_mod.discover_workspace(ws)
            self.assertEqual(len(found["php_sources"]), 1)
            self.assertEqual(len(found["go_targets"]), 1)
            self.assertEqual(len(found["rust_targets"]), 1)
            self.assertTrue(found["rust_targets"][0]["verified"])

            # Reverse sibling lookup from inside a Go target directory discovers sibling PHP source
            sib_ws = ws / "siblings"
            sib_php = sib_ws / "billing-php"
            sib_go = sib_ws / "billing-go"
            (sib_php / "routes").mkdir(parents=True)
            (sib_php / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            (sib_go / "bootstrap").mkdir(parents=True)
            (sib_go / "go.mod").write_text("module billing\n\ngo 1.25\nrequire go.laravel.com v0.2.0\n", encoding="utf-8")
            (sib_go / "bootstrap" / "app.go").write_text("package bootstrap\n", encoding="utf-8")
            rev_found = proj_mod.discover_workspace(sib_go)
            self.assertEqual(rev_found["execution_mode"], "target-root")
            self.assertEqual(len(rev_found["php_sources"]), 1)
            self.assertEqual(Path(rev_found["php_sources"][0]["path"]), sib_php.resolve())

            for tool_key in ("python", "python3", "golangci-lint", "rustfmt", "pg_dump", "mysqldump"):
                self.assertIn(tool_key, found["toolchains"])


if __name__ == "__main__":
    unittest.main()
