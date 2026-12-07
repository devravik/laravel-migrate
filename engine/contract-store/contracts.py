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
    body: str | bytes | None = None
    body_base64: str | None = None
    multipart_files: dict[str, Any] | None = None
    hmac: dict[str, Any] | None = None
    extract: dict[str, str] = field(default_factory=dict)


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


def _split_combined_set_cookies(raw_cookies: list[str]) -> list[str]:
    """Split HTTP-combined Set-Cookie headers without splitting Expires=Day, DD Mon YYYY commas."""
    out: list[str] = []
    split_re = re.compile(r",\s*(?=[!#$%&'*+\-.^_`|~0-9A-Za-z]+=)")
    for item in raw_cookies:
        if not item:
            continue
        parts = split_re.split(item)
        for p in parts:
            s = p.strip()
            if s:
                out.append(s)
    return out


def _extract_headers_and_cookies(headers_obj: Any) -> tuple[dict[str, str], list[str]]:
    lowered: dict[str, str] = {}
    if hasattr(headers_obj, "keys") and hasattr(headers_obj, "get_all"):
        seen_k: set[str] = set()
        for k in headers_obj.keys():
            kl = str(k).lower()
            if kl in seen_k:
                continue
            seen_k.add(kl)
            if kl == "set-cookie":
                continue
            vals = [str(v).strip() for v in (headers_obj.get_all(k) or []) if str(v).strip()]
            if vals:
                lowered[kl] = ", ".join(vals)
    else:
        for k, v in headers_obj.items():
            kl = str(k).lower()
            if kl == "set-cookie":
                continue
            lowered[kl] = f"{lowered[kl]}, {v}" if kl in lowered else str(v)

    raw_cookies = list(headers_obj.get_all("Set-Cookie") or []) if hasattr(headers_obj, "get_all") else []
    if not raw_cookies:
        for k, v in headers_obj.items():
            if str(k).lower() == "set-cookie" and v:
                raw_cookies.append(str(v))
    cookies = _split_combined_set_cookies(raw_cookies)
    if cookies:
        lowered["set-cookie"] = ", ".join(cookies)
    return lowered, cookies


def parse_set_cookie_attributes(set_cookies: list[str]) -> dict[str, dict[str, Any]]:
    """Extract safe Set-Cookie flags per cookie name without storing secret values."""
    attrs: dict[str, dict[str, Any]] = {}
    for raw in _split_combined_set_cookies(set_cookies):
        parts = [p.strip() for p in raw.split(";") if p.strip()]
        if not parts or "=" not in parts[0]:
            continue
        name = parts[0].split("=", 1)[0].strip()
        flags = {p.lower(): p for p in parts[1:]}
        samesite = None
        max_age: int | None = None
        expires: str | None = None
        path: str | None = None
        domain: str | None = None
        for fl_lower, fl_orig in flags.items():
            if fl_lower.startswith("samesite="):
                samesite = fl_orig.split("=", 1)[1].strip().lower()
            elif fl_lower.startswith("max-age="):
                try:
                    max_age = int(fl_orig.split("=", 1)[1].strip())
                except ValueError:
                    max_age = None
            elif fl_lower.startswith("expires="):
                expires = fl_orig.split("=", 1)[1].strip()
            elif fl_lower.startswith("path="):
                path = fl_orig.split("=", 1)[1].strip()
            elif fl_lower.startswith("domain="):
                domain = fl_orig.split("=", 1)[1].strip().lower()
        attrs[name] = {
            "httponly": "httponly" in flags,
            "secure": "secure" in flags,
            "partitioned": "partitioned" in flags,
            "samesite": samesite,
            "max_age": max_age,
            "expires": expires,
            "path": path,
            "domain": domain,
        }
    return attrs


