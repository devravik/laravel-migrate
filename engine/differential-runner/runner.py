#!/usr/bin/env python3
"""M3 Differential Replay Runner for HTTP, multi-step workflows, and CLI contracts."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.error
from pathlib import Path
from typing import Any

ENGINE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE_DIR / "contract-store"))
sys.path.insert(0, str(ENGINE_DIR / "behaviour-capture"))

from capture import _extract_side_effects, infer_json_schema  # noqa: E402
from contracts import HttpSessionClient, load_contracts  # noqa: E402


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
    """Evaluate a target HTTP response against an ActionContract or workflow step."""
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
    needs_json = (
        expected_resp.get("json_schema") is not None
        or expected_resp.get("json_body") is not None
        or bool(expected_resp.get("validation_error_keys"))
        or bool(expected_resp.get("side_effects"))
    )
    if needs_json:
        try:
            parsed_actual = json.loads(actual_body)
        except json.JSONDecodeError:
            if expected_resp.get("json_schema") is not None or expected_resp.get("json_body") is not None:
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

    expected_effects = sorted(expected_resp.get("side_effects") or [])
    if expected_effects:
        actual_effects = _extract_side_effects(actual_headers, parsed_actual)
        missing_fx = sorted(set(expected_effects) - set(actual_effects))
        if missing_fx:
            mismatches.append(f"missing expected side effects: {missing_fx}")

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
    parser = argparse.ArgumentParser(description="Replay behavioural contracts against target app.")
    parser.add_argument("--contracts-dir", required=True)
    parser.add_argument("--target-url", help="Base HTTP URL of running target app.")
    parser.add_argument("--target-cwd", help="Working directory for CLI contract replay.")
    parser.add_argument("--output", help="Optional path for verification JSON output.")
    args = parser.parse_args(argv)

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
