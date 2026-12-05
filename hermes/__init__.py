"""Optional Hermes Agent native plugin wrapper for laravel-migrate."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def tool_discover(workspace: str = ".") -> dict[str, Any]:
    mod = _load("hermes_discover", "engine/project-discovery/discover.py")
    return mod.discover_workspace(Path(workspace))


def tool_audit(source: str, output: str | None = None, run_artisan: bool = False) -> dict[str, Any]:
    mod = _load("hermes_audit", "engine/source-analysis/audit_laravel.py")
    return mod.audit_laravel_app(
        Path(source),
        Path(output) if output else None,
        run_artisan=run_artisan,
    )


def tool_security_scan(target: str, kind: str) -> dict[str, Any]:
    mod = _load("hermes_sec", "engine/target-adapters/security_scan.py")
    return mod.scan_target_security_and_solid(Path(target), kind)


TOOL_SPECS = [
    {
        "name": "laravel_migrate_discover",
        "description": "Detect Laravel PHP sources and verified Go/Rust targets in a workspace.",
        "handler": tool_discover,
    },
    {
        "name": "laravel_migrate_audit",
        "description": "Perform read-only static/Artisan audit of a Laravel PHP application.",
        "handler": tool_audit,
    },
    {
        "name": "laravel_migrate_security_scan",
        "description": "Scan a Laravel Go or Laravel Rust target for security and Pragmatic SOLID issues.",
        "handler": tool_security_scan,
    },
]


def register(ctx: Any) -> None:
    """Register laravel-migrate deterministic tools into a Hermes runtime context."""
    register_fn = getattr(ctx, "register_tool", None)
    for spec in TOOL_SPECS:
        if callable(register_fn):
            register_fn(spec["name"], spec["handler"], description=spec["description"])
