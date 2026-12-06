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
}


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def parse_skill_frontmatter(skill_md: Path) -> dict[str, str]:
    text = _read_text(skill_md)
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.DOTALL)
    if not match:
        return {"name": skill_md.parent.name, "description": ""}

    block = match.group(1)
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
        elif capture_desc and (line.startswith("  ") or line.startswith("\t")):
            desc_lines.append(line.strip())
        elif re.match(r"^[a-zA-Z0-9_-]+:", line):
            capture_desc = False

    return {
        "name": name,
        "description": " ".join(desc_lines).strip(),
    }


def extract_version_info(target_dir: Path, kind: str, workspace: Path | None = None) -> dict[str, Any]:
    if kind == "go":
        go_mod = target_dir / "go.mod"
        mod_text = _read_text(go_mod)
        go_ver_match = re.search(r"^go\s+([^\s]+)", mod_text, re.MULTILINE)
        laravel_deps: list[dict[str, str]] = []
        for line in mod_text.splitlines():
            stripped = line.strip()
            if "laravel" in stripped.lower() and not stripped.startswith("module "):
                if stripped.startswith("require "):
                    stripped = stripped[len("require "):].strip()
                parts = stripped.split()
                if len(parts) >= 2 and not parts[0].startswith("("):
                    laravel_deps.append({"module": parts[0], "version": parts[1]})
        return {
            "framework": "laravel-go",
            "language_version": go_ver_match.group(1) if go_ver_match else None,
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
        try:
            parsed = tomllib.loads(cargo_text)
            pkg = parsed.get("package", {})
            edition = pkg.get("edition")
            msrv = pkg.get("rust-version")
            deps = parsed.get("dependencies", {})
            if isinstance(deps, dict):
                for name, spec in deps.items():
                    if "laravel" in name.lower() or "laravel" in str(spec).lower():
                        ver = spec if isinstance(spec, str) else spec.get("version") or spec.get("git") or str(spec)
                        laravel_deps.append({"crate": name, "spec": str(ver)})
        except tomllib.TOMLDecodeError:
            pass

        return {
            "framework": "laravel-rust",
            "language_edition": edition,
            "language_version": msrv,
            "manifest": "Cargo.toml" if cargo_toml.is_file() else None,
            "has_lockfile": (target_dir / "Cargo.lock").is_file(),
            "framework_packages": laravel_deps,
        }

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
    skills_root = target_dir / ".agents" / "skills"
    discovered: list[dict[str, Any]] = []
    area_map: dict[str, list[str]] = {area: [] for area in AREA_SKILL_HINTS}

    if skills_root.is_dir():
        for entry in sorted(skills_root.iterdir(), key=lambda p: p.name):
            skill_md = entry / "SKILL.md"
            if entry.is_dir() and skill_md.is_file():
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
                        "skill_path": str(skill_md.relative_to(target_dir).as_posix()),
                        "supporting_files": refs,
                    }
                )
                for area, hints in AREA_SKILL_HINTS.items():
                    if entry.name in hints or meta["name"] in hints:
                        area_map[area].append(meta["name"])

    return {
        "skills_directory_present": skills_root.is_dir(),
        "count": len(discovered),
        "skills": discovered,
        "area_mapping": area_map,
    }


def extract_commands_and_docs(
    target_dir: Path,
    agents_text: str,
    command_prefixes: tuple[str, ...] | list[str] | None = None,
) -> tuple[list[str], list[str]]:
    doc_refs = sorted(
        set(
            re.findall(
                r"(?:docs/[A-Za-z0-9_./-]+\.md|\.agents/skills/[A-Za-z0-9_./-]+|https?://[^\s)\]>]+)",
                agents_text,
            )
        )
    )
    commands: list[str] = []
    cmd_prefixes = tuple(command_prefixes) if command_prefixes else ("go test", "go vet", "gofmt", "cargo test", "cargo clippy", "cargo fmt", "npm run", "laravel ")
    for line in agents_text.splitlines():
        snippets = re.findall(r"`([^`]+)`", line)
        matched = False
        for snip in snippets:
            s = snip.strip()
            if any(s.startswith(pfx) for pfx in cmd_prefixes):
                if s not in commands:
                    commands.append(s)
                matched = True
        if not matched:
            stripped = line.strip().strip("`")
            if any(stripped.startswith(pfx) for pfx in cmd_prefixes) and stripped not in commands:
                commands.append(stripped)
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
    if (target / "package.json").is_file():
        for npm_cmd in ("npm run types:check", "npm run check", "npm run build"):
            if npm_cmd not in default_commands:
                default_commands.append(npm_cmd)

    api_capabilities = {
        "framework": profile.get("framework", f"laravel-{kind}"),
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
