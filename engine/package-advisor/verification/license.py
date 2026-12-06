"""License metadata verification via crates.io, GitHub, and ClearlyDefined API."""

from __future__ import annotations

import urllib.parse
from typing import Any

from discovery.http_client import HttpGetFn, get_json

PERMISSIVE_SPDX = {"MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "0BSD", "Unlicense", "Zlib", "BSL-1.0"}
WEAK_COPYLEFT_SPDX = {"MPL-2.0", "LGPL-2.1", "LGPL-3.0", "LGPL-2.1-only", "LGPL-3.0-only"}


def fetch_clearlydefined_license(
    registry: str,
    package: str,
    version: str | None,
    *,
    http_get: HttpGetFn | None = None,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Query ClearlyDefined REST API as license fallback when registry/GitHub omits SPDX."""
    if not version:
        return {"status": "unverified", "license": None, "source": "clearlydefined"}
    if registry == "rust":
        coord = f"crate/cratesio/-/{urllib.parse.quote(package, safe='')}/{urllib.parse.quote(version, safe='')}"
    elif registry == "go":
        parts = package.split("/")
        ns = "%2F".join(urllib.parse.quote(p, safe="") for p in parts[:-1]) or "-"
        name = urllib.parse.quote(parts[-1], safe="")
        coord = f"go/golang/{ns}/{name}/{urllib.parse.quote(version, safe='')}"
    else:
        return {"status": "unverified", "license": None, "source": "clearlydefined"}

    url = f"https://api.clearlydefined.io/definitions/{coord}"
    code, data = get_json(url, http_get=http_get, timeout=timeout)
    if 200 <= code < 300 and isinstance(data, dict):
        declared = (data.get("licensed") or {}).get("declared")
        if declared and declared != "NOASSERTION":
            return {"status": "verified_online", "license": str(declared), "source": "clearlydefined"}
    return {"status": "unverified", "license": None, "source": "clearlydefined"}


def classify_spdx(license_str: str | None) -> str:
    """Categorize an SPDX license expression into permissive/weak_copyleft/copyleft/unknown."""
    if not license_str:
        return "unknown"
    tokens = {tok.strip() for tok in license_str.replace("(", "").replace(")", "").replace("/", " OR ").split() if tok not in {"OR", "AND", "WITH"}}
    if tokens & PERMISSIVE_SPDX:
        return "permissive"
    if tokens & WEAK_COPYLEFT_SPDX:
        return "weak_copyleft"
    if any("GPL" in tok or "AGPL" in tok for tok in tokens):
        return "copyleft"
    return "custom_or_review"


def verify_license(
    registry: str,
    package: str,
    registry_meta: dict[str, Any],
    github_meta: dict[str, Any],
    *,
    query_clearlydefined: bool = False,
    http_get: HttpGetFn | None = None,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Resolve license evidence across registry metadata, GitHub, and ClearlyDefined."""
    lic = registry_meta.get("license")
    source = "crates.io" if lic else None
    if not lic and github_meta.get("license_spdx"):
        lic = github_meta["license_spdx"]
        source = "github"
    if not lic and query_clearlydefined:
        cd = fetch_clearlydefined_license(
            registry,
            package,
            registry_meta.get("latest_version"),
            http_get=http_get,
            timeout=timeout,
        )
        if cd.get("license"):
            lic = cd["license"]
            source = "clearlydefined"

    if not lic:
        return {
            "status": "unverified",
            "license": None,
            "category": "unknown",
            "source": None,
        }
    return {
        "status": "verified",
        "license": str(lic),
        "category": classify_spdx(str(lic)),
        "source": source,
    }
