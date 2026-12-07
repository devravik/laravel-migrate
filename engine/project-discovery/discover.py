#!/usr/bin/env python3
"""Deterministic workspace, Laravel PHP source, and Go/Rust target discovery."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

_ENGINE_DIR = Path(__file__).resolve().parent.parent
if str(_ENGINE_DIR / "target-adapters") not in sys.path:
    sys.path.insert(0, str(_ENGINE_DIR / "target-adapters"))
from target_registry import list_target_profiles  # noqa: E402


IGNORED_DIRS = {
    ".git",
    ".laravel-migrate",
    ".agents",
    ".claude",
    ".gemini",
    "node_modules",
    "vendor",
    "target",
    "__pycache__",
}


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _run_version(cmd: list[str]) -> str | None:
    exe = shutil.which(cmd[0])
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, *cmd[1:]],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip().splitlines()
        return out[0].strip() if out else "installed"
    except (OSError, subprocess.SubprocessError):
        return "installed"


def inspect_toolchains() -> dict[str, Any]:
    """Check available local compilers, runtimes, and CLIs."""
    tools = {
        "php": ["php", "--version"],
        "composer": ["composer", "--version"],
        "laravel": ["laravel", "--version"],
        "go": ["go", "version"],
        "golangci-lint": ["golangci-lint", "--version"],
        "cargo": ["cargo", "--version"],
        "rustc": ["rustc", "--version"],
        "rustfmt": ["rustfmt", "--version"],
        "node": ["node", "--version"],
        "npm": ["npm", "--version"],
        "python": ["python", "--version"],
        "python3": ["python3", "--version"],
        "git": ["git", "--version"],
        "docker": ["docker", "--version"],
        "psql": ["psql", "--version"],
        "pg_dump": ["pg_dump", "--version"],
        "mysql": ["mysql", "--version"],
        "mysqldump": ["mysqldump", "--version"],
        "sqlite3": ["sqlite3", "--version"],
    }
    return {
        name: {
            "available": shutil.which(cmd[0]) is not None,
            "version": _run_version(cmd),
        }
        for name, cmd in tools.items()
    }


def detect_laravel_php(directory: Path) -> dict[str, Any] | None:
    """Detect whether directory is a Laravel PHP application."""
    composer_path = directory / "composer.json"
    if not composer_path.is_file():
        return None

    composer = _read_json(composer_path)
    if not isinstance(composer, dict):
        return None

    require = composer.get("require", {})
    if not isinstance(require, dict) or ("laravel/framework" not in require and "laravel/lumen-framework" not in require):
        return None

    signals = ["composer.json(laravel/framework)" if "laravel/framework" in require else "composer.json(laravel/lumen-framework)"]
    for rel in ("artisan", "bootstrap", "routes", "app", "database", "config"):
        if (directory / rel).exists():
            signals.append(rel)

    locked_version = None
    lock_data = _read_json(directory / "composer.lock")
    if isinstance(lock_data, dict):
        for pkg in lock_data.get("packages", []):
            if isinstance(pkg, dict) and pkg.get("name") in ("laravel/framework", "laravel/lumen-framework"):
                locked_version = pkg.get("version")
                break

    pkg_json = _read_json(directory / "package.json")
    frontend_stack: list[str] = []
    if isinstance(pkg_json, dict):
        all_deps = {
            **pkg_json.get("dependencies", {}),
            **pkg_json.get("devDependencies", {}),
        }
        for dep in (
            "@inertiajs/react",
            "@inertiajs/vue3",
            "@inertiajs/svelte",
            "@inertiajs/inertia",
            "react",
            "vue",
            "svelte",
            "vite",
            "tailwindcss",
        ):
            if dep in all_deps:
                frontend_stack.append(dep)
    if any(k.startswith("livewire/") for k in require):
        frontend_stack.append("livewire")
    if "filament/filament" in require:
        frontend_stack.append("filament")

    return {
        "kind": "laravel-php",
        "path": str(directory.resolve()),
        "name": directory.name,
        "php_constraint": require.get("php"),
        "laravel_constraint": require.get("laravel/framework") or require.get("laravel/lumen-framework"),
        "laravel_locked_version": locked_version,
        "has_artisan": (directory / "artisan").is_file(),
        "frontend_stack": sorted(set(frontend_stack)),
        "signals": signals,
    }


def detect_laravel_go(directory: Path) -> dict[str, Any] | None:
    """Verify whether directory is an official Laravel Go application."""
    go_mod = directory / "go.mod"
    if not go_mod.is_file():
        return None

    go_mod_text = _read_text(go_mod)
    non_module_lines = "\n".join(
        ln for ln in go_mod_text.splitlines() if not ln.strip().startswith(("module ", "//"))
    )
    has_laravel_mod = bool(
        re.search(
            r"(?:^|\s)(?:go\.laravel\.com(?:/[^\s]+)?|github\.com/laravel/[^\s]+|laravel\.build/[^\s]+)",
            non_module_lines,
        )
    )
    has_bootstrap = (directory / "bootstrap" / "app.go").is_file()
    agents_md = directory / "AGENTS.md"
    agents_text = _read_text(agents_md)
    has_agents_ref = "laravel" in agents_text.lower() and "go" in agents_text.lower()
    skills_dir = directory / ".agents" / "skills"
    skill_names = (
        sorted(p.name for p in skills_dir.iterdir() if p.is_dir())
        if skills_dir.is_dir()
        else []
    )
    has_native_skill = "writing-laravel-go-apps" in skill_names

    signals: list[str] = []
    if has_laravel_mod:
        signals.append("go.mod(laravel)")
    if has_bootstrap:
        signals.append("bootstrap/app.go")
    if has_agents_ref:
        signals.append("AGENTS.md")
    if has_native_skill:
        signals.append(".agents/skills/writing-laravel-go-apps")

    if not signals:
        return None

    verified = has_laravel_mod and (has_bootstrap or has_native_skill or has_agents_ref)
    return {
        "kind": "laravel-go",
        "path": str(directory.resolve()),
        "name": directory.name,
        "verified": verified,
        "signals": signals,
        "skills": skill_names,
    }


def _has_laravel_rust_dep(deps: Any) -> bool:
    if not isinstance(deps, dict):
        return False
    return any(
        k == "laravel"
        or k.startswith("laravel-")
        or k.startswith("laravel_")
        or "laravel/rust" in str(v)
        for k, v in deps.items()
    )


def detect_laravel_rust(directory: Path) -> dict[str, Any] | None:
    """Verify whether directory is an official Laravel Rust application."""
    cargo_toml = directory / "Cargo.toml"
    if not cargo_toml.is_file():
        return None

    cargo_text = _read_text(cargo_toml)
    has_laravel_crate = False
    member_dirs: list[Path] = []
    try:
        parsed = tomllib.loads(cargo_text)
        dep_tables = [parsed.get("dependencies", {})]
        ws_tbl = parsed.get("workspace")
        if isinstance(ws_tbl, dict):
            ws_deps = ws_tbl.get("dependencies")
            if isinstance(ws_deps, dict):
                dep_tables.append(ws_deps)
            members = ws_tbl.get("members") or []
            if isinstance(members, list):
                for pat in members:
                    pat_str = str(pat).strip()
                    if not pat_str:
                        continue
                    matches = (
                        sorted(directory.glob(pat_str))
                        if any(ch in pat_str for ch in ("*", "?", "["))
                        else [directory / pat_str]
                    )
                    for mdir in matches:
                        if mdir.is_dir() and mdir not in member_dirs:
                            member_dirs.append(mdir)
        for deps in dep_tables:
            if _has_laravel_rust_dep(deps):
                has_laravel_crate = True
                break
        if not has_laravel_crate:
            for mdir in member_dirs:
                mcargo = mdir / "Cargo.toml"
                if not mcargo.is_file():
                    continue
                try:
                    mparsed = tomllib.loads(_read_text(mcargo))
                    if _has_laravel_rust_dep(mparsed.get("dependencies")):
                        has_laravel_crate = True
                        break
                except tomllib.TOMLDecodeError:
                    continue
    except tomllib.TOMLDecodeError:
        has_laravel_crate = bool(
            re.search(r'(?:^|\n)\s*(?:laravel(?:[_-][a-z0-9_-]+)?\s*=|["\']?laravel[_-]rust)', cargo_text, re.IGNORECASE)
        )

    has_app_rs = (directory / "src" / "app.rs").is_file() or any(
        (mdir / "src" / "app.rs").is_file() for mdir in member_dirs
    )
    agents_text = _read_text(directory / "AGENTS.md")
    has_agents_ref = "laravel" in agents_text.lower() and "rust" in agents_text.lower()
    skills_dir = directory / ".agents" / "skills"
    skill_names = (
        sorted(p.name for p in skills_dir.iterdir() if p.is_dir())
        if skills_dir.is_dir()
        else []
    )
    has_native_skill = "writing-laravel-rust-apps" in skill_names

    signals: list[str] = []
    if has_laravel_crate:
        signals.append("Cargo.toml(laravel)")
    if has_app_rs:
        signals.append("src/app.rs")
    if has_agents_ref:
        signals.append("AGENTS.md")
    if has_native_skill:
        signals.append(".agents/skills/writing-laravel-rust-apps")

    if not signals:
        return None

    verified = has_laravel_crate and (has_app_rs or has_native_skill or has_agents_ref)
    return {
        "kind": "laravel-rust",
        "path": str(directory.resolve()),
        "name": directory.name,
        "verified": verified,
        "signals": signals,
        "skills": skill_names,
    }


def detect_custom_target(directory: Path, kind: str, profile: dict[str, Any]) -> dict[str, Any] | None:
    """Detect a workspace-configured or runtime-registered custom target from its declarative profile."""
    manifests = [m for m in (profile.get("manifest_files") or []) if (directory / m).is_file()]
    if not manifests:
        return None
    marker_re = profile.get("framework_marker_regex")
    manifest_text = _read_text(directory / manifests[0])
    has_marker = bool(re.search(str(marker_re), manifest_text, re.IGNORECASE)) if marker_re else True
    bootstrap_ok = any((directory / b).exists() for b in (profile.get("bootstrap_files") or []))
    agents_ok = (directory / "AGENTS.md").is_file()
    skills_dir = directory / ".agents" / "skills"
    skill_names = sorted(p.name for p in skills_dir.iterdir() if p.is_dir()) if skills_dir.is_dir() else []
    signals = [f"{manifests[0]}"]
    if bootstrap_ok:
        signals.append("bootstrap")
    if agents_ok:
        signals.append("AGENTS.md")
    verified = has_marker and (bootstrap_ok or agents_ok or bool(skill_names))
    return {
        "kind": profile.get("framework", f"laravel-{kind}"),
        "target_key": kind,
        "path": str(directory.resolve()),
        "name": directory.name,
        "verified": verified,
        "signals": signals,
        "skills": skill_names,
    }


def discover_workspace(workspace: Path) -> dict[str, Any]:
    """Discover Laravel PHP sources and verified Go/Rust/registered targets in workspace, sibling app-root, and monorepo subdirs."""
    root = workspace.resolve()
    candidates: list[Path] = [root]
    seen_dirs: set[Path] = {root}

    def _add_candidate(p: Path) -> None:
        rp = p.resolve()
        if rp not in seen_dirs and p.is_dir() and p.name not in IGNORED_DIRS and not p.name.startswith("."):
            seen_dirs.add(rp)
            candidates.append(p)

    custom_profiles = {k: v for k, v in list_target_profiles(root).items() if k not in ("go", "rust")}

    if root.is_dir():
        for entry in sorted(root.iterdir(), key=lambda p: p.name):
            _add_candidate(entry)
            if (
                entry.is_dir()
                and entry.name in ("apps", "services", "packages", "backend", "api", "legacy", "web")
                and entry.name not in IGNORED_DIRS
            ):
                for sub_entry in sorted(entry.iterdir(), key=lambda p: p.name):
                    _add_candidate(sub_entry)
    # In app-root or target-root execution mode, also scan sibling directories in root.parent
    is_php_root = detect_laravel_php(root) is not None
    is_target_root = (
        detect_laravel_go(root) is not None
        or detect_laravel_rust(root) is not None
        or any(detect_custom_target(root, ck, prof) is not None for ck, prof in custom_profiles.items())
    )
    if (is_php_root or is_target_root) and root.parent.is_dir() and root.parent != root:
        for sib in sorted(root.parent.iterdir(), key=lambda p: p.name):
            _add_candidate(sib)

    php_sources: list[dict[str, Any]] = []
    go_targets: list[dict[str, Any]] = []
    rust_targets: list[dict[str, Any]] = []
    custom_targets: dict[str, list[dict[str, Any]]] = {}
    unverified_candidates: list[dict[str, Any]] = []

    for candidate in candidates:
        php_info = detect_laravel_php(candidate)
        if php_info:
            php_sources.append(php_info)

        go_info = detect_laravel_go(candidate)
        if go_info:
            if go_info["verified"]:
                go_targets.append(go_info)
            else:
                unverified_candidates.append(go_info)

        rust_info = detect_laravel_rust(candidate)
        if rust_info:
            if rust_info["verified"]:
                rust_targets.append(rust_info)
            else:
                unverified_candidates.append(rust_info)

        for ck, prof in custom_profiles.items():
            c_info = detect_custom_target(candidate, ck, prof)
            if c_info:
                if c_info["verified"]:
                    custom_targets.setdefault(ck, []).append(c_info)
                else:
                    unverified_candidates.append(c_info)

    suggested_targets: dict[str, str] = {}
    if len(php_sources) == 1:
        source_path = Path(php_sources[0]["path"])
        parent = source_path.parent
        base_name = source_path.name
        for tk in ("go", "rust", *custom_profiles.keys()):
            suggested_targets[tk] = str(parent / f"{base_name}-{tk}")

    requires_disambiguation = (
        len(php_sources) > 1
        or len(go_targets) > 1
        or len(rust_targets) > 1
        or any(len(v) > 1 for v in custom_targets.values())
    )
    exec_mode = "workspace-root"
    if php_sources and any(Path(s["path"]) == root for s in php_sources):
        exec_mode = "app-root"
    elif is_target_root:
        exec_mode = "target-root"
    out = {
        "workspace_root": str(root),
        "execution_mode": exec_mode,
        "php_sources": php_sources,
        "go_targets": go_targets,
        "rust_targets": rust_targets,
        "custom_targets": custom_targets,
        "unverified_candidates": unverified_candidates,
        "suggested_targets": suggested_targets,
        "requires_disambiguation": requires_disambiguation,
        "toolchains": inspect_toolchains(),
    }
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Detect Laravel PHP source and Go/Rust targets.")
    parser.add_argument("--workspace", default=".", help="Workspace root directory to inspect.")
    parser.add_argument("--output", help="Optional JSON output file path.")
    args = parser.parse_args(argv)

    result = discover_workspace(Path(args.workspace))
    encoded = json.dumps(result, indent=2)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    return 0


if __name__ == "__main__":
    sys.exit(main())
