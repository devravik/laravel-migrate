#!/usr/bin/env python3
"""M3 Behaviour Capture: static synthesis, HTTP, multi-step workflows, and CLI contracts."""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ENGINE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE_DIR / "contract-store"))

from contracts import (  # noqa: E402
    ActionContract,
    HttpSessionClient,
    parse_set_cookie_attributes,
    save_contract,
    write_contract_index,
)


RULE_KEY_RE = re.compile(r"['\"]([a-zA-Z0-9_.*-]+)['\"]\s*=>")


def infer_json_schema(value: Any) -> Any:
    """Infer lightweight structural JSON schema for parity assertions."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        if not value:
            return ["any"]
        return [infer_json_schema(value[0])]
    if isinstance(value, dict):
        return {k: infer_json_schema(v) for k, v in sorted(value.items())}
    return "unknown"


def _slug_feature(uri: str) -> str:
    clean = uri.strip("/").split("?")[0]
    if not clean:
        return "root"
    parts = [p for p in clean.split("/") if p and not p.startswith("{")]
    if parts and parts[0] in ("api", "v1", "v2") and len(parts) > 1:
        parts = parts[1:]
    return re.sub(r"[^a-z0-9_]+", "_", (parts[0] if parts else "root").lower()).strip("_") or "root"


def _extract_validation_fields(
    source_dir: Path,
    request_files: list[str],
    inventory: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    fields_by_feature: dict[str, list[str]] = {}
    if isinstance(inventory, dict):
        req_rules = inventory.get("request_rules") or {}
        if isinstance(req_rules, dict):
            for req_rel, r_map in req_rules.items():
                if not isinstance(r_map, dict):
                    continue
                stem = Path(str(req_rel)).stem.lower()
                keys = sorted({str(k).split(".")[0] for k in r_map.keys() if str(k).strip()})
                if keys:
                    fields_by_feature[stem] = sorted(set(fields_by_feature.get(stem, [])) | set(keys))
        req_meta = inventory.get("request_metadata") or {}
        if isinstance(req_meta, dict):
            for req_rel, meta in req_meta.items():
                if not isinstance(meta, dict):
                    continue
                stem = Path(str(req_rel)).stem.lower()
                r_keys = list((meta.get("rules") or {}).keys()) if isinstance(meta.get("rules"), dict) else []
                if r_keys:
                    clean_keys = sorted({str(k).split(".")[0] for k in r_keys if str(k).strip()})
                    fields_by_feature[stem] = sorted(set(fields_by_feature.get(stem, [])) | set(clean_keys))
    for rel in request_files:
        stem = Path(rel).stem.lower()
        if stem in fields_by_feature:
            continue
        fpath = source_dir / rel
        if not fpath.is_file():
            continue
        text = fpath.read_text(encoding="utf-8", errors="replace")
        m_rules = re.search(r"function\s+rules\s*\([^)]*\)[^{]*\{(.*)", text, re.DOTALL)
        scan_slice = m_rules.group(1) if m_rules else text
        # Stop before messages() / attributes() if present in the same class
        m_next = re.search(r"\bfunction\s+(?:messages|attributes|withValidator|passedValidation)\s*\(", scan_slice)
        if m_next:
            scan_slice = scan_slice[: m_next.start()]
        keys = sorted({k for k in RULE_KEY_RE.findall(scan_slice) if "." not in k})
        if keys:
            fields_by_feature[stem] = keys
    return fields_by_feature


def _extract_side_effects(headers: dict[str, str], parsed_json: Any) -> list[str]:
    effects: list[str] = []
    for h_key in (
        "x-dispatched-jobs",
        "x-dispatched-events",
        "x-dispatched-mails",
        "x-dispatched-notifications",
        "x-dispatched-webhooks",
    ):
        raw = headers.get(h_key)
        if raw:
            effects.extend(item.strip() for item in raw.split(",") if item.strip())
    if isinstance(parsed_json, dict):
        meta = parsed_json.get("_meta")
        if isinstance(meta, dict):
            for k in (
                "dispatched_jobs",
                "dispatched_events",
                "mails",
                "notifications",
                "webhooks",
                "side_effects",
            ):
                vals = meta.get(k)
                if isinstance(vals, list):
                    effects.extend(str(v) for v in vals)
    return sorted(set(effects))


def _build_expected_response(
    exec_res: dict[str, Any],
    scenario: dict[str, Any],
) -> dict[str, Any]:
    status = int(exec_res["status"])
    headers = exec_res["headers"]
    parsed_json = exec_res["json"]
    content_type = headers.get("content-type", "")

    validation_keys: list[str] = []
    require_validation_envelope = False
    if status == 422 and isinstance(parsed_json, dict):
        errors = parsed_json.get("errors")
        if isinstance(errors, dict):
            validation_keys = sorted(str(k) for k in errors.keys())
        require_validation_envelope = "message" in parsed_json and isinstance(errors, dict)

    pagination_keys: list[str] = []
    if isinstance(parsed_json, dict) and isinstance(parsed_json.get("data"), list):
        if {"data", "links", "meta"}.issubset(parsed_json.keys()):
            pagination_keys = ["data", "links", "meta"]
        elif {"data", "current_page"}.issubset(parsed_json.keys()):
            pagination_keys = ["current_page", "data"]

    tracked_headers = (
        "cache-control",
        "access-control-allow-origin",
        "access-control-allow-credentials",
        "x-ratelimit-limit",
        "retry-after",
        "x-inertia",
    )
    req_headers = sorted({str(h).lower() for h in (scenario.get("required_headers") or [])})
    expected_headers: dict[str, str] = {}
    for h in sorted(set(tracked_headers) | set(req_headers)):
        if h in headers:
            expected_headers[h] = headers[h]

    cookie_attrs = parse_set_cookie_attributes(exec_res.get("set_cookies") or [])

    ct_base = content_type.split(";")[0].strip().lower()
    expected_download: dict[str, Any] | None = None
    if headers.get("content-disposition") or ct_base in (
        "application/pdf",
        "text/csv",
        "application/octet-stream",
        "application/zip",
    ) or ct_base.startswith("image/"):
        csv_headers: list[str] = []
        if ct_base == "text/csv":
            rows = list(csv.reader(io.StringIO(exec_res.get("body") or "")))
            if rows:
                csv_headers = rows[0]
        expected_download = {
            "content_disposition": headers.get("content-disposition"),
            "byte_length": exec_res.get("byte_length"),
            "sha256": exec_res.get("raw_sha256") if scenario.get("verify_exact_bytes") else None,
            "csv_headers": csv_headers,
        }

    expected_html: dict[str, Any] | None = None
    if ct_base == "text/html":
        html_raw = exec_res.get("body") or ""
        title_m = re.search(r"<title[^>]*>(.*?)</title>", html_raw, re.IGNORECASE | re.DOTALL)
        form_actions = re.findall(r'<form\b[^>]*action=["\']([^"\']*)["\']', html_raw, re.IGNORECASE)
        expected_html = {
            "title": re.sub(r"\s+", " ", title_m.group(1)).strip() if title_m else None,
            "form_actions": form_actions,
            "forbid_text": ["Whoops!", "Stack trace:", "Fatal error:"],
        }

    return {
        "status": status,
        "content_type_prefix": content_type.split(";")[0].strip(),
        "redirect_location": headers.get("location"),
        "json_schema": infer_json_schema(parsed_json) if parsed_json is not None else None,
        "json_body": parsed_json,
        "expected_html": expected_html,
        "validation_error_keys": validation_keys,
        "require_validation_envelope": require_validation_envelope,
        "pagination_keys": pagination_keys,
        "required_headers": req_headers,
        "expected_headers": expected_headers,
        "expected_cookie_attributes": cookie_attrs,
        "expected_download": expected_download,
        "side_effects": _extract_side_effects(headers, parsed_json),
        "field_policies": dict(scenario.get("field_policies") or {}),
        "volatile_fields": list(scenario.get("volatile_fields") or []),
    }


SENSITIVE_HEADER_KEYS = frozenset(
    {"authorization", "cookie", "x-webhook-signature", "stripe-signature", "x-api-key", "proxy-authorization"}
)
SENSITIVE_BODY_KEYS = frozenset(
    {
        "password",
        "password_confirmation",
        "current_password",
        "secret",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "token",
        "client_secret",
        "private_key",
        "ssn",
        "credit_card",
        "card_number",
        "cvv",
    }
)


def _redact_headers(headers: dict[str, str]) -> dict[str, str]:
    redacted: dict[str, str] = {}
    for k, v in headers.items():
        if (
            k.lower() in SENSITIVE_HEADER_KEYS
            and not re.search(r"\{\{[^}]+\}\}", str(v))
        ):
            redacted[k] = "<redacted>"
        else:
            redacted[k] = v
    return redacted


def _redact_payload(value: Any) -> Any:
    """Recursively redact sensitive PII, credential, and API-key fields while preserving template tokens."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            kl = str(k).lower()
            if (kl in SENSITIVE_BODY_KEYS or any(tok in kl for tok in ("secret", "password", "api_key", "token"))) and not (
                isinstance(v, str) and re.search(r"\{\{[^}]+\}\}", v)
            ):
                out[k] = "<redacted>"
            else:
                out[k] = _redact_payload(v)
        return out
    if isinstance(value, list):
        return [_redact_payload(item) for item in value]
    return value


