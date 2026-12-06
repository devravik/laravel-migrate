"""Security vulnerability verification via pluggable advisory providers (OSV.dev default)."""

from __future__ import annotations

from typing import Any

from discovery.http_client import HttpPostFn
from discovery.providers import query_registered_advisories


def verify_security_osv(
    registry: str,
    package: str,
    version: str | None,
    *,
    online: bool = False,
    http_post: HttpPostFn | None = None,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Query registered advisory providers (OSV.dev + any custom feeds); mark unverified when offline."""
    return query_registered_advisories(
        registry,
        package,
        version,
        online=online,
        http_post=http_post,
        timeout=timeout,
    )
