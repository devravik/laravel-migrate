"""Future-proof architecture extensibility & anti-lock-in regression tests."""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


proj_disc = _load("fp_proj_disc", "engine/project-discovery/discover.py")
fi_disc = _load("fp_fi_disc", "engine/framework-intelligence/discover.py")
adapter_mod = _load("fp_adapter", "engine/target-adapters/adapter.py")
sec_mod = _load("fp_sec", "engine/target-adapters/security_scan.py")
state_mod = _load("fp_state", "engine/checkpoint-manager/state_manager.py")
pkg_adv = _load("fp_pkg_adv", "engine/source-analysis/package_advisor.py")
planner_mod = _load("fp_planner", "engine/migration-planner/planner.py")
report_mod = _load("fp_report", "engine/reporting/parity_report.py")
db_mod = _load("fp_db", "engine/database-comparator/compare_database.py")
deploy_mod = _load("fp_deploy", "engine/deployment-generator/generator.py")
audit_mod = _load("fp_audit", "engine/source-analysis/audit_laravel.py")


class TestFutureProofArchitecture(unittest.TestCase):
    def test_extensible_custom_target_profile_without_core_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_src = ws / "orders-php"
            kotlin_tgt = ws / "orders-kotlin"
            (php_src / "routes").mkdir(parents=True)
            (php_src / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            (php_src / "routes" / "web.php").write_text("<?php\nRoute::get('/health', fn() => 'ok');\n", encoding="utf-8")

            # Register a custom target declarative profile via workspace config `.laravel-migrate/targets/kotlin.json`
            targets_cfg = ws / ".laravel-migrate" / "targets"
            targets_cfg.mkdir(parents=True)
            (targets_cfg / "kotlin.json").write_text(
                json.dumps(
                    {
                        "kind": "kotlin",
                        "framework": "ktor-laravel",
                        "manifest_files": ["build.gradle.kts"],
                        "framework_marker_regex": "ktor-laravel",
                        "bootstrap_files": ["src/Application.kt"],
                        "source_extensions": [".kt"],
                        "test_path_hints": ["src/test/"],
                        "layout_globs": {"routes": ["src/routes/**/*.kt"], "tests": ["src/test/**/*.kt"]},
                        "command_prefixes": ["python3 "],
                        "default_validation_commands": ["python3 -c \"print('ok')\""],
                        "security_rules": [{"id": "kt_raw_sql", "pattern": r"createStatement\s*\("}],
                    }
                ),
                encoding="utf-8",
            )

            (kotlin_tgt / "src" / "routes").mkdir(parents=True)
            (kotlin_tgt / "src" / "test").mkdir(parents=True)
            (kotlin_tgt / "build.gradle.kts").write_text('implementation("dev.ktor:ktor-laravel:1.0")', encoding="utf-8")
            (kotlin_tgt / "src" / "Application.kt").write_text("fun main() {}\n", encoding="utf-8")
            (kotlin_tgt / "src" / "routes" / "Orders.kt").write_text(
                'fun q(id: String) { val s = createStatement("SELECT * FROM orders WHERE id=" + id) }\n',
                encoding="utf-8",
            )
            (kotlin_tgt / "AGENTS.md").write_text(
                "# Ktor Laravel\nRun check via `python3 -c \"print('discovered-gate-ok')\"`.\n",
                encoding="utf-8",
            )

            disc = proj_disc.discover_workspace(ws)
            self.assertIn("kotlin", disc["custom_targets"])
            self.assertTrue(disc["custom_targets"]["kotlin"][0]["verified"])
            self.assertEqual(disc["suggested_targets"]["kotlin"], str(ws / "orders-php-kotlin"))

            fi = fi_disc.discover_framework_intelligence(
                kotlin_tgt, "kotlin", output_dir=ws / ".laravel-migrate" / "framework-intelligence" / "kotlin", workspace=ws
            )
            self.assertEqual(fi["api_capabilities"]["framework"], "ktor-laravel")
            self.assertEqual(fi["api_capabilities"]["command_source"], "agents_md")
            self.assertTrue(fi["api_capabilities"]["detected_commands"])

            inspected = adapter_mod.inspect_existing_target(kotlin_tgt, "kotlin", workspace=ws)
            self.assertEqual(inspected["routes"], ["src/routes/Orders.kt"])

            gates = adapter_mod.run_native_quality_gates(kotlin_tgt, "kotlin", workspace=ws)
            self.assertEqual(gates["gate_source"], "discovered_agents_commands")
            self.assertEqual(gates["overall_status"], "passed")

            sec = sec_mod.scan_target(kotlin_tgt, "kotlin", workspace=ws)
            self.assertFalse(sec["passed"])
            self.assertEqual(sec["blocking_findings"][0]["rule"], "kt_raw_sql")

            state_mod.init_workspace(ws, source_path=php_src)
            st = state_mod.update_target(ws, "kotlin", kotlin_tgt, framework_version="1.0.0")
            self.assertEqual(st["active_target"], "kotlin")
            fp = state_mod.compute_target_fingerprint(kotlin_tgt, "kotlin", workspace=ws)
            self.assertIn("src/Application.kt", fp["files"])

    def test_pluggable_ecosystem_vcs_gitlab_advisory_goproxy_psr4_and_no_silent_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "modular-php"
            (php_app / "src" / "Telemetry").mkdir(parents=True)
            (php_app / "composer.json").write_text(
                json.dumps(
                    {
                        "name": "acme/modular",
                        "autoload": {"psr-4": {"App\\": "app/", "Modular\\": "src/"}},
                        "require": {
                            "php": "^8.3",
                            "laravel/framework": "^12.0",
                            "vendor/custom-telemetry": "^1.4",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (php_app / "src" / "Telemetry" / "Tracker.php").write_text(
                "<?php\nnamespace Modular\\Telemetry;\nuse Vendor\\CustomTelemetry\\MetricClient;\nclass Tracker { public function emit($c) { return $c->recordSpan('checkout'); } }\n",
                encoding="utf-8",
            )
            mig = ws / ".laravel-migrate"
            mig.mkdir(parents=True)
            (mig / "capability-rules.json").write_text(
                json.dumps(
                    {
                        "rules": [
                            {
                                "match_tokens": ["recordspan", "telemetry", "metricclient"],
                                "capabilities": ["distributed_tracing", "span_export"],
                                "detected_labels": {"recordSpan": "Distributed trace span emission"},
                                "search_queries": {"go": ["otel tracing"], "rust": ["tracing opentelemetry"], "kotlin": ["opentelemetry kt"]},
                                "compatibility_checks": ["Preserve traceparent W3C header propagation"],
                                "developer_decisions": ["Confirm OTLP collector endpoint"],
                                "preferred_tier": "maintained_ecosystem_library",
                                "supports_sidecar": False,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            # Register a custom "kotlin" ecosystem provider AND custom "internal-sec" advisory feed
            pkg_adv.register_ecosystem_provider(
                "kotlin",
                search_fn=lambda q, limit, http_get: [
                    {
                        "package": "io.opentelemetry:opentelemetry-api",
                        "registry": "kotlin",
                        "repository_url": "https://gitlab.com/acme/otel-kt",
                        "discovery_source": "maven-central-custom",
                    }
                ],
                fetch_fn=lambda pkg, http_get: {
                    "package": pkg,
                    "registry": "kotlin",
                    "latest_version": "1.40.0",
                    "published_at": "2026-11-01T00:00:00Z",
                    "license": "Apache-2.0",
                    "required_toolchain": "17",
                    "dependency_count": 4,
                    "docs_verified": True,
                    "repository_url": "https://gitlab.com/acme/otel-kt",
                    "lookup_status": "verified_online",
                },
                osv_ecosystem="Maven",
            )
            pkg_adv.register_advisory_provider(
                "internal-sec",
                lambda eco, pkg, ver, post, timeout: {"status": "verified_no_known_advisories", "source": "internal-sec", "advisories": []},
            )

            def fake_get(url: str, headers=None, timeout=4.0):
                if url == "https://gitlab.com/api/v4/projects/acme%2Fotel-kt":
                    return 200, json.dumps(
                        {
                            "web_url": "https://gitlab.com/acme/otel-kt",
                            "star_count": 320,
                            "archived": False,
                            "last_activity_at": "2026-11-20T00:00:00Z",
                            "license": {"key": "apache-2.0"},
                        }
                    )
                if url.startswith("https://gitlab.com/api/v4/projects/acme%2Fotel-kt/releases"):
                    return 200, json.dumps([{"tag_name": "v1.40.0", "released_at": "2026-11-01T00:00:00Z"}])
                if url == "https://custom-proxy.internal/pkg.go.dev":
                    return 404, ""
                if url == "https://custom-proxy.internal/example.com/otel/@latest":
                    return 200, json.dumps({"Version": "v1.2.0", "Time": "2026-11-01T00:00:00Z"})
                if url == "https://custom-proxy.internal/example.com/otel/@v/v1.2.0.mod":
                    return 200, "module example.com/otel\n\ngo 1.21\n"
                return 404, ""

            def fake_post(url: str, payload: bytes, headers=None, timeout=4.0):
                return 200, json.dumps({"vulns": []})

            # Verify GOPROXY override works without hardcoded proxy.golang.org
            with mock.patch.dict(os.environ, {"GOPROXY": "https://custom-proxy.internal,direct"}):
                go_meta = pkg_adv.fetch_go_module_metadata("example.com/otel", http_get=fake_get)
                self.assertEqual(go_meta["latest_version"], "v1.2.0")
                self.assertIn("https://custom-proxy.internal", go_meta["registry_url"])

            # Verify PSR-4 modular scanning + custom capability rule + GitLab + custom ecosystem provider
            pkg_data = audit_mod.inspect_packages(php_app)
            res = pkg_adv.assess_packages(
                pkg_data,
                source_dir=php_app,
                check_versions=True,
                discover=True,
                http_get=fake_get,
                http_post=fake_post,
                ecosystems=["kotlin"],
                target_toolchains={"kotlin": "21"},
            )
            tel = next(p for p in res["packages"] if p["package"] == "vendor/custom-telemetry")
            self.assertIn("src/Telemetry/Tracker.php", tel["source_evidence"]["matched_files"])
            self.assertIn("distributed_tracing", tel["required_capabilities"])
            self.assertIn("Distributed trace span emission", tel["detected_functionality"])
            kt_cand = tel["ecosystem_candidates"]["kotlin"][0]
            self.assertEqual(kt_cand["package"], "io.opentelemetry:opentelemetry-api")
            self.assertEqual(kt_cand["verification_status"], "verified")
            self.assertEqual(kt_cand["toolchain_compatibility"]["status"], "compatible")
            self.assertIn("internal-sec", kt_cand["security"]["sources_checked"])

            # Verify missing integration/migration_cost metadata NEVER silently passes as "verified"
            rubric, _ = pkg_adv.evaluate_mandatory_criteria(
                registry="rust",
                registry_meta={"lookup_status": "verified_online", "latest_version": "1.0.0"},
                maintenance_info={"status": "active"},
                license_info={"status": "verified", "category": "permissive"},
                security_info={"status": "verified_no_known_advisories"},
                toolchain_info=pkg_adv.check_toolchain_compatibility("rust", {"lookup_status": "verified_online"}, None),
                required_capabilities=["cache"],
            )
            self.assertEqual(rubric["compatibility"], "unverified")
            self.assertEqual(rubric["integration"], "unverified")
            self.assertEqual(rubric["migration_cost"], "unverified")

    def test_decision_provenance_stale_audit_and_toolchain_fallback_honesty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "app-php"
            go_app = ws / "app-go"
            (php_app / "routes").mkdir(parents=True)
            go_app.mkdir(parents=True)
            (php_app / "composer.json").write_text(
                json.dumps({"require": {"laravel/framework": "^12.0", "acme/custom-lib": "^1.0"}}),
                encoding="utf-8",
            )
            (php_app / "routes" / "web.php").write_text("<?php\n", encoding="utf-8")
            (go_app / "go.mod").write_text("module app\nrequire go.laravel.com v0.1.0\n", encoding="utf-8")
            (go_app / "AGENTS.md").write_text("Laravel Go\n", encoding="utf-8")

            # Fallback toolchain detection must mark toolchain_verified=False when go.mod omits `go` directive
            tc = deploy_mod._detect_toolchain_and_assets(go_app, "go")
            self.assertFalse(tc["toolchain_verified"])
            self.assertEqual(tc["toolchain_source"], "fallback_default")

            state_mod.init_workspace(ws, source_path=php_app, go_target=go_app, active_target="go")
            mig = ws / ".laravel-migrate"
            audit_mod.audit_laravel_app(php_app, mig / "audit")
            fi_disc.discover_framework_intelligence(go_app, "go", mig / "framework-intelligence" / "go")
            planner_mod.generate_migration_plan(
                mig / "audit",
                mig / "framework-intelligence" / "go",
                mig / "contracts",
                "go",
                mig / "plans" / "go",
            )

            # Approve plan while acme/custom-lib is still unverified -> decision provenance records sha & unverified warning
            st = state_mod.approve_plan(ws, "go", package_decisions={"acme/custom-lib": "defer"})
            approval = st["plan_approval"]
            self.assertIsNotNone(approval["discovery_evidence_sha256"])
            self.assertEqual(approval["decision_records"]["acme/custom-lib"]["verification_status"], "unverified")
            self.assertEqual(len(st["decision_history"]), 1)

            rep = report_mod.build_parity_report(ws)
            self.assertEqual(rep["package_decision_audit"]["status"], "warning")
            self.assertEqual(rep["package_decision_audit"]["unverified_or_rejected"][0]["package"], "acme/custom-lib")

            # Tampering with discovery evidence after approval must mark package_decision_audit as unverified (stale_evidence)
            ev_path = mig / "plans" / "go" / "package-discovery-evidence.json"
            ev_path.write_text(ev_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            rep_stale = report_mod.build_parity_report(ws)
            self.assertTrue(rep_stale["package_decision_audit"]["stale_evidence"])
            self.assertEqual(rep_stale["package_decision_audit"]["status"], "unverified")

    def test_pluggable_database_streaming_driver_registry(self) -> None:
        class _FakeCustomSession:
            isolation_mode = "duckdb_snapshot_tx"

            def __init__(self, dsn: Any) -> None:
                self.rows = [{"id": 1, "sku": "SKU-1"}, {"id": 2, "sku": "SKU-2"}]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def fetch_chunk(self, table: str, pk_columns, last_pk, limit: int, order_by=None):
                if last_pk is None:
                    return list(self.rows[:limit])
                return []

        db_mod.register_streaming_driver("duckdb_mock", _FakeCustomSession)
        res = db_mod.stream_compare_tables(
            "duckdb://src",
            "duckdb://dst",
            ["orders"],
            source_driver="duckdb_mock",
            target_driver="duckdb_mock",
        )
        self.assertTrue(res["parity"])
        self.assertEqual(res["total_rows_compared"], 2)


if __name__ == "__main__":
    unittest.main()
