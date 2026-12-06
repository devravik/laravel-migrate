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
PLANNER_PATH = ROOT / "engine" / "migration-planner" / "planner.py"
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
planner_mod = load_module("planner", PLANNER_PATH)
state_mod = load_module("state_manager", STATE_PATH)
guard_mod = load_module("safety_guard", GUARD_PATH)


def _mock_ecosystem_transport():
    """Return deterministic mock (http_get, http_post) covering all 7 integrations."""

    def fake_get(url: str, headers=None, timeout=4.0):
        if "pkg.go.dev/search" in url and "meilisearch" in url:
            return 200, '<a href="/github.com/meilisearch/meilisearch-go">meilisearch-go</a>'
        if "pkg.go.dev/search" in url and "stripe" in url:
            return 200, '<a href="/github.com/stripe/stripe-go/v81">stripe-go</a>'
        if url == "https://proxy.golang.org/github.com/meilisearch/meilisearch-go/@latest":
            return 200, json.dumps({"Version": "v0.29.0", "Time": "2026-10-15T12:00:00Z"})
        if url == "https://proxy.golang.org/github.com/meilisearch/meilisearch-go/@v/v0.29.0.mod":
            return 200, "module github.com/meilisearch/meilisearch-go\n\ngo 1.22\n"
        if url == "https://pkg.go.dev/github.com/meilisearch/meilisearch-go":
            return 200, "<html><h1>meilisearch-go docs</h1></html>"
        if url == "https://proxy.golang.org/github.com/stripe/stripe-go/v81/@latest":
            return 200, json.dumps({"Version": "v81.2.0", "Time": "2026-11-01T00:00:00Z"})
        if url == "https://proxy.golang.org/github.com/stripe/stripe-go/v81/@v/v81.2.0.mod":
            return 200, "module github.com/stripe/stripe-go/v81\n\ngo 1.22\n"
        if url == "https://pkg.go.dev/github.com/stripe/stripe-go/v81":
            return 200, "<html><h1>stripe-go docs</h1></html>"
        if url.startswith("https://crates.io/api/v1/crates?q=") and "meilisearch" in url:
            return 200, json.dumps(
                {
                    "crates": [
                        {
                            "name": "meilisearch-sdk",
                            "description": "Meilisearch Rust SDK",
                            "downloads": 250000,
                            "recent_downloads": 25000,
                            "repository": "https://github.com/meilisearch/meilisearch-rust",
                        }
                    ]
                }
            )
        if url == "https://crates.io/api/v1/crates/meilisearch-sdk":
            return 200, json.dumps(
                {
                    "crate": {
                        "max_stable_version": "0.28.0",
                        "updated_at": "2026-10-01T00:00:00Z",
                        "downloads": 250000,
                        "repository": "https://github.com/meilisearch/meilisearch-rust",
                    },
                    "versions": [
                        {
                            "num": "0.28.0",
                            "license": "MIT/Apache-2.0",
                            "yanked": False,
                            "rust_version": "1.75",
                            "created_at": "2026-10-01T00:00:00Z",
                        }
                    ],
                }
            )
        if url == "https://docs.rs/crate/meilisearch-sdk/0.28.0/status.json":
            return 200, json.dumps({"doc_status": True})
        if url == "https://crates.io/api/v1/crates/vuln-crate":
            return 200, json.dumps(
                {
                    "crate": {
                        "max_stable_version": "1.2.0",
                        "updated_at": "2026-10-01T00:00:00Z",
                        "downloads": 50000,
                        "repository": "https://github.com/example/vuln-crate",
                    },
                    "versions": [
                        {
                            "num": "1.2.0",
                            "license": None,
                            "yanked": False,
                            "rust_version": "1.99",
                            "created_at": "2026-10-01T00:00:00Z",
                        }
                    ],
                }
            )
        if url == "https://docs.rs/crate/vuln-crate/1.2.0/status.json":
            return 200, json.dumps({"doc_status": True})
        if url.startswith("https://api.github.com/repos/meilisearch/"):
            if url.endswith("/releases/latest"):
                return 200, json.dumps({"tag_name": "v0.29.0", "published_at": "2026-10-15T12:00:00Z"})
            return 200, json.dumps(
                {
                    "stargazers_count": 1200,
                    "forks_count": 120,
                    "open_issues_count": 14,
                    "archived": False,
                    "disabled": False,
                    "pushed_at": "2026-11-10T00:00:00Z",
                    "license": {"spdx_id": "MIT"},
                    "html_url": "https://github.com/meilisearch/meilisearch-go",
                }
            )
        if url == "https://api.github.com/repos/stripe/stripe-go":
            return 200, json.dumps(
                {
                    "stargazers_count": 2300,
                    "forks_count": 400,
                    "open_issues_count": 20,
                    "archived": False,
                    "disabled": False,
                    "pushed_at": "2026-11-20T00:00:00Z",
                    "license": {"spdx_id": "MIT"},
                    "html_url": "https://github.com/stripe/stripe-go",
                }
            )
        if url == "https://api.github.com/repos/example/vuln-crate":
            return 200, json.dumps(
                {
                    "stargazers_count": 500,
                    "archived": False,
                    "pushed_at": "2026-10-01T00:00:00Z",
                    "license": {"spdx_id": "NOASSERTION"},
                }
            )
        if url == "https://api.clearlydefined.io/definitions/crate/cratesio/-/vuln-crate/1.2.0":
            return 200, json.dumps({"licensed": {"declared": "Apache-2.0"}})
        return 404, ""

    def fake_post(url: str, payload: bytes, headers=None, timeout=4.0):
        body = json.loads(payload.decode("utf-8"))
        if url == "https://api.osv.dev/v1/query":
            pkg = (body.get("package") or {}).get("name")
            if pkg == "vuln-crate":
                return 200, json.dumps(
                    {"vulns": [{"id": "RUSTSEC-2026-0001", "aliases": ["CVE-2026-9999"], "summary": "Auth bypass"}]}
                )
            return 200, json.dumps({"vulns": []})
        return 404, ""

    return fake_get, fake_post


