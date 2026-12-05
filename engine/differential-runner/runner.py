#!/usr/bin/env python3
"""M3 Differential Contract Replay Runner."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ENGINE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE_DIR / "contract-store"))
sys.path.insert(0, str(ENGINE_DIR / "behaviour-capture"))

from capture import infer_json_schema  # noqa: E402
from contracts import load_contracts  # noqa: E402


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _strip_volatile(value: Any, volatile_fields: set[str]) -> Any:
    if isinstance(value, dict):
        return {
            k: _strip_volatile(v, volatile_fields)
            for k, v in sorted(value.items())
            if k not in volatile_fields
        }
    if isinstance(value, list):
        return [_strip_volatile(item, volatile_fields) for item in value]
    return value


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
            return [f"{path}: expected array, got {actual!r}"]
        if expected and expected[0] != "any" and actual and actual[0] != "any":
            diffs.extend(compare_schema(expected[0], actual[0], f"{path}[0]"))
        return diffs
    if expected != actual and not (expected == "number" and actual == "integer"):
        diffs.append(f"{path}: expected type '{expected}', got '{actual}'")
    return diffs


def evaluate_response(
    contract: dict[str, Any],
    actual_status: int,
    actual_headers: dict[str, str],
    actual_body: str,
) -> dict[str, Any]:
    """Evaluate a target HTTP response against an ActionContract."""
    expected_resp = contract.get("expected_response") or {}
    expected_status = int(expected_resp.get("status", contract.get("expected_status", 200)))
    volatile = set(expected_resp.get("volatile_fields") or [])
    mismatches: list[str] = []

    if actual_status != expected_status:
        mismatches.append(f"status mismatch: expected {expected_status}, got {actual_status}")

    expected_redirect = expected_resp.get("redirect_location")
    if expected_redirect is not None:
        actual_loc = actual_headers.get("location")
        if actual_loc != expected_redirect:
            mismatches.append(
                f"redirect mismatch: expected {expected_redirect!r}, got {actual_loc!r}"
            )

    expected_ct = expected_resp.get("content_type_prefix")
    if expected_ct:
        actual_ct = actual_headers.get("content-type", "").split(";")[0].strip()
        if actual_ct and actual_ct != expected_ct:
            mismatches.append(f"content-type mismatch: expected {expected_ct}, got {actual_ct}")

    parsed_actual: Any = None
    if expected_resp.get("json_schema") is not None or expected_resp.get("json_body") is not None or expected_resp.get("validation_error_keys"):
        try:
            parsed_actual = json.loads(actual_body)
        except json.JSONDecodeError:
            mismatches.append("expected JSON response body, got non-JSON payload")

    if parsed_actual is not None:
        if expected_resp.get("json_schema") is not None:
            actual_schema = infer_json_schema(parsed_actual)
            mismatches.extend(compare_schema(expected_resp["json_schema"], actual_schema))

        if expected_resp.get("json_body") is not None:
            norm_exp = _strip_volatile(expected_resp["json_body"], volatile)
            norm_act = _strip_volatile(parsed_actual, volatile)
            if norm_exp != norm_act:
                mismatches.append("JSON body mismatch on non-volatile fields")

        exp_val_keys = sorted(expected_resp.get("validation_error_keys") or [])
        if exp_val_keys and actual_status == 422:
            errors_obj = parsed_actual.get("errors") if isinstance(parsed_actual, dict) else None
            act_val_keys = sorted(errors_obj.keys()) if isinstance(errors_obj, dict) else []
            missing_keys = sorted(set(exp_val_keys) - set(act_val_keys))
            if missing_keys:
                mismatches.append(f"missing validation error keys: {missing_keys}")

    status = "verified" if not mismatches else "failed"
    if status == "verified" and contract.get("capture_mode") == "static_audit":
        status = "partially_verified"

    return {
        "contract_id": contract.get("contract_id"),
        "feature": contract.get("feature"),
        "method": contract.get("method"),
        "uri": contract.get("uri"),
        "status": status,
        "actual_status": actual_status,
        "expected_status": expected_status,
        "mismatches": mismatches,
    }


def replay_contract_http(
    base_url: str,
    contract: dict[str, Any],
    timeout: float = 10.0,
) -> dict[str, Any]:
    req_spec = contract.get("request") or {}
    method = str(req_spec.get("method") or contract.get("method", "GET")).upper()
    uri = str(req_spec.get("uri") or contract.get("uri", "/"))
    url = urllib.parse.urljoin(base_url.rstrip("/") + "/", uri.lstrip("/"))
    query = req_spec.get("query") or {}
    if query:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{urllib.parse.urlencode(query)}"

    headers = {
        k: v
        for k, v in (req_spec.get("headers") or {}).items()
        if v != "<redacted>"
    }
    body_bytes: bytes | None = None
    if req_spec.get("json_body") is not None:
        body_bytes = json.dumps(req_spec["json_body"]).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    elif req_spec.get("form_body") is not None:
        body_bytes = urllib.parse.urlencode(req_spec["form_body"]).encode("utf-8")
        headers.setdefault("Content-Type", "application/x-www-form-urlencoded")

    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)

    try:
        with opener.open(req, timeout=timeout) as resp:
            status = resp.status
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        with err:
            status = err.code
            resp_headers = {k.lower(): v for k, v in err.headers.items()}
            body = err.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as err:
        return {
            "contract_id": contract.get("contract_id"),
            "feature": contract.get("feature"),
            "method": method,
            "uri": uri,
            "status": "blocked",
            "mismatches": [f"target unreachable: {err.reason}"],
        }

    return evaluate_response(contract, status, resp_headers, body)


def replay_all(
    contracts_dir: Path,
    target_url: str,
    output_path: Path | None = None,
) -> dict[str, Any]:
    contracts = load_contracts(contracts_dir)
    if not contracts:
        summary = {
            "overall_status": "unverified",
            "total": 0,
            "counts": {},
            "results": [],
        }
    else:
        results = [replay_contract_http(target_url, c) for c in contracts]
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

        summary = {
            "overall_status": overall,
            "total": len(results),
            "counts": counts,
            "results": results,
        }

    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay behavioural contracts against target URL.")
    parser.add_argument("--contracts-dir", required=True)
    parser.add_argument("--target-url", required=True)
    parser.add_argument("--output", help="Optional path for verification JSON output.")
    args = parser.parse_args(argv)

    res = replay_all(
        Path(args.contracts_dir),
        args.target_url,
        Path(args.output) if args.output else None,
    )
    print(json.dumps(res, indent=2))
    return 0 if res["overall_status"] in ("verified", "partially_verified") else 1


if __name__ == "__main__":
    sys.exit(main())
