#!/usr/bin/env python3
"""Contract schemas, storage helpers, and shared HTTP session runner for M3."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.cookiejar
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


REQUIRED_PARITY_CHECKS = (
    "response_parity",
    "validation_parity",
    "authorization_parity",
    "database_delta_parity",
    "transaction_parity",
    "event_parity",
)


@dataclass
class HttpRequestSpec:
    method: str = "GET"
    uri: str = "/"
    headers: dict[str, str] = field(default_factory=dict)
    query: dict[str, str] = field(default_factory=dict)
    json_body: dict[str, Any] | list[Any] | None = None
    form_body: dict[str, str] | None = None


@dataclass
class HttpExpectation:
    status: int = 200
    content_type_prefix: str = "application/json"
    redirect_location: str | None = None
    json_schema: Any = None
    json_body: Any = None
    validation_error_keys: list[str] = field(default_factory=list)
    required_headers: list[str] = field(default_factory=list)
    volatile_fields: list[str] = field(
        default_factory=lambda: ["id", "uuid", "created_at", "updated_at", "timestamp"]
    )


@dataclass
class ActionContract:
    """Observable behavioural contract for an HTTP route, multi-step workflow, or CLI command."""

    contract_id: str
    feature: str
    method: str
    uri: str
    kind: str = "http"
    source_files: list[str] = field(default_factory=list)
    required_checks: list[str] = field(default_factory=lambda: list(REQUIRED_PARITY_CHECKS))
    expected_status: int = 200
    request: dict[str, Any] = field(default_factory=dict)
    expected_response: dict[str, Any] = field(default_factory=dict)
    steps: list[dict[str, Any]] = field(default_factory=list)
    cli: dict[str, Any] = field(default_factory=dict)
    auth_required: bool = False
    policy_abilities: list[str] = field(default_factory=list)
    expected_db_tables: list[str] = field(default_factory=list)
    expected_events_or_jobs: list[str] = field(default_factory=list)
    capture_mode: str = "static"
    notes: str = ""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _render_template(value: Any, variables: dict[str, str]) -> Any:
    if isinstance(value, str):
        rendered = value
        for k, v in variables.items():
            rendered = rendered.replace(f"{{{{{k}}}}}", v)
        return rendered
    if isinstance(value, list):
        return [_render_template(item, variables) for item in value]
    if isinstance(value, dict):
        return {k: _render_template(v, variables) for k, v in value.items()}
    return value


def _extract_headers_and_cookies(headers_obj: Any) -> tuple[dict[str, str], list[str]]:
    lowered = {k.lower(): v for k, v in headers_obj.items()}
    cookies = list(headers_obj.get_all("Set-Cookie") or []) if hasattr(headers_obj, "get_all") else []
    if not cookies and lowered.get("set-cookie"):
        cookies = [lowered["set-cookie"]]
    return lowered, cookies


def parse_set_cookie_attributes(set_cookies: list[str]) -> dict[str, dict[str, Any]]:
    """Extract safe Set-Cookie flags (HttpOnly, Secure, SameSite) per cookie name without storing values."""
    attrs: dict[str, dict[str, Any]] = {}
    for raw in set_cookies:
        parts = [p.strip() for p in raw.split(";") if p.strip()]
        if not parts or "=" not in parts[0]:
            continue
        name = parts[0].split("=", 1)[0].strip()
        flags = {p.lower(): p for p in parts[1:]}
        samesite = None
        for fl_lower, fl_orig in flags.items():
            if fl_lower.startswith("samesite="):
                samesite = fl_orig.split("=", 1)[1].strip().lower()
        attrs[name] = {
            "httponly": "httponly" in flags,
            "secure": "secure" in flags,
            "samesite": samesite,
        }
    return attrs


def _mp_escape(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "")


def _encode_multipart(
    fields: dict[str, Any] | None,
    files: dict[str, Any],
) -> tuple[bytes, str]:
    """Encode multipart/form-data fields (including repeated arrays) and file specs safely into bytes + Content-Type header."""
    boundary = f"----laravelMigrateBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []

    for k, v in (fields or {}).items():
        if v is None:
            continue
        vals = v if isinstance(v, (list, tuple)) else [v]
        esc_k = _mp_escape(str(k))
        for item_v in vals:
            if item_v is None:
                continue
            chunks.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{esc_k}"\r\n\r\n{item_v}\r\n'.encode("utf-8")
            )

    for field_name, file_spec in files.items():
        file_list = file_spec if isinstance(file_spec, list) else [file_spec]
        esc_fn = _mp_escape(str(field_name))
        for item_spec in file_list:
            spec_d = item_spec if isinstance(item_spec, dict) else {"content": str(item_spec)}
            filename = _mp_escape(str(spec_d.get("filename") or f"{field_name}.bin"))
            ctype = _mp_escape(str(spec_d.get("content_type") or "application/octet-stream"))
            if spec_d.get("content_base64"):
                raw_content = base64.b64decode(str(spec_d["content_base64"]))
            elif spec_d.get("path"):
                raw_content = Path(str(spec_d["path"])).read_bytes()
            else:
                raw_val = spec_d.get("content", "")
                raw_content = raw_val if isinstance(raw_val, bytes) else str(raw_val).encode("utf-8")
            chunks.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{esc_fn}"; filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n'.encode(
                    "utf-8"
                )
                + raw_content
                + b"\r\n"
            )

    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _lookup_dotpath(obj: Any, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and 0 <= int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


class HttpSessionClient:
    """Stateful HTTP client retaining cookies and extracted workflow variables across steps."""

    def __init__(self) -> None:
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookie_jar),
            _NoRedirectHandler(),
        )
        self.loopback_opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(self.cookie_jar),
            _NoRedirectHandler(),
        )
        self.variables: dict[str, str] = {}

    def execute(
        self,
        base_url: str,
        step_spec: dict[str, Any],
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        spec = _render_template(step_spec, self.variables)
        method = str(spec.get("method", "GET")).upper()
        uri = str(spec.get("uri", "/"))
        url = urllib.parse.urljoin(base_url.rstrip("/") + "/", uri.lstrip("/"))
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        opener = self.loopback_opener if host in ("127.0.0.1", "localhost", "::1") else self.opener
        query = spec.get("query") or {}
        if query:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{urllib.parse.urlencode(query, doseq=True)}"

        headers = {
            k: v
            for k, v in (spec.get("headers") or {}).items()
            if v != "<redacted>"
        }
        headers.setdefault("Accept", "application/json")

        body_bytes: bytes | None = None
        multipart_files = spec.get("multipart_files") or spec.get("files")
        if isinstance(multipart_files, dict) and multipart_files:
            body_bytes, mp_ctype = _encode_multipart(spec.get("form_body"), multipart_files)
            headers["Content-Type"] = mp_ctype
        elif spec.get("json_body") is not None:
            body_bytes = json.dumps(spec["json_body"]).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        elif spec.get("form_body") is not None:
            body_bytes = urllib.parse.urlencode(spec["form_body"], doseq=True).encode("utf-8")
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif spec.get("body") is not None:
            raw_b = spec["body"]
            body_bytes = raw_b if isinstance(raw_b, bytes) else str(raw_b).encode("utf-8")

        hmac_cfg = spec.get("hmac")
        if isinstance(hmac_cfg, dict):
            secret = ""
            if hmac_cfg.get("secret_env"):
                secret = os.environ.get(str(hmac_cfg["secret_env"]), "")
            elif hmac_cfg.get("secret") and hmac_cfg.get("secret") != "<redacted>":
                secret = str(hmac_cfg["secret"])
            if secret:
                scheme = str(hmac_cfg.get("scheme") or "plain").lower()
                alg_name = str(hmac_cfg.get("algorithm") or "sha256").lower()
                hash_fn = {"sha256": hashlib.sha256, "sha512": hashlib.sha512, "sha1": hashlib.sha1}.get(alg_name, hashlib.sha256)
                ts_val = str(hmac_cfg.get("timestamp") or int(time.time()))
                payload_b = body_bytes or b""
                if scheme == "stripe":
                    signed_payload = f"{ts_val}.".encode("utf-8") + payload_b
                    digest = hmac.new(secret.encode("utf-8"), signed_payload, hash_fn).hexdigest()
                    sig_hdr = str(hmac_cfg.get("header") or "Stripe-Signature")
                    headers[sig_hdr] = f"t={ts_val},v1={digest}"
                elif scheme == "slack":
                    signed_payload = f"v0:{ts_val}:".encode("utf-8") + payload_b
                    digest = hmac.new(secret.encode("utf-8"), signed_payload, hash_fn).hexdigest()
                    headers[str(hmac_cfg.get("timestamp_header") or "X-Slack-Request-Timestamp")] = ts_val
                    headers[str(hmac_cfg.get("header") or "X-Slack-Signature")] = f"v0={digest}"
                elif scheme == "svix":
                    msg_id = str(hmac_cfg.get("msg_id") or f"msg_{uuid.uuid4().hex[:12]}")
                    signed_payload = f"{msg_id}.{ts_val}.".encode("utf-8") + payload_b
                    b64 = base64.b64encode(hmac.new(secret.encode("utf-8"), signed_payload, hash_fn).digest()).decode("ascii")
                    headers.setdefault("webhook-id", msg_id)
                    headers.setdefault("webhook-timestamp", ts_val)
                    headers[str(hmac_cfg.get("header") or "webhook-signature")] = f"v1,{b64}"
                else:
                    mac_raw = hmac.new(secret.encode("utf-8"), payload_b, hash_fn).digest()
                    digest = base64.b64encode(mac_raw).decode("ascii") if hmac_cfg.get("encoding") == "base64" else mac_raw.hex()
                    sig_hdr = str(hmac_cfg.get("header") or "X-Webhook-Signature")
                    sig_prefix = str(hmac_cfg.get("prefix") or "")
                    headers[sig_hdr] = f"{sig_prefix}{digest}"

        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        set_cookies: list[str] = []
        t_start = time.monotonic()
        try:
            with opener.open(req, timeout=timeout) as resp:
                status = resp.status
                resp_headers, set_cookies = _extract_headers_and_cookies(resp.headers)
                ctype_low = resp_headers.get("content-type", "").lower()
                if "text/event-stream" in ctype_low:
                    max_sse_bytes = int(spec.get("sse_max_bytes") or 65536)
                    raw_chunks: list[bytes] = []
                    total_b = 0
                    while total_b < max_sse_bytes:
                        line = resp.readline(8192)
                        if not line:
                            break
                        raw_chunks.append(line)
                        total_b += len(line)
                        if spec.get("sse_stop_on_blank") and line in (b"\n", b"\r\n"):
                            if total_b > 2:
                                break
                    raw_body = b"".join(raw_chunks)
                else:
                    raw_body = resp.read()
        except urllib.error.HTTPError as err:
            with err:
                status = err.code
                resp_headers, set_cookies = _extract_headers_and_cookies(err.headers)
                raw_body = err.read()
        elapsed_ms = round((time.monotonic() - t_start) * 1000.0, 2)

        text_body = raw_body.decode("utf-8", errors="replace")
        parsed_json: Any = None
        content_type = resp_headers.get("content-type", "")
        if "application/json" in content_type or text_body.lstrip().startswith(("{", "[")):
            try:
                parsed_json = json.loads(text_body)
            except json.JSONDecodeError:
                parsed_json = None

        for var_name, rule in (step_spec.get("extract") or {}).items():
            if not isinstance(rule, str) or ":" not in rule:
                continue
            source_kind, source_key = rule.split(":", 1)
            if source_kind == "json" and parsed_json is not None:
                found = _lookup_dotpath(parsed_json, source_key)
                if found is not None:
                    self.variables[var_name] = str(found)
            elif source_kind == "header":
                val = resp_headers.get(source_key.lower())
                if val is not None:
                    self.variables[var_name] = val
            elif source_kind == "cookie":
                for cookie in self.cookie_jar:
                    if cookie.name == source_key and cookie.value is not None:
                        self.variables[var_name] = cookie.value
                        break
            elif source_kind == "csrf":
                field_n = re.escape(source_key or "_token")
                m_c = (
                    re.search(rf'<input[^>]+name=["\']{field_n}["\'][^>]+value=["\']([^"\']*)["\']', text_body, re.IGNORECASE)
                    or re.search(rf'<input[^>]+value=["\']([^"\']*)["\'][^>]+name=["\']{field_n}["\']', text_body, re.IGNORECASE)
                    or re.search(r'<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\']([^"\']*)["\']', text_body, re.IGNORECASE)
                )
                if m_c:
                    self.variables[var_name] = m_c.group(1)
            elif source_kind == "regex":
                m_r = re.search(source_key, text_body, re.DOTALL)
                if m_r:
                    self.variables[var_name] = m_r.group(1) if m_r.groups() else m_r.group(0)

        return {
            "method": method,
            "uri": uri,
            "request_headers": headers,
            "status": status,
            "headers": resp_headers,
            "set_cookies": set_cookies,
            "body": text_body,
            "byte_length": len(raw_body),
            "raw_sha256": hashlib.sha256(raw_body).hexdigest(),
            "json": parsed_json,
            "elapsed_ms": elapsed_ms,
        }


def _safe_filename(contract_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", contract_id).strip("_") or "contract"


def save_contract(contracts_dir: Path, contract: ActionContract | dict[str, Any]) -> Path:
    contracts_dir.mkdir(parents=True, exist_ok=True)
    payload = asdict(contract) if isinstance(contract, ActionContract) else dict(contract)
    out_path = contracts_dir / f"{_safe_filename(str(payload['contract_id']))}.json"
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return out_path


def load_contracts(contracts_dir: Path) -> list[dict[str, Any]]:
    if not contracts_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(contracts_dir.glob("*.json")):
        if path.name == "index.json":
            continue
        items.append(json.loads(path.read_text(encoding="utf-8")))
    return items


def write_contract_index(contracts_dir: Path) -> Path:
    contracts = load_contracts(contracts_dir)
    index = {
        "schema_version": 1,
        "count": len(contracts),
        "contracts": [
            {
                "contract_id": c.get("contract_id"),
                "kind": c.get("kind", "http"),
                "feature": c.get("feature"),
                "method": c.get("method"),
                "uri": c.get("uri"),
                "capture_mode": c.get("capture_mode", "static"),
                "expected_status": c.get("expected_status"),
            }
            for c in contracts
        ],
    }
    out = contracts_dir / "index.json"
    out.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
    return out
