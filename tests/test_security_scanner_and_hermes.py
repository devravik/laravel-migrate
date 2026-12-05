"""Tests for M6 static security/SOLID scanner and Hermes native plugin wrapper."""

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
        self.assertTrue((REPO_ROOT / "hermes" / "plugin.yaml").is_file())
        ctx = _MockHermesContext()
        hermes_mod.register(ctx)
        self.assertIn("laravel_migrate_discover", ctx.registered)
        self.assertIn("laravel_migrate_audit", ctx.registered)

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


if __name__ == "__main__":
    unittest.main()
