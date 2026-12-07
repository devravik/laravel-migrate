"""Pluggable provider registries for package ecosystems, VCS hosts, and security advisories."""

from __future__ import annotations

import os
import re
import urllib.parse
from typing import Any, Callable

from discovery.go_ecosystem import fetch_go_module_metadata, search_go_packages
from discovery.http_client import HttpGetFn, HttpPostFn, get_json, post_json
from discovery.rust_ecosystem import fetch_rust_crate_metadata, search_rust_crates

EcosystemSearchFn = Callable[[str, int, HttpGetFn | None], list[dict[str, Any]]]
EcosystemFetchFn = Callable[[str, HttpGetFn | None], dict[str, Any]]
VcsFetchFn = Callable[[str, HttpGetFn | None, float], dict[str, Any] | None]
AdvisoryQueryFn = Callable[[str, str, str, HttpPostFn | None, float], dict[str, Any]]

_ECOSYSTEM_PROVIDERS: dict[str, dict[str, Any]] = {}
_VCS_PROVIDERS: list[dict[str, Any]] = []
_ADVISORY_PROVIDERS: dict[str, AdvisoryQueryFn] = {}


def register_ecosystem_provider(
    ecosystem: str,
    *,
    search_fn: EcosystemSearchFn,
    fetch_fn: EcosystemFetchFn,
    osv_ecosystem: str | None = None,
) -> None:
    """Register a target language/package ecosystem adapter without editing core advisor code."""
    key = ecosystem.strip().lower()
    _ECOSYSTEM_PROVIDERS[key] = {
        "search_fn": search_fn,
        "fetch_fn": fetch_fn,
        "osv_ecosystem": osv_ecosystem or key,
    }


def list_registered_ecosystems() -> list[str]:
    """Return registered ecosystem names."""
    return sorted(_ECOSYSTEM_PROVIDERS.keys())


def search_ecosystem_candidates(
    ecosystem: str,
    query: str,
    *,
    limit: int = 3,
    http_get: HttpGetFn | None = None,
) -> list[dict[str, Any]]:
    """Dispatch capability search to the registered provider for `ecosystem`."""
    prov = _ECOSYSTEM_PROVIDERS.get(ecosystem.strip().lower())
    if not prov:
        return []
    return list(prov["search_fn"](query, limit, http_get))


def fetch_ecosystem_metadata(
    ecosystem: str,
    package: str,
    *,
    http_get: HttpGetFn | None = None,
) -> dict[str, Any]:
    """Dispatch candidate metadata lookup to the registered provider for `ecosystem`."""
    prov = _ECOSYSTEM_PROVIDERS.get(ecosystem.strip().lower())
    if not prov:
        return {"latest_version": None, "lookup_status": "unsupported_registry"}
    return dict(prov["fetch_fn"](package, http_get))


def register_vcs_provider(
    name: str,
    *,
    match_fn: Callable[[str], bool],
    fetch_fn: VcsFetchFn,
) -> None:
    """Register a VCS repository metadata provider (e.g. GitHub, GitLab, Codeberg)."""
    # Replace existing entry of same name so re-registration is idempotent
    _VCS_PROVIDERS[:] = [p for p in _VCS_PROVIDERS if p["name"] != name]
    _VCS_PROVIDERS.append({"name": name, "match_fn": match_fn, "fetch_fn": fetch_fn})