class TestPackageAdvisorAndApprovalGate(unittest.TestCase):
    def test_no_hardcoded_third_party_registry_and_capability_extraction_from_source(self) -> None:
        self.assertFalse(hasattr(advisor_mod, "PACKAGE_REGISTRY"))
        self.assertIn("laravel/framework", advisor_mod.CORE_FRAMEWORK_RULES)
        self.assertNotIn("laravel/cashier", advisor_mod.CORE_FRAMEWORK_RULES)
        self.assertNotIn("laravel/scout", advisor_mod.CORE_FRAMEWORK_RULES)

        with tempfile.TemporaryDirectory() as tmp:
            php_app = Path(tmp) / "shop-php"
            for rel in ("app/Models", "app/Services", "config", "database/migrations"):
                (php_app / rel).mkdir(parents=True, exist_ok=True)
            (php_app / "composer.json").write_text(
                json.dumps(
                    {
                        "name": "acme/shop",
                        "require": {
                            "php": "^8.3",
                            "laravel/framework": "^12.0",
                            "laravel/scout": "^10.0",
                            "spatie/laravel-permission": "^6.0",
                            "acme/proprietary-erp-sdk": "^2.1",
                        },
                        "require-dev": {"phpunit/phpunit": "^11.0", "laravel/pint": "^1.0"},
                    }
                ),
                encoding="utf-8",
            )
            (php_app / "composer.lock").write_text(
                json.dumps(
                    {
                        "packages": [],
                        "packages-dev": [
                            {
                                "name": "laravel/pint",
                                "version": "v1.18.0",
                                "autoload": {"psr-4": {"App\\": "app/"}},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (php_app / "config" / "scout.php").write_text(
                "<?php\nreturn ['driver' => env('SCOUT_DRIVER', 'meilisearch')];\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Models" / "User.php").write_text(
                "<?php\nnamespace App\\Models;\nuse Laravel\\Scout\\Searchable;\nuse Spatie\\Permission\\Traits\\HasRoles;\nclass User { use HasRoles, Searchable; }\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Services" / "ErpSync.php").write_text(
                "<?php\nnamespace App\\Services;\nuse App\\Models\\User;\nuse Acme\\ProprietaryErpSdk\\ErpClient;\nclass ErpSync { public function run($c) { return $c->pushLedger(); } }\n",
                encoding="utf-8",
            )
            (php_app / "database" / "migrations" / "2025_01_01_000000_rbac.php").write_text(
                "<?php\nSchema::create('roles', fn($t) => $t->id());\nSchema::create('model_has_roles', fn($t) => $t->id());\n",
                encoding="utf-8",
            )

            pkg_data = audit_mod.inspect_packages(php_app)
            offline = advisor_mod.assess_packages(pkg_data, source_dir=php_app, check_versions=False)
            by_name = {item["package"]: item for item in offline["packages"]}

            # Scout reads actual PHP usage + config/scout.php driver, NOT hardcoded alternatives when offline
            scout = by_name["laravel/scout"]
            self.assertEqual(scout["verification_status"], "unverified")
            self.assertEqual(scout["go_alternatives"], [])
            self.assertEqual(scout["rust_alternatives"], [])
            self.assertIn("meilisearch_driver", scout["required_capabilities"])
            self.assertIn("app/Models/User.php", scout["source_evidence"]["matched_files"])
            self.assertTrue(any("meilisearch" in q for q in scout["capability_search_queries"]["go"]))

            # Spatie Permission with existing roles/model_has_roles tables prefers lightweight native service over external engine
            perm = by_name["spatie/laravel-permission"]
            self.assertEqual(perm["classification"], "custom_implementation_recommended")
            self.assertEqual(perm["recommended_approach"]["tier"], "native_stdlib_implementation")
            self.assertIn("roles", perm["source_evidence"]["related_tables"])

            # Standalone require-dev CLI tools whose composer.lock has generic `App\\` must stay dev_only_review
            pint = by_name["laravel/pint"]
            self.assertEqual(pint["classification"], "dev_only_review")
            self.assertFalse(pint["requires_developer_decision"])
            self.assertNotIn("laravel/pint", offline["decisions_required_packages"])

            # Unknown package inspects actual source file & method calls
            unknown = by_name["acme/proprietary-erp-sdk"]
            self.assertEqual(unknown["classification"], "unsupported_or_needs_decision")
            self.assertIn("app/Services/ErpSync.php", unknown["source_evidence"]["matched_files"])
            self.assertIn("pushLedger", unknown["source_evidence"]["method_calls_sample"])

            # Now run dynamic discovery + deterministic 7-API verification
            fake_get, fake_post = _mock_ecosystem_transport()
            discovered = advisor_mod.assess_packages(
                pkg_data,
                source_dir=php_app,
                check_versions=True,
                discover=True,
                http_get=fake_get,
                http_post=fake_post,
                target_toolchains={"go": "1.24", "rust": "1.87"},
            )
            d_by = {item["package"]: item for item in discovered["packages"]}
            d_scout = d_by["laravel/scout"]
            self.assertEqual(d_scout["classification"], "native_alternative_available")
            self.assertEqual(d_scout["verification_status"], "verified")
            go_cand = d_scout["go_alternatives"][0]
            self.assertEqual(go_cand["package"], "github.com/meilisearch/meilisearch-go")
            self.assertEqual(go_cand["latest_version"], "v0.29.0")
            self.assertEqual(go_cand["license"], "MIT")
            self.assertEqual(go_cand["maintenance"]["status"], "active")
            self.assertEqual(go_cand["security"]["status"], "verified_no_known_advisories")
            self.assertEqual(go_cand["toolchain_compatibility"]["status"], "compatible")
            self.assertTrue(go_cand["docs_verified"])
            self.assertEqual(go_cand["verification_status"], "verified")

            rs_cand = d_scout["rust_alternatives"][0]
            self.assertEqual(rs_cand["package"], "meilisearch-sdk")
            self.assertEqual(rs_cand["latest_version"], "0.28.0")
            self.assertEqual(rs_cand["license"], "MIT/Apache-2.0")
            self.assertFalse(rs_cand["yanked"])
            self.assertEqual(rs_cand["verification_status"], "verified")

    def test_llm_candidate_verification_rejects_vulnerable_or_incompatible_crates_and_uses_clearlydefined(self) -> None:
        fake_get, fake_post = _mock_ecosystem_transport()
        packages = {
            "composer": {
                "require": {"laravel/framework": "^12.0", "acme/proprietary-erp-sdk": "^2.1"},
                "require_dev": {},
            }
        }
        llm_candidates = {
            "acme/proprietary-erp-sdk": {
                "rust": [{"package": "vuln-crate", "purpose": "LLM-suggested candidate"}],
            }
        }
        res = advisor_mod.assess_packages(
            packages,
            check_versions=True,
            candidate_specs=llm_candidates,
            http_get=fake_get,
            http_post=fake_post,
            target_toolchains={"rust": "1.87"},
        )
        item = next(p for p in res["packages"] if p["package"] == "acme/proprietary-erp-sdk")
        cand = item["rust_alternatives"][0]
        self.assertEqual(cand["license"], "Apache-2.0")
        self.assertEqual(cand["license_source"], "clearlydefined")
        self.assertEqual(cand["security"]["status"], "vulnerabilities_detected")
        self.assertEqual(cand["toolchain_compatibility"]["status"], "incompatible")
        self.assertEqual(cand["verification_status"], "rejected")
        # Rejected candidates cannot be recommended as verified alternatives
        self.assertEqual(item["classification"], "unsupported_or_needs_decision")

    def test_planning_time_rediscovery_writes_evidence_diff_and_cli_briefs(self) -> None:
        fake_get, fake_post = _mock_ecosystem_transport()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "billing-php"
            (php_app / "app" / "Models").mkdir(parents=True)
            (php_app / "routes").mkdir(parents=True)
            (php_app / "database" / "migrations").mkdir(parents=True)
            (php_app / "composer.json").write_text(
                json.dumps(
                    {
                        "name": "acme/billing",
                        "require": {
                            "php": "^8.3",
                            "laravel/framework": "^12.0",
                            "laravel/cashier": "^15.0",
                            "vendor/bespoke-pdf": "^1.0",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (php_app / "app" / "Models" / "User.php").write_text(
                "<?php\nuse Laravel\\Cashier\\Billable;\nclass User { use Billable; }\n",
                encoding="utf-8",
            )
            (php_app / "routes" / "web.php").write_text("<?php\n", encoding="utf-8")

            mig = ws / ".laravel-migrate"
            audit_dir = mig / "audit"
            report = audit_mod.audit_laravel_app(php_app, output_dir=audit_dir, run_artisan=False)
            self.assertTrue((audit_dir / "package-recommendations.json").is_file())
            self.assertIn("vendor/bespoke-pdf", report["package_recommendations"]["decisions_required_packages"])

            # Verify CLI --emit-discovery-briefs outputs capability briefs
            cli_out = ws / "cli-briefs.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ADVISOR_PATH),
                    "--packages",
                    str(audit_dir / "packages.json"),
                    "--source",
                    str(php_app),
                    "--emit-discovery-briefs",
                    "--output",
                    str(cli_out),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            briefs_payload = json.loads(cli_out.read_text(encoding="utf-8"))
            self.assertIn("briefs", briefs_payload)

            # Planning-time re-discovery refreshes recommendations & writes package-discovery-evidence.json
            fi_go = mig / "framework-intelligence" / "go"
            fi_go.mkdir(parents=True)
            (fi_go / "version.json").write_text(json.dumps({"framework": "laravel-go", "toolchain_version": "1.24"}), encoding="utf-8")
            (fi_go / "skills-index.json").write_text(json.dumps({"skills": [{"name": "database-and-models"}]}), encoding="utf-8")

            plan = planner_mod.generate_migration_plan(
                audit_dir,
                fi_go,
                mig / "contracts",
                "go",
                mig / "plans" / "go",
                discover_packages=True,
                check_versions=True,
                http_get=fake_get,
                http_post=fake_post,
            )
            self.assertTrue((mig / "plans" / "go" / "package-discovery-evidence.json").is_file())
            self.assertTrue(plan["package_discovery_diff"]["has_changes"])
            cashier = next(p for p in plan["package_compatibility"] if p["package"] == "laravel/cashier")
            self.assertEqual(cashier["classification"], "native_alternative_available")
            self.assertEqual(cashier["go_alternatives"][0]["package"], "github.com/stripe/stripe-go/v81")
            plan_md = (mig / "plans" / "go" / "migration-plan.md").read_text(encoding="utf-8")
            self.assertIn("Detailed Dependency Evaluation & Verification Evidence", plan_md)
            self.assertIn("Dependency: `laravel/cashier`", plan_md)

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
