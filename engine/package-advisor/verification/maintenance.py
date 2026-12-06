"""Evaluate package release recency, archived status, yanked status, and repo activity."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def verify_maintenance(
    registry_meta: dict[str, Any],
    github_meta: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Classify package maintenance health purely from observed metadata."""
    ref_now = now or datetime.now(timezone.utc)
    if registry_meta.get("yanked"):
        return {
            "status": "yanked",
            "latest_release_at": registry_meta.get("published_at"),
            "github_pushed_at": github_meta.get("pushed_at"),
            "archived": bool(github_meta.get("archived", False)),
            "reason": "Latest release is marked yanked in registry.",
        }
    if github_meta.get("archived") or github_meta.get("disabled"):
        return {
            "status": "archived",
            "latest_release_at": registry_meta.get("published_at"),
            "github_pushed_at": github_meta.get("pushed_at"),
            "archived": True,
            "reason": "Upstream GitHub repository is archived or disabled.",
        }

    timestamps = [
        _parse_iso_dt(github_meta.get("latest_release_at")),
        _parse_iso_dt(github_meta.get("pushed_at")),
        _parse_iso_dt(registry_meta.get("published_at")),
    ]
    valid_dts = [dt for dt in timestamps if dt is not None]
    if not valid_dts:
        return {
            "status": "unverified",
            "latest_release_at": registry_meta.get("published_at"),
            "github_pushed_at": github_meta.get("pushed_at"),
            "archived": False,
            "reason": "No release or commit timestamp could be verified.",
        }

    most_recent = max(valid_dts)
    age_days = max(0, int((ref_now - most_recent).total_seconds() // 86400))
    if age_days <= 365:
        status = "active"
    elif age_days <= 730:
        status = "aging"
    else:
        status = "stale"

    return {
        "status": status,
        "days_since_activity": age_days,
        "latest_release_at": registry_meta.get("published_at") or github_meta.get("latest_release_at"),
        "github_pushed_at": github_meta.get("pushed_at"),
        "stars": github_meta.get("stars"),
        "open_issues": github_meta.get("open_issues"),
        "archived": False,
    }
