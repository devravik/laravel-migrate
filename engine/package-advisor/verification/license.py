"""License metadata verification via crates.io, GitHub, and ClearlyDefined API."""

from __future__ import annotations

import re
import urllib.parse
from typing import Any

from discovery.http_client import HttpGetFn, get_json

PERMISSIVE_SPDX = {
    "MIT",
    "MIT-0",
    "Apache-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "ISC",
    "0BSD",
    "CC0-1.0",
    "Unlicense",
    "Zlib",
    "BSL-1.0",
}
WEAK_COPYLEFT_SPDX = {
    "MPL-1.1",
    "MPL-2.0",
    "LGPL-2.0",
    "LGPL-2.0-only",
    "LGPL-2.0-or-later",
    "LGPL-2.1",
    "LGPL-2.1-only",
    "LGPL-2.1-or-later",
    "LGPL-3.0",
    "LGPL-3.0-only",
    "LGPL-3.0-or-later",
}

_STRICTNESS_RANK = {
    "permissive": 0,
    "weak_copyleft": 1,
    "custom_or_review": 2,
    "unknown": 2,
    "copyleft": 3,
}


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


def _classify_single_spdx_id(lic_id: str) -> str:
    """Classify a single base SPDX identifier (weak-copyleft checked before general GPL)."""
    cleaned = lic_id.strip()
    if not cleaned:
        return "unknown"
    upper = cleaned.upper()
    if cleaned in WEAK_COPYLEFT_SPDX or upper.startswith("LGPL"):
        return "weak_copyleft"
    if cleaned in PERMISSIVE_SPDX:
        return "permissive"
    if "AGPL" in upper or "GPL" in upper:
        return "copyleft"
    return "custom_or_review"


def _tokenize_spdx(expr: str) -> list[str]:
    """Tokenize an SPDX license expression preserving parentheses and boolean operators."""
    return re.findall(r"\(|\)|/|[^\s()/]+", expr)


def classify_spdx(license_str: str | None) -> str:
    """Categorize an SPDX license expression into permissive/weak_copyleft/copyleft/unknown."""
    if not license_str or not str(license_str).strip():
        return "unknown"
    tokens = _tokenize_spdx(str(license_str).strip())
    if not tokens:
        return "unknown"

    pos = 0

    def _peek() -> str | None:
        return tokens[pos] if pos < len(tokens) else None

    def _parse_or() -> str:
        vals = [_parse_and()]
        while (_peek() or "") in ("OR", "/"):
            pos_inc()
            vals.append(_parse_and())
        return min(vals, key=lambda c: _STRICTNESS_RANK.get(c, 2))

    def _parse_and() -> str:
        vals = [_parse_atom()]
        while (_peek() or "") == "AND":
            pos_inc()
            vals.append(_parse_atom())
        # Conjunction requires satisfying every branch, so strictest category wins.
        if "copyleft" in vals:
            return "copyleft"
        if "custom_or_review" in vals or "unknown" in vals:
            return "custom_or_review"
        if "weak_copyleft" in vals:
            return "weak_copyleft"
        return "permissive"

    def _parse_atom() -> str:
        tok = _peek()
        if tok is None:
            return "unknown"
        if tok == "(":
            pos_inc()
            inner = _parse_or()
            if _peek() == ")":
                pos_inc()
            return inner
        if tok in ("AND", "OR", "/", ")", "WITH"):
            pos_inc()
            return "unknown"
        pos_inc()
        base_cat = _classify_single_spdx_id(tok)
        if _peek() == "WITH":
            pos_inc()
            if _peek() not in (None, "(", ")", "AND", "OR", "/"):
                pos_inc()
        return base_cat

    def pos_inc() -> None:
        nonlocal pos
        pos += 1

    result = _parse_or()
    return result or "unknown"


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
    default_reg_src = "crates.io" if registry == "rust" else ("pkg.go.dev" if registry == "go" else registry)
    source = default_reg_src if lic else None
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
