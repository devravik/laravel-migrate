"""Go ecosystem deterministic integrations: proxy.golang.org and pkg.go.dev."""

from __future__ import annotations

import os
import re
import urllib.parse
from typing import Any

from discovery.http_client import HttpGetFn, default_http_get, get_json


def _resolve_goproxy_bases() -> list[str]:
    raw = os.environ.get("GOPROXY", "").strip()
    if not raw:
        return ["https://proxy.golang.org"]
    bases = [
        part.strip().rstrip("/")
        for part in raw.split(",")
        if part.strip() and part.strip().lower() not in {"direct", "off"}
    ]
    return bases or ["https://proxy.golang.org"]


def escape_go_module(module: str) -> str:
    """Escape uppercase letters according to the Go module proxy protocol."""
    return re.sub(r"([A-Z])", lambda m: "!" + m.group(1).lower(), module)


def parse_go_mod_directive(go_mod_text: str) -> dict[str, Any]:
    """Extract `go` version directive and direct requires count from go.mod text."""
    go_ver = None
    m = re.search(r"^\s*go\s+([0-9]+\.[0-9]+(?:\.[0-9]+)?)", go_mod_text, re.MULTILINE)
    if m:
        go_ver = m.group(1)
    direct_deps = 0
    in_block: str | None = None
    for line in go_mod_text.splitlines():
        if "// indirect" in line:
            continue
        code = line.split("//", 1)[0].strip()
        if not code:
            continue
        if re.match(r"^(?:replace|exclude|retract)\s*\($", code):
            in_block = "skip"
            continue
        if re.match(r"^require\s*\($", code):
            in_block = "require"
            continue
        if code == ")":
            in_block = None
            continue
        if in_block == "skip" or "=>" in code:
            continue
        if code.startswith(("module ", "go ", "toolchain ", "replace ", "exclude ", "retract ")):
            continue
        single_req = False
        if code.startswith("require "):
            code = code[len("require "):].strip()
            single_req = True
        if (in_block == "require" or single_req) and re.match(r"^[a-zA-Z0-9._-]+/[^\s]+\s+v[^\s]+", code):
            direct_deps += 1
    return {"go_version_required": go_ver, "dependency_count": direct_deps}


def search_go_packages(
    query: str,
    *,
    limit: int = 3,
    http_get: HttpGetFn | None = None,
    timeout: float = 4.0,
) -> list[dict[str, Any]]:
    """Search pkg.go.dev for Go candidate packages matching a capability query."""
    if not query.strip():
        return []
    fn = http_get or default_http_get
    q = urllib.parse.quote_plus(query.strip())
    url = f"https://pkg.go.dev/search?q={q}&m=module"
    code, html = fn(url, {"Accept": "text/html"}, timeout)
    if code < 200 or code >= 300 or not html:
        return []

    seen: set[str] = set()
    results: list[dict[str, Any]] = []
    # Strip header, nav, and footer chrome so navbar/footer links never pollute results
    cleaned_html = re.sub(r"<(?:header|nav|footer)\b[^>]*>[\s\S]*?</(?:header|nav|footer)>", " ", html, flags=re.IGNORECASE)
    # Match pkg.go.dev snippet anchors pointing to module/package paths
    anchor_re = re.compile(
        r'<a[^>]+href="/((?:github\.com|golang\.org/x|gitlab\.com|go\.uber\.org|google\.golang\.org|[a-z0-9.-]+\.[a-z]{2,})/[^"?#\s<>]+)"[^>]*>',
        re.IGNORECASE,
    )
    excluded_domains = ("go.dev/", "pkg.go.dev/", "blog.golang.org/", "golang.org/doc")
    excluded_repo_suffixes = ("/issues", "/pulls", "/wiki", "/discussions", "/actions", "/security", "/releases")

    def _accept_path(mod_path: str) -> bool:
        low = mod_path.lower()
        if mod_path.startswith(("search", "std", "about", "license-policy")) or "/@" in mod_path:
            return False
        if any(low.startswith(d) for d in excluded_domains):
            return False
        if any(s in low for s in excluded_repo_suffixes):
            return False
        return True

    snippet_blocks = re.findall(
        r'<div[^>]+class="[^"]*SearchSnippet[^"]*"[^>]*>[\s\S]*?(?=<div[^>]+class="[^"]*SearchSnippet(?:-|\b)|</main>|<footer|$)',
        cleaned_html,
        flags=re.IGNORECASE,
    )
    if snippet_blocks:
        for block in snippet_blocks:
            for m in anchor_re.finditer(block):
                mod_path = m.group(1).strip("/")
                if not _accept_path(mod_path) or mod_path in seen:
                    continue
                seen.add(mod_path)
                results.append(
                    {
                        "package": mod_path,
                        "registry": "go",
                        "docs_url": f"https://pkg.go.dev/{mod_path}",
                        "discovery_source": "pkg.go.dev",
                    }
                )
                break
            if len(results) >= limit:
                break
        if results:
            return results

    for m in anchor_re.finditer(cleaned_html):
        mod_path = m.group(1).strip("/")
        if not _accept_path(mod_path):
            continue
        if mod_path in seen:
            continue
        seen.add(mod_path)
        results.append(
            {
                "package": mod_path,
                "registry": "go",
                "docs_url": f"https://pkg.go.dev/{mod_path}",
                "discovery_source": "pkg.go.dev",
            }
        )
        if len(results) >= limit:
            break
    return results


