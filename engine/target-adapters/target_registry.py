#!/usr/bin/env python3
"""Extensible target framework profile registry (built-in Go/Rust + workspace/plugin targets)."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any


BUILTIN_TARGET_PROFILES: dict[str, dict[str, Any]] = {
    "go": {
        "kind": "go",
        "framework": "laravel-go",
        "manifest_files": ["go.mod"],
        "lockfiles": ["go.sum"],
        "framework_marker_regex": r"(?:go\.laravel\.com(?:/[^\s]+)?|github\.com/laravel/[^\s]+|laravel\.build/[^\s]+)",
        "bootstrap_files": ["bootstrap/app.go"],
        "native_skills": ["writing-laravel-go-apps"],
        "source_extensions": [".go"],
        "test_path_hints": ["_test.go", "tests/"],
        "layout_globs": {
            "bootstrap": ["bootstrap/**/*.go"],
            "routes": ["routes/**/*.go"],
            "handlers": ["handlers/**/*.go"],
            "middleware": ["middleware/**/*.go"],
            "models": ["models/**/*.go"],
            "services": ["services/**/*.go"],
            "policies": ["policies/**/*.go"],
            "commands": ["commands/**/*.go"],
            "jobs": ["jobs/**/*.go"],
            "events": ["events/**/*.go"],
            "mail": ["mail/**/*.go"],
            "helpers": ["helpers/**/*.go"],
            "migrations": ["database/migrations/**/*"],
            "tests": ["tests/**/*.go"],
            "frontend_pages": ["resources/js/pages/**/*"],
        },
        "security_rules": [
            {"id": "raw_sql_where_raw", "pattern": r'(?i)\.(?:WhereRaw|OrWhereRaw|OrderByRaw|HavingRaw|SelectRaw)\s*\([^)]*(?:\+|fmt\.Sprintf)'},
        ],
        "command_prefixes": [
            "go test",
            "go vet",
            "go build",
            "gofmt",
            "golangci-lint",
            "npm run",
            "pnpm",
            "yarn",
            "bun",
            "make",
            "laravel ",
        ],
        "default_validation_commands": ["gofmt -l .", "go vet ./...", "go test ./..."],
        "quality_gates": [
            {"command": ["gofmt", "-l", "."], "mode": "clean_stdout", "optional_if_missing": False},
            {"command": ["go", "vet", "./..."], "mode": "exit_zero", "optional_if_missing": False},
            {"command": ["go", "test", "-race", "./..."], "fallback_command": ["go", "test", "./..."], "mode": "exit_zero", "optional_if_missing": False},
        ],
    },
    "rust": {
        "kind": "rust",
        "framework": "laravel-rust",
        "manifest_files": ["Cargo.toml"],
        "lockfiles": ["Cargo.lock"],
        "framework_marker_regex": r"(?:laravel[_-]rust|laravel::|\[(?:workspace\.)?dependencies\][^\[]*\blaravel(?:[_-][a-z0-9_-]+)?\s*=|(?:^|\n)\s*laravel(?:[_-][a-z0-9_-]+)?\s*=)",
        "bootstrap_files": ["src/app.rs"],
        "native_skills": ["writing-laravel-rust-apps"],
        "source_extensions": [".rs"],
        "test_path_hints": ["tests/"],
        "layout_globs": {
            "bootstrap": ["src/app.rs"],
            "config": ["src/config/**/*.rs"],
            "routes": ["src/routes/**/*.rs"],
            "handlers": ["src/http/handlers/**/*.rs"],
            "middleware": ["src/http/middleware/**/*.rs"],
            "models": ["src/models/**/*.rs"],
            "services": ["src/services/**/*.rs"],
            "observers": ["src/observers/**/*.rs"],
            "listeners": ["src/listeners/**/*.rs"],
            "notifications": ["src/notifications/**/*.rs"],
            "policies": ["src/policies/**/*.rs"],
            "commands": ["src/console/**/*.rs"],
            "jobs": ["src/jobs/**/*.rs"],
            "events": ["src/events/**/*.rs"],
            "mail": ["src/mail/**/*.rs"],
            "support": ["src/support/**/*.rs"],
            "migrations": ["database/migrations/**/*"],
            "seeders": ["database/seeders/**/*"],
            "tests": ["tests/**/*.rs"],
            "frontend_pages": ["resources/js/pages/**/*"],
            "views": ["resources/views/**/*"],
        },
        "security_rules": [
            {"id": "raw_sql_rust_sqlx_raw", "pattern": r'(?i)sqlx::raw_sql\s*\(\s*&?\s*format!\s*\('},
        ],
        "command_prefixes": [
            "cargo test",
            "cargo clippy",
            "cargo check",
            "cargo build",
            "cargo fmt",
            "npm run",
            "pnpm",
            "yarn",
            "bun",
            "make",
            "laravel ",
        ],
        "default_validation_commands": ["cargo fmt --check", "cargo clippy --all-targets", "cargo test"],
        "quality_gates": [
            {"command": ["cargo", "fmt", "--check"], "mode": "exit_zero", "optional_if_missing": False},
            {"command": ["cargo", "clippy", "--all-targets", "--", "-D", "warnings"], "mode": "exit_zero", "optional_if_missing": False},
            {"command": ["cargo", "test", "--all-targets"], "mode": "exit_zero", "optional_if_missing": False},
        ],
    },
}

_CUSTOM_TARGET_PROFILES: dict[str, dict[str, Any]] = {}


def register_target_profile(kind: str, profile: dict[str, Any]) -> dict[str, Any]:
    """Register a migration target profile at runtime without modifying core engine switches."""
    norm = kind.strip().lower()
    if not norm:
        raise ValueError("Target kind cannot be empty.")
    merged = deepcopy(profile)
    merged["kind"] = norm
    merged.setdefault("framework", f"laravel-{norm}")
    merged.setdefault("manifest_files", [])
    merged.setdefault("bootstrap_files", [])
    merged.setdefault("native_skills", [])
    merged.setdefault("source_extensions", [f".{norm}"])
    merged.setdefault("test_path_hints", ["tests/"])
    merged.setdefault("layout_globs", {})
    merged.setdefault("command_prefixes", ["npm run", "pnpm", "yarn", "bun", "make", "laravel "])
    merged.setdefault("default_validation_commands", [])
    _CUSTOM_TARGET_PROFILES[norm] = merged
    return merged


def _load_workspace_profiles(workspace: Path | None) -> dict[str, dict[str, Any]]:
    if workspace is None:
        return {}
    targets_dir = workspace / ".laravel-migrate" / "targets"
    if not targets_dir.is_dir():
        return {}
    loaded: dict[str, dict[str, Any]] = {}
    for fp in sorted(targets_dir.glob("*.json")):
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            k = str(data.get("kind") or fp.stem).strip().lower()
            if k:
                spec = deepcopy(data)
                spec["kind"] = k
                spec.setdefault("framework", f"laravel-{k}")
                loaded[k] = spec
    return loaded


def _merge_list_additive(base_list: list[Any], override_list: list[Any]) -> list[Any]:
    out = [deepcopy(x) for x in base_list]
    seen = {json.dumps(x, sort_keys=True) if isinstance(x, (dict, list)) else x for x in out}
    for item in override_list:
        sig = json.dumps(item, sort_keys=True) if isinstance(item, (dict, list)) else item
        if sig not in seen:
            seen.add(sig)
            out.append(deepcopy(item))
    return out


def _merge_profile(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = deepcopy(base)
    for key, val in override.items():
        if key == "layout_globs" and isinstance(val, dict) and isinstance(merged.get(key), dict):
            globs_out = deepcopy(merged[key])
            for gk, gv in val.items():
                if gk in globs_out and isinstance(globs_out[gk], list) and isinstance(gv, list):
                    globs_out[gk] = _merge_list_additive(globs_out[gk], gv)
                else:
                    globs_out[gk] = deepcopy(gv)
            merged[key] = globs_out
        elif key == "security_rules" and isinstance(val, list) and isinstance(merged.get(key), list):
            existing = {str(r.get("id")): dict(r) for r in merged[key] if isinstance(r, dict) and r.get("id")}
            extras: list[Any] = []
            for item in val:
                if isinstance(item, dict) and item.get("id"):
                    existing[str(item["id"])] = deepcopy(item)
                else:
                    extras.append(deepcopy(item))
            merged[key] = list(existing.values()) + extras
        elif isinstance(val, list) and isinstance(merged.get(key), list):
            merged[key] = _merge_list_additive(merged[key], val)
        elif isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **deepcopy(val)}
        else:
            merged[key] = deepcopy(val)
    return merged


def list_target_profiles(workspace: Path | None = None) -> dict[str, dict[str, Any]]:
    """Return all built-in, runtime-registered, and workspace-configured target profiles."""
    combined: dict[str, dict[str, Any]] = {k: deepcopy(v) for k, v in BUILTIN_TARGET_PROFILES.items()}
    for k, prof in _CUSTOM_TARGET_PROFILES.items():
        combined[k] = _merge_profile(combined[k], prof) if k in combined else deepcopy(prof)
    for k, prof in _load_workspace_profiles(workspace).items():
        combined[k] = _merge_profile(combined[k], prof) if k in combined else deepcopy(prof)
    return combined


def get_target_profile(kind: str, workspace: Path | None = None) -> dict[str, Any] | None:
    """Return profile for `kind` from built-in, runtime, or `.laravel-migrate/targets/*.json`."""
    return list_target_profiles(workspace).get(kind.strip().lower())


def is_supported_target(kind: str, workspace: Path | None = None) -> bool:
    """Return True if `kind` is registered natively or configured in the workspace."""
    return get_target_profile(kind, workspace=workspace) is not None
