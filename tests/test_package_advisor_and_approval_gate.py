import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADVISOR_PATH = ROOT / "engine" / "source-analysis" / "package_advisor.py"
AUDIT_PATH = ROOT / "engine" / "source-analysis" / "audit_laravel.py"
STATE_PATH = ROOT / "engine" / "checkpoint-manager" / "state_manager.py"
GUARD_PATH = ROOT / "hooks" / "scripts" / "safety-guard.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


advisor_mod = load_module("package_advisor", ADVISOR_PATH)
audit_mod = load_module("audit_laravel", AUDIT_PATH)
state_mod = load_module("state_manager", STATE_PATH)
guard_mod = load_module("safety_guard", GUARD_PATH)


class TestPackageAdvisorAndApprovalGate(unittest.TestCase):
    def test_advisor_suggests_alternatives_live_versions_and_fallbacks(self) -> None:
        packages = {
            "composer": {
                "require": {
                    "laravel/framework": {"constraint": "^12.0"},
                    "laravel/scout": {"constraint": "^10.0"},
                    "spatie/laravel-webhook-server": {"constraint": "^3.0"},
                    "acme/proprietary-erp-sdk": {"constraint": "^2.1"},
                },
                "require_dev": {
                    "phpunit/phpunit": {"constraint": "^11.0"},
                },
            }
        }

        def fake_fetcher(registry: str, package: str) -> dict:
            if registry == "go" and package == "github.com/meilisearch/meilisearch-go":
                return {
                    "registry": "go",
                    "package": package,
                    "latest_version": "v0.29.0",
                    "status": "ok",
                }
            if registry == "rust" and package == "meilisearch-sdk":
                return {
                    "registry": "rust",
                    "package": package,
                    "latest_version": "0.27.1",
                    "license": "MIT",
                    "yanked": False,
                    "status": "ok",
                }
            return {"registry": registry, "package": package, "latest_version": None, "status": "unavailable"}

        result = advisor_mod.assess_packages(
            packages,
            check_versions=True,
            version_fetcher=fake_fetcher,
        )
        by_name = {item["package"]: item for item in result["packages"]}

        scout = by_name["laravel/scout"]
        self.assertEqual(scout["classification"], "native_alternative_available")
        self.assertEqual(scout["go_alternatives"][0]["package"], "github.com/meilisearch/meilisearch-go")
        self.assertEqual(scout["go_alternatives"][0]["latest_version"], "v0.29.0")
        self.assertEqual(scout["rust_alternatives"][0]["package"], "meilisearch-sdk")
        self.assertEqual(scout["rust_alternatives"][0]["latest_version"], "0.27.1")
        self.assertEqual(scout["rust_alternatives"][0]["license"], "MIT")
        self.assertFalse(scout["rust_alternatives"][0]["yanked"])

        # Also verify live crates.io payload parsing extracts license & yanked status
        import io
        from unittest import mock

        payload = json.dumps(
            {
                "crate": {"max_stable_version": "0.28.0", "updated_at": "2026-01-01T00:00:00Z"},
                "versions": [{"num": "0.28.0", "license": "MIT/Apache-2.0", "yanked": False}],
            }
        ).encode("utf-8")

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch.object(advisor_mod.urllib.request, "urlopen", return_value=_FakeResp(payload)):
            crate_info = advisor_mod.lookup_latest_version("rust", "meilisearch-sdk")
            self.assertEqual(crate_info["latest_version"], "0.28.0")
            self.assertEqual(crate_info["license"], "MIT/Apache-2.0")
            self.assertFalse(crate_info["yanked"])

        webhook = by_name["spatie/laravel-webhook-server"]
        self.assertEqual(webhook["classification"], "custom_implementation_recommended")
        self.assertTrue(webhook["requires_developer_decision"])
        self.assertTrue(any("HMAC" in step or "worker" in step.lower() for step in webhook["fallback_strategies"]))

        unknown = by_name["acme/proprietary-erp-sdk"]
        self.assertEqual(unknown["classification"], "unsupported_or_needs_decision")
        self.assertTrue(unknown["requires_developer_decision"])
        self.assertGreaterEqual(len(unknown["fallback_strategies"]), 2)
        self.assertIn("acme/proprietary-erp-sdk", result["decisions_required_packages"])

    def test_audit_writes_package_recommendations_and_cli_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "billing-php"
            php_app.mkdir()
            (php_app / "composer.json").write_text(
                json.dumps(
                    {
                        "name": "acme/billing",
                        "require": {
                            "php": "^8.3",
                            "laravel/framework": "^12.0",
                            "spatie/laravel-permission": "^6.0",
                            "vendor/bespoke-pdf": "^1.0",
                        },
                    }
                ),
                encoding="utf-8",
            )
            out_dir = ws / ".laravel-migrate" / "audit"
            report = audit_mod.audit_laravel_app(php_app, output_dir=out_dir, run_artisan=False)
            rec_file = out_dir / "package-recommendations.json"
            self.assertTrue(rec_file.is_file())
            self.assertIn("vendor/bespoke-pdf", report["package_recommendations"]["decisions_required_packages"])

            audit_md = (out_dir / "audit-report.md").read_text(encoding="utf-8")
            self.assertIn("Third-Party Package Alternatives & Recommendations", audit_md)
            self.assertIn("vendor/bespoke-pdf", audit_md)

            cli_out = ws / "cli-pkg-rec.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ADVISOR_PATH),
                    "--packages",
                    str(out_dir / "packages.json"),
                    "--output",
                    str(cli_out),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(cli_out.is_file())

    def test_plan_tamper_detection_blocks_target_edits_until_reapproved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_src = ws / "app-php"
            rust_dst = ws / "app-rust"
            (php_src / "routes").mkdir(parents=True)
            (php_src / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            (php_src / "routes" / "web.php").write_text("<?php\n", encoding="utf-8")
            rust_dst.mkdir()

            state_mod.init_workspace(ws, source_path=php_src, rust_target=rust_dst, active_target="rust")
            plan_dir = ws / ".laravel-migrate" / "plans" / "rust"
            plan_dir.mkdir(parents=True, exist_ok=True)
            plan_file = plan_dir / "plan.json"
            plan_file.write_text(
                json.dumps({"target": "rust", "decisions_required_packages": [], "features": []}),
                encoding="utf-8",
            )

            state_mod.approve_plan(ws, "rust", package_decisions={})
            self.assertTrue(state_mod.check_plan_gate(ws, "rust")["allowed"])

            # Mutating plan.json after approval must invalidate approval in both check_plan_gate and safety guard
            plan_file.write_text(
                json.dumps({"target": "rust", "decisions_required_packages": [], "features": [{"feature": "extra"}]}),
                encoding="utf-8",
            )
            gate = state_mod.check_plan_gate(ws, "rust")
            self.assertFalse(gate["allowed"])
            self.assertIn("changed after approval", gate["reason"])

            allowed, reason = guard_mod.evaluate_tool_call(
                "write_file", {"Path": str(rust_dst / "src" / "main.rs")}, ws
            )
            self.assertFalse(allowed)
            self.assertIn("changed after approval", reason)


if __name__ == "__main__":
    unittest.main()