def _sanitize_hmac(hmac_cfg: Any) -> dict[str, Any] | None:
    if not isinstance(hmac_cfg, dict):
        return None
    clean = dict(hmac_cfg)
    if "secret" in clean:
        clean["secret"] = "<redacted>"
    return clean


def extract_contracts_from_audit(
    audit_dir: Path,
    source_dir: Path,
    contracts_dir: Path,
) -> list[dict[str, Any]]:
    """Synthesize baseline ActionContracts from static audit inventory."""
    inventory = json.loads((audit_dir / "inventory.json").read_text(encoding="utf-8"))
    db_info = json.loads((audit_dir / "database.json").read_text(encoding="utf-8"))

    routes: list[dict[str, Any]] = inventory.get("routes", [])
    requests_meta = _extract_validation_fields(source_dir, inventory.get("requests", []), inventory=inventory)
    tables = set(db_info.get("created_tables", []))

    created: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    _non_create_post_suffixes = ("/login", "/logout", "/refresh", "/search", "/export", "/import", "/restore", "/cancel", "/verify", "/auth")
    for idx, route in enumerate(routes):
        method = str(route.get("method", "get")).upper()
        uri = str(route.get("uri", "/"))
        feature = _slug_feature(uri)
        cid_base = f"{feature}.{method.lower()}.{idx + 1}.v1"
        cid = cid_base
        while cid in seen_ids:
            cid = f"{cid_base}_{len(seen_ids)}"
        seen_ids.add(cid)

        uri_l = uri.rstrip("/").lower()
        is_non_create_post = (
            uri_l.endswith(_non_create_post_suffixes)
            or "webhook" in uri_l
            or "broadcasting/auth" in uri_l
            or "{" in uri_l
        )
        expected_status = (
            int(route.get("status_code") or 302)
            if route.get("route_kind") == "redirect"
            else (201 if method == "POST" and uri.startswith("/api") and not is_non_create_post else 200)
        )
        matched_tables = [t for t in sorted(tables) if feature in t.lower() or t.lower().rstrip("s") in feature]

        validation_keys: list[str] = []
        for req_name, keys in requests_meta.items():
            if feature.rstrip("s") in req_name:
                validation_keys.extend(keys)

        mw = [str(m).lower() for m in (route.get("middleware") or [])]
        auth_req = any("auth" in m or "sanctum" in m for m in mw)
        resolved_uri = re.sub(r"\{[^}]+\}", "1", uri)
        exp_resp: dict[str, Any] = {
            "status": expected_status,
            "validation_error_keys": sorted(set(validation_keys)),
        }
        if route.get("route_kind") == "redirect" and route.get("redirect_to") is not None:
            exp_resp["redirect_location"] = str(route["redirect_to"])

        contract = ActionContract(
            contract_id=cid,
            feature=feature,
            method=method,
            uri=uri,
            kind="http",
            source_files=[str(route.get("file", ""))],
            expected_status=expected_status,
            request={
                "method": method,
                "uri": resolved_uri,
                "uri_template": uri,
                "headers": {"Accept": "application/json"} if ("api" in str(route.get("file", "")) or uri.startswith("/api")) else {},
            },
            expected_response=exp_resp,
            auth_required=auth_req,
            expected_db_tables=matched_tables,
            capture_mode="static_audit",
            notes="Synthesized from Laravel static audit; enrich with live HTTP capture before cutover.",
        )
        save_contract(contracts_dir, contract)
        created.append(
            {
                "contract_id": cid,
                "feature": feature,
                "method": method,
                "uri": uri,
            }
        )

    for idx, cmd_meta in enumerate(inventory.get("command_details") or [], start=1):
        cmd_name = str(cmd_meta.get("name") or f"command_{idx}")
        safe_cmd = re.sub(r"[^a-z0-9_]+", "_", cmd_name.lower()).strip("_") or f"cmd_{idx}"
        cid = f"console.{safe_cmd}.{idx}.cli.v1"
        target_cmd = ["{{TARGET_CONSOLE_BIN}}", cmd_name]
        contract = ActionContract(
            contract_id=cid,
            feature="console",
            method="CLI",
            uri=cmd_name,
            kind="cli",
            source_files=[str(cmd_meta.get("file", ""))],
            expected_status=0,
            cli={
                "source_command": ["php", "artisan", cmd_name],
                "target_command": target_cmd,
                "expected_exit_code": 0,
            },
            capture_mode="static_audit",
            notes=f"Synthesized from console command '{cmd_meta.get('signature') or cmd_name}'.",
        )
        save_contract(contracts_dir, contract)
        created.append(
            {
                "contract_id": cid,
                "feature": "console",
                "method": "CLI",
                "uri": cmd_name,
            }
        )

    for idx, ch_name in enumerate(inventory.get("broadcast_channels") or [], start=1):
        ch_str = str(ch_name).strip()
        resolved_ch = re.sub(r"\{[^}]+\}", "1", ch_str)
        if not resolved_ch.startswith(("private-", "presence-")):
            channel_val = f"private-{resolved_ch}"
        else:
            channel_val = resolved_ch
        safe_ch = re.sub(r"[^a-z0-9_]+", "_", ch_str.lower()).strip("_") or f"channel_{idx}"
        cid = f"broadcasting.auth.{safe_ch}.{idx}.v1"
        is_presence = channel_val.startswith("presence-")
        exp_bc: dict[str, Any] = {
            "status": 200,
            "json_schema": {
                "auth": "string",
                **({"channel_data": "string"} if is_presence else {}),
            },
            "field_regex": {"auth": r"^[^:]+:[0-9a-fA-F]{64}$"},
        }
        contract = ActionContract(
            contract_id=cid,
            feature="broadcasting",
            method="POST",
            uri="/broadcasting/auth",
            kind="http",
            source_files=["routes/channels.php"],
            expected_status=200,
            request={
                "method": "POST",
                "uri": "/broadcasting/auth",
                "headers": {"Accept": "application/json", "Authorization": "Bearer {{TEST_AUTH_TOKEN}}"},
                "form_body": {"channel_name": channel_val, "socket_id": "1234.5678"},
            },
            expected_response=exp_bc,
            auth_required=True,
            capture_mode="static_audit",
            notes=f"Synthesized from Broadcast::channel('{ch_name}').",
        )
        save_contract(contracts_dir, contract)
        created.append({"contract_id": cid, "feature": "broadcasting", "method": "POST", "uri": "/broadcasting/auth"})

    write_contract_index(contracts_dir)
    return created


