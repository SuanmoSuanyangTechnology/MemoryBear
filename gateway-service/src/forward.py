"""Forward target resolution: path prefix → target service (static config → K8s Service DNS).

Forwarder: unified forwarding — external paths /api|/v1 → internal /internal/v1,
forward-whitelisted request headers plus all x-* headers (identity headers were
sanitized and re-injected by the middleware after termination). Credential face:
both strategies terminate credentials in the middleware, so this layer never
carries external authorization / x-api-key — except on the public share-view
exemption, where the client's Authorization is deliberately captured by the
middleware (it carries a share access token, not a platform credential) and
forwarded verbatim; the enterprise gateway rewrites the middleware-injected
internal token as authorization: Bearer (the x-internal-token header itself is
not forwarded — avoids a second credential source downstream).

Streaming/buffered is not route-configured: every request goes send(stream=True)
and the split follows upstream response headers (response-header driven, see
is_streaming_response) — download/export stream chunk by chunk, JSON etc. are
buffered.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import cache
from typing import Literal, Protocol

import httpx
from error_core.codes import BizCode
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from memorybear_grpc.metadata import traceparent_trace_id
from observability_core.trace import TRACE_ID_HEADER, get_trace_id
from pydantic import BaseModel
from starlette.convertors import UUIDConvertor
from starlette.types import Receive, Scope, Send

from .circuit import CircuitBreaker
from .envelope import fail_envelope
from .knowledge_routes import versioned_knowledge_target
from .metrics import (
    gateway_circuit_breaker_state,
    gateway_forward_requests_total,
    gateway_forward_retries_total,
    gateway_upstream_errors_total,
)
from .stream_gate import StreamGate

logger = logging.getLogger(__name__)

# 透传白名单：网关只透传这些请求头（对齐老单体 transport.request_headers 语义）。
# Idempotency-Key 是契约要求的幂等键（外部目录安装等写接口），非凭据，必须透传。
_FORWARD_HEADERS = (
    "accept", "accept-language", "content-type", "content-length", "range",
    "idempotency-key", "mcp-protocol-version", "if-none-match",
)
# Hop-by-hop/length headers stripped from responses: streaming rebuilds the
# framing itself. Attachment downloads re-add the upstream content-length (raw
# byte pass-through keeps the declaration valid).
_DROP_HEADERS = ("content-length", "transfer-encoding", "connection")
# 流式内容类型：命中即逐块透传。KB 现状流式响应即下载/导出
# （file.py/knowledge.py StreamingResponse：application/octet-stream、zip、csv），
# 无 text/event-stream 端点；新增流式类型加进集合即可，无需路由配置
_STREAMING_CONTENT_TYPES = frozenset({
    "application/octet-stream", "application/zip", "text/csv", "text/event-stream",
})


def is_streaming_response(headers) -> bool:
    """响应头驱动分流：流式内容类型或显式 Content-Disposition: attachment 下载头
    → 逐块透传；否则缓冲交付。响应侧事实是唯一依据——下载类请求（fetch/a 标签）
    请求头不携带流式意图，Accept 判别不可行。"""
    content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type in _STREAMING_CONTENT_TYPES:
        return True
    return "attachment" in headers.get("content-disposition", "").lower()


def rewrite_internal_path(external_path: str) -> str:
    if external_path.startswith("/internal/v1/"):
        return external_path
    if external_path.startswith("/api/"):
        return "/internal/v1" + external_path[len("/api"):]
    if external_path.startswith("/v1/"):
        return "/internal/v1" + external_path[len("/v1"):]
    return external_path


@cache
def _compile_api_key_path(template: str) -> tuple[str, re.Pattern[str]]:
    """Compile one "METHOD /path/{param}" allowlist entry into (method, regex).

    ``{param}`` matches one segment, and ``{id:uuid}`` matches a UUID segment.
    Cache the result for the route's lifetime.
    """
    method, _, path = template.partition(" ")
    parts = re.split(r"(\{[^}]+\})", path.strip())
    regex = []
    for index, part in enumerate(parts):
        if index % 2 == 0:
            regex.append(re.escape(part))
        elif part.endswith(":uuid}"):
            regex.append(UUIDConvertor.regex)
        else:
            regex.append("[^/]+")
    return method.strip().upper(), re.compile("".join(regex))


class TargetRoute(BaseModel):
    path_prefix: str
    service: str
    base_url: str      # K8s Service DNS 名，如 http://mem-knowledge:8080
    aud: str           # 内部 token 受众 = 目标服务名
    # API-key scope gate: scopes an API key must carry to use this route (all-of,
    # matching the monolith's @require_api_key semantics). Empty = no API-key
    # usage declared; the pipeline denies those requests (fail-closed) instead of
    # letting a missing declaration silently widen a key's reach.
    required_scopes: tuple[str, ...] = ()
    # API-key path allowlist: "METHOD /template" entries (e.g.
    # "GET /v1/tools/{tool_id}"), matched against the *external* path. Empty = no
    # allowlist declared → opt-in, the route keeps its previous behaviour. A
    # non-empty list is an exhaustive contract: anything not listed is denied at
    # termination (403 for an unlisted path, 405 for an unlisted method).
    api_key_paths: tuple[str, ...] = ()
    # internal：沿用 /api|/v1 → /internal/v1 重写（core 默认）。
    # preserve：原样转发（企业 /api/market 直连 market-service）。
    path_mode: Literal["internal", "preserve"] = "internal"
    # terminate（默认）：验凭据并注入身份 / 内部 token。
    # passthrough：不验凭据、不注入身份，Authorization 原样转发，路径不改写
    # （/sys 管理面；身份由目标服务用平台管理员凭据自行验签）。
    auth_mode: Literal["terminate", "passthrough"] = "terminate"
    # Optional gRPC dispatch: base_url stays the HTTP fallback so one route
    # entry flips transports without a second config surface.
    # None = inherit GATEWAY_APP_CHAT_PROTOCOL; an explicit value in the route
    # file wins so a hot reload can roll back without touching the deployment.
    protocol: Literal["http", "grpc"] | None = None
    grpc_target: str | None = None
    grpc_method: str = ""

    def target_path(self, external_path: str, *, method: str = "GET") -> str:
        if self.path_mode == "preserve":
            return external_path
        if self.service == "kb":
            target = versioned_knowledge_target(external_path, method)
            if target is not None:
                return target
        return rewrite_internal_path(external_path)

    def api_key_path_verdict(self, method: str, path: str) -> str | None:
        """Allowlist verdict for one API-key request.

        Returns ``None`` when allowed, ``"method"`` when the path is in the
        contract but this method is not, and ``"path"`` when the path is not in
        the contract at all. Opt-in: a route without ``api_key_paths`` always
        allows.

        HEAD is matched as GET (Starlette adds HEAD to every GET route, so a bare
        probe must not regress to 405). The trailing slash is dropped from the
        request side only: ``/v1/tools/`` and ``/v1/tools`` are one contract
        entry — the gateway does not follow the downstream 307.
        """
        if not self.api_key_paths:
            return None
        wanted = "GET" if method.upper() == "HEAD" else method.upper()
        target = path.rstrip("/") or "/"
        path_matched = False
        for template in self.api_key_paths:
            template_method, pattern = _compile_api_key_path(template)
            if pattern.fullmatch(target) is None:
                continue
            if template_method == wanted:
                return None
            path_matched = True
        return "method" if path_matched else "path"


class TargetResolver(Protocol):
    """抽象留扩展点：static → Consul/服务网格 只换实现（设计 4.1.1 / 4.6）。"""

    def resolve(self, path: str) -> TargetRoute | None: ...


class StaticTargetResolver:
    def __init__(self, routes: list[TargetRoute]) -> None:
        # 前缀最长匹配：按 path_prefix 长度降序，首个命中即返回
        self._routes = sorted(routes, key=lambda r: len(r.path_prefix), reverse=True)

    def replace(self, routes: list[TargetRoute]) -> None:
        """Atomically swap the route table; in-flight requests keep their route."""

        self._routes = sorted(routes, key=lambda r: len(r.path_prefix), reverse=True)

    @property
    def size(self) -> int:
        return len(self._routes)

    def resolve(self, path: str) -> TargetRoute | None:
        for route in self._routes:
            if path.startswith(route.path_prefix):
                return route
        return None


class _GuardedStream:
    """Async iterator that always runs stream shutdown.

    ``aclose()`` on a never-started async generator does not execute its body,
    so a plain generator's ``finally`` would leak both the StreamGate slot and
    the upstream ``httpx.Response`` when closed before the first read.
    """

    def __init__(
        self,
        generator: AsyncIterator[bytes],
        shutdown: Callable[[], Awaitable[None]],
    ) -> None:
        self._generator = generator
        self._shutdown = shutdown

    def __aiter__(self) -> _GuardedStream:
        return self

    async def __anext__(self) -> bytes:
        try:
            return await self._generator.__anext__()
        except BaseException:
            await self._shutdown()
            raise

    async def aclose(self) -> None:
        with contextlib.suppress(BaseException):
            await self._generator.aclose()
        await self._shutdown()


class GuardedStreamingResponse(StreamingResponse):
    """StreamingResponse that always closes the body iterator.

    Starlette never closes ``body_iterator`` itself: when the
    ``http.response.start`` send fails or the response task is cancelled before
    /between reads, the iterator is abandoned without ``aclose()``, leaking the
    StreamGate slot and the upstream response. The ``finally`` hook below runs
    the iterator's cleanup on every exit path; ``_GuardedStream`` (and the gRPC
    ``_SSEStream``) make that cleanup deterministic even for a never-started
    body and keep repeated calls idempotent.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(Exception):
                    await aclose()


