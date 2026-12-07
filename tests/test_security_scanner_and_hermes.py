"""Tests for static security/SOLID scanner and Hermes native plugin wrapper."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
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


sec_mod = _load_module("security_scan", "engine/target-adapters/security_scan.py")
hermes_mod = _load_module("hermes_plugin", "hermes/__init__.py")


class _MockHermesContext:
    def __init__(self) -> None:
        self.registered: dict[str, tuple[dict, object]] = {}

    def register_tool(self, name: str, schema: dict, handler: object) -> None:
        self.registered[name] = (schema, handler)


class TestSecurityScannerAndHermes(unittest.TestCase):
    def test_security_scanner_flags_raw_sql_and_passes_clean_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            go_app = ws / "go-target"
            (go_app / "handlers").mkdir(parents=True)
            (go_app / "handlers" / "orders.go").write_text(
                'package handlers\n'
                'type OrderRepository interface { Find(id int) }\n'
                'func Bad(q string) string { return fmt.Sprintf("SELECT * FROM orders WHERE id=%s", q) }\n',
                encoding="utf-8",
            )

            res_bad = sec_mod.scan_target(go_app, "go")
            self.assertFalse(res_bad["passed"])
            self.assertEqual(res_bad["blocking_findings"][0]["rule"], "raw_sql_sprintf")
            self.assertEqual(
                res_bad["advisory_warnings"][0]["rule"],
                "speculative_repository_abstraction",
            )

            # Replace with parameterized query and no speculative repo
            (go_app / "handlers" / "orders.go").write_text(
                'package handlers\n'
                'func Good() string { return "SELECT * FROM orders WHERE id = $1" }\n',
                encoding="utf-8",
            )
            out_file = ws / "security.json"
            rc = sec_mod.main(["--target", str(go_app), "--kind", "go", "--output", str(out_file)])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out_file.read_text(encoding="utf-8"))["passed"])

    def test_security_scanner_rust_format_and_hardcoded_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rust_app = Path(tmp) / "rust-target"
            (rust_app / "src").mkdir(parents=True)
            (rust_app / "src" / "orders.rs").write_text(
                'const JWT_SECRET: &str = "super_secret_prod_value";\n'
                'fn bad(id: i64) { let _ = sqlx::query(&format!("SELECT * FROM orders WHERE id={}", id)); }\n',
                encoding="utf-8",
            )
            res = sec_mod.scan_target(rust_app, "rust")
            self.assertFalse(res["passed"])
            rules = {f["rule"] for f in res["blocking_findings"]}
            self.assertIn("raw_sql_rust_format", rules)
            self.assertIn("hardcoded_secret", rules)

    def test_security_scanner_detects_non_constant_time_webhook_signature(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            go_app = Path(tmp) / "go-wh"
            (go_app / "handlers" / "webhooks").mkdir(parents=True)
            (go_app / "handlers" / "webhooks" / "stripe.go").write_text(
                "package webhooks\nfunc Handle(sig, expected string) bool { return sig == expected }\n",
                encoding="utf-8",
            )
            bad = sec_mod.scan_target(go_app, "go")
            self.assertFalse(bad["passed"])
            self.assertEqual(bad["blocking_findings"][0]["rule"], "non_constant_time_webhook_sig")

            (go_app / "handlers" / "webhooks" / "stripe.go").write_text(
                'package webhooks\nimport "crypto/hmac"\nfunc Handle(sig, expected []byte) bool { return hmac.Equal(sig, expected) }\n',
                encoding="utf-8",
            )
            good = sec_mod.scan_target(go_app, "go")
            self.assertTrue(good["passed"])
            self.assertEqual(good["advisory_warnings"], [])

    def test_hermes_plugin_wrapper_registers_and_runs_tools(self) -> None:
        yaml_path = REPO_ROOT / "hermes" / "plugin.yaml"
        self.assertTrue(yaml_path.is_file())
        ctx = _MockHermesContext()
        hermes_mod.register(ctx)
        self.assertIn("laravel_migrate_discover", ctx.registered)
        self.assertIn("laravel_migrate_audit", ctx.registered)

        # Verify plugin.yaml provides_tools matches all registered tools cleanly
        yaml_lines = yaml_path.read_text(encoding="utf-8").splitlines()
        provided = [
            ln.strip()[2:].strip()
            for ln in yaml_lines
            if ln.strip().startswith("- ")
        ]
        self.assertEqual(set(provided), set(ctx.registered.keys()))
        self.assertEqual(len(provided), len(ctx.registered))

        with tempfile.TemporaryDirectory() as tmp:
            php_app = Path(tmp) / "demo"
            php_app.mkdir()
            (php_app / "composer.json").write_text(
                json.dumps({"require": {"laravel/framework": "^12.0"}}), encoding="utf-8"
            )
            disc = json.loads(hermes_mod.laravel_migrate_discover(tmp))
            self.assertEqual(len(disc["php_sources"]), 1)
            aud = json.loads(hermes_mod.laravel_migrate_audit(str(php_app)))
            self.assertEqual(aud["composer_packages"], 1)

    def test_hermes_verify_target_and_extended_tool_wrappers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "app-php"
            go_app = ws / "app-go"
            (php_app / "routes").mkdir(parents=True)
            (php_app / "database" / "migrations").mkdir(parents=True)
            (go_app / "handlers").mkdir(parents=True)
            (go_app / "database" / "migrations").mkdir(parents=True)

            (php_app / "composer.json").write_text(
                json.dumps({"require": {"laravel/framework": "^12.0"}}), encoding="utf-8"
            )
            (php_app / "routes" / "api.php").write_text(
                "<?php\nuse Illuminate\\Support\\Facades\\Route;\nRoute::get('/orders', [OrderController::class, 'index']);\n",
                encoding="utf-8",
            )
            (go_app / "go.mod").write_text("module demo\n\ngo 1.25\n", encoding="utf-8")
            (go_app / "handlers" / "orders.go").write_text(
                'package handlers\n'
                'func Health() string { return "/up" }\n'
                'func ListOrders() string { return "SELECT * FROM orders" }\n',
                encoding="utf-8",
            )

            audit_dir = ws / ".laravel-migrate" / "audit"
            hermes_mod.laravel_migrate_audit(str(php_app), str(audit_dir))
            inv_path = audit_dir / "inventory.json"
            inv = json.loads(inv_path.read_text(encoding="utf-8"))
            inv["tenancy_and_databases"] = {
                "multi_tenancy": {"detected": True, "tenant_scoped_tables": ["orders"]}
            }
            inv_path.write_text(json.dumps(inv, indent=2), encoding="utf-8")

            # Verify target runs scan_target (not missing scan_target_security) and forwards audit inventory + workspace
            verify_res = json.loads(
                hermes_mod.laravel_migrate_verify_target(
                    str(go_app), "go", workspace=str(ws), audit_inventory_json=str(inv_path)
                )
            )
            self.assertIn("security_scan", verify_res)
            self.assertTrue(verify_res["security_scan"]["passed"])
            self.assertEqual(
                verify_res["security_scan"]["advisory_warnings"][0]["rule"],
                "tenant_scope_missing",
            )

            # Inspect target & package advisor wrappers
            insp = json.loads(hermes_mod.laravel_migrate_inspect_target(str(go_app), "go", workspace=str(ws)))
            self.assertTrue(insp["exists"])
            adv = json.loads(
                hermes_mod.laravel_migrate_package_advisor(
                    str(audit_dir / "packages.json"),
                    source=str(php_app),
                    emit_discovery_briefs=True,
                )
            )
            self.assertIn("briefs", adv)

            # State lifecycle actions
            hermes_mod.laravel_migrate_state(
                str(ws), "init", json.dumps({"source": str(php_app), "active_target": "go"})
            )
            hermes_mod.laravel_migrate_state(
                str(ws), "set-target", json.dumps({"kind": "go", "path": str(go_app), "version": "0.2.0"})
            )
            hermes_mod.laravel_migrate_state(
                str(ws), "update-milestone", json.dumps({"milestone": "audit", "status": "completed"})
            )
            hermes_mod.laravel_migrate_state(
                str(ws),
                "record-framework-evidence",
                json.dumps(
                    {
                        "feature": "orders",
                        "framework": "laravel-go",
                        "framework_version": "0.2.0",
                        "instructions": ["AGENTS.md"],
                        "reviewed": True,
                        "target": "go",
                    }
                ),
            )
            hermes_mod.laravel_migrate_state(
                str(ws), "begin-feature", json.dumps({"feature": "orders", "step": "implement", "target": "go"})
            )
            hermes_mod.laravel_migrate_state(
                str(ws),
                "complete-feature",
                json.dumps({"feature": "orders", "step": "implement", "status": "implemented", "target": "go"}),
            )
            fp_res = json.loads(
                hermes_mod.laravel_migrate_state(str(ws), "record-target-fingerprint", json.dumps({"kind": "go"}))
            )
            self.assertEqual(fp_res["target_kind"], "go")
            drift_res = json.loads(
                hermes_mod.laravel_migrate_state(str(ws), "check-target-drift", json.dumps({"kind": "go"}))
            )
            self.assertFalse(drift_res["has_drift"])
            scope_res = json.loads(
                hermes_mod.laravel_migrate_state(
                    str(ws),
                    "propose-scope-change",
                    json.dumps(
                        {
                            "kind": "new_feature",
                            "item": "orders.export",
                            "reason": "Needed by user",
                            "confirm": True,
                            "target": "go",
                        }
                    ),
                )
            )
            self.assertEqual(scope_res["scope_changes"][0]["status"], "confirmed")
            lock_res = json.loads(hermes_mod.laravel_migrate_state(str(ws), "lock-status", "{}"))
            self.assertFalse(lock_res["locked"])

            # Capture + 3-way spec + replay wrappers
            contracts_dir = ws / ".laravel-migrate" / "contracts"
            cap_res = json.loads(
                hermes_mod.laravel_migrate_capture(
                    mode="from-audit",
                    audit_dir=str(audit_dir),
                    source=str(php_app),
                    output=str(contracts_dir),
                )
            )
            self.assertGreaterEqual(len(cap_res), 1)
            three_way_out = contracts_dir / "three-way-spec.json"
            hermes_mod.laravel_migrate_capture(
                mode="synth-three-way",
                audit_dir=str(audit_dir),
                output=str(three_way_out),
            )
            self.assertTrue(three_way_out.is_file())

            # Database snapshot & schema compare wrappers
            db1 = ws / "src.sqlite"
            db2 = ws / "tgt.sqlite"
            for dbp in (db1, db2):
                conn = sqlite3.connect(dbp)
                conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, total TEXT)")
                conn.commit()
                conn.close()
            s1 = ws / "s1.json"
            s2 = ws / "s2.json"
            hermes_mod.laravel_migrate_compare_database(
                "snapshot-sqlite", json.dumps({"db": str(db1), "output": str(s1)})
            )
            hermes_mod.laravel_migrate_compare_database(
                "snapshot-sqlite", json.dumps({"db": str(db2), "output": str(s2)})
            )
            cmp_res = json.loads(
                hermes_mod.laravel_migrate_compare_database(
                    "compare-schemas", json.dumps({"source": str(s1), "target": str(s2)})
                )
            )
            self.assertTrue(cmp_res["compatible"])

            # Deployment generate + verify wrappers
            hermes_mod.laravel_migrate_deployment(
                action="generate",
                target=str(go_app),
                kind="go",
                app_name="demo",
                args_json=json.dumps(
                    {
                        "audit_db": str(audit_dir / "database.json"),
                        "audit_inventory": str(inv_path),
                    }
                ),
            )
            dep_ver = json.loads(
                hermes_mod.laravel_migrate_deployment(
                    action="verify",
                    target=str(go_app),
                    args_json=json.dumps({"audit_inventory": str(inv_path)}),
                )
            )
            self.assertTrue(dep_ver["ready"])

            # Orchestrate features wrapper
            fi_dir = ws / ".laravel-migrate" / "framework-intelligence" / "go"
            hermes_mod.laravel_migrate_framework_intel(str(go_app), "go", str(fi_dir), workspace=str(ws))
            plan_dir = ws / ".laravel-migrate" / "plans" / "go"
            hermes_mod.laravel_migrate_plan(
                str(audit_dir), str(fi_dir), str(contracts_dir), "go", str(plan_dir), target_path=str(go_app)
            )
            orch = json.loads(
                hermes_mod.laravel_migrate_orchestrate_features(
                    workspace=str(ws),
                    target="go",
                    verify_command=f"{sys.executable} -c \"import sys; sys.exit(0)\"",
                )
            )
            self.assertEqual(orch["status"], "verified")


if __name__ == "__main__":
    unittest.main()
