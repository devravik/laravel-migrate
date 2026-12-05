"""Regression tests modeled on real `laravel new --go` and `laravel new --rust` outputs."""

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


discover_mod = _load_module("real_discover", "engine/project-discovery/discover.py")
fi_mod = _load_module("real_fi", "engine/framework-intelligence/discover.py")
adapter_mod = _load_module("real_adapter", "engine/target-adapters/adapter.py")


class TestRealFrameworkLayouts(unittest.TestCase):
    def test_real_go_laravel_com_layout_and_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            go_app = ws / "probe-go"
            (go_app / "bootstrap").mkdir(parents=True)
            (go_app / ".agents" / "skills" / "writing-laravel-go-apps").mkdir(parents=True)
            (go_app / ".agents" / "skills" / "upgrading-laravel-go").mkdir(parents=True)
            (go_app / "node_modules" / "fake-pkg").mkdir(parents=True)
            # File inside node_modules must be pruned and ignored
            (go_app / "node_modules" / "fake-pkg" / "index.json").write_text('{"cmd":"php artisan"}', encoding="utf-8")

            (go_app / "go.mod").write_text(
                "module app\n\ngo 1.27\n\nrequire go.laravel.com v0.2.0\n",
                encoding="utf-8",
            )
            (go_app / "bootstrap" / "app.go").write_text("package bootstrap\n", encoding="utf-8")
            (go_app / "AGENTS.md").write_text(
                "# Laravel for Go Application\n"
                "- Run tests: `go test ./...` (filter: `go test ./tests/feature -run Posts`)\n"
                "- Vet Go: `go vet ./...`\n"
                "- Format Go: `gofmt -w .`\n",
                encoding="utf-8",
            )
            (go_app / ".agents" / "skills" / "writing-laravel-go-apps" / "SKILL.md").write_text(
                "---\nname: writing-laravel-go-apps\ndescription: Go apps.\n---\n",
                encoding="utf-8",
            )
            (go_app / ".agents" / "skills" / "upgrading-laravel-go" / "SKILL.md").write_text(
                "---\nname: upgrading-laravel-go\ndescription: Upgrade Go.\n---\n",
                encoding="utf-8",
            )

            ws_info = discover_mod.discover_workspace(ws)
            self.assertEqual(len(ws_info["go_targets"]), 1)
            self.assertTrue(ws_info["go_targets"][0]["verified"])

            fi = fi_mod.discover_framework_intelligence(go_app, "go")
            self.assertEqual(
                fi["version"]["framework_packages"],
                [{"module": "go.laravel.com", "version": "v0.2.0"}],
            )
            self.assertIn("go vet ./...", fi["api_capabilities"]["detected_commands"])
            self.assertNotIn("- Vet Go:", " ".join(fi["api_capabilities"]["detected_commands"]))
            self.assertIn("upgrading-laravel-go", fi["skills_index"]["area_mapping"]["upgrading"])

            php_ind = adapter_mod.check_php_independence(go_app)
            self.assertTrue(php_ind["independent"])

    def test_real_laravel_rust_crate_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            rust_app = ws / "probe-rust"
            (rust_app / "src").mkdir(parents=True)
            (rust_app / ".agents" / "skills" / "writing-laravel-rust-apps").mkdir(parents=True)
            (rust_app / ".agents" / "skills" / "upgrading-laravel-rust").mkdir(parents=True)
            (rust_app / "Cargo.toml").write_text(
                '[package]\nname = "probe-rust"\nedition = "2024"\n\n'
                '[dependencies]\nlaravel-rust = { version = "0.2", features = ["database-postgres"] }\n',
                encoding="utf-8",
            )
            (rust_app / "src" / "app.rs").write_text("pub struct Application;\n", encoding="utf-8")
            (rust_app / "AGENTS.md").write_text(
                "# Laravel for Rust Application\n- Lint Rust: `cargo clippy --all-targets`\n",
                encoding="utf-8",
            )
            (rust_app / ".agents" / "skills" / "writing-laravel-rust-apps" / "SKILL.md").write_text(
                "---\nname: writing-laravel-rust-apps\ndescription: Rust apps.\n---\n",
                encoding="utf-8",
            )
            (rust_app / ".agents" / "skills" / "upgrading-laravel-rust" / "SKILL.md").write_text(
                "---\nname: upgrading-laravel-rust\ndescription: Upgrade Rust.\n---\n",
                encoding="utf-8",
            )

            ws_info = discover_mod.discover_workspace(ws)
            self.assertEqual(len(ws_info["rust_targets"]), 1)
            self.assertTrue(ws_info["rust_targets"][0]["verified"])

            fi = fi_mod.discover_framework_intelligence(rust_app, "rust")
            self.assertEqual(
                fi["version"]["framework_packages"],
                [{"crate": "laravel-rust", "spec": "0.2"}],
            )
            self.assertIn("cargo clippy --all-targets", fi["api_capabilities"]["detected_commands"])
            self.assertIn("upgrading-laravel-rust", fi["skills_index"]["area_mapping"]["upgrading"])


if __name__ == "__main__":
    unittest.main()
