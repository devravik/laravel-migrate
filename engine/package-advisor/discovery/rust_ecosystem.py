"""Rust ecosystem deterministic integrations: crates.io API and docs.rs."""

from __future__ import annotations

import os
import urllib.parse
from typing import Any

from discovery.http_client import HttpGetFn, default_http_get, get_json


def _crates_api_base() -> str:
    return os.environ.get("CRATES_IO_API_BASE", "https://crates.io/api/v1").rstrip("/")


def _docs_rs_base() -> str:
    return os.environ.get("DOCS_RS_BASE", "https://docs.rs").rstrip("/")


def search_rust_crates(
    query: str,
    *,
    limit: int = 3,
    http_get: HttpGetFn | None = None,
    timeout: float = 4.0,
) -> list[dict[str, Any]]:
    """Search crates.io for Rust crates matching a capability query."""
    if not query.strip():
        return []
    q = urllib.parse.quote_plus(query.strip())
    url = f"{_crates_api_base()}/crates?q={q}&per_page={max(1, limit)}&sort=recent-downloads"
    code, data = get_json(url, http_get=http_get, timeout=timeout)
    if code < 200 or code >= 300 or not isinstance(data, dict):
        return []

    out: list[dict[str, Any]] = []
    for crate in (data.get("crates") or [])[:limit]:
        if not isinstance(crate, dict) or not crate.get("name"):
            continue
        name = str(crate["name"])
        out.append(
            {
                "package": name,
                "registry": "rust",
                "purpose": str(crate.get("description") or "").strip(),
                "downloads": crate.get("downloads"),
                "recent_downloads": crate.get("recent_downloads"),
                "repository_url": crate.get("repository"),
                "docs_url": crate.get("documentation") or f"https://docs.rs/{name}",
                "discovery_source": "crates.io",
            }
        )
    return out


def fetch_rust_crate_metadata(
    crate_name: str,
    *,
    http_get: HttpGetFn | None = None,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Query crates.io and docs.rs for version, MSRV, license, yanked status, and docs."""
    api_base = _crates_api_base()
    docs_base = _docs_rs_base()
    url = f"{api_base}/crates/{crate_name}"
    code, data = get_json(url, http_get=http_get, timeout=timeout)
    if code < 200 or code >= 300 or not isinstance(data, dict):
        return {
            "package": crate_name,
            "registry": "rust",
            "latest_version": None,
            "published_at": None,
            "lookup_status": "offline_or_unavailable",
            "registry_url": url,
            "docs_verified": False,
        }

    crate = data.get("crate") or {}
    versions = data.get("versions") or []
    ver = crate.get("max_stable_version") or crate.get("newest_version")
    matched = next((v for v in versions if v.get("num") == ver), versions[0] if versions else {})
    if not isinstance(matched, dict):
        matched = {}

    # Check docs.rs status endpoint (or fallback URL check)
    docs_url = crate.get("documentation") or (f"{docs_base}/{crate_name}/{ver}" if ver else f"{docs_base}/{crate_name}")
    docs_verified = False
    if ver:
        status_code, status_json = get_json(
            f"{docs_base}/crate/{crate_name}/{ver}/status.json",
            http_get=http_get,
            timeout=timeout,
        )
        if 200 <= status_code < 300 and isinstance(status_json, dict):
            docs_verified = status_json.get("doc_status") is True
        else:
            fn = http_get or default_http_get
            d_code, _ = fn(f"{docs_base}/{crate_name}/{ver}/", {"Accept": "text/html"}, timeout)
            docs_verified = 200 <= d_code < 300

    dependency_count: int | None = None
    if ver:
        dep_code, dep_json = get_json(
            f"{api_base}/crates/{crate_name}/{ver}/dependencies",
            http_get=http_get,
            timeout=timeout,
        )
        if 200 <= dep_code < 300 and isinstance(dep_json, dict) and isinstance(dep_json.get("dependencies"), list):
            dependency_count = sum(
                1
                for dep in dep_json["dependencies"]
                if isinstance(dep, dict) and dep.get("kind") in (None, "normal")
            )

    return {
        "package": crate_name,
        "registry": "rust",
        "latest_version": ver,
        "published_at": matched.get("created_at") or crate.get("updated_at"),
        "license": matched.get("license") or crate.get("license"),
        "yanked": bool(matched.get("yanked", False)),
        "rust_version": matched.get("rust_version"),
        "required_toolchain": matched.get("rust_version"),
        "downloads": crate.get("downloads"),
        "recent_downloads": crate.get("recent_downloads"),
        "dependency_count": dependency_count,
        "repository_url": crate.get("repository"),
        "docs_url": docs_url,
        "docs_verified": docs_verified,
        "registry_url": url,
        "lookup_status": "verified_online",
    }
