"""M67: Rust complex schema generation and compilation parity with Go on identical fixtures."""

from __future__ import annotations

import importlib.util
import json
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


scaffold_mod = _load("m67_scaffold", "engine/target-adapters/scaffold_target.py")
m53_mod = _load("m67_m53", "tests/test_m53_m54_m55_schema_validation_and_safe_writes.py")


class TestM67RustToolchainSchemaCompile(unittest.TestCase):
    def test_m67_rust_complex_schema_generates_and_compiles_with_cargo(self) -> None:
        self.assertIsNotNone(shutil.which("laravel"), "Requires official `laravel` CLI on PATH.")
        self.assertIsNotNone(shutil.which("cargo"), "Requires `cargo` Rust toolchain on PATH.")

        net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
        helper = m53_mod.TestM53M54M55SchemaValidationAndSafeWrites()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            audit_dir = helper._write_complex_audit(ws)
            rust_dir = ws / "app-rust"
            subprocess.run(["laravel", "new", "app-rust", "--rust"], cwd=str(ws), env=net_env, check=True, capture_output=True)

            res = scaffold_mod.generate_from_audit(
                audit_dir,
                rust_dir,
                "rust",
                allow_overwrite=True,
                approved_route_removals=["GET /api/legacy-export"],
            )
            self.assertEqual(res["kind"], "rust")
            migs = sorted((rust_dir / "database" / "migrations").glob("*.rs"))
            combined = "\n".join(p.read_text(encoding="utf-8") for p in migs)
            self.assertIn("tenants_active_slug_uidx", combined)
            self.assertIn("accounts_lookup_idx", combined)
            self.assertIn("accounts_tenant_code_def", combined)
            self.assertIn("adjustments_kind_nonempty", combined)
            self.assertIn("deferrable", combined.lower())
            self.assertIn("2026_12_05_900001_extend_users_table.rs", [p.name for p in migs])
            self.assertIn("9999_12_31_000001_add_deferred_foreign_keys.rs", [p.name for p in migs])

            chk = subprocess.run(["cargo", "check"], cwd=str(rust_dir), env=net_env, capture_output=True, text=True, check=False)
            self.assertEqual(chk.returncode, 0, f"M67 Rust complex schema cargo check failed:\n{chk.stderr}\n{chk.stdout}")


if __name__ == "__main__":
    unittest.main()
