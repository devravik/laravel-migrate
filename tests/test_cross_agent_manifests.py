"""Validate manifests, skills, subagents, hooks, commands, and CLI scripts across agents."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


class TestCrossAgentManifests(unittest.TestCase):
    def test_json_manifests_valid(self) -> None:
        json_files = [
            "plugin.json",
            ".claude-plugin/plugin.json",
            "gemini-extension.json",
            "hooks.json",
            "hooks/hooks.json",
        ]
        for rel in json_files:
            path = REPO_ROOT / rel
            self.assertTrue(path.is_file(), f"Missing {rel}")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict, f"{rel} must be a JSON object")

        agy_manifest = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
        allowed_agy_keys = {
            "name",
            "displayName",
            "description",
            "logo",
            "suggestedPrompts",
            "version",
            "author",
            "homepage",
            "repository",
            "disabled",
        }
        self.assertTrue(set(agy_manifest.keys()).issubset(allowed_agy_keys))

    def test_skills_and_agents_frontmatter_and_size(self) -> None:
        for skill_name in ("audit", "plan", "migrate", "verify"):
            skill_md = REPO_ROOT / "skills" / skill_name / "SKILL.md"
            self.assertTrue(skill_md.is_file(), f"Missing skill {skill_name}")
            text = skill_md.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\n"))
            self.assertIn(f"name: {skill_name}", text)
            self.assertIn("description:", text)
            self.assertLess(len(text.encode("utf-8")), 24000)

            linked_skill = REPO_ROOT / ".agents" / "skills" / skill_name / "SKILL.md"
            self.assertTrue(linked_skill.is_file(), f"Missing .agents/skills/{skill_name}/SKILL.md")

        expected_agents = (
            "migration-orchestrator",
            "laravel-source-analyst",
            "database-analyst",
            "behaviour-analyst",
            "package-compatibility-analyst",
            "laravel-go-specialist",
            "laravel-rust-specialist",
            "architecture-reviewer",
            "test-engineer",
            "parity-reviewer",
            "deployment-reviewer",
        )
        for agent_name in expected_agents:
            agent_md = REPO_ROOT / "agents" / f"{agent_name}.md"
            self.assertTrue(agent_md.is_file(), f"Missing agent {agent_name}")
            text = agent_md.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\n"))
            self.assertIn(f"name: {agent_name}", text)
            self.assertIn("description:", text)

    def test_gemini_commands_valid_toml_and_universal_docs_present(self) -> None:
        for cmd in ("audit", "plan", "migrate", "verify"):
            toml_path = REPO_ROOT / "commands" / "laravel-migrate" / f"{cmd}.toml"
            self.assertTrue(toml_path.is_file(), f"Missing {toml_path}")
            parsed = tomllib.loads(toml_path.read_text(encoding="utf-8"))
            self.assertIn("description", parsed)
            self.assertIn("prompt", parsed)

        for doc in ("AGENTS.md", "GEMINI.md", "rules/AGENTS.md", "README.md"):
            self.assertTrue((REPO_ROOT / doc).is_file(), f"Missing {doc}")

    def test_safety_guard_cli_both_runtimes(self) -> None:
        guard = REPO_ROOT / "hooks" / "scripts" / "safety-guard.py"
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_src = ws / "app-php"
            php_src.mkdir()
            (ws / ".laravel-migrate").mkdir()
            (ws / ".laravel-migrate" / "state.json").write_text(
                json.dumps({"source": {"path": str(php_src)}}), encoding="utf-8"
            )

            agy_payload = json.dumps(
                {
                    "cwd": str(ws),
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": str(php_src / "routes" / "web.php")},
                    },
                }
            )
            proc_agy = subprocess.run(
                [sys.executable, str(guard), "--runtime", "antigravity"],
                input=agy_payload,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_agy.returncode, 0)
            self.assertEqual(json.loads(proc_agy.stdout)["decision"], "deny")

            claude_payload = json.dumps(
                {
                    "cwd": str(ws),
                    "tool_name": "Bash",
                    "tool_input": {"command": "DROP TABLE orders;"},
                }
            )
            proc_claude = subprocess.run(
                [sys.executable, str(guard), "--runtime", "claude"],
                input=claude_payload,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_claude.returncode, 2)
            self.assertIn("destructive database", proc_claude.stderr)

    def test_install_agents_dry_run(self) -> None:
        installer = REPO_ROOT / "scripts" / "install-agents.sh"
        for agent in ("hermes", "codex", "cursor", "opencode", "antigravity", "claude", "gemini"):
            proc = subprocess.run(
                ["bash", str(installer), "--agent", agent, "--dry-run"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"install-agents --agent {agent} failed: {proc.stderr}")

    def test_resolve_engine_script(self) -> None:
        resolver = REPO_ROOT / "scripts" / "resolve-engine.sh"
        proc = subprocess.run(
            ["bash", str(resolver)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(Path(proc.stdout.strip()).resolve(), REPO_ROOT.resolve())


if __name__ == "__main__":
    unittest.main()
