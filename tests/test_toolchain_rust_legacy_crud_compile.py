"""Toolchain Compile Verification for Generated Legacy Laravel Go / Rust CRUD, Auth, and Async Scaffolds."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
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


audit_mod = _load("tc_audit", "engine/source-analysis/audit_laravel.py")
scaffold_mod = _load("tc_scaffold", "engine/target-adapters/scaffold_target.py")
legacy_fx = _load("tc_legacy_fx", "tests/helpers/legacy_erp_fixture.py")
_write_legacy_erp_fixture = legacy_fx._write_legacy_erp_fixture


class TestM69RustToolchainCrudCompile(unittest.TestCase):
    def test_m69_m70_legacy_rust_crud_async_checks_cleanly(self) -> None:
        self.assertIsNotNone(shutil.which("laravel"), "Requires official `laravel` CLI on PATH.")
        self.assertIsNotNone(shutil.which("cargo"), "Requires `cargo` Rust toolchain on PATH.")
        net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "legacy-php"
            _write_legacy_erp_fixture(php_dir)
            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_mod.audit_laravel_app(php_dir, audit_dir)

            rs_dir = ws / "legacy-rust"
            subprocess.run(["laravel", "new", "legacy-rust", "--rust"], cwd=str(ws), env=net_env, check=True, capture_output=True)
            scaffold_mod.generate_from_audit(audit_dir, rs_dir, "rust", allow_overwrite=True)

            chk = subprocess.run(["cargo", "check", "--tests"], cwd=str(rs_dir), env=net_env, capture_output=True, text=True, check=False)
            self.assertEqual(chk.returncode, 0, f"cargo check --tests failed:\n{chk.stderr}\n{chk.stdout}")

    def test_m76_rich_legacy_rust_with_prefix_routekey_crypto_policies_webhooks_compiles(self) -> None:
        self.assertIsNotNone(shutil.which("laravel"), "Requires official `laravel` CLI on PATH.")
        self.assertIsNotNone(shutil.which("cargo"), "Requires `cargo` Rust toolchain on PATH.")
        rich_fx = _load("rich_fx_rs", "tests/test_practical_legacy_parity.py")
        net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "legacy-php"
            rich_fx._write_rich_legacy_app(php_dir)
            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_mod.audit_laravel_app(php_dir, audit_dir)

            rs_dir = ws / "legacy-rust"
            subprocess.run(["laravel", "new", "legacy-rust", "--rust"], cwd=str(ws), env=net_env, check=True, capture_output=True)
            scaffold_mod.generate_from_audit(audit_dir, rs_dir, "rust", allow_overwrite=True)

            chk = subprocess.run(["cargo", "check", "--tests"], cwd=str(rs_dir), env=net_env, capture_output=True, text=True, check=False)
            self.assertEqual(chk.returncode, 0, f"cargo check --tests failed:\n{chk.stderr}\n{chk.stdout}")


if __name__ == "__main__":
    unittest.main()
