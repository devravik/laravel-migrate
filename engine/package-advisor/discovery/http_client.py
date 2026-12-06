"""Fail-soft HTTP helpers shared by discovery and verification adapters."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable

DEFAULT_USER_AGENT = "laravel-migrate/0.1.0 (https://github.com/devravik/laravel-migrate)"
HttpGetFn = Callable[[str, dict[str, str] | None, float], tuple[int, str]]
HttpPostFn = Callable[[str, bytes, dict[str, str] | None, float], tuple[int, str]]


def default_http_get(url: str, headers: dict[str, str] | None = None, timeout: float = 4.0) -> tuple[int, str]:
    """Perform HTTP GET returning `(status_code, body)` or `(0, '')` on network error."""
    hdrs = {"User-Agent": DEFAULT_USER_AGENT, **(headers or {})}
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return int(exc.code), body
    except (OSError, urllib.error.URLError, ValueError):
        return 0, ""


def default_http_post(
    url: str,
    payload: bytes,
    headers: dict[str, str] | None = None,
    timeout: float = 4.0,
) -> tuple[int, str]:
    """Perform HTTP POST returning `(status_code, body)` or `(0, '')` on network error."""
    hdrs = {"User-Agent": DEFAULT_USER_AGENT, "Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=payload, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return int(exc.code), body
    except (OSError, urllib.error.URLError, ValueError):
        return 0, ""


def get_json(url: str, *, http_get: HttpGetFn | None = None, headers: dict[str, str] | None = None, timeout: float = 4.0) -> tuple[int, Any]:
    """GET JSON safely; returns `(status_code, parsed_json_or_none)`."""
    fn = http_get or default_http_get
    code, body = fn(url, {"Accept": "application/json", **(headers or {})}, timeout)
    if code < 200 or code >= 300 or not body:
        return code, None
    try:
        return code, json.loads(body)
    except json.JSONDecodeError:
        return code, None


def post_json(
    url: str,
    data: dict[str, Any],
    *,
    http_post: HttpPostFn | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 4.0,
) -> tuple[int, Any]:
    """POST JSON safely; returns `(status_code, parsed_json_or_none)`."""
    fn = http_post or default_http_post
    code, body = fn(url, json.dumps(data).encode("utf-8"), {"Accept": "application/json", **(headers or {})}, timeout)
    if code < 200 or code >= 300 or not body:
        return code, None
    try:
        return code, json.loads(body)
    except json.JSONDecodeError:
        return code, None
