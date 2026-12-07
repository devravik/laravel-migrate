"""GitHub repository activity, release, and license verification."""

from __future__ import annotations

import os
import re
from typing import Any

from discovery.http_client import HttpGetFn, get_json


def extract_github_slug(url_or_module: str | None) -> str | None:
    """Parse `owner/repo` from a GitHub URL or Go module path."""
    if not url_or_module:
        return None
    s = str(url_or_module).strip()
    m = re.match(r"^(?:https?://)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git|/|$)", s)
    if not m:
        return None
    return f"{m.group(1)}/{m.group(2)}"


_GITHUB_CACHE: dict[str, dict[str, Any]] = {}


def fetch_github_metadata(
    repo_url_or_module: str | None,
    *,
    http_get: HttpGetFn | None = None,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Query GitHub API for repo activity, stars, archived state, license, and latest release."""
    slug = extract_github_slug(repo_url_or_module)
    if not slug:
        return {"status": "no_github_repo", "repo": None}
    if http_get is None and slug in _GITHUB_CACHE:
        return dict(_GITHUB_CACHE[slug])

    headers: dict[str, str] = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    code, data = get_json(f"https://api.github.com/repos/{slug}", http_get=http_get, headers=headers, timeout=timeout)
    if code < 200 or code >= 300 or not isinstance(data, dict):
        return {
            "status": "unverified",
            "repo": slug,
            "repository_url": f"https://github.com/{slug}",
        }

    rel_code, rel_data = get_json(
        f"https://api.github.com/repos/{slug}/releases/latest",
        http_get=http_get,
        headers=headers,
        timeout=timeout,
    )
    rel = rel_data if (200 <= rel_code < 300 and isinstance(rel_data, dict)) else {}
    lic = (data.get("license") or {}).get("spdx_id")
    if lic == "NOASSERTION":
        lic = None

    result = {
        "status": "verified_online",
        "repo": slug,
        "repository_url": data.get("html_url") or f"https://github.com/{slug}",
        "stars": data.get("stargazers_count"),
        "forks": data.get("forks_count"),
        "open_issues": data.get("open_issues_count"),
        "archived": bool(data.get("archived", False)),
        "disabled": bool(data.get("disabled", False)),
        "pushed_at": data.get("pushed_at"),
        "license_spdx": lic,
        "latest_release_tag": rel.get("tag_name"),
        "latest_release_at": rel.get("published_at"),
    }
    if http_get is None:
        _GITHUB_CACHE[slug] = dict(result)
    return result
