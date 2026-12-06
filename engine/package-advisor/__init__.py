"""Dynamic, capability-driven package advisor with deterministic ecosystem verification."""

from __future__ import annotations

from recommendation import DECISION_HIERARCHY
from recommendation.advisor import (
    MANDATORY_CRITERIA,
    assess_packages,
    evaluate_single_package,
    lookup_latest_version,
)
from report.renderer import render_package_report_markdown

__all__ = [
    "DECISION_HIERARCHY",
    "MANDATORY_CRITERIA",
    "assess_packages",
    "evaluate_single_package",
    "lookup_latest_version",
    "render_package_report_markdown",
]