class Forwarder:
    def __init__(self, client: httpx.AsyncClient,
                 circuit_factory: Callable[[], CircuitBreaker] | None = None,
                 streaming_max_connections: int = 100,
                 sse_idle_timeout: float = 300.0,
                 read_timeout: float = 30.0,
                 gate: StreamGate | None = None) -> None:
        self._client = client
        # One breaker per target service: a dead dependency must not short-circuit
        # requests to healthy ones (a single shared breaker would open globally).
        self._circuit_factory = circuit_factory or CircuitBreaker
        self._circuits: dict[str, CircuitBreaker] = {}
        # HTTP and gRPC share one concurrency budget and one active-streams gauge
        # when the gateway injects the same gate into both forwarders.
        self._gate = gate or StreamGate(streaming_max_connections)
        # 流式空闲看门狗：读无超时上限，但上游超过该时长不发数据即视为挂死，回收流
        self._sse_idle_timeout = sse_idle_timeout
        # 缓冲分支体读取超时（对齐老 forward() 的 read=30s）：响应头已到、体迟迟
        # 不来/读断时快速失败，不占满看门狗时长
        self._read_timeout = read_timeout

    @property
    def _active_streams(self) -> int:
        """Active streaming responses; the gate is shared with the gRPC path."""
        return self._gate.active

    async def aclose(self) -> None:
        """Close the underlying HTTP connection pool on gateway shutdown."""
        await self._client.aclose()

    def _circuit_for(self, service: str) -> CircuitBreaker:
        circuit = self._circuits.get(service)
        if circuit is None:
            circuit = self._circuits[service] = self._circuit_factory()
        return circuit

    def circuit_for(self, service: str) -> CircuitBreaker:
        """The breaker for one target; the gRPC path shares it with HTTP."""
        return self._circuit_for(service)

    def internal_path(self, external_path: str) -> str:
        return rewrite_internal_path(external_path)

    def build_headers(self, request: Request) -> dict[str, str]:
        headers: dict[str, str] = {}
        for name in _FORWARD_HEADERS:
            value = request.headers.get(name)
            if value is not None:
                headers[name] = value
        # traceparent is the standard non-x-* tracing carrier; only a valid
        # value is propagated so malformed input cannot poison downstream logs.
        traceparent = request.headers.get("traceparent")
        if traceparent_trace_id(traceparent) is not None:
            headers["traceparent"] = traceparent
        # Identity headers (x-user-id / x-tenant-id / x-kb-* / x-model-* ...) were
        # sanitized and injected by the middleware after termination; re-serialize
        # them from the scope here. Credential headers no longer reach this layer:
        # only the enterprise internal token is rewritten as Authorization below,
        # and x-api-key / x-internal-token stay gateway-internal (defense in depth).
        internal = getattr(request.state, "internal_token", None)
        for name, value in request.headers.items():
            low = name.lower()
            if low.startswith("x-") and low not in (
                "x-api-key", "x-internal-token", "x-trace-id"
            ):
                headers[name] = value
        # Correlation id for this hop: the middleware-resolved trace (adopted
        # upstream value or generated), never the raw client header.
        trace_id = get_trace_id()
        if trace_id:
            headers[TRACE_ID_HEADER] = trace_id
        if internal:
            # Enterprise gateway mode: rewrite the internal token as
            # authorization: Bearer <internal token> (the x-internal-token header
            # itself is not forwarded — avoids a second credential source downstream).
            headers["authorization"] = f"Bearer {internal}"
        else:
            # Public share-view exemption: the client's Authorization was
            # captured by the middleware (it carries the viewer's share access
            # token, not a platform credential) and is forwarded verbatim — the
            # split's public share routes verify it. Never set on terminated
            # paths (the middleware sanitizes it out of the scope there).
            exempted = getattr(request.state, "forward_authorization", None)
            if exempted:
                headers["authorization"] = exempted
        return headers

    async def forward(self, request: Request, route: TargetRoute) -> Response:
        circuit = self._circuit_for(route.service)
        # 熔断门只约束新连接：开路期间新请求直接 502，已建立的流不受影响（评审稿 4.1.4）
        if circuit.is_open():
            gateway_circuit_breaker_state.labels(target=route.service).set(1)
            return JSONResponse(
                status_code=502,
                content=fail_envelope(request, BizCode.SERVICE_UNAVAILABLE, "circuit open"),
            )
        gateway_circuit_breaker_state.labels(target=route.service).set(0)
        # request.url.path 不含查询串，query 须单独拼回，否则分页/过滤等参数静默丢失
        url = route.base_url + route.target_path(request.url.path, method=request.method)
        if request.url.query:
            url += "?" + request.url.query
        headers = self.build_headers(request)
        body = await request.body()
        # 评审稿 4.1.4：GET/HEAD 对上游 502/503/504 状态码重试 1 次（200ms 抖动），
        # 传输异常（超时/连不上）同规则重试；非幂等（POST 等）不重试。重试的首次
        # 5xx 不计数/不记熔断（breaker 只跟踪传输故障），最终响应才按现状记录。
        retriable = request.method in ("GET", "HEAD")
        for attempt in range(2 if retriable else 1):
            # client.request() 会预读完整响应（send 默认 stream=False），流式响应
            # 预读既让 aiter_raw 抛 StreamConsumed，又会永远挂起等 EOF——必须先
            # send(stream=True) 拿未消费的响应；流式/缓冲的分流依据是上游响应头
            # （content-type / content-disposition，见 is_streaming_response），
            # 只有拿到响应头才能判定。响应头等待阶段无读超时（QA 导出等生成型
            # 端点响应头可能晚到；连接建立 connect=5s 兜底）
            upstream_request = self._client.build_request(
                request.method, url, headers=headers, content=body,
                timeout=httpx.Timeout(connect=5.0, read=None, write=30.0, pool=5.0),
            )
            try:
                upstream = await self._client.send(upstream_request, stream=True)
            except httpx.TimeoutException:
                gateway_upstream_errors_total.labels(
                    target=route.service, error_type="timeout").inc()
                if not retriable or attempt == 1:
                    circuit.record_failure()
                    return JSONResponse(
                        status_code=504,
                        content=fail_envelope(
                            request, BizCode.SERVICE_UNAVAILABLE, "upstream timeout"
                        ),
                    )
                # 重试间隔 200ms 抖动：避免多个连接同时重试造成惊群
                await asyncio.sleep(random.uniform(0.15, 0.25))
                # Count after the backoff: a request cancelled while waiting never sends the retry.
                gateway_forward_retries_total.labels(
                    target=route.service, method=request.method).inc()
                continue
            except httpx.HTTPError:
                gateway_upstream_errors_total.labels(
                    target=route.service, error_type="connect").inc()
                if not retriable or attempt == 1:
                    circuit.record_failure()
                    return JSONResponse(
                        status_code=502,
                        content=fail_envelope(
                            request, BizCode.SERVICE_UNAVAILABLE, "upstream unavailable"
                        ),
                    )
                # 重试间隔 200ms 抖动：避免多个连接同时重试造成惊群
                await asyncio.sleep(random.uniform(0.15, 0.25))
                gateway_forward_retries_total.labels(
                    target=route.service, method=request.method).inc()
                continue
            if upstream.status_code in (502, 503, 504) and retriable and attempt == 0:
                # 5xx 时响应体尚未生成/无意义：关连接重发（流式下载同样受益——
                # 下载 503 重试一次无害）
                await upstream.aclose()
                await asyncio.sleep(random.uniform(0.15, 0.25))
                gateway_forward_retries_total.labels(
                    target=route.service, method=request.method).inc()
                continue
            # 建连成功即计数；流中途失败不 record_failure（熔断只约束新连接，
            # 已建立流的中断不代表上游整体不健康）
            gateway_forward_requests_total.labels(
                target=route.service, status_class=f"{upstream.status_code // 100}xx").inc()
            circuit.record_success()
            # 响应头驱动分流：流式类型（下载/导出）逐块透传，其余缓冲交付
            if is_streaming_response(upstream.headers):
                return await self._stream_response(request, route, upstream, url)
            return await self._buffered_response(request, route, upstream)

    async def _stream_response(self, request: Request, route: TargetRoute,
                               upstream: httpx.Response, url: str) -> Response:
        # Slots are claimed only after the response is known to be streaming:
        # buffered requests never consume the streaming budget.
        if not self._gate.acquire():
            # Budget exhausted: drop the connected response so the upstream
            # generator is cancelled; a rejection is not a failure.
            await upstream.aclose()
            return JSONResponse(
                status_code=503,
                content=fail_envelope(request, BizCode.SERVICE_UNAVAILABLE, "too many streams"),
            )
        closed = False

        async def shutdown() -> None:
            # The slot is held for the whole stream, not just until the response
            # object is built, otherwise the limit and gauge read zero while
            # streams are still running. The gate release cannot suspend, so it
            # survives cancellation; the finally still closes the upstream if
            # the release ever raises.
            nonlocal closed
            if not closed:
                closed = True
                try:
                    self._gate.release()
                finally:
                    await upstream.aclose()

        async def body_iter():
            try:
                # Reads have no total timeout, but silence longer than
                # sse_idle_timeout means the upstream is hung: reap the stream,
                # release the slot and close the connection in finally.
                it = upstream.aiter_raw()
                while True:
                    try:
                        chunk = await asyncio.wait_for(
                            it.__anext__(), timeout=self._sse_idle_timeout)
                    except StopAsyncIteration:
                        break
                    except TimeoutError:
                        logger.warning("stream idle timeout (%.0fs), closing upstream: %s %s",
                                       self._sse_idle_timeout, request.method, url)
                        break
                    except httpx.HTTPError:
                        logger.warning("upstream read error, closing stream: %s %s",
                                       request.method, url)
                        break
                    yield chunk
            finally:
                # Client disconnect/idle timeout cancels this generator ->
                # finally releases the slot and closes the upstream
                # (bidirectional cancellation).
                await shutdown()
        # Response headers keep the buffered branch's full pass-through
        # semantics: copy upstream headers, drop hop-by-hop ones. Attachment
        # downloads keep the upstream content-length: aiter_raw forwards the
        # exact bytes, and CL-sensitive consumers (model media fetch,
        # downloaders) require it; other streams stay chunked. Cache-Control is
        # never rewritten (the origin owns end-to-end caching);
        # X-Accel-Buffering is forced to no as a hop-local instruction to the
        # entry nginx.
        passthrough = {k.lower(): v for k, v in upstream.headers.items()
                       if k.lower() not in _DROP_HEADERS}
        content_length = upstream.headers.get("content-length")
        content_disposition = upstream.headers.get("content-disposition", "")
        if content_length and "attachment" in content_disposition.lower():
            passthrough["content-length"] = content_length
        passthrough["x-accel-buffering"] = "no"
        return GuardedStreamingResponse(_GuardedStream(body_iter(), shutdown),
                                        status_code=upstream.status_code,
                                        headers=passthrough)

    async def _buffered_response(self, request: Request, route: TargetRoute,
                                 upstream: httpx.Response) -> Response:
        # 缓冲交付：响应头已到，体读取给显式 read_timeout（默认 30s，对齐老
        # forward() 的 read=30）；超时/读断快速失败，不占满流式看门狗时长
        try:
            content = await asyncio.wait_for(upstream.aread(), timeout=self._read_timeout)
        except TimeoutError:
            gateway_upstream_errors_total.labels(
                target=route.service, error_type="timeout").inc()
            self._circuit_for(route.service).record_failure()
            return JSONResponse(
                status_code=504,
                content=fail_envelope(request, BizCode.SERVICE_UNAVAILABLE, "upstream timeout"),
            )
        except httpx.HTTPError:
            gateway_upstream_errors_total.labels(
                target=route.service, error_type="connect").inc()
            self._circuit_for(route.service).record_failure()
            return JSONResponse(
                status_code=502,
                content=fail_envelope(
                    request, BizCode.SERVICE_UNAVAILABLE, "upstream unavailable"
                ),
            )
        finally:
            try:
                await upstream.aclose()
            except Exception:
                logger.warning(
                    "upstream close failed: target=%s %s %s",
                    route.service,
                    request.method,
                    request.url.path,
                    exc_info=True,
                )
        return Response(
            content=content,
            status_code=upstream.status_code,
            headers={k.lower(): v for k, v in upstream.headers.items()
                     if k.lower() not in _DROP_HEADERS},
        )