def fetch_vcs_metadata(
    repo_url_or_module: str | None,
    *,
    http_get: HttpGetFn | None = None,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Fetch repository maintenance metadata via the first matching registered VCS provider."""
    if not repo_url_or_module:
        return {"status": "no_vcs_repo", "repo": None}
    s = str(repo_url_or_module).strip()
    for prov in _VCS_PROVIDERS:
        if prov["match_fn"](s):
            res = prov["fetch_fn"](s, http_get, timeout)
            if res is not None:
                return res
    return {"status": "unverified", "repo": None, "repository_url": s if s.startswith("http") else None}


def _extract_gitlab_path(url_or_mod: str) -> str | None:
    m = re.match(r"^(?:https?://)?gitlab\.com/([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+?)(?:\.git|/-/|$)", url_or_mod)
    return m.group(1) if m else None


def _fetch_gitlab_repo(url_or_mod: str, http_get: HttpGetFn | None, timeout: float) -> dict[str, Any] | None:
    proj_path = _extract_gitlab_path(url_or_mod)
    if not proj_path:
        return None
    enc = urllib.parse.quote(proj_path, safe="")
    headers: dict[str, str] = {"Accept": "application/json"}
    token = os.environ.get("GITLAB_TOKEN")
    if token:
        headers["PRIVATE-TOKEN"] = token
    code, data = get_json(f"https://gitlab.com/api/v4/projects/{enc}", http_get=http_get, headers=headers, timeout=timeout)
    if code < 200 or code >= 300 or not isinstance(data, dict):
        return {"status": "unverified", "provider": "gitlab", "repo": proj_path, "repository_url": f"https://gitlab.com/{proj_path}"}
    rel_code, rel_data = get_json(
        f"https://gitlab.com/api/v4/projects/{enc}/releases?per_page=1",
        http_get=http_get,
        headers=headers,
        timeout=timeout,
    )
    rel = rel_data[0] if (200 <= rel_code < 300 and isinstance(rel_data, list) and rel_data) else {}
    return {
        "status": "verified_online",
        "provider": "gitlab",
        "repo": proj_path,
        "repository_url": data.get("web_url") or f"https://gitlab.com/{proj_path}",
        "stars": data.get("star_count"),
        "forks": data.get("forks_count"),
        "open_issues": data.get("open_issues_count"),
        "archived": bool(data.get("archived", False)),
        "disabled": False,
        "pushed_at": data.get("last_activity_at"),
        "license_spdx": ((data.get("license") or {}).get("key") or "").upper() or None,
        "latest_release_tag": rel.get("tag_name"),
        "latest_release_at": rel.get("released_at"),
    }


def register_advisory_provider(name: str, query_fn: AdvisoryQueryFn) -> None:
    """Register a vulnerability/advisory data source queried during security verification."""
    _ADVISORY_PROVIDERS[name] = query_fn


def _osv_query_provider(
    ecosystem: str,
    package: str,
    version: str,
    http_post: HttpPostFn | None,
    timeout: float,
) -> dict[str, Any]:
    pkg_clean = str(package or "").strip()
    ver_clean = str(version or "").strip()
    if not pkg_clean or not ver_clean:
        return {"status": "unverified", "source": "osv.dev", "advisories": []}
    eco_map = {"go": "Go", "rust": "crates.io", "php": "Packagist", "npm": "npm", "pypi": "PyPI"}
    eco_entry = _ECOSYSTEM_PROVIDERS.get(ecosystem.strip().lower())
    eco_label = (eco_entry or {}).get("osv_ecosystem") or eco_map.get(ecosystem.strip().lower()) or ecosystem
    payload = {"package": {"name": pkg_clean, "ecosystem": eco_label}, "version": ver_clean}
    code, data = post_json("https://api.osv.dev/v1/query", payload, http_post=http_post, timeout=timeout)
    if code < 200 or code >= 300 or not isinstance(data, dict):
        return {"status": "unverified", "source": "osv.dev", "advisories": []}
    vulns = data.get("vulns") or []
    advisories = [
        {
            "id": v.get("id"),
            "aliases": v.get("aliases") or [],
            "summary": str(v.get("summary") or "")[:160],
            "source": "osv.dev",
        }
        for v in vulns[:10]
        if isinstance(v, dict)
    ]
    return {
        "status": "vulnerabilities_detected" if advisories else "verified_no_known_advisories",
        "source": "osv.dev",
        "advisories": advisories,
    }


def query_registered_advisories(
    ecosystem: str,
    package: str,
    version: str | None,
    *,
    online: bool = False,
    http_post: HttpPostFn | None = None,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Query all registered advisory providers and aggregate security evidence."""
    if not online or not version or not _ADVISORY_PROVIDERS:
        return {
            "status": "unverified",
            "vulnerabilities_count": None,
            "advisories": [],
            "sources_checked": [],
            "note": "Offline or missing version; advisory providers not queried.",
        }

    all_advisories: list[dict[str, Any]] = []
    sources_checked: list[str] = []
    any_verified = False
    for prov_name, q_fn in _ADVISORY_PROVIDERS.items():
        res = q_fn(ecosystem, package, str(version), http_post, timeout)
        stat = res.get("status", "unverified")
        if stat != "unverified":
            any_verified = True
            sources_checked.append(prov_name)
        all_advisories.extend(res.get("advisories") or [])

    if not any_verified:
        return {
            "status": "unverified",
            "vulnerabilities_count": None,
            "advisories": [],
            "sources_checked": [],
            "note": "Advisory providers timed out or unavailable; security status unverified.",
        }

    if all_advisories:
        return {
            "status": "vulnerabilities_detected",
            "vulnerabilities_count": len(all_advisories),
            "advisories": all_advisories,
            "sources_checked": sources_checked,
            "note": f"{len(all_advisories)} known advisories found across {', '.join(sources_checked)}.",
        }
    return {
        "status": "verified_no_known_advisories",
        "vulnerabilities_count": 0,
        "advisories": [],
        "sources_checked": sources_checked,
        "note": f"No known advisories across {', '.join(sources_checked)} (absence of advisories does not guarantee security).",
    }


def _bootstrap_default_providers() -> None:
    register_ecosystem_provider(
        "go",
        search_fn=lambda q, limit, http_get: search_go_packages(q, limit=limit, http_get=http_get),
        fetch_fn=lambda pkg, http_get: fetch_go_module_metadata(pkg, http_get=http_get),
        osv_ecosystem="Go",
    )
    register_ecosystem_provider(
        "rust",
        search_fn=lambda q, limit, http_get: search_rust_crates(q, limit=limit, http_get=http_get),
        fetch_fn=lambda pkg, http_get: fetch_rust_crate_metadata(pkg, http_get=http_get),
        osv_ecosystem="crates.io",
    )
    from discovery.github import extract_github_slug, fetch_github_metadata

    register_vcs_provider(
        "github",
        match_fn=lambda s: extract_github_slug(s) is not None,
        fetch_fn=lambda s, http_get, timeout: fetch_github_metadata(s, http_get=http_get, timeout=timeout),
    )
    register_vcs_provider(
        "gitlab",
        match_fn=lambda s: _extract_gitlab_path(s) is not None,
        fetch_fn=_fetch_gitlab_repo,
    )
    register_advisory_provider("osv.dev", _osv_query_provider)


_bootstrap_default_providers()
