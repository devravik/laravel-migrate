#!/usr/bin/env python3
"""M2 Framework Intelligence discovery for Laravel Go and Laravel Rust targets."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

_ENGINE_DIR = Path(__file__).resolve().parent.parent
if str(_ENGINE_DIR / "target-adapters") not in sys.path:
    sys.path.insert(0, str(_ENGINE_DIR / "target-adapters"))
from target_registry import get_target_profile  # noqa: E402


AREA_SKILL_HINTS = {
    "application_structure": ("writing-laravel-go-apps", "writing-laravel-rust-apps"),
    "database_and_models": ("database-and-models",),
    "validation": ("validation-and-input",),
    "auth": ("auth-and-authorization",),
    "queues_and_workflows": ("queues-and-workflows",),
    "testing": ("testing-laravel-go-apps", "testing-laravel-rust-apps"),
    "frontend": ("inertia-frontend",),
    "upgrading": ("upgrading-laravel-go", "upgrading-laravel-rust"),
    "console": ("console-and-commands", "console-commands", "artisan-commands", "writing-laravel-go-apps", "writing-laravel-rust-apps"),
    "scheduler": ("scheduling", "scheduler", "queues-and-workflows"),
    "mail": ("mail-and-notifications", "mail", "notifications", "queues-and-workflows"),
    "storage": ("files-and-storage", "storage", "filesystems", "writing-laravel-go-apps", "writing-laravel-rust-apps"),
    "broadcasting": ("broadcasting", "websockets", "queues-and-workflows"),
    "cache": ("cache-and-redis", "cache", "caching", "writing-laravel-go-apps", "writing-laravel-rust-apps"),
    "routing": ("routing", "http-routing", "writing-laravel-go-apps", "writing-laravel-rust-apps"),
}


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _extract_skill_body_details(body: str) -> tuple[list[str], str]:
    headings: list[str] = []
    summary_lines: list[str] = []
    in_fence = False
    for raw_line in body.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped:
            continue
        hm = re.match(r"^#{1,6}\s+(.+?)\s*$", stripped)
        if hm:
            heading = hm.group(1).strip()
            if heading:
                headings.append(heading)
            continue
        summary_lines.append(stripped)
    return headings, " ".join(summary_lines).strip()


def parse_skill_frontmatter(skill_md: Path) -> dict[str, Any]:
    text = _read_text(skill_md).replace("\r\n", "\n").replace("\r", "\n")
    match = re.match(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", text, re.DOTALL)
    if not match:
        headings, summary = _extract_skill_body_details(text)
        return {
            "name": skill_md.parent.name,
            "description": "",
            "headings": headings,
            "summary": summary,
        }

    block = match.group(1)
    body = text[match.end():]
    name = skill_md.parent.name
    desc_lines: list[str] = []
    capture_desc = False
    for line in block.splitlines():
        if line.startswith("name:"):
            name = line.split(":", 1)[1].strip().strip("\"'")
            capture_desc = False
        elif line.startswith("description:"):
            raw = line.split(":", 1)[1].strip()
            if raw not in (">-", ">", "|", "|-", ""):
                desc_lines.append(raw.strip("\"'"))
            capture_desc = True
        elif capture_desc and (line.startswith("  ") or line.startswith("\t") or line.lstrip().startswith("- ")):
            item = line.strip()
            if item.startswith("- "):
                item = item[2:].strip().strip("\"'")
            if item:
                desc_lines.append(item)
        elif re.match(r"^[a-zA-Z0-9_-]+:", line):
            capture_desc = False

    headings, summary = _extract_skill_body_details(body)
    return {
        "name": name,
        "description": " ".join(desc_lines).strip(),
        "headings": headings,
        "summary": summary,
    }


def extract_version_info(target_dir: Path, kind: str, workspace: Path | None = None) -> dict[str, Any]:
    if kind == "go":
        go_mod = target_dir / "go.mod"
        mod_text = _read_text(go_mod)
        go_ver_match = re.search(r"^\s*go\s+([0-9]+\.[0-9]+(?:\.[0-9]+)?)", mod_text, re.MULTILINE)
        tc_ver_match = re.search(r"^\s*toolchain\s+go([0-9]+\.[0-9]+(?:\.[0-9]+)?)", mod_text, re.MULTILINE)
        lang_ver = go_ver_match.group(1) if go_ver_match else None
        tc_ver = tc_ver_match.group(1) if tc_ver_match else lang_ver
        laravel_deps: list[dict[str, str]] = []
        block_kind = ""
        for raw_line in mod_text.splitlines():
            code_part = raw_line.split("//", 1)[0].strip()
            if not code_part:
                continue
            if code_part.endswith("("):
                head = code_part[:-1].strip()
                block_kind = head
                continue
            if code_part == ")":
                block_kind = ""
                continue
            if block_kind in ("replace", "exclude", "retract") or code_part.startswith(("replace ", "exclude ", "retract ", "module ", "go ", "toolchain ")):
                continue
            if "laravel" not in code_part.lower():
                continue
            if code_part.startswith("require "):
                code_part = code_part[len("require "):].strip()
            parts = code_part.split()
            if len(parts) >= 2 and not parts[0].startswith("("):
                laravel_deps.append({"module": parts[0], "version": parts[1]})
        return {
            "framework": "laravel-go",
            "language_version": lang_ver,
            "toolchain_version": tc_ver,
            "manifest": "go.mod" if go_mod.is_file() else None,
            "has_lockfile": (target_dir / "go.sum").is_file(),
            "framework_packages": laravel_deps,
        }

    if kind == "rust":
        cargo_toml = target_dir / "Cargo.toml"
        cargo_text = _read_text(cargo_toml)
        laravel_deps = []
        edition = None
        msrv = None
        tc_channel = None
        toml_error = None
        for rt_name in ("rust-toolchain.toml", "rust-toolchain"):
            rt_path = target_dir / rt_name
            if rt_path.is_file():
                rt_text = _read_text(rt_path)
                m = re.search(r'channel\s*=\s*["\']([^"\']+)["\']', rt_text)
                if m:
                    tc_channel = m.group(1)
                    break
                first = next((ln.strip() for ln in rt_text.splitlines() if ln.strip() and not ln.strip().startswith("#")), None)
                if first and "[" not in first:
                    tc_channel = first
                    break
        try:
            parsed = tomllib.loads(cargo_text) if cargo_text.strip() else {}
            pkg = parsed.get("package") or {}
            ws_pkg = (parsed.get("workspace") or {}).get("package") or {}
            if not ws_pkg:
                for anc in target_dir.parents:
                    anc_cargo = anc / "Cargo.toml"
                    if anc_cargo.is_file():
                        try:
                            anc_parsed = tomllib.loads(_read_text(anc_cargo))
                            anc_ws = (anc_parsed.get("workspace") or {}).get("package")
                            if isinstance(anc_ws, dict):
                                ws_pkg = anc_ws
                                break
                        except tomllib.TOMLDecodeError:
                            pass

            def _resolve_cargo_pkg_field(val: Any, ws_key: str) -> Any:
                if isinstance(val, dict) and val.get("workspace"):
                    return ws_pkg.get(ws_key)
                return val if val is not None else ws_pkg.get(ws_key)

            edition = _resolve_cargo_pkg_field(pkg.get("edition"), "edition")
            msrv = _resolve_cargo_pkg_field(pkg.get("rust-version"), "rust-version")
            dep_tables: list[dict[str, Any]] = []
            for key in ("dependencies", "dev-dependencies", "build-dependencies"):
                if isinstance(parsed.get(key), dict):
                    dep_tables.append(parsed[key])
            ws_deps = (parsed.get("workspace") or {}).get("dependencies")
            if isinstance(ws_deps, dict):
                dep_tables.append(ws_deps)
            target_tbl = parsed.get("target")
            if isinstance(target_tbl, dict):
                for cfg_tbl in target_tbl.values():
                    if isinstance(cfg_tbl, dict):
                        for key in ("dependencies", "dev-dependencies"):
                            if isinstance(cfg_tbl.get(key), dict):
                                dep_tables.append(cfg_tbl[key])
            seen_crates: set[str] = set()
            for deps in dep_tables:
                for name, spec in deps.items():
                    if name in seen_crates:
                        continue
                    if "laravel" in name.lower() or "laravel" in str(spec).lower():
                        ver = spec if isinstance(spec, str) else spec.get("version") or spec.get("git") or spec.get("path") or str(spec)
                        laravel_deps.append({"crate": name, "spec": str(ver)})
                        seen_crates.add(name)
        except tomllib.TOMLDecodeError as exc:
            toml_error = str(exc)

        tc_ver = None
        if tc_channel:
            m_ver = re.search(r"(\d+\.\d+(?:\.\d+)?)", str(tc_channel))
            tc_ver = m_ver.group(1) if m_ver else str(tc_channel)
        out_rs: dict[str, Any] = {
            "framework": "laravel-rust",
            "language_edition": edition,
            "language_version": msrv or tc_ver,
            "toolchain_version": tc_ver or msrv,
            "manifest": "Cargo.toml" if cargo_toml.is_file() else None,
            "has_lockfile": (target_dir / "Cargo.lock").is_file(),
            "framework_packages": laravel_deps,
        }
        if toml_error:
            out_rs["toml_error"] = toml_error
        return out_rs

    profile = get_target_profile(kind, workspace=workspace) or {"framework": f"laravel-{kind}", "manifest_files": [], "lockfiles": []}
    manifests = [m for m in (profile.get("manifest_files") or []) if (target_dir / m).is_file()]
    lockfiles = [lf for lf in (profile.get("lockfiles") or []) if (target_dir / lf).is_file()]
    return {
        "framework": profile.get("framework", f"laravel-{kind}"),
        "manifest": manifests[0] if manifests else None,
        "has_lockfile": bool(lockfiles),
        "framework_packages": [],
    }


def discover_skills(target_dir: Path) -> dict[str, Any]:
    skill_roots = [
        target_dir / ".agents" / "skills",
        target_dir / ".claude" / "skills",
        target_dir / ".gemini" / "skills",
    ]
    discovered: list[dict[str, Any]] = []
    seen_dirs: set[str] = set()
    area_map: dict[str, list[str]] = {area: [] for area in AREA_SKILL_HINTS}

    for skills_root in skill_roots:
        if not skills_root.is_dir():
            continue
        for entry in sorted(skills_root.iterdir(), key=lambda p: p.name):
            skill_md = entry / "SKILL.md"
            if entry.is_dir() and skill_md.is_file() and entry.name not in seen_dirs:
                seen_dirs.add(entry.name)
                meta = parse_skill_frontmatter(skill_md)
                refs = sorted(
                    p.relative_to(entry).as_posix()
                    for p in entry.rglob("*")
                    if p.is_file() and p != skill_md
                )
                discovered.append(
                    {
                        "dir": entry.name,
                        "name": meta["name"],
                        "description": meta["description"],
                        "headings": meta.get("headings") or [],
                        "summary": meta.get("summary") or "",
                        "skill_path": str(skill_md.relative_to(target_dir).as_posix()),
                        "supporting_files": refs,
                    }
                )
                for area, hints in AREA_SKILL_HINTS.items():
                    area_token_re = rf"(?:^|[-_]){re.escape(area)}(?:$|[-_])"
                    if (
                        entry.name in hints
                        or meta["name"] in hints
                        or re.search(area_token_re, entry.name.lower())
                        or re.search(area_token_re, str(meta["name"]).lower())
                    ):
                        if meta["name"] not in area_map[area]:
                            area_map[area].append(meta["name"])

    return {
        "skills_directory_present": any(r.is_dir() for r in skill_roots),
        "count": len(discovered),
        "skills": discovered,
        "area_mapping": area_map,
    }


_NEGATIVE_CMD_LINE_RE = re.compile(r"\b(?:avoid|never|do\s+not|don't|instead\s+of|deprecated)\b", re.IGNORECASE)
_PLACEHOLDER_CMD_RE = re.compile(r"<[A-Za-z0-9_|-]+>")


def _is_safe_validation_command(cmd: str, cmd_prefixes: tuple[str, ...]) -> bool:
    s = " ".join(cmd.strip().split())
    if not s or _PLACEHOLDER_CMD_RE.search(s):
        return False
    if not any(s == pfx.strip() or s.startswith(pfx.strip() + " ") for pfx in cmd_prefixes):
        return False
    # Reject mutating formatter / scaffold invocations accidentally extracted from docs
    if s.startswith("gofmt ") and "-l" not in s:
        return False
    if s.startswith("cargo fmt") and "--check" not in s:
        return False
    if s.startswith("laravel ") and ("make:" in s or "new " in s):
        return False
    return True


_SHELL_FENCE_LANGS = {"", "bash", "sh", "shell", "zsh", "console", "terminal"}


def extract_commands_and_docs(
    target_dir: Path,
    agents_text: str,
    command_prefixes: tuple[str, ...] | list[str] | None = None,
) -> tuple[list[str], list[str]]:
    extra_texts = [agents_text]
    for extra_name in ("CLAUDE.md", "GEMINI.md"):
        ep = target_dir / extra_name
        if ep.is_file():
            extra_texts.append(_read_text(ep))
    combined_doc_text = "\n".join(extra_texts)
    found_docs = set(
        re.findall(
            r"(?:docs/[A-Za-z0-9_./-]+\.md|\.agents/skills/[A-Za-z0-9_./-]+|https?://[^\s)\]>]+)",
            combined_doc_text,
        )
    )
    docs_dir = target_dir / "docs"
    if docs_dir.is_dir():
        for md_file in sorted(docs_dir.rglob("*.md")):
            found_docs.add(md_file.relative_to(target_dir).as_posix())
    doc_refs = sorted(found_docs)

    commands: list[str] = []
    default_prefixes = (
        "go test",
        "go vet",
        "go build",
        "gofmt -l",
        "golangci-lint",
        "cargo test",
        "cargo clippy",
        "cargo check",
        "cargo build",
        "cargo fmt --check",
        "npm run",
        "pnpm ",
        "yarn ",
        "bun ",
        "make ",
        "laravel ",
    )
    cmd_prefixes = tuple(command_prefixes) if command_prefixes else default_prefixes

    def _maybe_add(candidate: str) -> bool:
        c = candidate.strip()
        if c.startswith(("$ ", "> ")):
            c = c[2:].strip()
        if _is_safe_validation_command(c, cmd_prefixes):
            if c not in commands:
                commands.append(c)
            return True
        return False

    in_fence = False
    fence_lang = ""
    for line in combined_doc_text.splitlines():
        stripped_line = line.strip()
        if stripped_line.startswith("```"):
            if not in_fence:
                in_fence = True
                fence_lang = stripped_line[3:].strip().split()[0].lower() if stripped_line[3:].strip() else ""
            else:
                in_fence = False
                fence_lang = ""
            continue

        if in_fence:
            if fence_lang not in _SHELL_FENCE_LANGS:
                continue
            if not stripped_line or stripped_line.startswith("#") or _NEGATIVE_CMD_LINE_RE.search(stripped_line):
                continue
            if not _maybe_add(stripped_line) and "&&" in stripped_line:
                for part in stripped_line.split("&&"):
                    _maybe_add(part)
            continue

        if _NEGATIVE_CMD_LINE_RE.search(line):
            continue
        snippets = re.findall(r"`([^`]+)`", line)
        matched = False
        for snip in snippets:
            if _maybe_add(snip):
                matched = True
        if not matched:
            no_bullet = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", stripped_line).strip().strip("`")
            _maybe_add(no_bullet)
    return doc_refs, commands


def discover_framework_intelligence(
    target_dir: Path,
    kind: str,
    output_dir: Path | None = None,
    *,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Discover target framework version, AGENTS.md, skills, docs, and conventions."""
    target = target_dir.resolve()
    profile = get_target_profile(kind, workspace=workspace)
    if not profile:
        raise ValueError(f"Unsupported kind '{kind}'. Register a target profile or configure .laravel-migrate/targets/{kind}.json.")

    version_info = extract_version_info(target, kind, workspace=workspace)
    agents_md_path = target / "AGENTS.md"
    agents_text = _read_text(agents_md_path) if agents_md_path.is_file() else ""
    skills_index = discover_skills(target)
    doc_refs, commands = extract_commands_and_docs(
        target, agents_text, command_prefixes=profile.get("command_prefixes")
    )

    default_commands = list(commands) if commands else list(profile.get("default_validation_commands") or [])
    pkg_json_path = target / "package.json"
    if pkg_json_path.is_file():
        try:
            scripts = (json.loads(_read_text(pkg_json_path))).get("scripts") or {}
        except json.JSONDecodeError:
            scripts = {}
        if isinstance(scripts, dict):
            for script_name in ("types:check", "check", "build"):
                npm_cmd = f"npm run {script_name}"
                if script_name in scripts and npm_cmd not in default_commands:
                    default_commands.append(npm_cmd)

    api_capabilities = {
        "framework": profile.get("framework", f"laravel-{kind}"),
        "toolchain_version": version_info.get("toolchain_version") or version_info.get("language_version"),
        "target_path": str(target),
        "agents_md_present": agents_md_path.is_file(),
        "skills_discovered": [s["name"] for s in skills_index["skills"]],
        "area_mapping": skills_index["area_mapping"],
        "detected_commands": commands,
        "baseline_validation_commands": default_commands,
        "command_source": "agents_md" if commands else "target_profile_default",
    }

    doc_index = {
        "framework": f"laravel-{kind}",
        "agents_md_path": str(agents_md_path) if agents_md_path.is_file() else None,
        "referenced_docs": doc_refs,
        "skill_supporting_files": {
            s["name"]: s["supporting_files"] for s in skills_index["skills"]
        },
    }

    conventions_md = "\n".join(
        [
            f"# Discovered Conventions: Laravel {kind.capitalize()}",
            "",
            f"- **Target Path**: `{target}`",
            f"- **AGENTS.md Present**: `{agents_md_path.is_file()}`",
            f"- **Skills Discovered**: {skills_index['count']}",
            "",
            "## Baseline Validation Commands",
            "",
            *[f"- `{cmd}`" for cmd in default_commands],
            "",
            "## Discovered Target Skills",
            "",
            *(
                [f"- `{s['name']}` (`{s['skill_path']}`): {s['description']}" for s in skills_index["skills"]]
                if skills_index["skills"]
                else ["- No `.agents/skills/` detected yet."]
            ),
            "",
        ]
    )

    if output_dir:
        out = output_dir.resolve()
        out.mkdir(parents=True, exist_ok=True)
        (out / "version.json").write_text(json.dumps(version_info, indent=2) + "\n", encoding="utf-8")
        (out / "agents-instructions.md").write_text(
            agents_text or "# Missing AGENTS.md in target project\n", encoding="utf-8"
        )
        (out / "skills-index.json").write_text(json.dumps(skills_index, indent=2) + "\n", encoding="utf-8")
        (out / "api-capabilities.json").write_text(
            json.dumps(api_capabilities, indent=2) + "\n", encoding="utf-8"
        )
        (out / "documentation-index.json").write_text(
            json.dumps(doc_index, indent=2) + "\n", encoding="utf-8"
        )
        (out / "conventions.md").write_text(conventions_md, encoding="utf-8")

    return {
        "version": version_info,
        "skills_index": skills_index,
        "api_capabilities": api_capabilities,
        "documentation_index": doc_index,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Discover target Laravel Go/Rust framework intelligence.")
    parser.add_argument("--target", required=True, help="Target Go or Rust project directory.")
    parser.add_argument("--kind", required=True, help="Target framework kind (e.g. go, rust, or custom profile).")
    parser.add_argument("--workspace", help="Optional workspace root for custom target profiles.")
    parser.add_argument("--output", help="Directory to write framework intelligence snapshots.")
    args = parser.parse_args(argv)

    result = discover_framework_intelligence(
        Path(args.target),
        args.kind,
        Path(args.output) if args.output else None,
        workspace=Path(args.workspace) if args.workspace else None,
    )
    print(json.dumps(result["api_capabilities"], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
