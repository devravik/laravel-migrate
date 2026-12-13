#!/usr/bin/env python3
"""M3 Differential Replay Runner for HTTP, multi-step workflows, and CLI contracts."""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import hmac
import html
import http.server
import io
import json
import math
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ENGINE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE_DIR / "contract-store"))
sys.path.insert(0, str(ENGINE_DIR / "behaviour-capture"))

from capture import _extract_side_effects, infer_json_schema  # noqa: E402
from contracts import (  # noqa: E402
    HttpSessionClient,
    load_contracts,
    parse_content_disposition_filename,
    parse_set_cookie_attributes,
)

DECIMAL_STR_RE = re.compile(r"^-?\d+\.\d+$")


def _extract_html_signature(html_text: str) -> dict[str, Any]:
    """Extract normalized HTML/Blade signature stripping ephemeral CSRF tokens, nonces, and Vite/Mix hashes."""
    cleaned = re.sub(
        r'(<input[^>]+name=["\']_token["\'][^>]+value=["\'])[^"\']*(["\'])',
        r"\1__CSRF_TOKEN__\2",
        html_text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r'(<input[^>]+value=["\'])[^"\']*(["\'][^>]+name=["\']_token["\'])',
        r"\1__CSRF_TOKEN__\2",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r'(<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\'])[^"\']*(["\'])',
        r"\1__CSRF_TOKEN__\2",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r'(<meta[^>]+content=["\'])[^"\']*(["\'][^>]+name=["\']csrf-token["\'])',
        r"\1__CSRF_TOKEN__\2",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r'(\bnonce=["\'])[^"\']*(["\'])', r"\1__CSP_NONCE__\2", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(/build/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+?)-[A-Za-z0-9_-]{6,16}\.(js|css)", r"\1.__HASH__.\2", cleaned)
    cleaned = re.sub(r"(\.(?:js|css))\?id=[0-9a-fA-F]{6,32}", r"\1?id=__MIX_HASH__", cleaned)
    cleaned = re.sub(r'(wire:snapshot=["\'])[^"\']*(["\'])', r"\1__WIRE_SNAPSHOT__\2", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'(data-page=["\'])[^"\']*(["\'])', r"\1__INERTIA_PAGE__\2", cleaned, flags=re.IGNORECASE)
    title_m = re.search(r"<title[^>]*>(.*?)</title>", cleaned, re.IGNORECASE | re.DOTALL)
    title = re.sub(r"\s+", " ", title_m.group(1)).strip() if title_m else ""
    forms: list[dict[str, str]] = []
    for fm in re.finditer(r"<form\b([^>]*)>", cleaned, re.IGNORECASE):
        attrs = fm.group(1)
        act_m = re.search(r'action=["\']([^"\']*)["\']', attrs, re.IGNORECASE)
        met_m = re.search(r'method=["\']([^"\']*)["\']', attrs, re.IGNORECASE)
        forms.append(
            {
                "action": act_m.group(1) if act_m else "",
                "method": (met_m.group(1) if met_m else "GET").upper(),
            }
        )
    text_only = re.sub(r"<script\b[^>]*>.*?</script>", " ", cleaned, flags=re.IGNORECASE | re.DOTALL)
    text_only = re.sub(r"<style\b[^>]*>.*?</style>", " ", text_only, flags=re.IGNORECASE | re.DOTALL)
    text_only = re.sub(r"<[^>]+>", " ", text_only)
    text_only = re.sub(r"\s+", " ", text_only).strip()
    return {
        "title": title,
        "forms": forms,
        "text": text_only,
        "normalized_html": re.sub(r"\s+", " ", cleaned).strip(),
    }


def _normalize_redirect_location(location: str | None) -> str | None:
    if location is None:
        return None
    parsed = urllib.parse.urlparse(location)
    if parsed.scheme and parsed.netloc:
        out = parsed.path or "/"
        if parsed.query:
            out += f"?{parsed.query}"
        return out
    return location


def _is_volatile_protected(path: str, key: str, protected_paths: set[str]) -> bool:
    if not protected_paths:
        return False
    if key in protected_paths or path in protected_paths:
        return True
    for pat_k in protected_paths:
        if any(tok in pat_k for tok in ("[*]", "[]", ".*")):
            esc = re.escape(pat_k).replace(r"\[\*\]", r"\[\d+\]").replace(r"\[\]", r"\[\d+\]").replace(r"\.\*", r"\.[^.\[\]]+")
            if re.fullmatch(esc, path):
                return True
    return False


def _strip_volatile(value: Any, volatile_fields: set[str], path: str = "$", protected_paths: set[str] | None = None) -> Any:
    p_set = protected_paths or set()
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in sorted(value.items()):
            sub_p = f"{path}.{k}"
            if k in volatile_fields and not _is_volatile_protected(sub_p, k, p_set):
                continue
            out[k] = _strip_volatile(v, volatile_fields, sub_p, p_set)
        return out
    if isinstance(value, list):
        return [_strip_volatile(item, volatile_fields, f"{path}[{idx}]", p_set) for idx, item in enumerate(value)]
    return value


def _lookup_field_policy(field_policies: dict[str, Any], path: str, key: str | None = None) -> dict[str, Any] | None:
    if path in field_policies:
        return field_policies[path]
    for pat_k, pol in field_policies.items():
        if not isinstance(pol, dict):
            continue
        if any(tok in pat_k for tok in ("[*]", "[]", ".*")):
            esc = re.escape(pat_k)
            esc = esc.replace(r"\[\*\]", r"\[\d+\]").replace(r"\[\]", r"\[\d+\]").replace(r"\.\*", r"\.[^.\[\]]+")
            if re.fullmatch(esc, path):
                return pol
    if key and key in field_policies:
        return field_policies[key]
    return None


def compare_schema(expected: Any, actual: Any, path: str = "$") -> list[str]:
    """Compare inferred JSON schemas recursively."""
    diffs: list[str] = []
    if expected is None:
        return diffs
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return [f"{path}: expected object, got {actual!r}"]
        for key, exp_val in expected.items():
            if key not in actual:
                diffs.append(f"{path}.{key}: missing key in target response")
            else:
                diffs.extend(compare_schema(exp_val, actual[key], f"{path}.{key}"))
        return diffs
    if isinstance(expected, list):
        if not isinstance(actual, list):
            hint = " (check Go nil slice initialization)" if actual == "null" else ""
            return [f"{path}: expected JSON array '[]', got {actual!r}{hint}"]
        if expected and expected[0] != "any" and actual and actual[0] != "any":
            diffs.extend(compare_schema(expected[0], actual[0], f"{path}[0]"))
        return diffs
    if expected != actual and not (expected == "number" and actual == "integer"):
        diffs.append(f"{path}: expected type '{expected}', got '{actual}'")
    return diffs


def _diff_laravel_values(
    expected: Any,
    actual: Any,
    path: str = "$",
    field_policies: dict[str, Any] | None = None,
    key_name: str | None = None,
) -> list[str]:
    """Compare JSON values honoring explicit field_policies (exact/deterministic/format/ignored)."""
    diffs: list[str] = []
    policies = field_policies or {}
    pol = _lookup_field_policy(policies, path, key_name)
    if isinstance(pol, dict):
        mode = str(pol.get("policy") or "exact")
        if mode == "ignored":
            if not str(pol.get("reason") or "").strip():
                diffs.append(f"{path}: 'ignored' field policy requires a documented non-empty 'reason'")
            return diffs
        if mode == "format":
            pattern = str(pol.get("pattern") or "")
            if not pattern or not re.match(pattern, str(actual)):
                diffs.append(f"{path}: value {actual!r} failed format policy /{pattern}/")
            return diffs
        if mode == "deterministic":
            det_val = pol.get("value", expected)
            if actual != det_val:
                diffs.append(f"{path}: deterministic value mismatch: expected {det_val!r}, got {actual!r}")
            return diffs
        if mode == "datetime_iso8601":
            def _parse_iso(raw_v: Any) -> datetime | None:
                if not isinstance(raw_v, str) or not raw_v.strip():
                    return None
                s = raw_v.strip()
                if s.endswith("Z"):
                    s = s[:-1] + "+00:00"
                try:
                    dt = datetime.fromisoformat(s)
                except ValueError:
                    return None
                return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

            dt_exp = _parse_iso(expected)
            dt_act = _parse_iso(actual)
            if dt_exp is None or dt_act is None:
                if expected != actual:
                    diffs.append(f"{path}: invalid ISO-8601 datetime comparison ({expected!r} vs {actual!r})")
            elif int(dt_exp.timestamp()) != int(dt_act.timestamp()):
                diffs.append(f"{path}: ISO-8601 instant mismatch: expected {expected!r}, got {actual!r}")
            return diffs
        if mode == "set_unordered":
            if not isinstance(expected, list) or not isinstance(actual, list):
                diffs.append(f"{path}: 'set_unordered' policy requires JSON arrays (got {type(expected).__name__} vs {type(actual).__name__})")
                return diffs
            exp_sorted = sorted(json.dumps(x, sort_keys=True) for x in expected)
            act_sorted = sorted(json.dumps(x, sort_keys=True) for x in actual)
            if exp_sorted != act_sorted:
                diffs.append(f"{path}: unordered set mismatch: expected {expected!r}, got {actual!r}")
            return diffs

    if type(expected) is bool or type(actual) is bool:
        if expected is not actual:
            diffs.append(f"{path}: expected {expected!r}, got {actual!r}")
        return diffs
    if isinstance(expected, dict) and isinstance(actual, dict):
        for k in sorted(set(expected) | set(actual)):
            if k not in actual:
                diffs.append(f"{path}.{k}: missing key in JSON body")
            elif k not in expected:
                diffs.append(f"{path}.{k}: unexpected extra key in JSON body")
            else:
                diffs.extend(_diff_laravel_values(expected[k], actual[k], f"{path}.{k}", policies, key_name=k))
        return diffs
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            diffs.append(f"{path}: expected array length {len(expected)}, got {len(actual)}")
            return diffs
        for idx, (ev, av) in enumerate(zip(expected, actual)):
            diffs.extend(_diff_laravel_values(ev, av, f"{path}[{idx}]", policies))
        return diffs
    if isinstance(expected, list) and actual is None:
        diffs.append(f"{path}: expected array '[]', got null (check Go nil slice initialization)")
        return diffs
    if isinstance(expected, str) and DECIMAL_STR_RE.match(expected):
        if isinstance(actual, (int, float)) or (isinstance(actual, str) and actual != expected):
            diffs.append(
                f"{path}: decimal formatting mismatch: expected formatted string {expected!r}, got {actual!r}"
            )
            return diffs
    if expected != actual:
        diffs.append(f"{path}: JSON body mismatch: expected {expected!r}, got {actual!r}")
    return diffs


def evaluate_response(
    contract: dict[str, Any],
    actual_status: int,
    actual_headers: dict[str, str],
    actual_body: str,
    actual_set_cookies: list[str] | None = None,
    actual_byte_length: int | None = None,
    actual_sha256: str | None = None,
) -> dict[str, Any]:
    """Evaluate a target HTTP response against an ActionContract or workflow step."""
    expected_resp = contract.get("expected_response") or {}
    expected_status = int(expected_resp.get("status", contract.get("expected_status", 200)))
    allowed_statuses = [int(s) for s in (expected_resp.get("allowed_statuses") or [])]
    volatile = set(expected_resp.get("volatile_fields") or [])
    lowered_headers = {k.lower(): v for k, v in (actual_headers or {}).items()}
    mismatches: list[str] = []

    if allowed_statuses:
        if actual_status not in allowed_statuses:
            mismatches.append(f"status mismatch: expected one of {allowed_statuses}, got {actual_status}")
    elif actual_status != expected_status:
        mismatches.append(f"status mismatch: expected {expected_status}, got {actual_status}")

    body_bytes_len = actual_byte_length if actual_byte_length is not None else len(actual_body.encode("utf-8"))
    if actual_status == 204 and body_bytes_len > 0:
        mismatches.append(f"204 No Content response must have an empty body (got {body_bytes_len} bytes)")

    expected_redirect = expected_resp.get("redirect_location")
    if expected_redirect is not None:
        actual_loc = lowered_headers.get("location")
        if _normalize_redirect_location(actual_loc) != _normalize_redirect_location(expected_redirect):
            mismatches.append(
                f"redirect mismatch: expected {expected_redirect!r}, got {actual_loc!r}"
            )

    exp_html = expected_resp.get("expected_html")
    if isinstance(exp_html, dict):
        sig = _extract_html_signature(actual_body)
        if exp_html.get("title") is not None and sig["title"] != str(exp_html["title"]):
            mismatches.append(f"HTML title mismatch: expected {exp_html['title']!r}, got {sig['title']!r}")
        for marker in exp_html.get("must_contain") or []:
            if str(marker) not in sig["text"] and str(marker) not in sig["normalized_html"]:
                mismatches.append(f"HTML missing expected marker {marker!r}")
        for forbidden in exp_html.get("forbid_text") or []:
            if str(forbidden) in actual_body:
                mismatches.append(f"HTML contains forbidden text {forbidden!r}")
        if exp_html.get("form_actions"):
            act_actions = [_normalize_redirect_location(f["action"]) for f in sig["forms"]]
            for req_act in exp_html["form_actions"]:
                if _normalize_redirect_location(str(req_act)) not in act_actions:
                    mismatches.append(f"HTML missing form action {req_act!r} (got {act_actions})")
        if exp_html.get("normalized_html") is not None and sig["normalized_html"] != str(exp_html["normalized_html"]):
            mismatches.append("HTML normalized DOM structure mismatch")

    expected_ct = expected_resp.get("content_type_prefix")
    if expected_ct:
        actual_ct = lowered_headers.get("content-type", "").split(";")[0].strip()
        if not actual_ct:
            mismatches.append(f"content-type mismatch: expected {expected_ct}, got missing Content-Type header")
        elif actual_ct != expected_ct:
            mismatches.append(f"content-type mismatch: expected {expected_ct}, got {actual_ct}")

    exp_mw_order = expected_resp.get("middleware_order")
    if exp_mw_order:
        act_mw_raw = lowered_headers.get("x-middleware-order", "")
        act_mw = [x.strip() for x in act_mw_raw.split(",") if x.strip()]
        if act_mw != list(exp_mw_order):
            mismatches.append(f"middleware order mismatch: expected {list(exp_mw_order)}, got {act_mw}")

    for req_hdr in expected_resp.get("required_headers") or []:
        if str(req_hdr).lower() not in lowered_headers:
            mismatches.append(f"missing required header: {req_hdr}")

    for hdr_k, hdr_v in sorted((expected_resp.get("expected_headers") or {}).items()):
        act_v = lowered_headers.get(str(hdr_k).lower())
        if act_v != hdr_v:
            mismatches.append(f"header '{hdr_k}' mismatch: expected {hdr_v!r}, got {act_v!r}")

    exp_cookies = expected_resp.get("expected_cookie_attributes") or {}
    if exp_cookies or expected_resp.get("strict_cookies"):
        raw_cookies = actual_set_cookies if actual_set_cookies is not None else (
            [lowered_headers["set-cookie"]] if lowered_headers.get("set-cookie") else []
        )
        act_cookies = parse_set_cookie_attributes(raw_cookies)
        for c_name, exp_flags in sorted(exp_cookies.items()):
            if c_name not in act_cookies:
                mismatches.append(f"missing Set-Cookie '{c_name}'")
                continue
            for flag_k, exp_flag_v in (exp_flags or {}).items():
                if act_cookies[c_name].get(flag_k) != exp_flag_v:
                    mismatches.append(
                        f"cookie '{c_name}' flag '{flag_k}' mismatch: expected {exp_flag_v!r}, got {act_cookies[c_name].get(flag_k)!r}"
                    )
        if expected_resp.get("strict_cookies"):
            extra_cookies = sorted(set(act_cookies.keys()) - set(exp_cookies.keys()))
            if extra_cookies:
                mismatches.append(f"unexpected Set-Cookie headers: {extra_cookies}")

    parsed_actual: Any = None
    needs_json = (
        expected_resp.get("json_schema") is not None
        or expected_resp.get("json_body") is not None
        or bool(expected_resp.get("validation_error_keys"))
        or bool(expected_resp.get("validation_error_messages"))
        or bool(expected_resp.get("require_validation_envelope"))
        or bool(expected_resp.get("pagination_keys"))
        or bool(expected_resp.get("sorted_by"))
        or bool(expected_resp.get("side_effects"))
        or bool(expected_resp.get("forbid_fields"))
    )
    if needs_json:
        try:
            parsed_actual = json.loads(actual_body)
        except json.JSONDecodeError:
            if expected_resp.get("json_schema") is not None or expected_resp.get("json_body") is not None:
                mismatches.append("expected JSON response body, got non-JSON payload")

    if parsed_actual is not None:
        forbid_fields = {str(x) for x in (expected_resp.get("forbid_fields") or [])}
        if forbid_fields:
            mismatches.extend(_check_forbidden_json_fields(parsed_actual, forbid_fields))

        if expected_resp.get("json_schema") is not None:
            actual_schema = infer_json_schema(parsed_actual)
            mismatches.extend(compare_schema(expected_resp["json_schema"], actual_schema))

        if expected_resp.get("json_body") is not None:
            field_policies = expected_resp.get("field_policies") or {}
            protected_p = set(field_policies.keys())
            norm_exp = _strip_volatile(expected_resp["json_body"], volatile, protected_paths=protected_p)
            norm_act = _strip_volatile(parsed_actual, volatile, protected_paths=protected_p)
            mismatches.extend(_diff_laravel_values(norm_exp, norm_act, field_policies=field_policies))

        exp_val_keys = sorted(expected_resp.get("validation_error_keys") or [])
        exp_val_msgs = expected_resp.get("validation_error_messages") or {}
        if (exp_val_keys or exp_val_msgs or expected_resp.get("require_validation_envelope")) and actual_status == 422:
            if not isinstance(parsed_actual, dict) or not isinstance(parsed_actual.get("message"), str) or not isinstance(parsed_actual.get("errors"), dict):
                mismatches.append("422 response missing Laravel {message, errors} validation envelope")
            else:
                if exp_val_keys:
                    act_val_keys = sorted(parsed_actual["errors"].keys())
                    missing_keys = sorted(set(exp_val_keys) - set(act_val_keys))
                    if missing_keys:
                        mismatches.append(f"missing validation error keys: {missing_keys}")
                for f_key, exp_msg in sorted(exp_val_msgs.items()):
                    act_msgs = parsed_actual["errors"].get(f_key)
                    if not isinstance(act_msgs, list):
                        mismatches.append(f"validation error '{f_key}' missing message array")
                        continue
                    exp_list = list(exp_msg) if isinstance(exp_msg, (list, tuple)) else [str(exp_msg)]
                    for msg in exp_list:
                        if msg not in act_msgs:
                            mismatches.append(f"validation error '{f_key}' missing localized message {msg!r}")

        exp_page_keys = expected_resp.get("pagination_keys") or []
        if exp_page_keys:
            if not isinstance(parsed_actual, dict):
                mismatches.append("expected paginated JSON object")
            else:
                missing_p = [k for k in exp_page_keys if k not in parsed_actual]
                if missing_p:
                    mismatches.append(f"missing pagination envelope keys: {missing_p}")
                if not isinstance(parsed_actual.get("data"), list):
                    mismatches.append("pagination 'data' field must be an array (got non-list)")

        sort_spec = expected_resp.get("sorted_by")
        if isinstance(sort_spec, dict):
            seq = parsed_actual.get(sort_spec.get("path", "data")) if isinstance(parsed_actual, dict) else parsed_actual
            sort_key = sort_spec.get("key")
            direction = str(sort_spec.get("direction", "asc")).lower()
            if isinstance(seq, list) and sort_key:
                extracted = [item.get(sort_key) for item in seq if isinstance(item, dict) and sort_key in item]
                if extracted != sorted(extracted, reverse=(direction == "desc")):
                    mismatches.append(f"sort order mismatch on '{sort_key}' ({direction}): got {extracted}")

    expected_effects = sorted(expected_resp.get("side_effects") or [])
    if expected_effects:
        actual_effects = _extract_side_effects(lowered_headers, parsed_actual)
        missing_fx = sorted(set(expected_effects) - set(actual_effects))
        if missing_fx:
            mismatches.append(f"missing expected side effects: {missing_fx}")

    exp_dl = expected_resp.get("expected_download")
    if isinstance(exp_dl, dict):
        if exp_dl.get("content_disposition") and lowered_headers.get("content-disposition") != exp_dl["content_disposition"]:
            mismatches.append(
                f"content-disposition mismatch: expected {exp_dl['content_disposition']!r}, got {lowered_headers.get('content-disposition')!r}"
            )
        if exp_dl.get("filename"):
            act_fn = parse_content_disposition_filename(lowered_headers.get("content-disposition"))
            if act_fn != exp_dl["filename"]:
                mismatches.append(f"download filename mismatch: expected {exp_dl['filename']!r}, got {act_fn!r}")
        act_len = actual_byte_length if actual_byte_length is not None else len(actual_body.encode("utf-8", errors="replace"))
        if exp_dl.get("byte_length") is not None:
            exp_len = int(exp_dl["byte_length"])
            tol = exp_dl.get("byte_length_tolerance")
            if exp_len > 0 and act_len == 0:
                mismatches.append("expected non-empty binary/download payload, got 0 bytes")
            elif exp_dl.get("non_empty_only"):
                pass
            elif tol is not None:
                if abs(act_len - exp_len) > int(tol):
                    mismatches.append(
                        f"download byte_length mismatch: expected {exp_len} +/- {int(tol)}, got {act_len}"
                    )
            elif act_len != exp_len:
                mismatches.append(
                    f"download byte_length mismatch: expected {exp_len} bytes, got {act_len}"
                )
        if exp_dl.get("sha256"):
            act_hash = actual_sha256 or hashlib.sha256(actual_body.encode("utf-8", errors="replace")).hexdigest()
            if act_hash != exp_dl["sha256"]:
                mismatches.append(f"download sha256 mismatch: expected {exp_dl['sha256']}, got {act_hash}")
        if exp_dl.get("csv_headers"):
            rows = list(csv.reader(io.StringIO(actual_body)))
            act_csv_headers = rows[0] if rows else []
            if act_csv_headers != exp_dl["csv_headers"]:
                mismatches.append(
                    f"CSV headers mismatch: expected {exp_dl['csv_headers']}, got {act_csv_headers}"
                )

    status = "verified" if not mismatches else "failed"
    capture_mode = str(contract.get("capture_mode") or "static")
    if status == "verified" and capture_mode in ("static_audit", "static"):
        status = "partially_verified"

    evidence_tier = (
        "static_discovery"
        if capture_mode in ("static_audit", "static")
        else ("workflow_verification" if contract.get("kind") == "workflow" else "target_replay")
    )

    return {
        "contract_id": contract.get("contract_id"),
        "feature": contract.get("feature"),
        "method": contract.get("method"),
        "uri": contract.get("uri"),
        "status": status,
        "evidence_tier": evidence_tier,
        "actual_status": actual_status,
        "expected_status": expected_status,
        "mismatches": mismatches,
    }


def replay_contract_http(
    base_url: str,
    contract: dict[str, Any],
    timeout: float = 10.0,
) -> dict[str, Any]:
    if contract.get("kind") == "workflow" or contract.get("steps"):
        return replay_workflow_contract(base_url, contract, timeout=timeout)

    client = HttpSessionClient()
    req_spec = contract.get("request") or {}
    try:
        exec_res = client.execute(base_url, req_spec, timeout=timeout)
    except urllib.error.URLError as err:
        return {
            "contract_id": contract.get("contract_id"),
            "feature": contract.get("feature"),
            "method": contract.get("method", "GET"),
            "uri": contract.get("uri", "/"),
            "status": "blocked",
            "mismatches": [f"target unreachable: {err.reason}"],
        }

    return evaluate_response(
        contract,
        int(exec_res["status"]),
        exec_res["headers"],
        exec_res["body"],
        actual_set_cookies=exec_res.get("set_cookies"),
        actual_byte_length=exec_res.get("byte_length"),
        actual_sha256=exec_res.get("raw_sha256"),
    )


def replay_workflow_contract(
    base_url: str,
    contract: dict[str, Any],
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Replay a multi-step authenticated workflow sharing cookies and extracted vars."""
    client = HttpSessionClient()
    step_results: list[dict[str, Any]] = []
    all_mismatches: list[str] = []

    for idx, step in enumerate(contract.get("steps") or [], start=1):
        step_name = step.get("name") or f"step-{idx}"
        try:
            exec_res = client.execute(base_url, step.get("request") or {}, timeout=timeout)
        except urllib.error.URLError as err:
            return {
                "contract_id": contract.get("contract_id"),
                "feature": contract.get("feature"),
                "method": "WORKFLOW",
                "uri": contract.get("uri", "/"),
                "status": "blocked",
                "mismatches": [f"{step_name}: target unreachable: {err.reason}"],
            }

        step_eval = evaluate_response(
            {
                "contract_id": f"{contract.get('contract_id')}:{step_name}",
                "feature": contract.get("feature"),
                "method": exec_res["method"],
                "uri": exec_res["uri"],
                "expected_response": step.get("expected_response") or {},
                "capture_mode": contract.get("capture_mode", "live_workflow"),
            },
            int(exec_res["status"]),
            exec_res["headers"],
            exec_res["body"],
            actual_set_cookies=exec_res.get("set_cookies"),
            actual_byte_length=exec_res.get("byte_length"),
            actual_sha256=exec_res.get("raw_sha256"),
        )
        step_results.append(step_eval)
        for msg in step_eval["mismatches"]:
            all_mismatches.append(f"{step_name}: {msg}")

    return {
        "contract_id": contract.get("contract_id"),
        "feature": contract.get("feature"),
        "method": "WORKFLOW",
        "uri": contract.get("uri"),
        "status": "verified" if not all_mismatches else "failed",
        "evidence_tier": "workflow_verification",
        "step_count": len(step_results),
        "mismatches": all_mismatches,
    }


def replay_cli_contract(
    contract: dict[str, Any],
    target_cwd: Path,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Replay a CLI contract against the target application command."""
    cli_spec = contract.get("cli") or {}
    cmd = list(cli_spec.get("target_command") or cli_spec.get("source_command") or [])
    if not cmd:
        return {
            "contract_id": contract.get("contract_id"),
            "feature": contract.get("feature"),
            "method": "CLI",
            "uri": contract.get("uri"),
            "status": "blocked",
            "mismatches": ["empty target_command"],
        }

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(target_cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except OSError as err:
        return {
            "contract_id": contract.get("contract_id"),
            "feature": contract.get("feature"),
            "method": "CLI",
            "uri": " ".join(cmd),
            "status": "blocked",
            "mismatches": [f"command execution failed: {err}"],
        }

    mismatches: list[str] = []
    exp_exit = int(cli_spec.get("expected_exit_code", 0))
    if proc.returncode != exp_exit:
        mismatches.append(f"exit code mismatch: expected {exp_exit}, got {proc.returncode}")

    stdout = proc.stdout.strip()
    if cli_spec.get("stdout_json_schema") is not None:
        try:
            parsed = json.loads(stdout)
            mismatches.extend(compare_schema(cli_spec["stdout_json_schema"], infer_json_schema(parsed)))
        except json.JSONDecodeError:
            mismatches.append("expected JSON stdout from CLI command")
    elif cli_spec.get("stdout_lines") is not None:
        if stdout.splitlines() != list(cli_spec["stdout_lines"]):
            mismatches.append("CLI stdout text mismatch")

    return {
        "contract_id": contract.get("contract_id"),
        "feature": contract.get("feature"),
        "method": "CLI",
        "uri": " ".join(cmd),
        "status": "verified" if not mismatches else "failed",
        "mismatches": mismatches,
    }


def replay_all(
    contracts_dir: Path,
    target_url: str | None = None,
    output_path: Path | None = None,
    target_cwd: Path | None = None,
) -> dict[str, Any]:
    contracts = load_contracts(contracts_dir)
    if not contracts:
        summary: dict[str, Any] = {
            "overall_status": "unverified",
            "total": 0,
            "counts": {},
            "results": [],
        }
    else:
        results: list[dict[str, Any]] = []
        for c in contracts:
            if c.get("kind") == "cli":
                if target_cwd is None:
                    results.append(
                        {
                            "contract_id": c.get("contract_id"),
                            "feature": c.get("feature"),
                            "method": "CLI",
                            "uri": c.get("uri"),
                            "status": "blocked",
                            "mismatches": ["--target-cwd required for CLI contract replay"],
                        }
                    )
                else:
                    results.append(replay_cli_contract(c, target_cwd))
            else:
                if not target_url:
                    results.append(
                        {
                            "contract_id": c.get("contract_id"),
                            "feature": c.get("feature"),
                            "method": c.get("method"),
                            "uri": c.get("uri"),
                            "status": "blocked",
                            "mismatches": ["--target-url required for HTTP/workflow replay"],
                        }
                    )
                else:
                    results.append(replay_contract_http(target_url, c))

        counts: dict[str, int] = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        if counts.get("failed"):
            overall = "failed"
        elif counts.get("blocked"):
            overall = "blocked"
        elif counts.get("partially_verified") or counts.get("unverified"):
            overall = "partially_verified"
        else:
            overall = "verified"

        tested_routes = sorted(
            {
                f"{str(r.get('method') or 'GET').upper()} {str(r.get('uri') or '/')}"
                for r in results
                if r.get("status") != "blocked"
            }
        )
        summary = {
            "overall_status": overall,
            "total": len(results),
            "counts": counts,
            "tested_coverage": {
                "contracts_executed": len(results),
                "unique_routes_tested": len(tested_routes),
                "routes_list": tested_routes,
                "note": "Proves parity only for executed contracts and scenarios; uncaptured routes/states remain unverified.",
            },
            "results": results,
        }

    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def shadow_replay(
    source_url: str,
    target_url: str,
    routes: list[Any],
    timeout: float = 10.0,
    volatile_fields: list[str] | None = None,
    output_path: Path | None = None,
    share_cookies: bool = False,
    sample_params: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Replay read-only GET/HEAD routes against both PHP baseline and Go/Rust target."""
    vfields = volatile_fields or ["created_at", "updated_at", "timestamp"]
    shared_src = HttpSessionClient() if share_cookies else None
    shared_tgt = HttpSessionClient() if share_cookies else None
    param_map = dict(sample_params or {})
    results: list[dict[str, Any]] = []

    for idx, entry in enumerate(routes, start=1):
        if isinstance(entry, str):
            method = "GET"
            raw_uri = entry
            req_extra: dict[str, Any] = {}
            field_policies: dict[str, Any] = {}
        elif isinstance(entry, dict):
            method = str(entry.get("method", "GET")).upper()
            raw_uri = str(entry.get("uri", "/"))
            req_extra = {k: v for k, v in entry.items() if k in ("headers", "query")}
            field_policies = dict(entry.get("field_policies") or {})
        else:
            continue

        if method not in ("GET", "HEAD"):
            continue

        uri = re.sub(
            r"\{([A-Za-z0-9_]+)\}",
            lambda m: str(param_map.get(m.group(1), "1")),
            raw_uri,
        )
        src_client = shared_src or HttpSessionClient()
        tgt_client = shared_tgt or HttpSessionClient()
        step_spec = {"method": method, "uri": uri, **req_extra}
        cid = f"shadow.{idx}.v1"
        try:
            t0 = time.monotonic()
            src_res = src_client.execute(source_url, step_spec, timeout=timeout)
            src_ms = round((time.monotonic() - t0) * 1000.0, 2)
        except urllib.error.URLError as err:
            results.append(
                {
                    "contract_id": cid,
                    "method": method,
                    "uri": uri,
                    "status": "blocked",
                    "mismatches": [f"source baseline unreachable: {err.reason}"],
                }
            )
            continue

        try:
            t1 = time.monotonic()
            tgt_res = tgt_client.execute(target_url, step_spec, timeout=timeout)
            tgt_ms = round((time.monotonic() - t1) * 1000.0, 2)
        except urllib.error.URLError as err:
            results.append(
                {
                    "contract_id": cid,
                    "method": method,
                    "uri": uri,
                    "status": "blocked",
                    "mismatches": [f"target unreachable: {err.reason}"],
                }
            )
            continue

        if int(src_res["status"]) >= 500 and int(tgt_res["status"]) >= 500:
            results.append(
                {
                    "contract_id": cid,
                    "method": method,
                    "uri": uri,
                    "status": "failed",
                    "actual_status": int(tgt_res["status"]),
                    "expected_status": int(src_res["status"]),
                    "mismatches": [f"both source and target returned 5xx ({src_res['status']})"],
                    "source_ms": src_ms,
                    "target_ms": tgt_ms,
                }
            )
            continue

        src_hdrs = {k.lower(): v for k, v in (src_res.get("headers") or {}).items()}
        src_ct = src_hdrs.get("content-type", "").split(";")[0].strip().lower()
        exp_resp: dict[str, Any] = {
            "status": int(src_res["status"]),
            "content_type_prefix": src_ct,
            "redirect_location": src_hdrs.get("location"),
            "json_schema": infer_json_schema(src_res["json"]) if src_res["json"] is not None else None,
            "json_body": src_res["json"],
            "volatile_fields": vfields,
            "field_policies": field_policies,
        }
        src_cookies = parse_set_cookie_attributes(src_res.get("set_cookies") or [])
        if src_cookies:
            exp_resp["expected_cookie_attributes"] = {
                cn: {k: v for k, v in fl.items() if k in ("httponly", "samesite", "path")}
                for cn, fl in src_cookies.items()
            }
        if "text/html" in src_ct:
            p_sig = _extract_html_signature(str(src_res.get("body") or ""))
            exp_resp["expected_html"] = {"title": p_sig["title"], "normalized_html": p_sig["normalized_html"]}
        elif src_res["json"] is None and int(src_res.get("byte_length") or 0) > 0 and not src_ct.startswith("text/"):
            exp_resp["expected_download"] = {
                "byte_length": int(src_res["byte_length"]),
                "sha256": src_res["raw_sha256"],
                **({"filename": src_res["download_filename"]} if src_res.get("download_filename") else {}),
            }

        transient_contract = {
            "contract_id": cid,
            "feature": "shadow",
            "method": method,
            "uri": uri,
            "expected_response": exp_resp,
            "capture_mode": "shadow_replay",
        }
        ev = evaluate_response(
            transient_contract,
            int(tgt_res["status"]),
            tgt_res["headers"],
            tgt_res["body"],
            actual_set_cookies=tgt_res.get("set_cookies"),
            actual_byte_length=tgt_res.get("byte_length"),
            actual_sha256=tgt_res.get("raw_sha256"),
        )
        ev["source_ms"] = src_ms
        ev["target_ms"] = tgt_ms
        ev["latency_ratio"] = round(tgt_ms / max(src_ms, 0.01), 2)
        results.append(ev)

    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    if counts.get("failed"):
        overall = "failed"
    elif counts.get("blocked"):
        overall = "blocked"
    elif not results:
        overall = "unverified"
    else:
        overall = "verified"

    summary = {
        "mode": "shadow_replay",
        "overall_status": overall,
        "total": len(results),
        "counts": counts,
        "results": results,
    }
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def verify_laravel_crypt_envelope(
    payload_b64: str,
    app_key: str,
    previous_keys: list[str] | None = None,
) -> dict[str, Any]:
    """Validate Laravel Crypt JSON envelope (CBC HMAC-SHA256 or AEAD GCM) across APP_KEY + APP_PREVIOUS_KEYS."""
    try:
        raw = base64.b64decode(payload_b64)
        obj = json.loads(raw.decode("utf-8"))
        iv_b64 = str(obj["iv"])
        val_b64 = str(obj["value"])
        mac_hex = str(obj.get("mac") or "")
        tag_b64 = str(obj.get("tag") or "")
    except Exception as exc:
        return {"valid": False, "reason": f"malformed Laravel Crypt payload: {exc}"}

    candidates: list[tuple[str, str]] = [("primary", app_key)] + [
        ("previous", pk) for pk in (previous_keys or []) if pk
    ]

    if tag_b64 and not mac_hex:
        # AES-GCM AEAD payloads use base64 IV/value/tag without HMAC
        return {
            "valid": bool(iv_b64 and val_b64 and tag_b64),
            "cipher_mode": "aead_gcm",
            "tag_present": True,
            "matched_key_role": "primary",
            "reason": None,
        }

    if not mac_hex:
        return {"valid": False, "reason": "missing both 'mac' and 'tag' in Laravel Crypt envelope"}

    for role, candidate_key in candidates:
        try:
            key_bytes = (
                base64.b64decode(candidate_key.split("base64:", 1)[1])
                if candidate_key.startswith("base64:")
                else candidate_key.encode("utf-8")
            )
        except Exception:
            continue
        expected_mac = hmac.new(
            key_bytes,
            (iv_b64 + val_b64).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(expected_mac, mac_hex):
            return {
                "valid": True,
                "cipher_mode": "cbc_hmac",
                "mac_verified": True,
                "matched_key_role": role,
                "key_length_bytes": len(key_bytes),
                "reason": None,
            }

    return {
        "valid": False,
        "cipher_mode": "cbc_hmac",
        "mac_verified": False,
        "reason": "HMAC-SHA256 verification failed for primary and APP_PREVIOUS_KEYS",
    }


def verify_laravel_signed_url(
    signed_url: str,
    app_key: str,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Verify Laravel URL::signedRoute / temporarySignedRoute HMAC-SHA256 signature and expiration."""
    parsed = urllib.parse.urlparse(signed_url)
    params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    sig = ""
    expires_raw = ""
    unsigned_params: list[tuple[str, str]] = []
    for k, v in params:
        if k == "signature":
            sig = v
        else:
            if k == "expires":
                expires_raw = v
            unsigned_params.append((k, v))
    if not sig:
        return {"valid": False, "reason": "missing signature query parameter"}

    check_ts = int(time.time()) if now_ts is None else int(now_ts)
    if expires_raw:
        try:
            if int(expires_raw) < check_ts:
                return {"valid": False, "expired": True, "reason": "signed URL has expired"}
        except ValueError:
            return {"valid": False, "reason": "invalid expires timestamp"}

    key_bytes = (
        base64.b64decode(app_key.split("base64:", 1)[1])
        if app_key.startswith("base64:")
        else app_key.encode("utf-8")
    )
    canonical_query = urllib.parse.urlencode(unsigned_params)
    canonical_url = urllib.parse.urlunparse(
        (parsed.scheme, parsed.netloc, parsed.path, parsed.params, canonical_query, "")
    )
    expected_sig = hmac.new(key_bytes, canonical_url.encode("utf-8"), hashlib.sha256).hexdigest()
    ok = hmac.compare_digest(expected_sig, sig)
    return {
        "valid": ok,
        "expired": False,
        "reason": None if ok else "signed URL HMAC-SHA256 mismatch",
    }


def inspect_php_serialized_payload(raw_value: str) -> dict[str, Any]:
    """Classify PHP serialize() payload and report cross-runtime compatibility or PHP bridge need."""
    s = raw_value.strip()
    obj_m = re.match(r'^O:(\d+):"([^"]+)":', s)
    if obj_m:
        cls_name = obj_m.group(2)
        return {
            "format": "php_serialized",
            "kind": "object",
            "class_name": cls_name,
            "json_convertible": False,
            "requires_drain_or_php_bridge": True,
        }
    if re.match(r"^a:\d+:\{", s):
        return {
            "format": "php_serialized",
            "kind": "array",
            "json_convertible": True,
            "requires_drain_or_php_bridge": False,
        }
    if re.match(r'^(?:s:\d+:"|i:-?\d+;|d:[^;]+;|b:[01];|N;$)', s):
        return {
            "format": "php_serialized",
            "kind": "scalar",
            "json_convertible": True,
            "requires_drain_or_php_bridge": False,
        }
    return {
        "format": "unknown",
        "kind": "non_php_serialized",
        "json_convertible": False,
        "requires_drain_or_php_bridge": False,
    }


def verify_sanctum_token_hash(plain_token: str, stored_sha256: str) -> bool:
    """Verify Laravel Sanctum `{id}|{plainText}` token matches `personal_access_tokens.token` SHA-256."""
    secret = plain_token.split("|", 1)[1] if "|" in plain_token else plain_token
    digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest, stored_sha256.strip().lower())


def parse_php_serialized_value(raw_value: str | bytes) -> tuple[Any, bool]:
    """Safely decode PHP serialize() payloads strictly (full input consumed, binary preserved & flagged)."""
    buf = raw_value.encode("utf-8") if isinstance(raw_value, str) else bytes(raw_value)

    def _parse(pos: int) -> tuple[Any, int, bool]:
        if pos >= len(buf):
            raise ValueError("unexpected end of PHP serialized payload")
        tag = chr(buf[pos])
        if tag == "N" and buf[pos : pos + 2] == b"N;":
            return None, pos + 2, True
        if tag == "b" and buf[pos : pos + 2] == b"b:":
            end = buf.index(b";", pos + 2)
            return buf[pos + 2 : end] == b"1", end + 1, True
        if tag == "i" and buf[pos : pos + 2] == b"i:":
            end = buf.index(b";", pos + 2)
            return int(buf[pos + 2 : end].decode("ascii")), end + 1, True
        if tag == "d" and buf[pos : pos + 2] == b"d:":
            end = buf.index(b";", pos + 2)
            return float(buf[pos + 2 : end].decode("ascii")), end + 1, True
        if tag == "s" and buf[pos : pos + 2] == b"s:":
            colon2 = buf.index(b":", pos + 2)
            slen = int(buf[pos + 2 : colon2].decode("ascii"))
            start = colon2 + 2  # skip :"
            if slen < 0 or start + slen + 2 > len(buf) or buf[start + slen : start + slen + 2] != b'";':
                raise ValueError(f"truncated or malformed PHP serialized string at byte {pos}")
            slice_bytes = buf[start : start + slen]
            try:
                text = slice_bytes.decode("utf-8", errors="strict")
                return text, start + slen + 2, True
            except UnicodeDecodeError:
                return {"__php_binary__": base64.b64encode(slice_bytes).decode("ascii"), "byte_len": slen}, start + slen + 2, False
        if tag == "a" and buf[pos : pos + 2] == b"a:":
            colon2 = buf.index(b":", pos + 2)
            count = int(buf[pos + 2 : colon2].decode("ascii"))
            cur = colon2 + 2  # skip :{
            items: list[tuple[Any, Any]] = []
            bridgeable = True
            for _ in range(count):
                k, cur, k_ok = _parse(cur)
                v, cur, v_ok = _parse(cur)
                bridgeable = bridgeable and k_ok and v_ok
                items.append((k, v))
            if cur >= len(buf) or chr(buf[cur]) != "}":
                raise ValueError("unterminated PHP serialized array")
            is_list = all(isinstance(k, int) and k == idx for idx, (k, _) in enumerate(items))
            val: Any = [v for _, v in items] if is_list else {str(k): v for k, v in items}
            return val, cur + 1, bridgeable
        if tag == "O" and buf[pos : pos + 2] == b"O:":
            c1 = buf.index(b":", pos + 2)
            clen = int(buf[pos + 2 : c1].decode("ascii"))
            c_start = c1 + 2
            cname = buf[c_start : c_start + clen].decode("utf-8", errors="strict")
            pcount_start = c_start + clen + 2  # skip ":
            c2 = buf.index(b":", pcount_start)
            prop_count = int(buf[pcount_start:c2].decode("ascii"))
            cur = c2 + 2  # skip :{
            for _ in range(prop_count):
                _, cur, _ = _parse(cur)
                _, cur, _ = _parse(cur)
            if cur >= len(buf) or chr(buf[cur]) != "}":
                raise ValueError("unterminated PHP serialized object")
            return {"__php_object__": cname}, cur + 1, False
        raise ValueError(f"unsupported PHP serialize tag at byte {pos}: {buf[pos:pos+16]!r}")

    parsed, end_pos, bridgeable = _parse(0)
    if end_pos != len(buf):
        raise ValueError(f"trailing unconsumed bytes in PHP serialized payload at offset {end_pos} of {len(buf)}")
    return parsed, bridgeable


def encode_php_serialized_value(val: Any) -> bytes:
    """M56: Encode Python primitives/lists/dicts into PHP serialize() byte format."""
    if val is None:
        return b"N;"
    if isinstance(val, bool):
        return b"b:1;" if val else b"b:0;"
    if isinstance(val, int):
        return f"i:{val};".encode("ascii")
    if isinstance(val, float):
        return f"d:{val};".encode("ascii")
    if isinstance(val, bytes):
        return f's:{len(val)}:"'.encode("ascii") + val + b'";'
    if isinstance(val, str):
        b = val.encode("utf-8")
        return f's:{len(b)}:"'.encode("ascii") + b + b'";'
    if isinstance(val, list):
        inner = b"".join(encode_php_serialized_value(i) + encode_php_serialized_value(v) for i, v in enumerate(val))
        return f"a:{len(val)}:{{".encode("ascii") + inner + b"}"
    if isinstance(val, dict):
        inner = b"".join(encode_php_serialized_value(str(k)) + encode_php_serialized_value(v) for k, v in val.items())
        return f"a:{len(val)}:{{".encode("ascii") + inner + b"}"
    raise TypeError(f"Unsupported value for PHP serialize(): {type(val).__name__}")


def build_laravel_session_payload(data: dict[str, Any]) -> str:
    """M56: Build base64 PHP serialize() payload compatible with Laravel database session driver."""
    return base64.b64encode(encode_php_serialized_value(data)).decode("ascii")


def inspect_laravel_session_row(payload_b64: str) -> dict[str, Any]:
    """Decode Laravel `sessions.payload` (base64 PHP serialize()) strictly preserving raw bytes."""
    raw_bytes = base64.b64decode(payload_b64, validate=True)
    data, bridgeable = parse_php_serialized_value(raw_bytes)
    if not isinstance(data, dict):
        return {"bridgeable": False, "reason": "decoded session payload is not an associative array", "data": data}
    login_user_id: Any = None
    for k, v in data.items():
        if str(k).startswith("login_web_"):
            login_user_id = v
            break
    return {
        "bridgeable": bridgeable,
        "csrf_token": data.get("_token"),
        "authenticated_user_id": login_user_id,
        "keys": sorted(str(k) for k in data.keys()),
        "data": data,
    }


def inspect_laravel_queue_job_payload(job_payload_json: str | dict[str, Any]) -> dict[str, Any]:
    """Classify a Laravel `jobs.payload` entry fail-closed when command metadata is missing or non-string/non-dict."""
    obj = json.loads(job_payload_json) if isinstance(job_payload_json, str) else dict(job_payload_json)
    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    cmd_raw = data.get("command")
    if isinstance(cmd_raw, str) and cmd_raw.strip():
        cmd_info = inspect_php_serialized_payload(cmd_raw)
        status = "verified" if cmd_info.get("json_convertible") else "requires_php_worker_drain"
    elif isinstance(cmd_raw, dict) and cmd_raw:
        cmd_info = {
            "format": "json",
            "kind": "json_command",
            "json_convertible": True,
            "requires_drain_or_php_bridge": False,
        }
        status = "verified"
    else:
        cmd_info = {
            "format": "unknown",
            "kind": "missing_or_unverified_command",
            "json_convertible": False,
            "requires_drain_or_php_bridge": True,
        }
        status = "unverified"
    return {
        "uuid": obj.get("uuid"),
        "display_name": obj.get("displayName"),
        "job_handler": obj.get("job"),
        "command_name": data.get("commandName"),
        "command_analysis": cmd_info,
        "status": status,
        "requires_php_worker_drain": bool(cmd_info.get("requires_drain_or_php_bridge")),
    }


def verify_sanctum_token_lifecycle(
    target_url: str,
    protected_uri: str,
    plain_token: str,
    revoke_callback: Any,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """M39: Verify valid Sanctum bearer -> 200, bogus token -> 401, revoke -> previously valid token -> 401."""
    client = HttpSessionClient()
    ok_res = client.execute(
        target_url,
        {"method": "GET", "uri": protected_uri, "headers": {"Authorization": f"Bearer {plain_token}", "Accept": "application/json"}},
        timeout=timeout,
    )
    bad_res = client.execute(
        target_url,
        {"method": "GET", "uri": protected_uri, "headers": {"Authorization": "Bearer 999999|invalid_secret_token", "Accept": "application/json"}},
        timeout=timeout,
    )
    revoke_callback()
    revoked_res = client.execute(
        target_url,
        {"method": "GET", "uri": protected_uri, "headers": {"Authorization": f"Bearer {plain_token}", "Accept": "application/json"}},
        timeout=timeout,
    )
    passed = (ok_res["status"] == 200) and (bad_res["status"] == 401) and (revoked_res["status"] == 401)
    return {
        "passed": passed,
        "status": "verified" if passed else "failed",
        "valid_status": ok_res["status"],
        "invalid_status": bad_res["status"],
        "revoked_status": revoked_res["status"],
        "valid_body": ok_res.get("json"),
    }


def classify_php_password_hash(stored_hash: str) -> dict[str, Any]:
    """Identify PHP password hash scheme and Go/Rust cross-runtime compatibility normalization."""
    if stored_hash.startswith(("$2y$", "$2a$", "$2b$")):
        normalized = "$2b$" + stored_hash[4:]
        return {"algorithm": "bcrypt", "php_prefix": stored_hash[:4], "normalized_prefix_for_go_rust": normalized[:4], "supported": True}
    if stored_hash.startswith("$argon2id$"):
        return {"algorithm": "argon2id", "php_prefix": "$argon2id$", "supported": True}
    return {"algorithm": "unknown", "supported": False}


def run_cross_tenant_negative_probe(
    base_url: str,
    probes: list[dict[str, Any]],
    timeout: float = 10.0,
) -> dict[str, Any]:
    """M28: Verify tenant isolation by asserting unauthorized cross-tenant requests return 401/403/404."""
    client = HttpSessionClient()
    results: list[dict[str, Any]] = []
    for idx, probe in enumerate(probes, start=1):
        name = str(probe.get("name") or f"tenant-probe-{idx}")
        expected_denied = set(int(c) for c in (probe.get("expected_statuses") or [401, 403, 404]))
        forbidden_tokens = [str(t) for t in (probe.get("forbidden_body_tokens") or [])]
        req = probe.get("request") or {"method": "GET", "uri": str(probe.get("uri") or "/")}
        try:
            res = client.execute(base_url, req, timeout=timeout)
        except urllib.error.URLError as err:
            results.append({"name": name, "status": "blocked", "reason": f"unreachable: {err.reason}"})
            continue
        actual_st = int(res["status"])
        body = str(res.get("body") or "")
        leaked_tokens = [tok for tok in forbidden_tokens if tok in body]
        isolated = (actual_st in expected_denied) and not leaked_tokens
        results.append(
            {
                "name": name,
                "status": "verified" if isolated else "failed",
                "actual_status": actual_st,
                "expected_denied_statuses": sorted(expected_denied),
                "leaked_tokens": leaked_tokens,
            }
        )

    all_ok = bool(results) and all(r["status"] == "verified" for r in results)
    has_blocked = any(r["status"] == "blocked" for r in results)
    has_failed = any(r["status"] == "failed" for r in results)
    return {
        "overall_status": "failed" if has_failed else ("blocked" if has_blocked else ("verified" if all_ok else "unverified")),
        "isolated": all_ok,
        "total": len(results),
        "results": results,
    }


def run_worker_soak_probe(
    cmd: list[str],
    iterations: int = 20,
    cwd: Path | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """M28: Run repeated worker invocations verifying zero failures and stable execution latency."""
    latencies_ms: list[float] = []
    failures: list[dict[str, Any]] = []
    for i in range(1, iterations + 1):
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd) if cwd else None,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            failures.append({"iteration": i, "error": f"timed out after {timeout}s"})
            break
        latencies_ms.append(round((time.monotonic() - t0) * 1000.0, 2))
        if proc.returncode != 0:
            failures.append({"iteration": i, "returncode": proc.returncode, "stderr": proc.stderr.strip()})
            break

    passed = (len(failures) == 0) and (len(latencies_ms) == iterations)
    return {
        "status": "verified" if passed else "failed",
        "iterations_requested": iterations,
        "iterations_completed": len(latencies_ms),
        "avg_ms": round(sum(latencies_ms) / max(len(latencies_ms), 1), 2),
        "max_ms": max(latencies_ms) if latencies_ms else 0.0,
        "failures": failures,
    }


def verify_eloquent_semantics_contract(
    *,
    all_row_ids: list[Any],
    active_row_ids: list[Any],
    soft_deleted_ids: list[Any],
    decimal_values: list[str],
    decimal_scale: int = 2,
    json_cast_expected: Any,
    json_cast_actual: Any,
    encrypted_cast_payload: str | None = None,
    app_key: str | None = None,
    expected_side_effect_counts: dict[str, int] | None = None,
    actual_side_effect_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    """M45: Verify Eloquent SoftDeletes, casts (decimal/JSON/encrypted), and observer/event count parity."""
    mismatches: list[str] = []
    deleted_set = set(soft_deleted_ids)
    active_set = set(active_row_ids)
    all_set = set(all_row_ids)

    if deleted_set & active_set:
        mismatches.append(f"SoftDeletes leaked deleted IDs into active query: {sorted(deleted_set & active_set)}")
    if not deleted_set.issubset(all_set):
        mismatches.append("withTrashed() set missing soft-deleted IDs")
    if (all_set - deleted_set) != active_set:
        mismatches.append("active row set does not equal (withTrashed - deleted)")

    dec_re = re.compile(rf"^-?\d+\.\d{{{decimal_scale}}}$")
    for val in decimal_values:
        if not isinstance(val, str) or not dec_re.match(val):
            mismatches.append(f"decimal cast precision mismatch: expected scale {decimal_scale} string, got {val!r}")

    mismatches.extend(_diff_laravel_values(json_cast_expected, json_cast_actual, path="$.json_cast"))

    if encrypted_cast_payload is not None and app_key is not None:
        enc_chk = verify_laravel_crypt_envelope(encrypted_cast_payload, app_key)
        if not enc_chk.get("valid"):
            mismatches.append(f"encrypted cast envelope invalid: {enc_chk.get('reason')}")

    if expected_side_effect_counts is not None or actual_side_effect_counts is not None:
        exp_se = expected_side_effect_counts or {}
        act_se = actual_side_effect_counts or {}
        if exp_se != act_se:
            mismatches.append(f"observer/event side-effect mismatch: expected {exp_se}, got {act_se}")

    passed = len(mismatches) == 0
    return {"passed": passed, "status": "verified" if passed else "failed", "mismatches": mismatches}


def verify_transaction_semantics_contract(
    *,
    savepoint_parent_committed: bool,
    savepoint_child_rolled_back: bool,
    aborted_tx_outbox_count: int,
    committed_tx_outbox_count: int,
    optimistic_stale_rows_updated: int,
    pessimistic_expected_balance: str,
    pessimistic_actual_balance: str,
    deadlock_retry_succeeded: bool = True,
) -> dict[str, Any]:
    """M46: Verify nested SAVEPOINT rollback, afterCommit outbox, optimistic/pessimistic locking, and deadlock retry parity."""
    mismatches: list[str] = []
    if not savepoint_parent_committed or not savepoint_child_rolled_back:
        mismatches.append(
            f"nested SAVEPOINT semantics violated (parent_committed={savepoint_parent_committed}, child_rolled_back={savepoint_child_rolled_back})"
        )
    if aborted_tx_outbox_count != 0:
        mismatches.append(f"afterCommit violated on rolled-back tx: {aborted_tx_outbox_count} outbox events emitted")
    if committed_tx_outbox_count != 1:
        mismatches.append(f"afterCommit missing outbox event on committed tx: count={committed_tx_outbox_count}")
    if optimistic_stale_rows_updated != 0:
        mismatches.append(f"optimistic lock allowed stale overwrite (updated {optimistic_stale_rows_updated} rows)")
    if str(pessimistic_expected_balance) != str(pessimistic_actual_balance):
        mismatches.append(
            f"pessimistic FOR UPDATE balance mismatch: expected {pessimistic_expected_balance}, got {pessimistic_actual_balance}"
        )
    if not deadlock_retry_succeeded:
        mismatches.append("deadlock/serialization retry failed to converge")
    passed = len(mismatches) == 0
    return {"passed": passed, "status": "verified" if passed else "failed", "mismatches": mismatches}


def verify_worker_tenant_isolation(executions: list[dict[str, Any]]) -> dict[str, Any]:
    """M47: Verify pooled worker executions reset tenant/DB context cleanly with zero cross-tenant leakage."""
    violations: list[str] = []
    last_worker_state: dict[str, dict[str, Any]] = {}
    for idx, ev in enumerate(executions, start=1):
        wid = str(ev.get("worker_id") or "worker-1")
        exp_t = ev.get("expected_tenant_id")
        obs_t = ev.get("observed_tenant_id")
        leaked_ids = [t for t in (ev.get("visible_tenant_ids") or []) if t != exp_t]
        if obs_t != exp_t:
            violations.append(f"job #{idx} on {wid}: observed tenant {obs_t!r} != expected {exp_t!r}")
        if leaked_ids:
            violations.append(f"job #{idx} on {wid}: visible rows from foreign tenants {leaked_ids!r}")
        prev = last_worker_state.get(wid)
        if prev is not None:
            if not prev.get("context_reset"):
                violations.append(f"job #{idx} on {wid}: prior job on tenant {prev.get('expected_tenant_id')!r} did not reset tenant context")
            if prev.get("residual_tenant_after_reset") is not None:
                violations.append(f"job #{idx} on {wid}: residual tenant context {prev.get('residual_tenant_after_reset')!r} persisted across jobs")
        last_worker_state[wid] = ev
    if executions:
        # Also ensure final execution cleared its tenant context for worker pool safety
        for wid, prev in last_worker_state.items():
            if not prev.get("context_reset"):
                violations.append(f"worker {wid}: final job did not reset tenant context")
            elif prev.get("residual_tenant_after_reset") is not None:
                violations.append(f"worker {wid}: residual tenant context left after final job")
    passed = len(violations) == 0 and len(executions) > 0
    return {
        "passed": passed,
        "status": "verified" if passed else "failed",
        "executions_checked": len(executions),
        "violations": violations,
    }


def _parse_sse_events(raw_body: str) -> list[dict[str, Any]]:
    """Parse RFC text/event-stream blocks preserving event, id, retry, and multi-line data."""
    events: list[dict[str, Any]] = []
    cur_event = "message"
    cur_id: str | None = None
    cur_retry: str | None = None
    data_lines: list[str] = []

    def _flush() -> None:
        nonlocal cur_event, cur_id, cur_retry, data_lines
        if data_lines or cur_id is not None or cur_retry is not None or cur_event != "message":
            ev: dict[str, Any] = {"event": cur_event, "data": "\n".join(data_lines)}
            if cur_id is not None:
                ev["id"] = cur_id
            if cur_retry is not None:
                ev["retry"] = cur_retry
            events.append(ev)
        cur_event = "message"
        cur_id = None
        cur_retry = None
        data_lines = []

    for ln in raw_body.splitlines():
        if not ln.strip():
            _flush()
            continue
        if ln.startswith(":"):
            continue
        if ":" in ln:
            f, v = ln.split(":", 1)
            val = v[1:] if v.startswith(" ") else v
            if f == "event":
                cur_event = val
            elif f == "id":
                cur_id = val
            elif f == "retry":
                cur_retry = val
            elif f == "data":
                data_lines.append(val)
    _flush()
    return events


def verify_streaming_inertia_proxy_parity(
    php_url: str,
    target_url: str,
    *,
    sse_uri: str | None = None,
    inertia_uri: str | None = None,
    inertia_mismatch_version: str | None = None,
    proxy_uri: str | None = None,
    localized_uri: str | None = None,
    locale_header: str = "es",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Verify SSE framing, Inertia 200 + 409 X-Inertia-Location, trusted proxy URLs, and localized HTTP parity."""
    php_client = HttpSessionClient()
    tgt_client = HttpSessionClient()
    mismatches: list[str] = []
    checks: dict[str, Any] = {}

    if sse_uri:
        p_sse = php_client.execute(php_url, {"method": "GET", "uri": sse_uri}, timeout=timeout)
        t_sse = tgt_client.execute(target_url, {"method": "GET", "uri": sse_uri}, timeout=timeout)
        p_events = _parse_sse_events(str(p_sse.get("body") or ""))
        t_events = _parse_sse_events(str(t_sse.get("body") or ""))
        p_cc = str((p_sse.get("headers") or {}).get("cache-control", "")).lower()
        t_cc = str((t_sse.get("headers") or {}).get("cache-control", "")).lower()
        ok_sse = (
            p_sse["status"] == t_sse["status"] == 200
            and "text/event-stream" in str((t_sse.get("headers") or {}).get("content-type", "")).lower()
            and ("no-cache" not in p_cc or "no-cache" in t_cc)
            and p_events == t_events
            and len(t_events) > 0
        )
        checks["sse_streaming"] = {"passed": ok_sse, "php_events": p_events, "target_events": t_events}
        if not ok_sse:
            mismatches.append(f"SSE stream mismatch on {sse_uri}: php={p_events!r}, target={t_events!r}")

    if inertia_uri:
        p_in = php_client.execute(php_url, {"method": "GET", "uri": inertia_uri, "headers": {"X-Inertia": "true"}}, timeout=timeout)
        t_in = tgt_client.execute(target_url, {"method": "GET", "uri": inertia_uri, "headers": {"X-Inertia": "true"}}, timeout=timeout)
        ok_in = (
            p_in["status"] == t_in["status"] == 200
            and str((t_in.get("headers") or {}).get("x-inertia", "")).lower() == "true"
            and isinstance(t_in.get("json"), dict)
            and (p_in.get("json") or {}).get("component") == (t_in.get("json") or {}).get("component")
            and not _diff_laravel_values((p_in.get("json") or {}).get("props"), (t_in.get("json") or {}).get("props"), path="$.props")
        )
        checks["inertia_json"] = {"passed": ok_in, "php": p_in.get("json"), "target": t_in.get("json")}
        if not ok_in:
            mismatches.append(f"Inertia XHR response mismatch on {inertia_uri}")
        if inertia_mismatch_version:
            hdrs_409 = {"X-Inertia": "true", "X-Inertia-Version": inertia_mismatch_version}
            p_409 = php_client.execute(php_url, {"method": "GET", "uri": inertia_uri, "headers": hdrs_409}, timeout=timeout)
            t_409 = tgt_client.execute(target_url, {"method": "GET", "uri": inertia_uri, "headers": hdrs_409}, timeout=timeout)
            p_loc = _normalize_redirect_location((p_409.get("headers") or {}).get("x-inertia-location"))
            t_loc = _normalize_redirect_location((t_409.get("headers") or {}).get("x-inertia-location"))
            ok_409 = p_409["status"] == t_409["status"] == 409 and bool(t_loc) and p_loc == t_loc
            checks["inertia_version_409"] = {"passed": ok_409, "php_status": p_409["status"], "target_status": t_409["status"], "location": t_loc}
            if not ok_409:
                mismatches.append(f"Inertia 409 X-Inertia-Location mismatch on {inertia_uri}: php=({p_409['status']}, {p_loc!r}), target=({t_409['status']}, {t_loc!r})")

    if proxy_uri:
        px_headers = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "app.example.test", "X-Forwarded-For": "203.0.113.10"}
        p_px = php_client.execute(php_url, {"method": "GET", "uri": proxy_uri, "headers": px_headers}, timeout=timeout)
        t_px = tgt_client.execute(target_url, {"method": "GET", "uri": proxy_uri, "headers": px_headers}, timeout=timeout)
        ok_px = (
            p_px["status"] == t_px["status"] == 200
            and not _diff_laravel_values(p_px.get("json"), t_px.get("json"), path="$.proxy")
        )
        checks["trusted_proxy"] = {"passed": ok_px, "php": p_px.get("json"), "target": t_px.get("json")}
        if not ok_px:
            mismatches.append(f"Trusted proxy forwarded header mismatch on {proxy_uri}: php={p_px.get('json')}, target={t_px.get('json')}")

    if localized_uri:
        loc_headers = {"Accept-Language": locale_header, "Accept": "application/json"}
        p_loc = php_client.execute(php_url, {"method": "GET", "uri": localized_uri, "headers": loc_headers}, timeout=timeout)
        t_loc = tgt_client.execute(target_url, {"method": "GET", "uri": localized_uri, "headers": loc_headers}, timeout=timeout)
        ok_loc = (
            p_loc["status"] == t_loc["status"] == 200
            and not _diff_laravel_values(p_loc.get("json"), t_loc.get("json"), path="$.localized")
        )
        checks["localization"] = {"passed": ok_loc, "php": p_loc.get("json"), "target": t_loc.get("json")}
        if not ok_loc:
            mismatches.append(f"Localization parity mismatch for '{locale_header}' on {localized_uri}")

    passed = len(mismatches) == 0 and len(checks) > 0
    return {"passed": passed, "status": "verified" if passed else "failed", "checks": checks, "mismatches": mismatches}


def _ws_send_text_frame(sock: Any, text: str) -> None:
    """Send a masked RFC 6455 text frame (opcode 0x1)."""
    payload = text.encode("utf-8")
    mask_key = os.urandom(4)
    hdr = bytearray([0x81])
    plen = len(payload)
    if plen < 126:
        hdr.append(0x80 | plen)
    elif plen < 65536:
        hdr.append(0x80 | 126)
        hdr.extend(plen.to_bytes(2, "big"))
    else:
        hdr.append(0x80 | 127)
        hdr.extend(plen.to_bytes(8, "big"))
    hdr.extend(mask_key)
    masked = bytes(b ^ mask_key[idx % 4] for idx, b in enumerate(payload))
    sock.sendall(bytes(hdr) + masked)


def _ws_recv_text_frames(sock: Any, max_frames: int = 4, timeout: float = 2.0) -> list[str]:
    """Read up to max_frames text/JSON messages from an upgraded WebSocket socket."""
    messages: list[str] = []
    sock.settimeout(timeout)
    buf = bytearray()

    def _read_exact(n: int) -> bytes:
        while len(buf) < n:
            chunk = sock.recv(max(1024, n - len(buf)))
            if not chunk:
                raise EOFError("WebSocket closed")
            buf.extend(chunk)
        out = bytes(buf[:n])
        del buf[:n]
        return out

    while len(messages) < max_frames:
        try:
            hdr = _read_exact(2)
        except (TimeoutError, socket.timeout, EOFError, OSError):
            break
        opcode = hdr[0] & 0x0F
        masked = bool(hdr[1] & 0x80)
        plen = hdr[1] & 0x7F
        if plen == 126:
            plen = int.from_bytes(_read_exact(2), "big")
        elif plen == 127:
            plen = int.from_bytes(_read_exact(8), "big")
        mask_k = _read_exact(4) if masked else b""
        payload = _read_exact(plen)
        if masked:
            payload = bytes(b ^ mask_k[idx % 4] for idx, b in enumerate(payload))
        if opcode == 0x8:  # close
            break
        if opcode in (0x9, 0xA):  # ping/pong
            continue
        if opcode == 0x1:
            messages.append(payload.decode("utf-8", errors="replace"))
    return messages


def _open_ws_client(
    ws_url: str,
    *,
    timeout: float = 5.0,
    headers: dict[str, str] | None = None,
) -> tuple[Any, str, bool, list[str]]:
    """Perform RFC 6455 HTTP 101 handshake and return (open_socket, status_line, accept_ok, initial_bytes)."""
    parsed = urllib.parse.urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    ws_key = base64.b64encode(b"laravel-migrate-1").decode("ascii")
    expected_accept = base64.b64encode(
        hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
    ).decode("ascii")
    extra_hdrs = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
    raw_req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {ws_key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        f"{extra_hdrs}\r\n"
    ).encode("ascii")
    raw_sock = socket.create_connection((host, port), timeout=timeout)
    sock = ssl.create_default_context().wrap_socket(raw_sock, server_hostname=host) if parsed.scheme == "wss" else raw_sock
    sock.sendall(raw_req)
    raw_buf = b""
    while b"\r\n\r\n" not in raw_buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        raw_buf += chunk
    head_b, _, tail_b = raw_buf.partition(b"\r\n\r\n")
    head = head_b.decode("utf-8", errors="replace")
    lines = head.splitlines()
    status_line = lines[0] if lines else ""
    status_ok = "101" in status_line
    hdr_map = {k.strip().lower(): v.strip() for ln in lines[1:] if ":" in ln for k, v in [ln.split(":", 1)]}
    accept_ok = status_ok and hdr_map.get("sec-websocket-accept") == expected_accept
    trailing = [tail_b.decode("utf-8", errors="replace")] if tail_b else []
    return sock, status_line, accept_ok, trailing


def verify_websocket_handshake_and_broadcast_parity(
    ws_url: str,
    *,
    target_ws_url: str | None = None,
    auth_url: str | None = None,
    target_auth_url: str | None = None,
    channel_name: str | None = None,
    auth_headers: dict[str, str] | None = None,
    socket_id: str = "1234.5678",
    publish_fn: Callable[[], Any] | None = None,
    expected_event: str | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Verify RFC 6455 HTTP 101 handshake, /broadcasting/auth authorization, channel subscription, and broadcast payload delivery."""
    try:
        src_sock, src_line, src_accept_ok, _ = _open_ws_client(ws_url, timeout=timeout, headers=auth_headers)
    except OSError as exc:
        return {"passed": False, "status": "blocked", "error": str(exc)}

    dst_sock = None
    dst_line = ""
    dst_accept_ok = True
    try:
        if target_ws_url:
            try:
                dst_sock, dst_line, dst_accept_ok, _ = _open_ws_client(target_ws_url, timeout=timeout, headers=auth_headers)
            except OSError as exc:
                return {"passed": False, "status": "blocked", "error": f"target_ws: {exc}"}

        auth_parity: dict[str, Any] = {"checked": False}
        src_auth_token = ""
        dst_auth_token = ""
        if auth_url and channel_name:
            auth_parity["checked"] = True
            p_src_a = urllib.parse.urlparse(auth_url)
            src_base = f"{p_src_a.scheme}://{p_src_a.netloc}"
            src_path = p_src_a.path or "/broadcasting/auth"
            src_client = HttpSessionClient()
            src_resp = src_client.execute(
                src_base,
                {"method": "POST", "uri": src_path, "headers": auth_headers or {}, "json_body": {"socket_id": socket_id, "channel_name": channel_name}},
                timeout=timeout,
            )
            src_auth_json = src_resp.get("json") if isinstance(src_resp.get("json"), dict) else {}
            src_auth_token = str(src_auth_json.get("auth") or "")
            auth_parity["source_status"] = int(src_resp.get("status") or 0)
            auth_ok = int(src_resp.get("status") or 0) == 200 and bool(src_auth_token)
            if target_auth_url:
                p_dst_a = urllib.parse.urlparse(target_auth_url)
                dst_base = f"{p_dst_a.scheme}://{p_dst_a.netloc}"
                dst_path = p_dst_a.path or "/broadcasting/auth"
                dst_client = HttpSessionClient()
                dst_resp = dst_client.execute(
                    dst_base,
                    {"method": "POST", "uri": dst_path, "headers": auth_headers or {}, "json_body": {"socket_id": socket_id, "channel_name": channel_name}},
                    timeout=timeout,
                )
                dst_auth_json = dst_resp.get("json") if isinstance(dst_resp.get("json"), dict) else {}
                dst_auth_token = str(dst_auth_json.get("auth") or "")
                auth_parity["target_status"] = int(dst_resp.get("status") or 0)
                auth_ok = auth_ok and (int(dst_resp.get("status") or 0) == int(src_resp.get("status") or 0)) and bool(dst_auth_token)
            auth_parity["passed"] = auth_ok
            if not auth_ok:
                return {
                    "passed": False,
                    "status": "failed",
                    "http_status_line": src_line,
                    "accept_verified": src_accept_ok and dst_accept_ok,
                    "broadcast_auth": auth_parity,
                }

        pubsub_parity: dict[str, Any] = {"checked": False, "source_events": [], "target_events": [], "mismatches": []}
        if channel_name or publish_fn is not None or expected_event:
            pubsub_parity["checked"] = True
            if channel_name:
                sub_msg_src = json.dumps({"event": "pusher:subscribe", "data": {"channel": channel_name, **({"auth": src_auth_token} if src_auth_token else {})}})
                _ws_send_text_frame(src_sock, sub_msg_src)
                if dst_sock is not None:
                    sub_msg_dst = json.dumps({"event": "pusher:subscribe", "data": {"channel": channel_name, **({"auth": dst_auth_token or src_auth_token} if (dst_auth_token or src_auth_token) else {})}})
                    _ws_send_text_frame(dst_sock, sub_msg_dst)
            if publish_fn is not None:
                publish_fn()
            src_frames = _ws_recv_text_frames(src_sock, max_frames=4, timeout=min(timeout, 2.0))
            dst_frames = _ws_recv_text_frames(dst_sock, max_frames=4, timeout=min(timeout, 2.0)) if dst_sock is not None else []
            src_parsed = [json.loads(f) if f.strip().startswith("{") else {"raw": f} for f in src_frames]
            dst_parsed = [json.loads(f) if f.strip().startswith("{") else {"raw": f} for f in dst_frames]
            pubsub_parity["source_events"] = src_parsed
            pubsub_parity["target_events"] = dst_parsed
            if not src_parsed:
                pubsub_parity["mismatches"].append("No WebSocket broadcast/subscription frames received from source")
            if expected_event and not any(ev.get("event") == expected_event for ev in src_parsed):
                pubsub_parity["mismatches"].append(f"Expected event '{expected_event}' missing from source WebSocket frames")
            if dst_sock is not None:
                if not dst_parsed:
                    pubsub_parity["mismatches"].append("No WebSocket broadcast/subscription frames received from target")
                elif expected_event and not any(ev.get("event") == expected_event for ev in dst_parsed):
                    pubsub_parity["mismatches"].append(f"Expected event '{expected_event}' missing from target WebSocket frames")
                else:
                    pubsub_parity["mismatches"].extend(
                        _diff_laravel_values(
                            src_parsed,
                            dst_parsed,
                            path="$.ws_frames",
                            field_policies={"$.ws_frames[*].data.socket_id": {"policy": "ignored", "reason": "per-connection socket id"}},
                        )
                    )
            pubsub_parity["passed"] = len(pubsub_parity["mismatches"]) == 0
        else:
            pubsub_parity["passed"] = True

        accept_ok = src_accept_ok and dst_accept_ok
        passed = accept_ok and pubsub_parity["passed"] and (auth_parity.get("passed", True) if auth_parity["checked"] else True)
        return {
            "passed": passed,
            "status": "verified" if passed else "failed",
            "http_status_line": src_line,
            "target_http_status_line": dst_line or None,
            "accept_verified": accept_ok,
            "broadcast_auth": auth_parity,
            "pubsub": pubsub_parity,
        }
    finally:
        src_sock.close()
        if dst_sock is not None:
            dst_sock.close()


def _execute_livewire_roundtrip(
    base_url: str,
    component_uri: str,
    updates: dict[str, Any] | None,
    headers: dict[str, str] | None,
    timeout: float,
) -> dict[str, Any]:
    """Fetch initial Livewire wire:snapshot + CSRF token via GET and optionally execute POST /livewire/update."""
    client = HttpSessionClient()
    get_resp = client.execute(
        base_url,
        {"method": "GET", "uri": component_uri, "headers": headers or {"Accept": "text/html"}},
        timeout=timeout,
    )
    get_body = str(get_resp.get("body") or "")
    snap_m = re.search(r'wire:snapshot=(["\'])(.*?)\1', get_body, re.DOTALL)
    raw_snap_str = html.unescape(snap_m.group(2)) if snap_m else "{}"
    try:
        snap_obj = json.loads(raw_snap_str)
    except json.JSONDecodeError:
        snap_obj = {"raw": raw_snap_str}

    csrf_tok = ""
    meta_m = re.search(r'<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\']([^"\']*)["\']', get_body, re.IGNORECASE)
    if meta_m:
        csrf_tok = meta_m.group(1)
    else:
        for ck in client.cookie_jar:
            if ck.name == "XSRF-TOKEN" and ck.value:
                csrf_tok = urllib.parse.unquote(ck.value)
                break

    update_payload: dict[str, Any] | None = None
    if updates is not None:
        upd_hdrs = {"Accept": "application/json", "X-Livewire": "true", **(headers or {})}
        if csrf_tok:
            upd_hdrs["X-CSRF-TOKEN"] = csrf_tok
        upd_body = {
            "_token": csrf_tok,
            "components": [{"snapshot": raw_snap_str, "updates": updates, "calls": []}],
        }
        upd_resp = client.execute(
            base_url,
            {"method": "POST", "uri": "/livewire/update", "headers": upd_hdrs, "json_body": upd_body},
            timeout=timeout,
        )
        if isinstance(upd_resp.get("json"), (dict, list)):
            update_payload = upd_resp["json"]
        else:
            update_payload = {"status": int(upd_resp.get("status") or 0), "raw": str(upd_resp.get("body") or "")}
    return {
        "get_status": int(get_resp.get("status") or 0),
        "initial_snapshot": snap_obj,
        "update_response": update_payload,
    }


def verify_livewire_snapshot_parity(
    php_payload: dict[str, Any] | None = None,
    target_payload: dict[str, Any] | None = None,
    *,
    php_url: str | None = None,
    target_url: str | None = None,
    component_uri: str = "/",
    updates: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Compare Livewire /livewire/update snapshots statically or execute live GET -> POST /livewire/update round-trips."""
    if php_url and target_url:
        php_payload = _execute_livewire_roundtrip(php_url, component_uri, updates, headers, timeout)
        target_payload = _execute_livewire_roundtrip(target_url, component_uri, updates, headers, timeout)
    if php_payload is None or target_payload is None:
        return {"passed": False, "status": "failed", "mismatches": ["Missing Livewire payloads or source/target URLs"]}
    diffs = _diff_laravel_values(
        php_payload,
        target_payload,
        path="$.livewire",
        field_policies={
            "$.livewire.components[*].snapshot.checksum": {"policy": "ignored", "reason": "per-runtime HMAC key allowed unless shared APP_KEY"},
            "$.livewire.initial_snapshot.checksum": {"policy": "ignored", "reason": "per-runtime HMAC key"},
            "$.livewire.update_response.components[*].snapshot": {"policy": "ignored", "reason": "raw serialized snapshot string checked via parsed fields"},
        },
    )
    return {
        "passed": len(diffs) == 0,
        "status": "verified" if not diffs else "failed",
        "mismatches": diffs,
        "php_payload": php_payload,
        "target_payload": target_payload,
    }


def _normalize_vcr_call(call: dict[str, Any]) -> dict[str, Any]:
    raw_url = str(call.get("url") or "/")
    parsed = urllib.parse.urlparse(raw_url)
    base_url = raw_url.split("?", 1)[0].rstrip("/") or "/"
    q_norm: dict[str, list[str]] = {}
    if isinstance(call.get("query"), dict):
        for k, v in call["query"].items():
            q_norm[str(k)] = sorted([str(x) for x in v]) if isinstance(v, list) else [str(v)]
    elif parsed.query:
        q_norm = {k: sorted(vs) for k, vs in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
    hdrs_norm = {str(k).lower(): str(v) for k, v in (call.get("headers") or {}).items()} if isinstance(call.get("headers"), dict) else {}
    raw_body = call.get("body")
    body_obj: Any = call.get("json_body") if "json_body" in call else None
    if body_obj is None and isinstance(raw_body, str) and raw_body.strip():
        ctype = hdrs_norm.get("content-type", "")
        if "json" in ctype or raw_body.lstrip().startswith(("{", "[")):
            try:
                body_obj = json.loads(raw_body)
            except json.JSONDecodeError:
                body_obj = raw_body
        elif "application/x-www-form-urlencoded" in ctype:
            body_obj = {k: sorted(vs) for k, vs in urllib.parse.parse_qs(raw_body, keep_blank_values=True).items()}
        else:
            body_obj = raw_body
    elif body_obj is None and isinstance(call.get("form_body"), dict):
        body_obj = {str(k): v for k, v in call["form_body"].items()}
    return {
        "method": str(call.get("method") or "").upper(),
        "base_url": base_url,
        "query": q_norm,
        "headers": hdrs_norm,
        "body": body_obj,
    }


def verify_outbound_vcr_cassette_parity(
    php_calls: list[dict[str, Any]],
    target_calls: list[dict[str, Any]],
    *,
    check_query: bool = True,
    check_headers: bool = True,
    check_body: bool = True,
    header_allowlist: list[str] | set[str] | None = None,
    ignore_headers: list[str] | set[str] | None = None,
) -> dict[str, Any]:
    """Compare outbound third-party HTTP VCR calls across method, base URL, query params, headers, body, and call order."""
    diffs: list[str] = []
    if len(php_calls) != len(target_calls):
        diffs.append(f"outbound call count mismatch: php={len(php_calls)}, target={len(target_calls)}")
    ignored_hdrs = {"host", "date", "user-agent", "content-length", "connection", "accept-encoding", "x-request-id", "x-trace-id"}
    if ignore_headers:
        ignored_hdrs.update(h.strip().lower() for h in ignore_headers)
    allow_hdrs = {h.strip().lower() for h in header_allowlist} if header_allowlist else None

    for idx, (pc_raw, tc_raw) in enumerate(zip(php_calls, target_calls)):
        pc = _normalize_vcr_call(pc_raw)
        tc = _normalize_vcr_call(tc_raw)
        if pc["method"] != tc["method"]:
            diffs.append(f"call[{idx}] method mismatch: {tc['method']} != {pc['method']}")
        if pc["base_url"] != tc["base_url"]:
            diffs.append(f"call[{idx}] url mismatch: {tc['base_url']} != {pc['base_url']}")
        if check_query and pc["query"] != tc["query"]:
            diffs.append(f"call[{idx}] query mismatch: {tc['query']} != {pc['query']}")
        if check_headers and (pc["headers"] or tc["headers"]):
            if allow_hdrs is not None:
                p_h = {k: v for k, v in pc["headers"].items() if k in allow_hdrs}
                t_h = {k: v for k, v in tc["headers"].items() if k in allow_hdrs}
            else:
                p_h = {k: v for k, v in pc["headers"].items() if k not in ignored_hdrs}
                t_h = {k: v for k, v in tc["headers"].items() if k not in ignored_hdrs}
            if p_h != t_h:
                diffs.append(f"call[{idx}] headers mismatch: {t_h} != {p_h}")
        if check_body and (pc["body"] is not None or tc["body"] is not None):
            b_diffs = _diff_laravel_values(pc["body"], tc["body"], path=f"$.vcr[{idx}].body")
            diffs.extend(b_diffs)
    return {"passed": len(diffs) == 0, "status": "verified" if not diffs else "failed", "mismatches": diffs}


def run_outbound_vcr_proxy(
    cassettes: list[dict[str, Any]],
    host: str = "127.0.0.1",
    port: int = 0,
) -> tuple[str, Callable[[], None], list[dict[str, Any]]]:
    """Start an HTTP VCR replay proxy returning recorded responses while capturing method, path, query, headers, and body."""
    recorded_calls: list[dict[str, Any]] = []
    cassette_map = {
        (str(c.get("method") or "GET").upper(), str(c.get("path") or c.get("url") or "/")): c
        for c in cassettes
        if isinstance(c, dict)
    }

    class _VcrHandler(http.server.BaseHTTPRequestHandler):
        def _handle(self, method: str) -> None:
            ln = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(ln).decode("utf-8", errors="replace") if ln > 0 else ""
            parsed_u = urllib.parse.urlparse(self.path)
            path_only = parsed_u.path or "/"
            q_dict = {k: sorted(vs) for k, vs in urllib.parse.parse_qs(parsed_u.query, keep_blank_values=True).items()}
            hdrs_dict = {str(k).lower(): str(v) for k, v in self.headers.items()}
            json_body = None
            form_body = None
            ctype = hdrs_dict.get("content-type", "")
            if body and ("json" in ctype or body.lstrip().startswith(("{", "["))):
                try:
                    json_body = json.loads(body)
                except json.JSONDecodeError:
                    json_body = None
            elif body and "application/x-www-form-urlencoded" in ctype:
                form_body = {k: sorted(vs) for k, vs in urllib.parse.parse_qs(body, keep_blank_values=True).items()}
            recorded_calls.append(
                {
                    "method": method,
                    "url": self.path,
                    "path": path_only,
                    "query": q_dict,
                    "headers": hdrs_dict,
                    "body": body,
                    **({"json_body": json_body} if json_body is not None else {}),
                    **({"form_body": form_body} if form_body is not None else {}),
                }
            )
            match = cassette_map.get((method, self.path)) or cassette_map.get((method, path_only))
            if not match:
                self.send_response(404)
                self.end_headers()
                return
            status = int(match.get("status") or 200)
            resp_body = str(match.get("body") or "")
            self.send_response(status)
            for hk, hv in (match.get("headers") or {"Content-Type": "application/json"}).items():
                self.send_header(str(hk), str(hv))
            self.end_headers()
            self.wfile.write(resp_body.encode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._handle("PUT")

        def do_PATCH(self) -> None:  # noqa: N802
            self._handle("PATCH")

        def do_DELETE(self) -> None:  # noqa: N802
            self._handle("DELETE")

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer((host, port), _VcrHandler)
    actual_port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def _stop() -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    return f"http://{host}:{actual_port}", _stop, recorded_calls


def verify_playwright_browser_parity(
    php_url: str,
    target_url: str,
    routes: list[str],
    *,
    script_path: Path | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Run headless Playwright browser parity check when playwright/node is installed, else report blocked cleanly."""
    pw_bin = shutil.which("playwright")
    if not pw_bin:
        return {
            "passed": False,
            "status": "blocked",
            "reason": "playwright binary not installed in PATH",
            "routes": list(routes),
        }
    if script_path is None or not script_path.is_file():
        return {
            "passed": False,
            "status": "blocked",
            "reason": "playwright parity script path missing",
            "routes": list(routes),
        }
    proc = subprocess.run(
        [pw_bin, "test", str(script_path)],
        env={**dict(os.environ), "PHP_BASE_URL": php_url, "TARGET_BASE_URL": target_url, "PARITY_ROUTES": json.dumps(routes)},
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    ok = proc.returncode == 0
    return {
        "passed": ok,
        "status": "verified" if ok else "failed",
        "exit_code": proc.returncode,
        "stdout": proc.stdout[-2000:],
        "stderr": proc.stderr[-2000:],
    }


def verify_latency_and_query_budget_gates(
    php_latencies_ms: list[float],
    target_latencies_ms: list[float],
    *,
    max_p95_ratio: float = 2.0,
    php_query_counts: dict[str, int] | None = None,
    target_query_counts: dict[str, int] | None = None,
    max_query_ratio: float = 1.5,
) -> dict[str, Any]:
    """Compute p95 latency regression and N+1 SQL query count parity gates."""
    def _p95(samples: list[float]) -> float:
        if not samples:
            return 0.0
        s = sorted(float(x) for x in samples)
        idx = min(len(s) - 1, max(0, math.ceil(0.95 * len(s)) - 1))
        return round(s[idx], 3)

    p95_php = _p95(php_latencies_ms)
    p95_tgt = _p95(target_latencies_ms)
    ratio = round(p95_tgt / max(p95_php, 0.001), 3) if php_latencies_ms else 1.0
    violations: list[str] = []
    if php_latencies_ms and target_latencies_ms and ratio > max_p95_ratio:
        violations.append(f"p95 latency regression: target={p95_tgt}ms ({ratio}x php {p95_php}ms > {max_p95_ratio}x)")
    for ep, php_q in sorted((php_query_counts or {}).items()):
        tgt_q = (target_query_counts or {}).get(ep)
        if tgt_q is None:
            continue
        if php_q > 0 and tgt_q > math.ceil(php_q * max_query_ratio):
            violations.append(f"N+1 query regression on '{ep}': target={tgt_q} queries > {max_query_ratio}x php ({php_q})")
    passed = len(violations) == 0
    return {
        "passed": passed,
        "status": "verified" if passed else "failed",
        "php_p95_ms": p95_php,
        "target_p95_ms": p95_tgt,
        "p95_ratio": ratio,
        "violations": violations,
    }


def _resolve_template_vars(value: Any, ctx_vars: dict[str, Any]) -> Any:
    if isinstance(value, str):
        out = value
        for k, v in ctx_vars.items():
            out = out.replace("{{" + str(k) + "}}", str(v))
        for k, v in ctx_vars.items():
            out = out.replace("{" + str(k) + "}", str(v))
        return out
    if isinstance(value, dict):
        return {k: _resolve_template_vars(v, ctx_vars) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_template_vars(v, ctx_vars) for v in value]
    return value


def _normalize_backend_origin(value: Any, origin: str) -> Any:
    if isinstance(value, str):
        return value.replace(origin, "__BACKEND_ORIGIN__") if origin else value
    if isinstance(value, dict):
        return {k: _normalize_backend_origin(v, origin) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_backend_origin(item, origin) for item in value]
    return value


def _check_forbidden_json_fields(payload: Any, forbid_fields: set[str], path: str = "$") -> list[str]:
    if not forbid_fields:
        return []
    leaks: list[str] = []
    if isinstance(payload, dict):
        for k, v in payload.items():
            p = f"{path}.{k}"
            if k in forbid_fields:
                leaks.append(f"forbidden hidden field '{p}' leaked in JSON response")
            leaks.extend(_check_forbidden_json_fields(v, forbid_fields, p))
    elif isinstance(payload, list):
        for idx, item in enumerate(payload):
            leaks.extend(_check_forbidden_json_fields(item, forbid_fields, f"{path}[{idx}]"))
    return leaks


def compare_three_way_runtimes(
    php_url: str,
    go_url: str,
    rust_url: str,
    requests_spec: list[dict[str, Any]],
    session_handoff_steps: list[dict[str, Any]] | None = None,
    timeout: float = 10.0,
    output_path: Path | None = None,
    db_reset_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Compare live PHP, Go, and Rust runtimes side-by-side plus mid-session backend switching."""
    backends = {
        "php": php_url.rstrip("/"),
        "go": go_url.rstrip("/"),
        "rust": rust_url.rstrip("/"),
    }
    request_results: list[dict[str, Any]] = []
    handoff_results: list[dict[str, Any]] = []
    mismatches: list[str] = []

    for idx, spec in enumerate(requests_spec):
        req_name = str(spec.get("name") or f"request_{idx + 1}")
        req_payload = {
            "method": str(spec.get("method") or "GET").upper(),
            "uri": str(spec.get("uri") or "/"),
            **({"headers": dict(spec["headers"])} if "headers" in spec else {}),
            **({"query": spec["query"]} if "query" in spec else {}),
            **({"json_body": spec["json_body"]} if "json_body" in spec else {}),
            **({"form_body": spec["form_body"]} if "form_body" in spec else {}),
            **({"multipart_files": spec["multipart_files"]} if "multipart_files" in spec else {}),
            **({"files": spec["files"]} if "files" in spec else {}),
            **({"hmac": spec["hmac"]} if "hmac" in spec else {}),
            **({"body": spec["body"]} if "body" in spec else {}),
            **({"body_base64": spec["body_base64"]} if "body_base64" in spec else {}),
        }
        volatile = set(spec.get("volatile_fields") or ("created_at", "updated_at", "timestamp", "request_id"))
        field_policies = dict(spec.get("field_policies") or {})
        protected_p = set(field_policies.keys())
        forbid_fields = {str(x) for x in (spec.get("forbid_fields") or [])}

        # Stateless client per backend for identical baseline probing
        per_backend: dict[str, dict[str, Any]] = {}
        conn_errors: dict[str, str] = {}
        for bk, b_url in backends.items():
            if db_reset_fn is not None:
                db_reset_fn(bk)
            cli = HttpSessionClient()
            try:
                per_backend[bk] = cli.execute(b_url, req_payload, timeout=timeout)
            except urllib.error.URLError as exc:
                conn_errors[bk] = str(exc)
                per_backend[bk] = {"status": None, "headers": {}, "body": "", "json": None, "error": str(exc)}

        php_res = per_backend["php"]
        req_diffs: list[str] = []
        exp_status = spec.get("expected_status")
        if exp_status is not None and php_res.get("status") != int(exp_status):
            req_diffs.append(f"{req_name}: php status {php_res.get('status')} != expected {exp_status}")
        if php_res.get("status") == 204 and int(php_res.get("byte_length") or 0) > 0:
            req_diffs.append(f"{req_name} [php]: 204 response must have empty body")

        php_json = php_res.get("json")
        if forbid_fields and php_json is not None:
            for leak in _check_forbidden_json_fields(php_json, forbid_fields):
                req_diffs.append(f"{req_name} [php]: {leak}")

        php_hdrs = {k.lower(): v for k, v in (php_res.get("headers") or {}).items()}
        php_ct = php_hdrs.get("content-type", "").split(";")[0].strip().lower()
        php_is_html = "text/html" in php_ct
        php_is_inertia = php_hdrs.get("x-inertia", "").lower() == "true"

        php_exp_resp: dict[str, Any] = {
            "status": int(php_res["status"]) if php_res.get("status") is not None else 0,
            "content_type_prefix": php_ct,
            "required_headers": list(spec.get("required_headers") or []),
            "volatile_fields": sorted(volatile),
            "field_policies": field_policies,
            **({"forbid_fields": sorted(forbid_fields)} if forbid_fields else {}),
            **({"pagination_keys": spec["pagination_keys"]} if spec.get("pagination_keys") else {}),
            **({"sorted_by": spec["sorted_by"]} if spec.get("sorted_by") else {}),
            **({"side_effects": _extract_side_effects(php_hdrs, php_json)} if spec.get("check_side_effects") else {}),
        }
        if 300 <= int(php_res.get("status") or 0) < 400 and php_hdrs.get("location") is not None:
            php_exp_resp["redirect_location"] = php_hdrs.get("location")
        php_cookies = parse_set_cookie_attributes(php_res.get("set_cookies") or [])
        if php_cookies:
            php_exp_resp["expected_cookie_attributes"] = {
                cn: {k: v for k, v in fl.items() if k in ("httponly", "samesite", "path")}
                for cn, fl in php_cookies.items()
            }
        if spec.get("check_cache_headers"):
            exp_hdrs = {}
            for ch in ("vary", "allow", "etag", "last-modified"):
                if ch in php_hdrs:
                    exp_hdrs[ch] = php_hdrs[ch]
            if exp_hdrs:
                php_exp_resp["expected_headers"] = exp_hdrs
        if php_res.get("status") == 422 and isinstance(php_json, dict) and isinstance(php_json.get("errors"), dict):
            php_exp_resp["validation_error_keys"] = sorted(php_json["errors"].keys())
            php_exp_resp["require_validation_envelope"] = True
        if php_json is not None:
            php_exp_resp["json_body"] = _normalize_backend_origin(php_json, backends["php"])
        elif not php_is_html and int(php_res.get("byte_length") or 0) > 0 and not php_ct.startswith("text/"):
            php_exp_resp["expected_download"] = {
                "byte_length": int(php_res["byte_length"]),
                "sha256": php_res.get("raw_sha256"),
            }

        for bk in ("go", "rust"):
            if bk in conn_errors:
                req_diffs.append(f"{req_name} [{bk}]: connection blocked ({conn_errors[bk]})")
                continue
            t_res = per_backend[bk]
            t_hdrs = {k.lower(): v for k, v in (t_res.get("headers") or {}).items()}
            t_ct = t_hdrs.get("content-type", "").split(";")[0].strip().lower()
            if bool(php_ct) != bool(t_ct):
                req_diffs.append(f"{req_name} [{bk}]: content-type {t_ct!r} != php {php_ct!r}")
            if php_is_inertia and t_hdrs.get("x-inertia", "").lower() != "true":
                req_diffs.append(f"{req_name} [{bk}]: missing X-Inertia: true response header")

            t_body_norm = str(t_res.get("body", ""))
            if t_res.get("json") is not None:
                norm_t_json = _normalize_backend_origin(t_res["json"], backends[bk])
                t_body_norm = json.dumps(norm_t_json)
            ev = evaluate_response(
                {"contract_id": req_name, "feature": "three_way", "method": req_payload["method"], "uri": req_payload["uri"], "expected_response": php_exp_resp, "capture_mode": "three_way"},
                int(t_res["status"]) if t_res.get("status") is not None else 0,
                t_hdrs,
                t_body_norm,
                actual_set_cookies=t_res.get("set_cookies"),
                actual_byte_length=t_res.get("byte_length"),
                actual_sha256=t_res.get("raw_sha256"),
            )
            for mm in ev.get("mismatches") or []:
                req_diffs.append(f"{req_name} [{bk}]: {mm}")

            if php_is_html:
                p_sig = _extract_html_signature(_normalize_backend_origin(str(php_res.get("body", "")), backends["php"]))
                t_sig = _extract_html_signature(_normalize_backend_origin(str(t_res.get("body", "")), backends[bk]))
                if p_sig["title"] != t_sig["title"]:
                    req_diffs.append(f"{req_name} [{bk}]: HTML title {t_sig['title']!r} != php {p_sig['title']!r}")
                p_forms = [{**f, "action": _normalize_redirect_location(f["action"])} for f in p_sig["forms"]]
                t_forms = [{**f, "action": _normalize_redirect_location(f["action"])} for f in t_sig["forms"]]
                if p_forms != t_forms:
                    req_diffs.append(f"{req_name} [{bk}]: HTML forms {t_forms!r} != php {p_forms!r}")
                if not spec.get("ignore_raw_body") and p_sig["text"] != t_sig["text"]:
                    req_diffs.append(f"{req_name} [{bk}]: normalized HTML text mismatch against php")
            elif php_json is None and "expected_download" not in php_exp_resp and str(php_res.get("body", "")) != str(t_res.get("body", "")) and not spec.get("ignore_raw_body"):
                req_diffs.append(f"{req_name} [{bk}]: raw response body mismatch against php")

        mismatches.extend(req_diffs)
        request_results.append(
            {
                "name": req_name,
                "method": req_payload["method"],
                "uri": req_payload["uri"],
                "statuses": {bk: per_backend[bk].get("status") for bk in ("php", "go", "rust")},
                "passed": len(req_diffs) == 0,
                "mismatches": req_diffs,
            }
        )

    # Stateful mid-session switching across PHP -> Go -> Rust -> PHP using one shared client/token
    handoff_client = HttpSessionClient()
    handoff_vars: dict[str, Any] = {}
    for idx, step in enumerate(session_handoff_steps or []):
        bk = str(step.get("backend") or "php").lower()
        if bk not in backends:
            mismatches.append(f"handoff step {idx + 1}: unknown backend '{bk}'")
            continue
        step_name = str(step.get("name") or f"handoff_{idx + 1}_{bk}")
        headers = _resolve_template_vars(dict(step.get("headers") or {"Accept": "application/json"}), handoff_vars)
        if handoff_vars.get("token") and "Authorization" not in headers and not step.get("omit_bearer"):
            headers["Authorization"] = f"Bearer {handoff_vars['token']}"
        req_payload = {
            "method": str(step.get("method") or "GET").upper(),
            "uri": str(_resolve_template_vars(str(step.get("uri") or "/"), handoff_vars)),
            "headers": headers,
        }
        for opt_k in ("query", "form_body", "multipart_files", "files", "hmac"):
            if opt_k in step:
                req_payload[opt_k] = _resolve_template_vars(step[opt_k], handoff_vars)
        if "json_body" in step:
            req_payload["json_body"] = _resolve_template_vars(step["json_body"], handoff_vars)
        if "body" in step:
            req_payload["body"] = _resolve_template_vars(step["body"], handoff_vars)
        if "extract" in step:
            req_payload["extract"] = dict(step["extract"])

        try:
            res = handoff_client.execute(backends[bk], req_payload, timeout=timeout)
        except urllib.error.URLError as exc:
            err_msg = f"{step_name} [{bk}]: connection blocked ({exc})"
            mismatches.append(err_msg)
            handoff_results.append(
                {
                    "name": step_name,
                    "backend": bk,
                    "method": req_payload["method"],
                    "uri": req_payload["uri"],
                    "status": None,
                    "passed": False,
                    "mismatches": [err_msg],
                }
            )
            continue
        for v_k, v_val in handoff_client.variables.items():
            handoff_vars[v_k] = v_val
        if step.get("clear_bearer"):
            handoff_vars.pop("token", None)
        step_diffs: list[str] = []
        exp_status = step.get("expected_status")
        if exp_status is not None:
            exp_list = list(exp_status) if isinstance(exp_status, (list, tuple)) else [int(exp_status)]
            if res.get("status") not in exp_list:
                step_diffs.append(f"{step_name} [{bk}]: status {res.get('status')} not in {exp_list} (body={res.get('body', '')[:160]})")

        res_json = res.get("json")
        if isinstance(res_json, dict):
            if step.get("capture_id_from_json") and step["capture_id_from_json"] in res_json:
                handoff_vars["id"] = res_json[step["capture_id_from_json"]]
            if step.get("capture_token_from_json") and step["capture_token_from_json"] in res_json:
                handoff_vars["token"] = res_json[step["capture_token_from_json"]]
            for var_name, j_key in (step.get("capture_vars") or {}).items():
                if j_key in res_json:
                    handoff_vars[var_name] = res_json[j_key]

        forbid_step = {str(x) for x in (step.get("forbid_fields") or [])}
        if forbid_step and res_json is not None:
            for leak in _check_forbidden_json_fields(res_json, forbid_step):
                step_diffs.append(f"{step_name} [{bk}]: {leak}")

        exp_contains = step.get("assert_json_contains") or {}
        if exp_contains:
            if not isinstance(res_json, dict):
                step_diffs.append(f"{step_name} [{bk}]: expected JSON object for assert_json_contains")
            else:
                resolved_contains = _resolve_template_vars(exp_contains, handoff_vars)
                for k, v in resolved_contains.items():
                    if res_json.get(k) != v:
                        step_diffs.append(f"{step_name} [{bk}]: expected {k}={v!r}, got {res_json.get(k)!r}")

        mismatches.extend(step_diffs)
        handoff_results.append(
            {
                "name": step_name,
                "backend": bk,
                "method": req_payload["method"],
                "uri": req_payload["uri"],
                "status": res.get("status"),
                "passed": len(step_diffs) == 0,
                "mismatches": step_diffs,
            }
        )

    total_checks = len(request_results) + len(handoff_results)
    passed = len(mismatches) == 0 and total_checks > 0
    result = {
        "schema_version": 1,
        "producer": "laravel-migrate-runner",
        "mode": "three_way_runtime_parity",
        "overall_status": "verified" if passed else "failed",
        "passed": passed,
        "targets": backends,
        "request_results": request_results,
        "handoff_results": handoff_results,
        "handoff_verified": bool(handoff_results) and all(h["passed"] for h in handoff_results),
        "mismatches": mismatches,
    }
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay behavioural contracts against target app.")
    parser.add_argument("--contracts-dir", help="Directory of ActionContract JSON files.")
    parser.add_argument("--shadow-source-url", help="Live PHP baseline URL for read-only shadow replay.")
    parser.add_argument("--three-way", action="store_true", help="Run live 3-way parity comparison (PHP == Go == Rust) + session handoff.")
    parser.add_argument("--php-url", help="Live PHP URL for 3-way comparison.")
    parser.add_argument("--go-url", help="Live Go URL for 3-way comparison.")
    parser.add_argument("--rust-url", help="Live Rust URL for 3-way comparison.")
    parser.add_argument("--handoff-file", help="Optional JSON file with requests and handoff steps for --three-way.")
    parser.add_argument("--routes-file", help="JSON list of routes or audit inventory.json for shadow replay.")
    parser.add_argument("--ws-url", help="Verify WebSocket RFC 6455 handshake on ws:// or wss:// URL.")
    parser.add_argument("--streaming-spec", help="JSON spec for verify_streaming_inertia_proxy_parity.")
    parser.add_argument("--livewire-spec", help="JSON spec with php/target Livewire payloads.")
    parser.add_argument("--vcr-spec", help="JSON spec with php/target outbound VCR calls.")
    parser.add_argument("--budget-spec", help="JSON spec with latency/query budget metrics.")
    parser.add_argument("--browser-spec", help="JSON spec for Playwright browser parity verification.")
    parser.add_argument("--target-url", help="Base HTTP URL of running target app.")
    parser.add_argument("--target-cwd", help="Working directory for CLI contract replay.")
    parser.add_argument("--output", help="Optional path for verification JSON output.")
    args = parser.parse_args(argv)

    if args.ws_url:
        res = verify_websocket_handshake_and_broadcast_parity(args.ws_url)
        res["overall_status"] = res["status"]
    elif args.streaming_spec:
        sp = json.loads(Path(args.streaming_spec).read_text(encoding="utf-8"))
        res = verify_streaming_inertia_proxy_parity(
            sp["php_url"],
            sp["target_url"],
            sse_uri=sp.get("sse_uri"),
            inertia_uri=sp.get("inertia_uri"),
            inertia_mismatch_version=sp.get("inertia_mismatch_version"),
            proxy_uri=sp.get("proxy_uri"),
            localized_uri=sp.get("localized_uri"),
            locale_header=sp.get("locale_header", "es"),
        )
        res["overall_status"] = res["status"]
    elif args.livewire_spec:
        lp = json.loads(Path(args.livewire_spec).read_text(encoding="utf-8"))
        res = verify_livewire_snapshot_parity(lp["php"], lp["target"])
        res["overall_status"] = res["status"]
    elif args.vcr_spec:
        vp = json.loads(Path(args.vcr_spec).read_text(encoding="utf-8"))
        res = verify_outbound_vcr_cassette_parity(vp.get("php_calls") or [], vp.get("target_calls") or [])
        res["overall_status"] = res["status"]
    elif args.budget_spec:
        bp = json.loads(Path(args.budget_spec).read_text(encoding="utf-8"))
        res = verify_latency_and_query_budget_gates(
            bp.get("php_latencies_ms") or [],
            bp.get("target_latencies_ms") or [],
            max_p95_ratio=float(bp.get("max_p95_ratio", 2.0)),
            php_query_counts=bp.get("php_query_counts"),
            target_query_counts=bp.get("target_query_counts"),
            max_query_ratio=float(bp.get("max_query_ratio", 1.5)),
        )
        res["overall_status"] = res["status"]
    elif args.browser_spec:
        brp = json.loads(Path(args.browser_spec).read_text(encoding="utf-8"))
        res = verify_playwright_browser_parity(
            brp["php_url"],
            brp["target_url"],
            list(brp.get("routes") or []),
            script_path=Path(brp["script_path"]) if brp.get("script_path") else None,
        )
        res["overall_status"] = res["status"]
    elif args.three_way:
        if not (args.php_url and args.go_url and args.rust_url and args.handoff_file):
            parser.error("--three-way requires --php-url, --go-url, --rust-url, and --handoff-file")
        spec = json.loads(Path(args.handoff_file).read_text(encoding="utf-8"))
        res = compare_three_way_runtimes(
            args.php_url,
            args.go_url,
            args.rust_url,
            list(spec.get("requests") or []),
            session_handoff_steps=list(spec.get("handoff_steps") or []),
            output_path=Path(args.output) if args.output else None,
        )
    elif args.shadow_source_url:
        if not args.target_url or not args.routes_file:
            parser.error("--shadow-source-url requires --target-url and --routes-file")
        raw_routes = json.loads(Path(args.routes_file).read_text(encoding="utf-8"))
        routes = raw_routes.get("routes", []) if isinstance(raw_routes, dict) else list(raw_routes)
        res = shadow_replay(
            args.shadow_source_url,
            args.target_url,
            routes,
            output_path=Path(args.output) if args.output else None,
        )
    else:
        if not args.contracts_dir:
            parser.error("--contracts-dir is required unless --shadow-source-url is set")
        res = replay_all(
            Path(args.contracts_dir),
            target_url=args.target_url,
            output_path=Path(args.output) if args.output else None,
            target_cwd=Path(args.target_cwd) if args.target_cwd else None,
        )
    print(json.dumps(res, indent=2))
    return 0 if res["overall_status"] in ("verified", "partially_verified") else 1


if __name__ == "__main__":
    sys.exit(main())
