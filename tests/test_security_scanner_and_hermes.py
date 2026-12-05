"""Tests for Item 8 static security/SOLID scanner and Hermes native plugin wrapper."""

from __future__ import annotations

import importlib.util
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


scanner_mod = _load_module("security_scanner", "engine/target-adapters/security_scan.py")
hermes_mod = _load_module("hermes_plugin", "hermes/__init__.py")


class _FakeHermesCtx:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def register_tool(self, name: str, handler: object, description: str = "") -> None:
        self.tools[name] = handler


class TestSecurityScannerAndHermes(unittest.TestCase):
    def test_go_security_and_solid_scanner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            go_app = Path(tmp) / "app-go"
            (go_app / "handlers").mkdir(parents=True)
            (go_app / "repositories").mkdir(parents=True)

            # Clean handler passes
            (go_app / "handlers" / "orders.go").write_text(
                "package handlers\nfunc Store() {}\n", encoding="utf-8"
            )
            clean_res = scanner_mod.scan_target_security_and_solid(go_app, "go")
            self.assertTrue(clean_res["passed"])
            self.assertEqual(clean_res["findings"], [])

            # Inject raw SQL interpolation, hardcoded secret, and speculative repo
            (go_app / "handlers" / "bad.go").write_text(
                'package handlers\n'
                'import "fmt"\n'
                'const password = "super_secret_prod_pw"\n'
                'func Bad(db any, id string) { _ = db.Raw(fmt.Sprintf("SELECT * FROM u WHERE id=%s", id)) }\n',
                encoding="utf-8",
            )
            (go_app / "repositories" / "user_repo.go").write_text(
                "package repositories\ntype UserRepository interface { Find(id int) }\n",
                encoding="utf-8",
            )

            bad_res = scanner_mod.scan_target_security_and_solid(go_app, "go")
            self.assertFalse(bad_res["passed"])
            rules = {f["rule"] for f in bad_res["findings"]}
            self.assertIn("raw_sql_interpolation", rules)
            self.assertIn("hardcoded_secret", rules)
            self.assertEqual(
                bad_res["solid_advisories"][0]["rule"],
                "speculative_repository_abstraction",
            )

    def test_rust_security_scanner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rust_app = Path(tmp) / "app-rust"
            (rust_app / "src" / "http" / "handlers").mkdir(parents=True)
            (rust_app / "src" / "http" / "handlers" / "orders.rs").write_text(
                'pub fn bad(q: &str) { let _ = sqlx::raw_sql(&format!("SELECT * FROM t WHERE x={}", q)); }\n',
                encoding="utf-8",
            )
            res = scanner_mod.scan_target_security_and_solid(rust_app, "rust")
            self.assertFalse(res["passed"])
            self.assertEqual(res["findings"][0]["rule"], "raw_sql_interpolation")

    def test_hermes_plugin_registration(self) -> None:
        ctx = _FakeHermesCtx()
        hermes_mod.register(ctx)
        self.assertIn("laravel_migrate_discover", ctx.tools)
        self.assertIn("laravel_migrate_audit", ctx.tools)
        self.assertIn("laravel_migrate_security_scan", ctx.tools)


if __name__ == "__main__":
    unittest.main()
