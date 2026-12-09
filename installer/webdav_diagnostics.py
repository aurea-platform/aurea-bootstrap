from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import urlsplit

from .checks import CheckResult, info, ok, warn
from .env_file import parse_env_file
from .env_validate import normalize_public_url
from .init_env import AUREA_PROXY_HTTP_PORT_DEFAULT


_PATH = "/api/webdav/"
_PROBES = (("OPTIONS", {}), ("PROPFIND", {"Depth": "0"}))


def check_webdav(env_path: Path) -> list[CheckResult]:
    env_values = parse_env_file(env_path) if env_path.exists() else {}
    public = normalize_public_url(env_values.get("AUREA_PUBLIC_URL", ""))
    port = env_values.get("AUREA_PROXY_HTTP_PORT") or AUREA_PROXY_HTTP_PORT_DEFAULT
    local = normalize_public_url(f"http://127.0.0.1:{port}")
    if not port.isascii() or not port.isdecimal():
        local = None

    results = []
    if not public:
        results.append(warn("Public WebDAV not checked", ["Set a valid AUREA_PUBLIC_URL."]))
    if not local:
        results.append(warn("Local WebDAV not checked", ["Set a valid AUREA_PROXY_HTTP_PORT."]))

    if public and public == local:
        return [_probe("Public/local", public, method, headers) for method, headers in _PROBES]

    for method, headers in _PROBES:
        public_result = _probe("Public", public, method, headers) if public else None
        local_result = _probe("Local", local, method, headers) if local else None
        results.extend(result for result in (public_result, local_result) if result is not None)
        if public_result and local_result and (
            (local_result.status == "OK" and public_result.status != "OK")
            or (local_result.status == "INFO" and public_result.status == "WARN")
        ):
            results.append(info(f"WebDAV {method} differs on the public path", [
                "Check public DNS, TLS and any reverse proxy, load balancer or WAF in front of aurea-proxy.",
            ]))
    return results


def _probe(label: str, url: str, method: str, headers: dict[str, str]) -> CheckResult:
    target = urlsplit(url)
    connect = HTTPSConnection if target.scheme == "https" else HTTPConnection
    title = f"{label} WebDAV {method}"
    # Direct HTTP, with no redirects, credentials or response body reads.
    try:
        with closing(connect(target.hostname, target.port, timeout=3)) as connection:
            connection.request(method, _PATH, headers=headers)
            with connection.getresponse() as response:
                status = response.status
                if method == "OPTIONS":
                    missing = [
                        name for name, tokens in (
                            ("DAV", {"1", "2"}),
                            ("MS-Author-Via", {"DAV"}),
                            ("Allow", {"OPTIONS", "PROPFIND"}),
                        )
                        if not tokens <= {part.strip().upper() for part in response.getheader(name, "").split(",")}
                    ]
    except (OSError, HTTPException, ValueError):
        return warn(f"{title} unverified", ["No HTTP response. Check connectivity, TLS trust and whether the service is running."])

    details = [f"HTTP {status}"]
    if method == "OPTIONS" and (200 <= status < 300 or status == 401):
        if missing:
            return warn(f"{title} missing expected headers or values", details + [", ".join(missing)])
        if status != 401:
            return ok(f"{title} advertises WebDAV", inline_detail=f"HTTP {status}")
    if method == "PROPFIND" and status == 207:
        return ok(f"{title} returned Multi-Status", inline_detail=f"HTTP {status}")
    if status == 401 or (method == "PROPFIND" and status == 404):
        return info(f"{title} unverified", [
            "The unauthenticated probe does not confirm access to a WebDAV resource.",
        ], inline_detail=f"HTTP {status} (unauthenticated)")
    return warn(f"{title} returned an unexpected response", details)
