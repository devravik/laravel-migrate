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
        "framework_marker_regex": r"(go\.laravel\.com|github\.com/laravel/go|laravel\.build/|\blaravel\b)",
        "bootstrap_files": ["bootstrap/app.go"],
        "native_skills": ["writing-laravel-go-apps"],
        "source_extensions": [".go"],
        "test_path_hints": ["_test.go", "tests/"],
        "layout_globs": {
            "bootstrap": ["bootstrap/**/*.go"],
            "routes": ["routes/**/*.go"],
            "handlers": ["handlers/**/*.go"],
            "models": ["models/**/*.go"],
            "services": ["services/**/*.go"],
            "migrations": ["database/migrations/**/*"],
            "tests": ["tests/**/*.go"],
            "frontend_pages": ["resources/js/pages/**/*"],
        },
        "command_prefixes": ["go test", "go vet", "gofmt", "npm run", "laravel "],
        "default_validation_commands": ["gofmt -w .", "go vet ./...", "go test ./..."],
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
        "framework_marker_regex": r"\blaravel\b",
        "bootstrap_files": ["src/app.rs"],
        "native_skills": ["writing-laravel-rust-apps"],
        "source_extensions": [".rs"],
        "test_path_hints": ["tests/"],
        "layout_globs": {
            "bootstrap": ["src/app.rs"],
            "routes": ["src/routes/**/*.rs"],
            "handlers": ["src/http/handlers/**/*.rs"],
            "middleware": ["src/http/middleware/**/*.rs"],
            "models": ["src/models/**/*.rs"],
            "migrations": ["database/migrations/**/*"],
            "tests": ["tests/**/*.rs"],
            "frontend_pages": ["resources/js/pages/**/*"],
        },
        "command_prefixes": ["cargo test", "cargo clippy", "cargo fmt", "npm run", "laravel "],
        "default_validation_commands": ["cargo fmt", "cargo clippy --all-targets", "cargo test"],
        "quality_gates": [
            {"command": ["cargo", "fmt", "--check"], "mode": "exit_zero", "optional_if_missing": False},
            {"command": ["cargo", "clippy", "--all-targets", "--all-features", "--", "-D", "warnings"], "mode": "exit_zero", "optional_if_missing": False},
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
    merged.setdefault("command_prefixes", ["npm run", "laravel "])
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


def list_target_profiles(workspace: Path | None = None) -> dict[str, dict[str, Any]]:
    """Return all built-in, runtime-registered, and workspace-configured target profiles."""
    combined = {k: deepcopy(v) for k, v in BUILTIN_TARGET_PROFILES.items()}
    combined.update({k: deepcopy(v) for k, v in _CUSTOM_TARGET_PROFILES.items()})
    combined.update(_load_workspace_profiles(workspace))
    return combined


def get_target_profile(kind: str, workspace: Path | None = None) -> dict[str, Any] | None:
    """Return profile for `kind` from built-in, runtime, or `.laravel-migrate/targets/*.json`."""
    return list_target_profiles(workspace).get(kind.strip().lower())


def is_supported_target(kind: str, workspace: Path | None = None) -> bool:
    """Return True if `kind` is registered natively or configured in the workspace."""
    return get_target_profile(kind, workspace=workspace) is not None
