"""Validate manifests, skills, subagents, hooks, commands, and CLI scripts across agents."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_guard_module():
    spec = importlib.util.spec_from_file_location(
        "safety_guard_manifest_tests", REPO_ROOT / "hooks" / "scripts" / "safety-guard.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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

        hooks_agy = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
        matcher = hooks_agy["laravel-migrate-safety-guard"]["PreToolUse"][0]["matcher"]
        for expected_tool in ("write", "edit", "multiedit", "notebookedit", "replace", "send_command_input"):
            self.assertIn(expected_tool, matcher.split("|"))

        hooks_claude = json.loads((REPO_ROOT / "hooks/hooks.json").read_text(encoding="utf-8"))
        claude_hook = hooks_claude["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertIn("timeout", claude_hook)
        self.assertIn("for p in", claude_hook["command"])

        gemini_ext = json.loads((REPO_ROOT / "gemini-extension.json").read_text(encoding="utf-8"))
        self.assertIn("BeforeTool", gemini_ext.get("hooks") or {})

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

        plan_text = (REPO_ROOT / "skills" / "plan" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("--workspace .", plan_text)

        migrate_text = (REPO_ROOT / "skills" / "migrate" / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(migrate_text.count("```"), 12)
        self.assertIn("record-framework-evidence --workspace . --target <go|rust>", migrate_text)

        verify_text = (REPO_ROOT / "skills" / "verify" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("--audit-inventory .laravel-migrate/audit/inventory.json --workspace .", verify_text)
        self.assertNotIn("generator.py verify --target <target_path> --kind", verify_text)
        self.assertNotIn("--verification-status verified", verify_text)
        self.assertNotIn(" --approved", verify_text)
        self.assertIn("--verification-status <observed_status>", verify_text)
        for subcmd in ("verify-state", "check-target-drift", "lock-status"):
            self.assertIn(subcmd, verify_text)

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

    def test_safety_guard_cli_all_runtimes(self) -> None:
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

            gemini_allow = json.dumps(
                {
                    "cwd": str(ws),
                    "tool_name": "run_shell_command",
                    "tool_input": {"command": "ls -la"},
                }
            )
            proc_gem_ok = subprocess.run(
                [sys.executable, str(guard), "--runtime", "gemini"],
                input=gemini_allow,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_gem_ok.returncode, 0)
            self.assertEqual(json.loads(proc_gem_ok.stdout)["decision"], "allow")

            proc_gem_deny = subprocess.run(
                [sys.executable, str(guard), "--runtime", "gemini"],
                input=claude_payload,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_gem_deny.returncode, 2)

    def test_safety_guard_blocks_pipeline_trusted_engine_subshell_and_missing_plan_bypasses(self) -> None:
        guard = _load_guard_module()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_src = ws / "app-php"
            go_dst = ws / "app-go"
            (php_src / "routes").mkdir(parents=True)
            (go_dst / "handlers").mkdir(parents=True)
            (php_src / "routes" / "web.php").write_text("<?php\n", encoding="utf-8")

            mig = ws / ".laravel-migrate"
            (mig / "plans" / "go").mkdir(parents=True)
            (mig / "audit").mkdir(parents=True)
            (mig / "contracts").mkdir(parents=True)
            (mig / "framework-intelligence" / "go").mkdir(parents=True)
            (mig / "progress").mkdir(parents=True)
            plan_file = mig / "plans" / "go" / "plan.json"
            plan_file.write_text('{"target": "go", "features": []}', encoding="utf-8")

            import hashlib

            plan_hash = hashlib.sha256(plan_file.read_bytes()).hexdigest()
            (mig / "state.json").write_text(
                json.dumps(
                    {
                        "source": {"path": str(php_src)},
                        "targets": {"go": {"path": str(go_dst)}},
                        "plan_approvals": {"go": {"status": "approved", "plan_sha256": plan_hash}},
                    }
                ),
                encoding="utf-8",
            )

            # Pipeline / chained readonly bypass attempts must all be denied
            for bad_cmd in (
                "ls && php artisan migrate:fresh --force",
                'cat dump.sql | psql prod_db -c "DROP TABLE users;"',
                "python3 engine/checkpoint-manager/state_manager.py status && echo '{}' > .laravel-migrate/state.json",
                "python3 engine/checkpoint-manager/state_manager.py status > .laravel-migrate/state.json",
                f"bash -c \"rm -rf {php_src / 'routes' / 'web.php'}\"",
                f"sh -c \"cd {php_src} && echo x > routes/web.php\"",
                "echo '{}' >| .laravel-migrate/state.json",
                f"chown root {php_src / 'routes' / 'web.php'}",
                f"node -e \"fs.appendFileSync('{php_src / 'routes' / 'web.php'}','x')\"",
                f"node -e \"fs.rmSync('{php_src}')\"",
                f"node -e \"fs.mkdirSync('{php_src / 'evil'}')\"",
                r"echo x > app-php\routes\web.php",
                "rm -rf .laravel-migrate",
            ):
                ok, reason = guard.evaluate_tool_call("run_command", {"CommandLine": bad_cmd}, ws)
                self.assertFalse(ok, f"Bypass should be blocked: {bad_cmd}")
                self.assertTrue(reason)

            # Protected .laravel-migrate subdirectories must block direct writes
            for protected_rel in (
                ".laravel-migrate/audit/inventory.json",
                ".laravel-migrate/contracts/c1.json",
                ".laravel-migrate/framework-intelligence/go/version.json",
                ".laravel-migrate/progress/journal.jsonl",
            ):
                ok_prot, _ = guard.evaluate_tool_call("write_file", {"Path": str(ws / protected_rel)}, ws)
                self.assertFalse(ok_prot, f"Expected protected path to be blocked: {protected_rel}")

            # Pure chained readonly command and standalone engine script remain allowed
            self.assertTrue(
                guard.evaluate_tool_call(
                    "run_command",
                    {"CommandLine": f"ls -la && cat {php_src / 'routes' / 'web.php'} | head -n 1"},
                    ws,
                )[0]
            )
            self.assertTrue(
                guard.evaluate_tool_call(
                    "run_command",
                    {"CommandLine": r"python3 engine\checkpoint-manager\state_manager.py status --workspace ."},
                    ws,
                )[0]
            )

            # Deleting approved plan.json must fail closed for target writes
            self.assertTrue(
                guard.evaluate_tool_call("write_file", {"Path": str(go_dst / "handlers" / "o.go")}, ws)[0]
            )
            plan_file.unlink()
            ok_missing_plan, missing_reason = guard.evaluate_tool_call(
                "write_file", {"Path": str(go_dst / "handlers" / "o.go")}, ws
            )
            self.assertFalse(ok_missing_plan)
            self.assertIn("missing", missing_reason.lower())

    def test_safety_guard_sibling_target_cwd_and_unrelated_child_isolation(self) -> None:
        guard = _load_guard_module()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_src = ws / "app-php"
            go_dst = ws / "app-go"
            unrelated = ws / "unrelated-service"
            (php_src / "routes").mkdir(parents=True)
            (go_dst / "handlers").mkdir(parents=True)
            unrelated.mkdir()
            (php_src / ".laravel-migrate").mkdir(parents=True)
            (php_src / ".laravel-migrate" / "state.json").write_text(
                json.dumps(
                    {
                        "source": {"path": str(php_src)},
                        "targets": {"go": {"path": str(go_dst)}},
                    }
                ),
                encoding="utf-8",
            )

            # Running inside sibling go target must resolve app-php/.laravel-migrate/state.json and block unapproved edits
            ok_sib_unapproved, reason_sib = guard.evaluate_tool_call(
                "write_file", {"Path": "handlers/orders.go"}, go_dst
            )
            self.assertFalse(ok_sib_unapproved)
            self.assertIn("not approved", reason_sib)

            # Running inside nested subdir of sibling target also binds
            ok_sub_unapproved, _ = guard.evaluate_tool_call(
                "write_file", {"Path": "orders.go"}, go_dst / "handlers"
            )
            self.assertFalse(ok_sub_unapproved)

            # Running at workspace root over an unrelated sibling project must not bind to app-php state
            ok_unrelated, _ = guard.evaluate_tool_call(
                "write_file", {"Path": str(unrelated / "main.go")}, ws
            )
            self.assertTrue(ok_unrelated)

            # Running at workspace root targeting app-go still enforces app-php state
            ok_ws_go, _ = guard.evaluate_tool_call(
                "write_file", {"Path": str(go_dst / "handlers" / "orders.go")}, ws
            )
            self.assertFalse(ok_ws_go)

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
            if agent in ("codex", "cursor", "opencode", "gemini"):
                self.assertIn("safety-guard.py", proc.stdout)

    def test_resolve_engine_script_normalizes_symlinks(self) -> None:
        resolver = REPO_ROOT / "scripts" / "resolve-engine.sh"
        proc = subprocess.run(
            ["bash", str(resolver)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(Path(proc.stdout.strip()).resolve(), REPO_ROOT.resolve())

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            (fake_home / ".hermes" / "plugins").mkdir(parents=True)
            (fake_home / ".hermes" / "plugins" / "laravel-migrate").symlink_to(REPO_ROOT / "hermes")
            # Invoke via symlinked scripts dir to verify physical path normalization
            link_scripts = Path(tmp) / "linked-repo"
            link_scripts.symlink_to(REPO_ROOT)
            proc_sym = subprocess.run(
                ["bash", str(link_scripts / "scripts" / "resolve-engine.sh")],
                env={**os.environ, "HOME": str(fake_home), "LARAVEL_MIGRATE_ROOT": ""},
                cwd=tmp,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_sym.returncode, 0, proc_sym.stderr)
            out_path = proc_sym.stdout.strip()
            self.assertNotIn("..", out_path)
            self.assertEqual(out_path, str(REPO_ROOT.resolve()))

    def test_shell_wrappers_flags_and_snapshot_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            contracts_dir = ws / "contracts"
            contracts_dir.mkdir()
            (contracts_dir / "c1.json").write_text(
                json.dumps(
                    {
                        "contract_id": "cli_ok",
                        "feature": "console",
                        "kind": "cli",
                        "method": "CLI",
                        "uri": "python-ok",
                        "cli": {
                            "target_command": [sys.executable, "-c", "print('ok')"],
                            "expected_exit_code": 0,
                            "stdout_lines": ["ok"],
                        },
                    }
                ),
                encoding="utf-8",
            )
            out_file = ws / "replay-out.json"
            proc_replay = subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "scripts" / "replay-tests.sh"),
                    str(contracts_dir),
                    "http://127.0.0.1:9999",
                    "--target-cwd",
                    str(ws),
                    "--output",
                    str(out_file),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_replay.returncode, 0, proc_replay.stderr)
            self.assertTrue(out_file.is_file())
            self.assertFalse((ws / "--target-cwd").exists())

            # inspect-framework.sh supports named flags
            go_app = ws / "go-app"
            go_app.mkdir()
            (go_app / "go.mod").write_text("module demo\n\ngo 1.25\n", encoding="utf-8")
            fi_out = ws / "fi-out"
            proc_fi = subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "scripts" / "inspect-framework.sh"),
                    "--target",
                    str(go_app),
                    "--kind",
                    "go",
                    "--output",
                    str(fi_out),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_fi.returncode, 0, proc_fi.stderr)
            self.assertTrue((fi_out / "api-capabilities.json").is_file())

            # verify-build.sh exposes --framework-intel in named-flag mode
            proc_vb_help = subprocess.run(
                ["bash", str(REPO_ROOT / "scripts" / "verify-build.sh"), "--help"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_vb_help.returncode, 0, proc_vb_help.stderr)
            self.assertIn("--framework-intel", proc_vb_help.stdout)

            # snapshot-database.sh preserves existing output on failure and uses defaults-extra-file instead of MYSQL_PWD
            bin_dir = ws / "bin"
            bin_dir.mkdir()
            pg_mock = bin_dir / "pg_dump"
            pg_mock.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            pg_mock.chmod(0o755)
            existing_dump = ws / "schema.sql"
            existing_dump.write_text("-- keep existing dump\n", encoding="utf-8")
            proc_pg_fail = subprocess.run(
                ["bash", str(REPO_ROOT / "scripts" / "snapshot-database.sh"), "pgsql", "postgres://localhost/db", str(existing_dump)],
                env={**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc_pg_fail.returncode, 0)
            self.assertEqual(existing_dump.read_text(encoding="utf-8"), "-- keep existing dump\n")

            args_log = ws / "mysql_args.txt"
            env_log = ws / "mysql_env_pwd.txt"
            my_mock = bin_dir / "mysqldump"
            my_mock.write_text(
                f"#!/usr/bin/env bash\n"
                f"printf '%s\\n' \"$@\" > {args_log}\n"
                f"printf '%s' \"${{MYSQL_PWD:-}}\" > {env_log}\n"
                f"echo 'CREATE TABLE t (id INT);'\n",
                encoding="utf-8",
            )
            my_mock.chmod(0o755)
            my_out = ws / "mysql.sql"
            proc_my = subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "scripts" / "snapshot-database.sh"),
                    "mysql",
                    "mysql://user:secretpass@127.0.0.1:3306/appdb",
                    str(my_out),
                ],
                env={**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_my.returncode, 0, proc_my.stderr)
            self.assertIn("--defaults-extra-file=", args_log.read_text(encoding="utf-8"))
            self.assertEqual(env_log.read_text(encoding="utf-8"), "")
            self.assertIn("CREATE TABLE t", my_out.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
