"""Structured schemas and evaluation hierarchy constants for dynamic package advice."""

from __future__ import annotations

DECISION_HIERARCHY: tuple[str, ...] = (
    "existing_target_framework_capability",
    "maintained_ecosystem_library",
    "native_stdlib_implementation",
    "external_service_or_sidecar",
    "isolated_legacy_boundary",
    "defer_or_unsupported",
)
