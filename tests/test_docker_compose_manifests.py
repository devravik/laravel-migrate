"""M40 & M33: Full multi-container Docker Compose lifecycle (app+db+redis+worker+scheduler) & non-root UID enforcement."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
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


deploy_mod = _load("m40_deploy", "engine/deployment-generator/generator.py")


class TestM40ComposeStackAndNonRoot(unittest.TestCase):
    def test_generated_dockerfile_and_compose_enforce_non_root_and_five_services(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            for kind, name, want_user in (("go", "goapp", "nonroot:nonroot"), ("rust", "rsapp", "10001:10001")):
                tgt = ws / name
                tgt.mkdir()
                if kind == "go":
                    (tgt / "go.mod").write_text("module goapp\n\ngo 1.25.0\n", encoding="utf-8")
                else:
                    (tgt / "Cargo.toml").write_text('[package]\nname = "rsapp"\nversion = "0.1.0"\n', encoding="utf-8")
                deploy_mod.generate_deployment_artifacts(tgt, kind, name)
                df = (tgt / "deployment" / "Dockerfile").read_text(encoding="utf-8")
                comp = (tgt / "deployment" / "docker-compose.yml").read_text(encoding="utf-8")
                self.assertIn(f"USER {want_user}", df)
                for svc in ("app:", "worker:", "scheduler:", "redis:", "db:"):
                    self.assertIn(svc, comp, f"{kind} compose missing {svc}")
                ver = deploy_mod.verify_deployment(tgt)
                self.assertTrue(ver["dockerfile_non_root_user"])
                self.assertTrue(ver["ready"], ver)

            # Mutating Dockerfile back to root MUST fail verify_deployment()
            bad_df = ws / "goapp" / "deployment" / "Dockerfile"
            bad_df.write_text(bad_df.read_text(encoding="utf-8").replace("USER nonroot:nonroot", "USER root"), encoding="utf-8")
            bad_ver = deploy_mod.verify_deployment(ws / "goapp")
            self.assertFalse(bad_ver["dockerfile_non_root_user"])
            self.assertFalse(bad_ver["ready"])


if __name__ == "__main__":
    unittest.main()
