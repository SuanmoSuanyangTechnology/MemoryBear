"""OpenAI 兼容连接的出站边界。鉴权始终只发往已检查的实际地址。"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import AsyncIterator

import httpx


class InvalidTarget(ValueError):
    pass


def _check_ip(address: str, port: int, private_targets: tuple[str, ...]) -> None:
    ip = ipaddress.ip_address(address)
    if (
        ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or (not ip.is_global and f"{ip}:{port}" not in private_targets)
    ):
        raise InvalidTarget("Disallowed target")


def validate_target(url: httpx.URL, private_targets: tuple[str, ...]) -> int:
    if url.scheme not in {"https", "http"} or not url.host or url.userinfo or url.port == 0:
        raise InvalidTarget("Invalid endpoint")
    port = url.port or (443 if url.scheme == "https" else 80)
    if not 1 <= port <= 65535:
        raise InvalidTarget("Invalid port")
    host = url.raw_host.decode()
    try:
        ipaddress.ip_address(host)
    except ValueError as exc:
        if len(host) > 253 or any(
            not re.fullmatch(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?", label)
            for label in host.rstrip(".").split(".")
        ):
            raise InvalidTarget("Invalid host") from exc
    else:
        _check_ip(host, port, private_targets)
    return port


class _LimitedStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream, limit: int) -> None:
        self.stream = stream
        self.remaining = limit

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self.stream:
                self.remaining -= len(chunk)
                if self.remaining < 0:
                    raise httpx.DecodingError("Upstream response too large")
                yield chunk
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        await self.stream.aclose()


class CustomTransport(httpx.AsyncHTTPTransport):
    def __init__(self, concurrency: int, private_targets: tuple[str, ...]) -> None:
        # 固定 IP 后同地址不同域名不能共享 TLS 连接。
        super().__init__(
            trust_env=False,
            limits=httpx.Limits(
                max_connections=concurrency,
                max_keepalive_connections=0,
            ),
        )
        self.private_targets = private_targets
        self.resolvers = asyncio.Semaphore(concurrency)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        port = validate_target(url, self.private_targets)
        if request.method == "GET":
            if not url.path.endswith("/models"):
                raise InvalidTarget("Invalid discovery path")
        elif request.method != "POST" or not url.path.endswith(
            ("/chat/completions", "/embeddings")
        ):
            raise InvalidTarget("Invalid inference path")
        try:
            async with self.resolvers:
                addresses = await asyncio.get_running_loop().getaddrinfo(
                    url.raw_host.decode(), port, type=socket.SOCK_STREAM
                )
        except OSError as exc:
            raise httpx.ConnectError("Resolution failed") from exc
        if not addresses:
            raise InvalidTarget("No target")
        for record in addresses:
            _check_ip(str(record[4][0]), port, self.private_targets)

        request.headers["Host"] = url.netloc.decode()
        request.headers["Accept-Encoding"] = "identity"
        for header in ("cookie", "openai-organization", "openai-project"):
            request.headers.pop(header, None)
        request.extensions["sni_hostname"] = url.raw_host.decode()
        request.url = url.copy_with(host=str(addresses[0][4][0]))
        try:
            response = await super().handle_async_request(request)
        finally:
            request.url = url
        # 错误正文和 Location 可能回显凭据；只向 SDK 传状态码。
        if not response.is_success:
            await response.aclose()
            return httpx.Response(response.status_code, json={})
        if response.headers.get("content-encoding", "identity") != "identity":
            await response.aclose()
            raise httpx.DecodingError("Unsupported response encoding")
        response.headers.pop("set-cookie", None)
        limit = 1024 * 1024 if request.method == "GET" else 16 * 1024 * 1024
        assert isinstance(response.stream, httpx.AsyncByteStream)
        response.stream = _LimitedStream(response.stream, limit)
        return response