def capture_http_scenario(
    base_url: str,
    scenario: dict[str, Any],
    contracts_dir: Path,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Capture single HTTP scenario or multi-step authenticated workflow."""
    if scenario.get("steps"):
        return capture_workflow_scenario(base_url, scenario, contracts_dir, timeout=timeout)

    client = HttpSessionClient()
    exec_res = client.execute(base_url, scenario, timeout=timeout)
    method = exec_res["method"]
    uri = exec_res["uri"]
    feature = str(scenario.get("feature") or _slug_feature(uri))
    contract_id = str(scenario.get("contract_id") or f"{feature}.{method.lower()}.live.v1")

    expected_response = _build_expected_response(exec_res, scenario)
    contract = ActionContract(
        contract_id=contract_id,
        feature=feature,
        method=method,
        uri=uri,
        kind="http",
        source_files=list(scenario.get("source_files", [])),
        expected_status=int(exec_res["status"]),
        request={
            "method": method,
            "uri": uri,
            "headers": _redact_headers(exec_res["request_headers"]),
            "query": scenario.get("query") or {},
            "json_body": _redact_payload(scenario.get("json_body")),
            "form_body": _redact_payload(scenario.get("form_body")),
            **({"body": scenario["body"]} if "body" in scenario and scenario["body"] is not None else {}),
            **({"multipart_files": scenario.get("multipart_files") or scenario.get("files")} if (scenario.get("multipart_files") or scenario.get("files")) else {}),
            **({"hmac": _sanitize_hmac(scenario.get("hmac"))} if scenario.get("hmac") else {}),
        },
        expected_response=expected_response,
        auth_required=bool(scenario.get("auth_required", exec_res["status"] in (401, 403))),
        expected_db_tables=list(scenario.get("expected_db_tables", [])),
        expected_events_or_jobs=expected_response.get("side_effects", []),
        capture_mode="live_http",
        notes=str(scenario.get("notes", "")),
    )
    out_path = save_contract(contracts_dir, contract)
    write_contract_index(contracts_dir)
    return {"contract_id": contract_id, "status": exec_res["status"], "path": str(out_path)}


def capture_workflow_scenario(
    base_url: str,
    scenario: dict[str, Any],
    contracts_dir: Path,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Capture a multi-step stateful workflow (cookies, CSRF/Bearer extraction, side effects)."""
    client = HttpSessionClient()
    steps = list(scenario.get("steps") or [])
    captured_steps: list[dict[str, Any]] = []
    all_effects: list[str] = []

    for step in steps:
        exec_res = client.execute(base_url, step, timeout=timeout)
        expected_resp = _build_expected_response(exec_res, step)
        all_effects.extend(expected_resp.get("side_effects", []))
        captured_steps.append(
            {
                "name": step.get("name") or f"{exec_res['method']} {exec_res['uri']}",
                "request": {
                    "method": exec_res["method"],
                    "uri": str(step.get("uri", "/")),
                    "headers": _redact_headers(step.get("headers") or {}),
                    "query": step.get("query") or {},
                    "json_body": step.get("json_body"),
                    "form_body": step.get("form_body"),
                    **({"body": step["body"]} if "body" in step and step["body"] is not None else {}),
                    **({"multipart_files": step.get("multipart_files") or step.get("files")} if (step.get("multipart_files") or step.get("files")) else {}),
                    "extract": step.get("extract") or {},
                    **({"hmac": _sanitize_hmac(step.get("hmac"))} if step.get("hmac") else {}),
                },
                "expected_response": expected_resp,
            }
        )

    first_req = captured_steps[0]["request"] if captured_steps else {"method": "GET", "uri": "/"}
    feature = str(scenario.get("feature") or _slug_feature(first_req["uri"]))
    contract_id = str(scenario.get("contract_id") or f"{feature}.workflow.v1")
    last_status = captured_steps[-1]["expected_response"]["status"] if captured_steps else 200

    contract = ActionContract(
        contract_id=contract_id,
        feature=feature,
        method="WORKFLOW",
        uri=first_req["uri"],
        kind="workflow",
        source_files=list(scenario.get("source_files", [])),
        expected_status=last_status,
        steps=captured_steps,
        auth_required=bool(scenario.get("auth_required", True)),
        expected_db_tables=list(scenario.get("expected_db_tables", [])),
        expected_events_or_jobs=sorted(set(all_effects)),
        capture_mode="live_workflow",
        notes=str(scenario.get("notes", "")),
    )
    out_path = save_contract(contracts_dir, contract)
    write_contract_index(contracts_dir)
    return {
        "contract_id": contract_id,
        "kind": "workflow",
        "steps": len(captured_steps),
        "path": str(out_path),
    }


def capture_cli_scenario(
    command: list[str],
    cwd: Path,
    contracts_dir: Path,
    contract_id: str | None = None,
    feature: str = "console",
    target_command: list[str] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Capture a CLI command contract (exit code, JSON/text stdout) for Artisan vs target parity."""
    proc = subprocess.run(
        command,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    stdout = proc.stdout.strip()
    parsed_json: Any = None
    if stdout.startswith(("{", "[")):
        try:
            parsed_json = json.loads(stdout)
        except json.JSONDecodeError:
            parsed_json = None

    cid = contract_id or f"{feature}.cli.v1"
    contract = ActionContract(
        contract_id=cid,
        feature=feature,
        method="CLI",
        uri=" ".join(command),
        kind="cli",
        expected_status=proc.returncode,
        cli={
            "source_command": command,
            "target_command": target_command or command,
            "expected_exit_code": proc.returncode,
            "stdout_json_schema": infer_json_schema(parsed_json) if parsed_json is not None else None,
            "stdout_json": parsed_json,
            "stdout_lines": stdout.splitlines() if parsed_json is None else None,
        },
        capture_mode="live_cli",
    )
    out_path = save_contract(contracts_dir, contract)
    write_contract_index(contracts_dir)
    return {"contract_id": cid, "exit_code": proc.returncode, "path": str(out_path)}


def _synthesize_sample_value(col_name: str, col_meta: dict[str, Any], rule_str: str) -> Any:
    """Generate a rule-valid synthetic value for a database column and Laravel rule string."""
    rl = rule_str.lower()
    if rl:
        m_in = re.search(r"\bin:([^|]+)", rule_str, re.IGNORECASE)
        if m_in:
            opts = [o.strip() for o in m_in.group(1).split(",") if o.strip()]
            if opts:
                return opts[0]
        if "email" in rl:
            return "parity@example.com"
        if "uuid" in rl:
            return "11111111-1111-4111-8111-111111111111"
        if "url" in rl:
            return "https://example.com/resource"
        if "boolean" in rl:
            return True
        if "integer" in rl or "numeric" in rl:
            m_min = re.search(r"\bmin:(\d+)", rl)
            return max(1, int(m_min.group(1))) if m_min else 1
        m_min_s = re.search(r"\bmin:(\d+)", rl)
        if m_min_s:
            min_len = int(m_min_s.group(1))
            base = f"SYNTH-{col_name[:8].upper()}"
            return base if len(base) >= min_len else base + ("X" * (min_len - len(base)))
    ctype = str(col_meta.get("type") or "").upper()
    if "INT" in ctype:
        return 1
    if "BOOL" in ctype:
        return True
    if "DECIMAL" in ctype or "NUMERIC" in ctype:
        return "19.90"
    if "UUID" in ctype:
        return "11111111-1111-4111-8111-111111111111"
    return f"SYNTH-{col_name[:8].upper()}"


def _spec_auth_profile(inventory: dict[str, Any], eff_tables: dict[str, Any]) -> dict[str, Any]:
    """Resolve auth table, login field, PK column, and login/logout URIs from audit artifacts."""
    cfg_p = inventory.get("config_policies") or {}
    auth_cfg = cfg_p.get("auth_config") or {}
    default_guard = str(auth_cfg.get("default_guard") or "web").strip()
    guards = auth_cfg.get("guards") if isinstance(auth_cfg.get("guards"), dict) else {}
    providers = auth_cfg.get("providers") if isinstance(auth_cfg.get("providers"), dict) else {}
    prov_name = str((guards.get(default_guard) or {}).get("provider") or "users")
    prov_meta = providers.get(prov_name) if isinstance(providers.get(prov_name), dict) else {}
    auth_table = str((prov_meta or {}).get("table") or "users")
    if auth_table not in eff_tables and isinstance(prov_meta, dict) and prov_meta.get("model"):
        m_cls = str(prov_meta["model"]).strip().split("\\")[-1].lower()
        for cand in (m_cls + "s", m_cls):
            if cand in eff_tables:
                auth_table = cand
                break
    t_meta = eff_tables.get(auth_table) if isinstance(eff_tables.get(auth_table), dict) else {}
    cols = (t_meta or {}).get("columns") or {}
    pk_col = str(((t_meta or {}).get("primary_key") or ["id"])[0] or "id")
    login_col = "email" if ("email" in cols or not cols) else next(
        (c for c in ("username", "login", "phone", "email") if c in cols),
        "email",
    )
    login_uri = "/api/login"
    logout_uri = "/api/logout"
    for rt in inventory.get("routes") or []:
        if not isinstance(rt, dict):
            continue
        r_m = str(rt.get("method") or "GET").upper()
        r_u = "/" + str(rt.get("uri") or "").strip("/")
        if r_m == "POST" and r_u.endswith("/login") and "/api" in r_u:
            login_uri = r_u
        elif r_m == "POST" and r_u.endswith("/logout") and "/api" in r_u:
            logout_uri = r_u
    return {
        "auth_table": auth_table,
        "pk_col": pk_col,
        "login_col": login_col,
        "login_uri": login_uri,
        "logout_uri": logout_uri,
    }


def _resolve_exact_route_table(
    rt: dict[str, Any],
    eff_tables: dict[str, Any],
    table_by_model: dict[str, str],
    table_by_controller: dict[str, str],
) -> str | None:
    """Resolve an exact table from a route's controller/model metadata or exact URI segment (no loose substring matches)."""
    ctrl_raw = str(rt.get("controller") or rt.get("action") or "")
    if ctrl_raw:
        ctrl_cls = ctrl_raw.split("@", 1)[0].strip().split("\\")[-1].lower()
        if ctrl_cls in table_by_controller:
            return table_by_controller[ctrl_cls]
        stem = re.sub(r"(controller|resource)$", "", ctrl_cls)
        if stem in table_by_model:
            return table_by_model[stem]
        for cand in (stem, stem + "s", stem + "es"):
            if cand in eff_tables:
                return cand
    uri_segs = [s.lower() for s in str(rt.get("uri") or "").strip("/").split("/") if s and not s.startswith("{")]
    for seg in reversed(uri_segs):
        if seg in ("api", "v1", "v2"):
            continue
        if seg in eff_tables:
            return seg
        if seg in table_by_model:
            return table_by_model[seg]
    return None


def generate_three_way_spec_from_audit(
    audit_dir: Path,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """M77/M129: Synthesize a complete PHP <-> Go <-> Rust 3-way parity, session/CSRF, RBAC/Policy, storage, and webhook spec from audit artifacts."""
    a_root = Path(audit_dir).resolve()
    inventory = json.loads((a_root / "inventory.json").read_text(encoding="utf-8"))
    db_info = json.loads((a_root / "database.json").read_text(encoding="utf-8"))

    hidden_by_table: dict[str, list[str]] = {}
    route_key_by_table: dict[str, str] = {}
    table_by_model: dict[str, str] = {}
    table_by_controller: dict[str, str] = {}
    eff_tables = (db_info.get("effective_schema") or {}).get("tables") or db_info.get("effective_schema") or {}
    for tbl_k, tmeta in eff_tables.items():
        if isinstance(tmeta, dict) and tmeta.get("primary_key"):
            route_key_by_table[str(tbl_k)] = str(tmeta["primary_key"][0])
        sing = str(tbl_k).rstrip("s").lower()
        table_by_model[sing] = str(tbl_k)
        table_by_controller[f"{sing}controller"] = str(tbl_k)

    for m_rel, md in (inventory.get("model_details") or {}).items():
        if not isinstance(md, dict):
            continue
        cls_name = str(md.get("class") or Path(str(m_rel)).stem).strip()
        tbl_name = str(md.get("table") or (cls_name.lower() + "s"))
        table_by_model[cls_name.lower()] = tbl_name
        table_by_controller[f"{cls_name.lower()}controller"] = tbl_name
        if md.get("hidden"):
            hidden_by_table[tbl_name] = [str(c) for c in md["hidden"]]
        if md.get("route_key_name"):
            route_key_by_table[tbl_name] = str(md["route_key_name"])
        elif md.get("primary_key") and tbl_name not in route_key_by_table:
            route_key_by_table[tbl_name] = str(md["primary_key"])

    policy_tables: set[str] = set()
    for pol in inventory.get("policies") or []:
        if isinstance(pol, dict):
            p_cls = str(pol.get("model") or pol.get("class") or "")
            p_stem = re.sub(r"policy$", "", p_cls.strip().split("\\")[-1].lower())
            if p_stem in table_by_model:
                policy_tables.add(table_by_model[p_stem])

    auth_prof = _spec_auth_profile(inventory, eff_tables)
    requests: list[dict[str, Any]] = [
        {"name": "health_parity", "method": "GET", "uri": "/api/health", "expected_status": 200},
    ]
    seen_req: set[tuple[str, str, str]] = {("GET", "/api/health", "200")}
    handoff_steps: list[dict[str, Any]] = []

    def _add_req(item: dict[str, Any]) -> None:
        st_k = ",".join(str(x) for x in item["expected_status"]) if isinstance(item.get("expected_status"), list) else str(item.get("expected_status"))
        k = (str(item.get("method") or "GET").upper(), str(item.get("uri") or "/"), f"{item.get('name')}:{st_k}")
        if k not in seen_req:
            seen_req.add(k)
            requests.append(item)

    dc = inventory.get("data_compatibility") or {}
    sanctum_detected = bool((dc.get("auth_tokens") or {}).get("sanctum_detected"))
    has_web_mutating = any(
        isinstance(rt, dict)
        and str(rt.get("method") or "GET").upper() in ("POST", "PUT", "PATCH", "DELETE")
        and not str(rt.get("uri") or "").strip("/").startswith("api/")
        and "webhook" not in str(rt.get("uri") or "").lower()
        for rt in (inventory.get("routes") or [])
    )
    if sanctum_detected or has_web_mutating:
        _add_req(
            {
                "name": "session_csrf_cookie_parity",
                "method": "GET",
                "uri": "/sanctum/csrf-cookie",
                "expected_status": [200, 204],
                "expect_cookies": ["XSRF-TOKEN"],
            }
        )

    for rt in inventory.get("routes") or []:
        if not isinstance(rt, dict):
            continue
        method = str(rt.get("method") or "GET").upper()
        uri = "/" + str(rt.get("uri") or "/").strip("/") if str(rt.get("uri") or "/").strip("/") else "/"
        mws = [str(m).lower() for m in (rt.get("middleware") or [])]
        is_verified = any(m == "verified" or m.startswith("verified:") for m in mws)
        rbac_rules = [m for m in mws if m.startswith(("role:", "permission:", "role_or_permission:", "can:", "ability:", "abilities:"))]
        is_auth = any("sanctum" in m or m == "auth" or m.startswith("auth:") for m in mws) or is_verified or bool(rbac_rules)
        is_inertia = bool(rt.get("inertia_component"))

        matched_tbl = _resolve_exact_route_table(rt, eff_tables, table_by_model, table_by_controller)
        forbid_cols = sorted(set(hidden_by_table.get(matched_tbl or "", [])))
        sample_id = "1"
        if matched_tbl and route_key_by_table.get(matched_tbl) in ("uuid", "slug"):
            sample_id = "11111111-1111-4111-8111-111111111111" if route_key_by_table[matched_tbl] == "uuid" else "sample-slug"

        if rt.get("route_kind") == "redirect" and rt.get("redirect_to") is not None:
            red_status = int(rt.get("status_code") or 302)
            _add_req(
                {
                    "name": f"redirect_{_slug_feature(uri)}",
                    "method": "GET",
                    "uri": uri,
                    "expected_status": red_status,
                }
            )
            continue

        if is_auth and method == "GET" and "{" not in uri:
            _add_req(
                {
                    "name": f"unauth_{_slug_feature(uri)}_401",
                    "method": method,
                    "uri": uri,
                    "headers": {"Accept": "application/json"},
                    "expected_status": 401,
                }
            )
            auth_item: dict[str, Any] = {
                "name": f"auth_{_slug_feature(uri)}_200",
                "method": "GET",
                "uri": uri,
                "headers": {"X-Inertia": "true", "Authorization": "Bearer {{TEST_AUTH_TOKEN}}"} if is_inertia else {"Accept": "application/json", "Authorization": "Bearer {{TEST_AUTH_TOKEN}}"},
                "volatile_fields": ["created_at", "updated_at", "deleted_at", "version"],
                "expected_status": 200,
            }
            if forbid_cols:
                auth_item["forbid_fields"] = forbid_cols
            _add_req(auth_item)
            if not uri.startswith("/api"):
                _add_req(
                    {
                        "name": f"unauth_web_redirect_{_slug_feature(uri)}_302",
                        "method": method,
                        "uri": uri,
                        "headers": {"Accept": "text/html"},
                        "expected_status": 302,
                    }
                )
        elif method == "GET" and "{" not in uri and uri not in ("/up", "/health", "/api/health"):
            req_item: dict[str, Any] = {
                "name": f"get_{_slug_feature(uri)}",
                "method": "GET",
                "uri": uri,
                "headers": {"X-Inertia": "true"} if is_inertia else {"Accept": "application/json"},
                "volatile_fields": ["created_at", "updated_at", "deleted_at", "version"],
                "expected_status": 200,
            }
            if forbid_cols:
                req_item["forbid_fields"] = forbid_cols
            _add_req(req_item)
        elif method == "GET" and "{" in uri:
            missing_uri = re.sub(r"\{[^}]+\}", "999999999", uri)
            hdrs_404 = {"Accept": "application/json"}
            if is_auth:
                hdrs_404["Authorization"] = "Bearer {{TEST_AUTH_TOKEN}}"
            _add_req(
                {
                    "name": f"missing_{_slug_feature(uri)}_404",
                    "method": "GET",
                    "uri": missing_uri,
                    "headers": hdrs_404,
                    "expected_status": 404,
                }
            )
        elif method == "POST" and not is_auth and "{" not in uri and "webhook" not in uri.lower() and "login" not in uri.lower():
            _add_req(
                {
                    "name": f"invalid_{_slug_feature(uri)}_422",
                    "method": "POST",
                    "uri": uri,
                    "headers": {"Accept": "application/json"},
                    "json_body": {},
                    "expected_status": 422,
                }
            )

        target_probe_uri = re.sub(r"\{[^}]+\}", sample_id, uri)
        if is_verified:
            _add_req(
                {
                    "name": f"unverified_{_slug_feature(uri)}_{method.lower()}_403",
                    "method": method if method in ("GET", "POST", "PUT", "PATCH", "DELETE") else "GET",
                    "uri": target_probe_uri,
                    "headers": {"Accept": "application/json", "Authorization": "Bearer {{TEST_UNVERIFIED_TOKEN}}"},
                    "expected_status": [403, 409],
                }
            )
        if rbac_rules or (matched_tbl and matched_tbl in policy_tables and method in ("GET", "POST", "PUT", "PATCH", "DELETE") and "{" in uri):
            _add_req(
                {
                    "name": f"forbidden_policy_rbac_{_slug_feature(uri)}_{method.lower()}_403",
                    "method": method if method in ("GET", "POST", "PUT", "PATCH", "DELETE") else "GET",
                    "uri": target_probe_uri,
                    "headers": {"Accept": "application/json", "Authorization": "Bearer {{TEST_NON_OWNER_TOKEN}}"},
                    "expected_status": 403,
                }
            )

    # Signed storage URL expiry rejection + upload/filename safety probes
    storage_meta = (inventory.get("filesystems") or {}) if isinstance(inventory.get("filesystems"), dict) else {}
    has_storage = bool(storage_meta.get("disks") or (dc.get("auth_tokens") or {}).get("signed_url_files"))
    if has_storage:
        _add_req(
            {
                "name": "storage_expired_signature_403",
                "method": "GET",
                "uri": "/storage/download/folder/report..v2.pdf?expires=1&signature=tampered",
                "headers": {"Accept": "application/json"},
                "expected_status": 403,
            }
        )
        _add_req(
            {
                "name": "storage_presign_dotted_nested_200",
                "method": "GET",
                "uri": "/storage/presign/folder/report..v2.pdf",
                "headers": {"Accept": "application/json"},
                "expected_status": [200, 404],
            }
        )

    # Webhook signature rejection + idempotent replay probes
    for wh_idx, wh in enumerate((inventory.get("webhooks") or {}).get("inbound_routes") or [], start=1):
        if not isinstance(wh, dict) or not wh.get("uri"):
            continue
        wh_uri = "/" + str(wh["uri"]).strip("/")
        prov = str(wh.get("provider") or "generic").lower()
        sig_hdr = (
            "Stripe-Signature"
            if prov == "stripe"
            else ("X-Shopify-Hmac-Sha256" if prov == "shopify" else ("svix-signature" if prov == "svix" else ("X-Slack-Signature" if prov == "slack" else "X-Webhook-Signature")))
        )
        _add_req(
            {
                "name": f"webhook_{wh_idx}_bad_sig_rejected",
                "method": "POST",
                "uri": wh_uri,
                "headers": {"Accept": "application/json", sig_hdr: "invalid-signature"},
                "json_body": {"id": f"evt_bad_{wh_idx}", "type": "test.event"},
                "expected_status": [400, 401, 403],
            }
        )

    # Synthesize cross-backend handoff sequence using exact controller/table bindings and resolved auth/PK fields
    req_rules_map = inventory.get("request_rules") or {}
    for tbl, tmeta in sorted(eff_tables.items()):
        if tbl in ("users", "admins", "migrations", "personal_access_tokens", "sessions", "jobs", "failed_jobs", "cache", "webhook_events"):
            continue
        post_route = next(
            (
                r
                for r in (inventory.get("routes") or [])
                if isinstance(r, dict)
                and str(r.get("method", "")).upper() == "POST"
                and _resolve_exact_route_table(r, eff_tables, table_by_model, table_by_controller) == tbl
            ),
            None,
        )
        if post_route is None:
            continue
        raw_api_base = "/" + str(post_route.get("uri") or f"api/{tbl}").strip("/")
        api_base = re.sub(r"\{[^}]+\}", "1", raw_api_base)
        post_mws = [str(m).lower() for m in (post_route.get("middleware") or [])]
        requires_auth_post = any("sanctum" in m or m == "auth" or m.startswith("auth:") for m in post_mws)
        cols = (tmeta.get("columns") or {}) if isinstance(tmeta, dict) else {}
        pk_set = set(tmeta.get("primary_key") or ["id"])
        tbl_rules: dict[str, str] = {}
        sing_norm = re.sub(r"[^a-z0-9]+", "", tbl.rstrip("s").lower())
        tbl_norm = re.sub(r"[^a-z0-9]+", "", tbl.lower())
        for req_rel, r_dict in req_rules_map.items():
            if not isinstance(r_dict, dict):
                continue
            req_stem = re.sub(r"^(store|update|create|patch)", "", Path(str(req_rel)).stem.lower())
            req_stem = re.sub(r"request$", "", req_stem)
            req_norm = re.sub(r"[^a-z0-9]+", "", req_stem)
            if req_norm in (sing_norm, tbl_norm):
                for rk, rv in r_dict.items():
                    tbl_rules[str(rk)] = str(rv)
        sample_body: dict[str, Any] = {}
        for cn, cm in cols.items():
            if cn in pk_set or cn in ("created_at", "updated_at", "deleted_at"):
                continue
            if cm.get("stored_as") or cm.get("virtual_as"):
                continue
            r_str = tbl_rules.get(cn, "")
            if cm.get("notnull", True) or cn in tbl_rules:
                val = _synthesize_sample_value(cn, cm if isinstance(cm, dict) else {}, r_str)
                sample_body[cn] = val
                if "confirmed" in r_str.lower():
                    sample_body[f"{cn}_confirmation"] = val
        if sample_body:
            forbid_c = hidden_by_table.get(tbl, [])
            capture_key = route_key_by_table.get(tbl) or str((tmeta.get("primary_key") or ["id"])[0])
            if sanctum_detected and requires_auth_post and not any(s.get("name") == "login_on_php" for s in handoff_steps):
                login_col = auth_prof["login_col"]
                login_body: dict[str, Any] = {
                    login_col: "{{TEST_AUTH_LOGIN}}" if login_col != "email" else "{{TEST_AUTH_EMAIL}}",
                    "password": "{{TEST_AUTH_PASSWORD}}",
                    "device_name": "parity-probe",
                }
                if login_col != "email":
                    login_body["email"] = "{{TEST_AUTH_EMAIL}}"
                handoff_steps.append(
                    {
                        "name": "login_on_php",
                        "backend": "php",
                        "method": "POST",
                        "uri": auth_prof["login_uri"],
                        "json_body": login_body,
                        "expected_status": 200,
                        "capture_token_from_json": "token",
                    }
                )
            handoff_steps.extend(
                [
                    {"name": f"create_{tbl}_on_php", "backend": "php", "method": "POST", "uri": api_base, "json_body": sample_body, "expected_status": 201, "capture_id_from_json": capture_key, **({"forbid_fields": forbid_c} if forbid_c else {})},
                    {"name": f"read_{tbl}_on_go", "backend": "go", "method": "GET", "uri": f"{api_base}/{{id}}", "expected_status": 200, **({"forbid_fields": forbid_c} if forbid_c else {})},
                    {"name": f"read_{tbl}_on_rust", "backend": "rust", "method": "GET", "uri": f"{api_base}/{{id}}", "expected_status": 200, **({"forbid_fields": forbid_c} if forbid_c else {})},
                    {"name": f"update_{tbl}_on_go", "backend": "go", "method": "PATCH", "uri": f"{api_base}/{{id}}", "json_body": sample_body, "expected_status": 200, **({"forbid_fields": forbid_c} if forbid_c else {})},
                    {"name": f"delete_{tbl}_on_go", "backend": "go", "method": "DELETE", "uri": f"{api_base}/{{id}}", "expected_status": [200, 204]},
                    {"name": f"confirm_{tbl}_404_on_rust", "backend": "rust", "method": "GET", "uri": f"{api_base}/{{id}}", "expected_status": 404},
                    {"name": f"confirm_{tbl}_404_on_php", "backend": "php", "method": "GET", "uri": f"{api_base}/{{id}}", "expected_status": 404},
                ]
            )
    if handoff_steps and any(s.get("name") == "login_on_php" for s in handoff_steps):
        first_auth_base = next((s["uri"] for s in handoff_steps if s.get("method") == "POST" and s.get("uri") != auth_prof["login_uri"]), "/api")
        handoff_steps.extend(
            [
                {"name": "logout_on_rust", "backend": "rust", "method": "POST", "uri": auth_prof["logout_uri"], "expected_status": 200, "clear_bearer": True},
                {"name": "confirm_unauth_on_go", "backend": "go", "method": "GET", "uri": first_auth_base, "expected_status": 401},
            ]
        )

    spec = {
        "schema_version": 1,
        "generated_from": str(a_root),
        "auth_profile": auth_prof,
        "requests": requests,
        "handoff_steps": handoff_steps,
    }
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    return spec


def import_har_contracts(har_path: Path, contracts_dir: Path) -> list[dict[str, Any]]:
    """Import HTTP Archive (.har) traffic into sanitized ActionContracts with PII/secret redaction."""
    import urllib.parse

    har_data = json.loads(har_path.read_text(encoding="utf-8"))
    entries = ((har_data.get("log") or {}).get("entries") or []) if isinstance(har_data, dict) else []
    created: list[dict[str, Any]] = []
    for idx, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            continue
        req = entry.get("request") or {}
        resp = entry.get("response") or {}
        method = str(req.get("method") or "GET").upper()
        parsed_u = urllib.parse.urlparse(str(req.get("url") or "/"))
        uri = parsed_u.path or "/"
        query_map = {
            str(k): ("<redacted>" if any(s in str(k).lower() for s in ("token", "secret", "key", "password")) else v[0])
            for k, v in urllib.parse.parse_qs(parsed_u.query).items()
            if v
        }
        req_hdrs = {
            str(h.get("name")): str(h.get("value") or "")
            for h in (req.get("headers") or [])
            if isinstance(h, dict) and h.get("name")
        }
        post_data = req.get("postData") or {}
        json_body = None
        if isinstance(post_data, dict) and post_data.get("text"):
            try:
                json_body = _redact_payload(json.loads(str(post_data["text"])))
            except json.JSONDecodeError:
                json_body = None
        status = int(resp.get("status") or 200)
        feature = _slug_feature(uri)
        cid = f"{feature}.{method.lower()}.har.{idx}.v1"
        contract = ActionContract(
            contract_id=cid,
            feature=feature,
            method=method,
            uri=uri,
            kind="http",
            expected_status=status,
            request={
                "method": method,
                "uri": uri,
                "headers": _redact_headers(req_hdrs),
                "query": query_map,
                "json_body": json_body,
            },
            expected_response={"status": status},
            auth_required=any(h.lower() in ("authorization", "cookie") for h in req_hdrs),
            capture_mode="har_import",
            notes=f"Imported from HAR entry {idx}.",
        )
        save_contract(contracts_dir, contract)
        created.append({"contract_id": cid, "feature": feature, "method": method, "uri": uri, "status": status})
    write_contract_index(contracts_dir)
    return created


def import_access_log_contracts(log_path: Path, contracts_dir: Path) -> list[dict[str, Any]]:
    """Import Nginx/Apache/JSON access logs into sanitized read-only replay contracts."""
    line_re = re.compile(r'"(GET|HEAD|OPTIONS|POST|PUT|PATCH|DELETE)\s+([^\s"]+)\s+HTTP/[^"]+"\s+(\d{3})')
    created: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(log_path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        method = "GET"
        raw_uri = "/"
        status = 200
        if line.startswith("{"):
            try:
                rec = json.loads(line)
                method = str(rec.get("method") or "GET").upper()
                raw_uri = str(rec.get("uri") or rec.get("path") or "/")
                status = int(rec.get("status") or 200)
            except (json.JSONDecodeError, ValueError):
                continue
        else:
            m = line_re.search(line)
            if not m:
                continue
            method, raw_uri, status = m.group(1).upper(), m.group(2), int(m.group(3))
        path_only = raw_uri.split("?", 1)[0] or "/"
        feature = _slug_feature(path_only)
        cid = f"{feature}.{method.lower()}.log.{idx}.v1"
        contract = ActionContract(
            contract_id=cid,
            feature=feature,
            method=method,
            uri=path_only,
            kind="http",
            expected_status=status,
            request={"method": method, "uri": path_only, "headers": {}},
            expected_response={"status": status},
            capture_mode="access_log",
            notes=f"Imported from access log line {idx}.",
        )
        save_contract(contracts_dir, contract)
        created.append({"contract_id": cid, "feature": feature, "method": method, "uri": path_only, "status": status})
    write_contract_index(contracts_dir)
    return created


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capture Laravel PHP behavioural contracts.")
    sub = parser.add_subparsers(dest="mode", required=True)

    p_static = sub.add_parser("from-audit", help="Generate baseline contracts from audit output.")
    p_static.add_argument("--audit-dir", required=True)
    p_static.add_argument("--source", required=True)
    p_static.add_argument("--output", required=True)

    p_http = sub.add_parser("http", help="Capture live HTTP/workflow contracts from a local isolated server.")
    p_http.add_argument("--base-url", required=True)
    p_http.add_argument("--scenarios", required=True, help="JSON file with list of HTTP/workflow scenario objects.")
    p_http.add_argument("--output", required=True)

    p_cli = sub.add_parser("cli", help="Capture a CLI command contract.")
    p_cli.add_argument("--cwd", default=".")
    p_cli.add_argument("--output", required=True)
    p_cli.add_argument("--contract-id")
    p_cli.add_argument("--feature", default="console")
    p_cli.add_argument("cmd", nargs=argparse.REMAINDER)

    p_synth = sub.add_parser("synth-three-way", help="Synthesize runnable 3-way parity & handoff spec from audit.")
    p_synth.add_argument("--audit-dir", required=True)
    p_synth.add_argument("--output", required=True)

    p_har = sub.add_parser("from-har", help="Import sanitized contracts from a HAR capture file.")
    p_har.add_argument("--har", required=True)
    p_har.add_argument("--output", required=True)

    p_log = sub.add_parser("from-access-log", help="Import sanitized contracts from an HTTP access log.")
    p_log.add_argument("--log", required=True)
    p_log.add_argument("--output", required=True)

    args = parser.parse_args(argv)
    if args.mode == "from-har":
        res = import_har_contracts(Path(args.har), Path(args.output))
        print(json.dumps({"captured": len(res), "contracts": res}, indent=2))
        return 0
    if args.mode == "from-access-log":
        res = import_access_log_contracts(Path(args.log), Path(args.output))
        print(json.dumps({"captured": len(res), "contracts": res}, indent=2))
        return 0
    if args.mode == "synth-three-way":
        res = generate_three_way_spec_from_audit(Path(args.audit_dir), Path(args.output))
        print(json.dumps({"requests": len(res["requests"]), "handoff_steps": len(res["handoff_steps"]), "output": args.output}, indent=2))
        return 0
    if args.mode == "from-audit":
        res = extract_contracts_from_audit(
            Path(args.audit_dir), Path(args.source), Path(args.output)
        )
        print(json.dumps({"captured": len(res), "contracts": res}, indent=2))
        return 0

    if args.mode == "http":
        scenarios = json.loads(Path(args.scenarios).read_text(encoding="utf-8"))
        results = [
            capture_http_scenario(args.base_url, sc, Path(args.output))
            for sc in scenarios
        ]
        print(json.dumps({"captured": len(results), "contracts": results}, indent=2))
        return 0

    cmd = [c for c in args.cmd if c != "--"]
    res = capture_cli_scenario(
        cmd,
        Path(args.cwd),
        Path(args.output),
        contract_id=args.contract_id,
        feature=args.feature,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
