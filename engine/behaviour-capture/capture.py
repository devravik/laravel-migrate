#!/usr/bin/env python3
"""M3 Behaviour Capture: static contract synthesis and live isolated HTTP capture."""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ENGINE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE_DIR / "contract-store"))

from contracts import ActionContract, save_contract, write_contract_index  # noqa: E402


RULE_KEY_RE = re.compile(r"['\"]([a-zA-Z0-9_.*-]+)['\"]\s*=>")
POLICY_METHOD_RE = re.compile(r"function\s+(viewAny|view|create|update|delete|restore|forceDelete)\s*\(")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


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


def _extract_validation_fields(source_dir: Path, request_files: list[str]) -> dict[str, list[str]]:
    fields_by_feature: dict[str, list[str]] = {}
    for rel in request_files:
        text = (source_dir / rel).read_text(encoding="utf-8", errors="replace")
        stem = Path(rel).stem.lower()
        keys = sorted(set(RULE_KEY_RE.findall(text)))
        if keys:
            fields_by_feature[stem] = keys
    return fields_by_feature


def extract_contracts_from_audit(
    audit_dir: Path,
    source_dir: Path,
    contracts_dir: Path,
) -> list[dict[str, Any]]:
    """Synthesize baseline ActionContracts from static audit inventory."""
    inventory = json.loads((audit_dir / "inventory.json").read_text(encoding="utf-8"))
    db_info = json.loads((audit_dir / "database.json").read_text(encoding="utf-8"))

    routes: list[dict[str, str]] = inventory.get("routes", [])
    requests_meta = _extract_validation_fields(source_dir, inventory.get("requests", []))
    tables = set(db_info.get("created_tables", []))

    created: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, route in enumerate(routes):
        method = str(route.get("method", "get")).upper()
        uri = str(route.get("uri", "/"))
        feature = _slug_feature(uri)
        cid_base = f"{feature}.{method.lower()}.{idx + 1}.v1"
        cid = cid_base
        while cid in seen_ids:
            cid = f"{cid_base}_{len(seen_ids)}"
        seen_ids.add(cid)

        expected_status = 201 if method == "POST" and uri.startswith("/api") else 200
        matched_tables = [t for t in sorted(tables) if feature in t.lower() or t.lower().rstrip("s") in feature]

        validation_keys: list[str] = []
        for req_name, keys in requests_meta.items():
            if feature.rstrip("s") in req_name:
                validation_keys.extend(keys)

        contract = ActionContract(
            contract_id=cid,
            feature=feature,
            method=method,
            uri=uri,
            source_files=[str(route.get("file", ""))],
            expected_status=expected_status,
            request={
                "method": method,
                "uri": uri,
                "headers": {"Accept": "application/json"} if "api" in str(route.get("file", "")) else {},
            },
            expected_response={
                "status": expected_status,
                "validation_error_keys": sorted(set(validation_keys)),
            },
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

    write_contract_index(contracts_dir)
    return created


def capture_http_scenario(
    base_url: str,
    scenario: dict[str, Any],
    contracts_dir: Path,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Execute one HTTP scenario against a local isolated source app and record contract."""
    method = str(scenario.get("method", "GET")).upper()
    uri = str(scenario.get("uri", "/"))
    feature = str(scenario.get("feature") or _slug_feature(uri))
    contract_id = str(scenario.get("contract_id") or f"{feature}.{method.lower()}.live.v1")

    url = urllib.parse.urljoin(base_url.rstrip("/") + "/", uri.lstrip("/"))
    query = scenario.get("query") or {}
    if query:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{urllib.parse.urlencode(query)}"

    headers = {"Accept": "application/json", **(scenario.get("headers") or {})}
    body_bytes: bytes | None = None
    if scenario.get("json_body") is not None:
        body_bytes = json.dumps(scenario["json_body"]).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    elif scenario.get("form_body") is not None:
        body_bytes = urllib.parse.urlencode(scenario["form_body"]).encode("utf-8")
        headers.setdefault("Content-Type", "application/x-www-form-urlencoded")

    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)

    status = 0
    resp_headers: dict[str, str] = {}
    raw_body = b""
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = resp.status
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            raw_body = resp.read()
    except urllib.error.HTTPError as err:
        with err:
            status = err.code
            resp_headers = {k.lower(): v for k, v in err.headers.items()}
            raw_body = err.read()

    # Never persist raw Set-Cookie secret values
    safe_headers = {
        k: ("<redacted>" if k in ("set-cookie", "authorization") else v)
        for k, v in resp_headers.items()
    }
    content_type = safe_headers.get("content-type", "")
    text_body = raw_body.decode("utf-8", errors="replace")

    parsed_json: Any = None
    json_schema: Any = None
    validation_keys: list[str] = []
    if "application/json" in content_type or text_body.lstrip().startswith(("{", "[")):
        try:
            parsed_json = json.loads(text_body)
            json_schema = infer_json_schema(parsed_json)
            if status == 422 and isinstance(parsed_json, dict):
                errors = parsed_json.get("errors")
                if isinstance(errors, dict):
                    validation_keys = sorted(str(k) for k in errors.keys())
        except json.JSONDecodeError:
            parsed_json = None

    expected_response: dict[str, Any] = {
        "status": status,
        "content_type_prefix": content_type.split(";")[0].strip(),
        "redirect_location": safe_headers.get("location"),
        "json_schema": json_schema,
        "json_body": parsed_json,
        "validation_error_keys": validation_keys,
        "volatile_fields": scenario.get(
            "volatile_fields", ["id", "uuid", "created_at", "updated_at", "timestamp"]
        ),
    }

    contract = ActionContract(
        contract_id=contract_id,
        feature=feature,
        method=method,
        uri=uri,
        source_files=list(scenario.get("source_files", [])),
        expected_status=status,
        request={
            "method": method,
            "uri": uri,
            "headers": {
                k: ("<redacted>" if k.lower() in ("authorization", "cookie") else v)
                for k, v in headers.items()
            },
            "query": query,
            "json_body": scenario.get("json_body"),
            "form_body": scenario.get("form_body"),
        },
        expected_response=expected_response,
        auth_required=bool(scenario.get("auth_required", status in (401, 403))),
        expected_db_tables=list(scenario.get("expected_db_tables", [])),
        capture_mode="live_http",
        notes=str(scenario.get("notes", "")),
    )
    out_path = save_contract(contracts_dir, contract)
    write_contract_index(contracts_dir)
    return {
        "contract_id": contract_id,
        "status": status,
        "path": str(out_path),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capture Laravel PHP behavioural contracts.")
    sub = parser.add_subparsers(dest="mode", required=True)

    p_static = sub.add_parser("from-audit", help="Generate baseline contracts from audit output.")
    p_static.add_argument("--audit-dir", required=True)
    p_static.add_argument("--source", required=True)
    p_static.add_argument("--output", required=True)

    p_http = sub.add_parser("http", help="Capture live HTTP contracts from a local isolated PHP server.")
    p_http.add_argument("--base-url", required=True)
    p_http.add_argument("--scenarios", required=True, help="JSON file with list of HTTP scenario objects.")
    p_http.add_argument("--output", required=True)

    args = parser.parse_args(argv)
    if args.mode == "from-audit":
        res = extract_contracts_from_audit(
            Path(args.audit_dir), Path(args.source), Path(args.output)
        )
        print(json.dumps({"captured": len(res), "contracts": res}, indent=2))
        return 0

    scenarios = json.loads(Path(args.scenarios).read_text(encoding="utf-8"))
    results = [
        capture_http_scenario(args.base_url, sc, Path(args.output))
        for sc in scenarios
    ]
    print(json.dumps({"captured": len(results), "contracts": results}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