def parse_content_disposition_filename(header_val: str | None) -> str | None:
    """Parse RFC 5987 filename* or standard filename parameter from Content-Disposition."""
    if not header_val:
        return None
    m_ext = re.search(r"filename\*\s*=\s*([^;]+)", header_val, re.IGNORECASE)
    if m_ext:
        raw_ext = m_ext.group(1).strip().strip('"')
        if "''" in raw_ext:
            _, encoded_part = raw_ext.split("''", 1)
            return urllib.parse.unquote(encoded_part)
        return urllib.parse.unquote(raw_ext)
    m_std = re.search(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\s]+)', header_val, re.IGNORECASE)
    if m_std:
        return (m_std.group(1) or m_std.group(2) or "").strip() or None
    return None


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

        raw_headers = spec.get("headers") or {}
        redacted_dropped = [str(k) for k, v in raw_headers.items() if v == "<redacted>"]
        headers = {
            k: v
            for k, v in raw_headers.items()
            if v != "<redacted>"
        }
        has_accept = any(str(k).lower() == "accept" for k in headers)
        if not has_accept:
            is_api_route = uri.lstrip("/").startswith("api/") or spec.get("json_body") is not None or spec.get("expected_format") == "json"
            headers["Accept"] = "application/json" if is_api_route else "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8"

        body_bytes: bytes | None = None
        multipart_files = spec.get("multipart_files") or spec.get("files")
        if isinstance(multipart_files, dict) and multipart_files:
            body_bytes, mp_ctype = _encode_multipart(spec.get("form_body"), multipart_files)
            headers["Content-Type"] = mp_ctype
        elif spec.get("body_base64") is not None:
            body_bytes = base64.b64decode(str(spec["body_base64"]))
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
        ttfe_ms: float | None = None
        sse_timed_out = False
        redirect_chain: list[dict[str, Any]] = []
        max_redirects = int(spec.get("max_redirects") or 5) if spec.get("follow_redirects") else 0
        cur_req = req
        for hop_idx in range(max_redirects + 1):
            try:
                with opener.open(cur_req, timeout=timeout) as resp:
                    status = resp.status
                    resp_headers, set_cookies = _extract_headers_and_cookies(resp.headers)
                    ctype_low = resp_headers.get("content-type", "").lower()
                    if "text/event-stream" in ctype_low:
                        max_sse_bytes = int(spec.get("sse_max_bytes") or 65536)
                        raw_chunks: list[bytes] = []
                        total_b = 0
                        seen_data_event = False
                        while total_b < max_sse_bytes:
                            try:
                                line = resp.readline(8192)
                            except (TimeoutError, OSError):
                                sse_timed_out = True
                                break
                            if not line:
                                break
                            if ttfe_ms is None and not line.startswith(b":") and line.strip():
                                ttfe_ms = round((time.monotonic() - t_start) * 1000.0, 2)
                            if line.startswith((b"data:", b"event:", b"id:")):
                                seen_data_event = True
                            raw_chunks.append(line)
                            total_b += len(line)
                            if spec.get("sse_stop_on_blank") and seen_data_event and line in (b"\n", b"\r\n"):
                                break
                        raw_body = b"".join(raw_chunks)
                    else:
                        raw_body = resp.read()
            except urllib.error.HTTPError as err:
                with err:
                    status = err.code
                    resp_headers, set_cookies = _extract_headers_and_cookies(err.headers)
                    try:
                        raw_body = err.read()
                    except (TimeoutError, OSError):
                        raw_body = b""
            if spec.get("follow_redirects") and status in (301, 302, 303, 307, 308) and hop_idx < max_redirects:
                loc = resp_headers.get("location")
                if loc:
                    redirect_chain.append({"status": status, "location": loc})
                    next_url = urllib.parse.urljoin(cur_req.full_url, loc)
                    next_method = "GET" if status in (301, 302, 303) else cur_req.get_method()
                    next_data = None if next_method == "GET" else cur_req.data
                    cur_req = urllib.request.Request(next_url, data=next_data, headers=headers, method=next_method)
                    continue
            break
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
                        val = cookie.value
                        if source_key.upper() == "XSRF-TOKEN":
                            val = urllib.parse.unquote(val)
                        self.variables[var_name] = val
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
            "redacted_headers_dropped": redacted_dropped,
            "status": status,
            "headers": resp_headers,
            "set_cookies": set_cookies,
            "download_filename": parse_content_disposition_filename(resp_headers.get("content-disposition")),
            "body": text_body,
            "body_base64": base64.b64encode(raw_body).decode("ascii"),
            "byte_length": len(raw_body),
            "raw_sha256": hashlib.sha256(raw_body).hexdigest(),
            "json": parsed_json,
            "elapsed_ms": elapsed_ms,
            "ttfe_ms": ttfe_ms,
            "sse_timed_out": sse_timed_out,
            "redirect_chain": redirect_chain,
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
