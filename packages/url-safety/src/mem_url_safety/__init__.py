"""Safe, bounded metadata probes for caller-supplied HTTP URLs."""

from __future__ import annotations

import asyncio
import ipaddress
import mimetypes
import os
import re
import socket
import time
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

import httpx

__all__ = ["PublicUrlError", "fetch_file_info", "validate_public_url"]

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata",
        "metadata.google.internal",
        "instance-data",
        "instance-data.ec2.internal",
    }
)


class PublicUrlError(ValueError):
    """A safe public error category for URL probing failures."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason

    @property
    def is_invalid_parameter(self) -> bool:
        return self.reason in {
            "invalid_url", "private_address", "too_many_redirects",
            "invalid_redirect", "response_too_large", "invalid_content_length",
        }


def _parse_url(url: str) -> httpx.URL:
    if not isinstance(url, str) or not url or len(url) > 8192:
        raise PublicUrlError("invalid_url")
    if any(ord(char) < 32 or ord(char) == 127 for char in url):
        raise PublicUrlError("invalid_url")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise PublicUrlError("invalid_url") from exc
    if parsed.scheme.lower() not in _ALLOWED_SCHEMES or not parsed.hostname:
        raise PublicUrlError("invalid_url")
    if parsed.username is not None or parsed.password is not None or port is None and parsed.netloc.endswith(":"):
        raise PublicUrlError("invalid_url")
    try:
        target = httpx.URL(url)
    except (httpx.InvalidURL, UnicodeError) as exc:
        raise PublicUrlError("invalid_url") from exc
    if not target.raw_host or target.scheme not in _ALLOWED_SCHEMES:
        raise PublicUrlError("invalid_url")
    return target


def _is_public_address(raw: str) -> bool:
    try:
        address = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return (
        address.is_global
        and not address.is_multicast
        and not address.is_reserved
        and not (isinstance(address, ipaddress.IPv6Address) and address.is_site_local)
    )


async def validate_public_url(
    url: str,
    *,
    allow_private_networks: bool = False,
) -> str:
    """Validate protocol, hostname and every resolved address of ``url``."""

    await _resolve_target(url, allow_private_networks)
    return url


async def _resolve_target(
    url: str, allow_private_networks: bool
) -> tuple[httpx.URL, tuple[str, ...]]:
    target = _parse_url(url)
    hostname = target.raw_host.decode("ascii").rstrip(".")
    if not hostname:
        raise PublicUrlError("invalid_url")
    if not allow_private_networks and hostname in _BLOCKED_HOSTNAMES:
        raise PublicUrlError("private_address")
    try:
        port = target.port or (443 if target.scheme == "https" else 80)
        addresses = await asyncio.to_thread(
            socket.getaddrinfo,
            hostname,
            port,
            type=socket.SOCK_STREAM,
        )
    except (OSError, ValueError) as exc:
        raise PublicUrlError("dns_resolution_failed") from exc
    if not addresses:
        raise PublicUrlError("dns_resolution_failed")
    if not allow_private_networks and any(not _is_public_address(info[4][0]) for info in addresses):
        raise PublicUrlError("private_address")
    return target, tuple(dict.fromkeys(info[4][0] for info in addresses))


def _header_size(headers: httpx.Headers) -> int | None:
    raw = headers.get("Content-Length")
    if raw is None:
        return None
    try:
        size = int(raw)
    except ValueError as exc:
        raise PublicUrlError("invalid_content_length") from exc
    if size < 0:
        raise PublicUrlError("invalid_content_length")
    return size


def _filename(headers: httpx.Headers, url: str, content_type: str) -> tuple[str, str]:
    disposition = headers.get("Content-Disposition", "")
    match = re.search(r"filename\*=UTF-8''([^;]+)", disposition, re.IGNORECASE)
    if match is None:
        match = re.search(r"filename\s*=\s*\"([^\"]+)\"", disposition, re.IGNORECASE)
    if match is None:
        match = re.search(r"filename\s*=\s*([^;]+)", disposition, re.IGNORECASE)
    name = unquote(match.group(1).strip()) if match else ""
    if not name:
        name = unquote(PurePosixPath(urlsplit(url).path).name) or "unknown"
    name = os.path.basename(name.replace("\\", "/")) or "unknown"
    extension = os.path.splitext(name)[1]
    if not extension:
        guessed = mimetypes.guess_extension(content_type)
        if guessed:
            extension = guessed
            name = f"{name}{guessed}"
    return name, extension.lower()


async def _metadata(
    response: httpx.Response, url: str, target: httpx.URL, method: str, limit: int
) -> dict[str, Any]:
    size = _header_size(response.headers)
    if method == "GET":
        if size is not None and size > limit:
            raise PublicUrlError("response_too_large")
        total = 0
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > limit:
                raise PublicUrlError("response_too_large")
        if size is None:
            size = total
    content_type = response.headers.get(
        "Content-Type", "application/octet-stream"
    ).split(";", 1)[0].strip()
    file_name, file_ext = _filename(response.headers, str(target), content_type)
    return {
        "url": url,
        "file_name": file_name,
        "file_ext": file_ext,
        "file_size": size,
        "content_type": content_type,
    }


async def fetch_file_info(
    url: str,
    *,
    allow_private_networks: bool = False,
    max_redirects: int = 5,
    max_response_bytes: int = 10 * 1024 * 1024,
    total_timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Probe public URL metadata with bounded redirects, time and body size."""

    if max_response_bytes <= 0 or total_timeout_seconds <= 0:
        raise ValueError("probe limits must be positive")
    method = "HEAD"
    current = url
    deadline = time.monotonic() + total_timeout_seconds
    # Never share a TLS connection between different hosts resolving to the same IP.
    limits = httpx.Limits(max_keepalive_connections=0)
    try:
        async with asyncio.timeout(total_timeout_seconds), httpx.AsyncHTTPTransport(
            trust_env=False, limits=limits
        ) as transport:
            while True:
                target, addresses = await _resolve_target(current, allow_private_networks)
                response = None
                for index, address in enumerate(addresses):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise PublicUrlError("timeout")
                    # Bound one address attempt so a dead first address cannot consume
                    # the whole budget. All attempts still share the overall deadline.
                    attempt_timeout = remaining / (len(addresses) - index)
                    # Connect only to a checked address, retaining the original HTTP and TLS identity.
                    request = httpx.Request(
                        method,
                        target.copy_with(host=address),
                        headers={"Host": target.netloc, "Accept-Encoding": "identity"},
                        extensions={"sni_hostname": target.raw_host.decode("ascii")},
                    )
                    try:
                        async with asyncio.timeout(attempt_timeout):
                            response = await transport.handle_async_request(request)
                        break
                    except (TimeoutError, httpx.ConnectError, httpx.ConnectTimeout):
                        if index == len(addresses) - 1:
                            raise
                assert response is not None
                try:
                    if response.status_code in _REDIRECT_CODES:
                        location = response.headers.get("Location")
                        if not location or any(ord(c) < 32 or ord(c) == 127 for c in location):
                            raise PublicUrlError("invalid_redirect")
                        if max_redirects <= 0:
                            raise PublicUrlError("too_many_redirects")
                        max_redirects -= 1
                        try:
                            current = urljoin(current, location)
                        except ValueError as exc:
                            raise PublicUrlError("invalid_redirect") from exc
                    elif response.status_code == 200:
                        return await _metadata(response, url, target, method, max_response_bytes)
                    elif method == "HEAD":
                        method, current = "GET", url
                    else:
                        raise PublicUrlError("upstream_status")
                finally:
                    await response.aclose()
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise PublicUrlError("timeout") from exc
    except httpx.RequestError as exc:
        raise PublicUrlError("upstream_unavailable") from exc