def _probe_goproxy_module(
    mod_path: str,
    bases: list[str],
    http_get: HttpGetFn | None,
    timeout: float,
) -> tuple[str, dict[str, Any] | None, str]:
    escaped = escape_go_module(mod_path)
    for proxy_base in bases:
        latest_url = f"{proxy_base}/{escaped}/@latest"
        code, cand = get_json(latest_url, http_get=http_get, timeout=timeout)
        if 200 <= code < 300 and isinstance(cand, dict):
            return mod_path, cand, proxy_base
    return mod_path, None, bases[0]


def fetch_go_module_metadata(
    module: str,
    *,
    http_get: HttpGetFn | None = None,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Query configured GOPROXY (@latest + .mod) and pkg.go.dev docs for a Go module (walking up subpackages)."""
    bases = _resolve_goproxy_bases()
    resolved_mod, data, used_proxy = _probe_goproxy_module(module, bases, http_get, timeout)
    if data is None and "/" in module:
        parts = module.split("/")
        min_cut = 3 if parts[0] in ("github.com", "gitlab.com", "bitbucket.org", "golang.org", "google.golang.org") else 2
        for cut in range(len(parts) - 1, min_cut - 1, -1):
            parent_mod = "/".join(parts[:cut])
            cand_mod, cand_data, cand_proxy = _probe_goproxy_module(parent_mod, bases, http_get, timeout)
            if cand_data is not None:
                resolved_mod, data, used_proxy = cand_mod, cand_data, cand_proxy
                break
    escaped = escape_go_module(resolved_mod)

    if not isinstance(data, dict):
        return {
            "package": module,
            "registry": "go",
            "latest_version": None,
            "published_at": None,
            "lookup_status": "offline_or_unavailable",
            "registry_url": f"https://pkg.go.dev/{module}",
            "docs_verified": False,
        }

    version = data.get("Version")
    go_mod_info: dict[str, Any] = {}
    if version:
        mod_url = f"{used_proxy}/{escaped}/@v/{version}.mod"
        fn = http_get or default_http_get
        m_code, m_body = fn(mod_url, {"Accept": "text/plain"}, timeout)
        if 200 <= m_code < 300 and m_body:
            go_mod_info = parse_go_mod_directive(m_body)

    # Probe pkg.go.dev documentation availability (prefer requested package URL, fallback to resolved module)
    docs_url = f"https://pkg.go.dev/{module}"
    fn = http_get or default_http_get
    d_code, d_html = fn(docs_url, {"Accept": "text/html"}, timeout)
    docs_verified = bool(200 <= d_code < 300 and d_html and "404" not in d_html[:200])
    if not docs_verified and resolved_mod != module:
        alt_docs = f"https://pkg.go.dev/{resolved_mod}"
        d_code2, d_html2 = fn(alt_docs, {"Accept": "text/html"}, timeout)
        if 200 <= d_code2 < 300 and d_html2 and "404" not in d_html2[:200]:
            docs_verified = True
            docs_url = alt_docs

    repo_url = None
    pkg_license = None
    canonical = resolved_mod or module
    if canonical.startswith(("github.com/", "gitlab.com/", "bitbucket.org/")):
        parts = canonical.split("/")
        if len(parts) >= 3:
            repo_url = f"https://{parts[0]}/{parts[1]}/{parts[2]}"
    if d_html:
        if not repo_url:
            gs_m = re.search(
                r'<meta\s+name=["\']go-source["\']\s+content=["\'][^"\']*\s+(https?://(?:github\.com|gitlab\.com|bitbucket\.org)/[^\s"\']+)["\']',
                d_html,
                re.IGNORECASE,
            )
            if gs_m:
                repo_url = gs_m.group(1).rstrip("/")
            else:
                rh_m = re.search(r'href="(https?://(?:github\.com|gitlab\.com|bitbucket\.org)/[^/"?#\s]+/[^/"?#\s]+)"', d_html, re.IGNORECASE)
                if rh_m:
                    repo_url = rh_m.group(1).rstrip("/")
        lic_m = re.search(
            r'data-test-id="UnitHeader-licenses?"[^>]*>[\s\S]{0,400}?<a[^>]*>([^<]+)</a>|Licenses?:\s*<a[^>]*>([^<]+)</a>',
            d_html,
            re.IGNORECASE,
        )
        if lic_m:
            raw_lic = (lic_m.group(1) or lic_m.group(2) or "").strip()
            if raw_lic and raw_lic.lower() not in ("none", "unknown", "none detected"):
                pkg_license = raw_lic

    out_meta: dict[str, Any] = {
        "package": canonical,
        "module": canonical,
        "registry": "go",
        "latest_version": version,
        "published_at": data.get("Time"),
        "go_version_required": go_mod_info.get("go_version_required"),
        "required_toolchain": go_mod_info.get("go_version_required"),
        "dependency_count": go_mod_info.get("dependency_count"),
        "docs_url": docs_url,
        "docs_verified": docs_verified,
        "repository_url": repo_url,
        **({"license": pkg_license} if pkg_license else {}),
        "registry_url": f"{used_proxy}/{escaped}/@latest",
        "lookup_status": "verified_online",
    }
    if resolved_mod != module:
        out_meta["requested_package"] = module
    return out_meta
