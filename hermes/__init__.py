"""Hermes Agent native plugin wrapper exposing deterministic laravel-migrate tools."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any


PLUGIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = PLUGIN_DIR.parent


def _load_engine_fn(rel_path: str, fn_name: str):
    spec = importlib.util.spec_from_file_location(fn_name, REPO_ROOT / rel_path)
    if not spec or not spec.loader:
        raise RuntimeError(f"Unable to load {rel_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return getattr(mod, fn_name)


def laravel_migrate_discover(workspace: str = ".") -> str:
    """Detect Laravel PHP sources and verified Laravel Go/Rust targets in workspace."""
    discover_workspace = _load_engine_fn("engine/project-discovery/discover.py", "discover_workspace")
    return json.dumps(discover_workspace(Path(workspace)), indent=2)


def laravel_migrate_audit(source: str, output: str | None = None) -> str:
    """Audit a Laravel PHP application read-only and optionally write .laravel-migrate/audit."""
    audit_laravel_app = _load_engine_fn("engine/source-analysis/audit_laravel.py", "audit_laravel_app")
    result = audit_laravel_app(Path(source), Path(output) if output else None)
    return json.dumps(result["summary"], indent=2)


def register(ctx: Any) -> None:
    """Register laravel-migrate deterministic tools into a Hermes runtime context."""
    tools = [
        (
            "laravel_migrate_discover",
            {
                "description": "Detect Laravel PHP sources and verified Laravel Go/Rust sibling targets.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": {"type": "string", "default": "."},
                    },
                },
            },
            laravel_migrate_discover,
        ),
        (
            "laravel_migrate_audit",
            {
                "description": "Run deterministic read-only Laravel PHP audit.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "source": {"type": "string"},
                        "output": {"type": "string"},
                    },
                    "required": ["source"],
                },
            },
            laravel_migrate_audit,
        ),
    ]
    for name, schema, handler in tools:
        if hasattr(ctx, "register_tool"):
            ctx.register_tool(name=name, schema=schema, handler=handler)
        elif hasattr(ctx, "add_tool"):
            ctx.add_tool(name, handler, schema)
