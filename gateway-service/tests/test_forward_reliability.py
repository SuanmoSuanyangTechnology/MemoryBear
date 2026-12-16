"""Reliability tests for HTTP forwarder retries and buffered response cleanup."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.requests import Request

from src.forward import Forwarder, TargetRoute
from src.metrics import gateway_forward_retries_total


def _make_request(method: str = "GET", path: str = "/api/knowledges/list") -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def _route(service: str) -> TargetRoute:
    return TargetRoute(
        path_prefix="/api/knowledges",
        service=service,
        base_url="http://mem-knowledge:8080",
        aud=service,
    )


def _retry_count(service: str, method: str) -> float:
    return gateway_forward_retries_total.labels(target=service, method=method)._value.get()


class _FakeUpstreamResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        body: bytes = b'{"ok":true}',
        aread_side_effect: Exception | BaseException | None = None,
        aclose_side_effect: BaseException | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = httpx.Headers(headers or {"content-type": "application/json"})
        self._body = body
        self._aread_side_effect = aread_side_effect
        self._aclose_side_effect = aclose_side_effect
        self.closed = False

    async def aread(self) -> bytes:
        if self._aread_side_effect is not None:
            raise self._aread_side_effect
        return self._body

    async def aclose(self) -> None:
        self.closed = True
        if self._aclose_side_effect is not None:
            raise self._aclose_side_effect


@pytest.mark.asyncio
async def test_buffered_response_closes_upstream_on_cancellation() -> None:
    """Client cancellation during buffered body read must still close upstream."""
    started = asyncio.Event()
    never = asyncio.Event()

    class _HangingResponse(_FakeUpstreamResponse):
        async def aread(self) -> bytes:
            started.set()
            await never.wait()
            return b""

    upstream = _HangingResponse()
    client = httpx.AsyncClient()
    try:
        forwarder = Forwarder(client, read_timeout=5.0)
        task = asyncio.create_task(
            forwarder._buffered_response(
                _make_request("GET"), _route("kb-cancel"), upstream  # type: ignore[arg-type]
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert upstream.closed is True
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_buffered_response_success_returns_body_and_closes_upstream() -> None:
    """Normal buffered response returns body/headers and closes upstream."""
    upstream = _FakeUpstreamResponse(
        status_code=200,
        headers={"content-type": "application/json", "x-request-id": "req-1"},
        body=b'{"status":"ok"}',
    )
    client = httpx.AsyncClient()
    try:
        forwarder = Forwarder(client, read_timeout=5.0)
        resp = await forwarder._buffered_response(
            _make_request("GET"), _route("kb-ok"), upstream  # type: ignore[arg-type]
        )
        assert resp.status_code == 200
        assert resp.body == b'{"status":"ok"}'
        assert resp.headers["x-request-id"] == "req-1"
        assert upstream.closed is True
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_buffered_response_close_error_does_not_mask_response(caplog) -> None:
    """upstream.aclose() failure must not mask 200, 502, or 504 buffered responses."""
    client = httpx.AsyncClient()
    try:
        forwarder = Forwarder(client, read_timeout=5.0)
        with caplog.at_level(logging.WARNING, logger="src.forward"):
            ok_upstream = _FakeUpstreamResponse(
                status_code=200,
                body=b'{"status":"ok"}',
                aclose_side_effect=RuntimeError("close error on 200"),
            )
            ok_resp = await forwarder._buffered_response(
                _make_request("GET"), _route("kb-close-200"), ok_upstream  # type: ignore[arg-type]
            )
            assert ok_resp.status_code == 200
            assert ok_resp.body == b'{"status":"ok"}'
            assert ok_upstream.closed is True

            timeout_upstream = _FakeUpstreamResponse(
                aread_side_effect=TimeoutError(),
                aclose_side_effect=RuntimeError("close error on 504"),
            )
            timeout_resp = await forwarder._buffered_response(
                _make_request("GET"),
                _route("kb-close-504"),
                timeout_upstream,  # type: ignore[arg-type]
            )
            assert timeout_resp.status_code == 504
            assert timeout_upstream.closed is True

            err_upstream = _FakeUpstreamResponse(
                aread_side_effect=httpx.ReadError("broken pipe"),
                aclose_side_effect=RuntimeError("close error on 502"),
            )
            err_resp = await forwarder._buffered_response(
                _make_request("GET"), _route("kb-close-502"), err_upstream  # type: ignore[arg-type]
            )
            assert err_resp.status_code == 502
            assert err_upstream.closed is True

        assert sum("upstream close failed" in rec.message for rec in caplog.records) == 3
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_buffered_response_close_error_does_not_mask_cancellation(caplog) -> None:
    """upstream.aclose() raising during cancellation must still propagate CancelledError."""
    started = asyncio.Event()
    never = asyncio.Event()

    class _HangingCloseErrorResponse(_FakeUpstreamResponse):
        async def aread(self) -> bytes:
            started.set()
            await never.wait()
            return b""

    upstream = _HangingCloseErrorResponse(
        aclose_side_effect=RuntimeError("close error on cancel")
    )
    client = httpx.AsyncClient()
    try:
        forwarder = Forwarder(client, read_timeout=5.0)
        with caplog.at_level(logging.WARNING, logger="src.forward"):
            task = asyncio.create_task(
                forwarder._buffered_response(
                    _make_request("GET"),
                    _route("kb-close-cancel"),
                    upstream,  # type: ignore[arg-type]
                )
            )
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert upstream.closed is True
        assert any("upstream close failed" in rec.message for rec in caplog.records)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_transport_timeout_retry_increments_retry_metric(monkeypatch) -> None:
    """GET retry after httpx.TimeoutException must increment retry metric."""
    monkeypatch.setattr("src.forward.asyncio.sleep", AsyncMock())
    service = "kb-timeout-retry"
    before = _retry_count(service, "GET")

    ok_response = _FakeUpstreamResponse(status_code=200, body=b"recovered")
    client = httpx.AsyncClient()
    try:
        client.send = AsyncMock(  # type: ignore[method-assign]
            side_effect=[httpx.ReadTimeout("timed out"), ok_response]
        )
        forwarder = Forwarder(client)
        resp = await forwarder.forward(_make_request("GET"), _route(service))
        assert resp.status_code == 200
        assert resp.body == b"recovered"
        assert _retry_count(service, "GET") == before + 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_transport_connect_error_retry_increments_retry_metric(monkeypatch) -> None:
    """GET retry after httpx.HTTPError must increment retry metric."""
    monkeypatch.setattr("src.forward.asyncio.sleep", AsyncMock())
    service = "kb-connect-retry"
    before = _retry_count(service, "GET")

    ok_response = _FakeUpstreamResponse(status_code=200, body=b"recovered")
    client = httpx.AsyncClient()
    try:
        client.send = AsyncMock(  # type: ignore[method-assign]
            side_effect=[httpx.ConnectError("refused"), ok_response]
        )
        forwarder = Forwarder(client)
        resp = await forwarder.forward(_make_request("GET"), _route(service))
        assert resp.status_code == 200
        assert resp.body == b"recovered"
        assert _retry_count(service, "GET") == before + 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_post_timeout_does_not_retry_or_increment_retry_metric() -> None:
    """Non-idempotent POST must not retry or increment retry metric on timeout."""
    service = "kb-post-timeout"
    before = _retry_count(service, "POST")

    client = httpx.AsyncClient()
    try:
        client.send = AsyncMock(  # type: ignore[method-assign]
            side_effect=httpx.ReadTimeout("timed out")
        )
        forwarder = Forwarder(client)
        resp = await forwarder.forward(_make_request("POST"), _route(service))
        assert resp.status_code == 504
        assert client.send.await_count == 1
        assert _retry_count(service, "POST") == before
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_503_retry_increments_retry_metric_and_closes_first_response(monkeypatch) -> None:
    """GET retry after upstream 503 closes the first response and counts the retry."""
    monkeypatch.setattr("src.forward.asyncio.sleep", AsyncMock())
    service = "kb-503-retry"
    before = _retry_count(service, "GET")

    first = _FakeUpstreamResponse(status_code=503, body=b"unavailable")
    second = _FakeUpstreamResponse(status_code=200, body=b"ok")
    client = httpx.AsyncClient()
    try:
        client.send = AsyncMock(side_effect=[first, second])  # type: ignore[method-assign]
        forwarder = Forwarder(client)
        resp = await forwarder.forward(_make_request("GET"), _route(service))
        assert resp.status_code == 200
        assert first.closed is True
        assert _retry_count(service, "GET") == before + 1
    finally:
        await client.aclose()


class _FakeStreamingResponse(_FakeUpstreamResponse):
    def __init__(self, chunks: list[bytes], *, hang_after: int | None = None) -> None:
        super().__init__(
            status_code=200,
            headers={"content-type": "text/event-stream"},
        )
        self._chunks = chunks
        self._hang_after = hang_after
        self.close_count = 0
        self.yielded_event = asyncio.Event()
        self._never = asyncio.Event()

    async def aiter_raw(self):
        for idx, chunk in enumerate(self._chunks):
            yield chunk
            if self._hang_after is not None and idx + 1 == self._hang_after:
                self.yielded_event.set()
                await self._never.wait()

    async def aclose(self) -> None:
        self.closed = True
        self.close_count += 1


@pytest.mark.asyncio
async def test_guarded_streaming_asgi_header_send_failure_releases_slot_and_upstream() -> None:
    """ASGI header send failure must release the StreamGate slot and close upstream."""
    upstream = _FakeStreamingResponse([b"data: one\n\n", b"data: two\n\n"])
    client = httpx.AsyncClient()
    try:
        forwarder = Forwarder(client, streaming_max_connections=1)
        req = _make_request("GET")
        resp = await forwarder._stream_response(
            req, _route("kb-stream-hdr-fail"), upstream, "http://mem-knowledge:8080/stream"  # type: ignore[arg-type]
        )
        assert forwarder._active_streams == 1

        async def receive():
            return {"type": "http.disconnect"}

        async def failing_send(message):
            if message["type"] == "http.response.start":
                raise ConnectionResetError("client disconnected before headers")

        with pytest.raises(ConnectionResetError):
            await resp(req.scope, receive, failing_send)

        assert forwarder._active_streams == 0
        assert upstream.closed is True
        assert upstream.close_count == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_guarded_streaming_asgi_mid_stream_cancel_releases_slot_and_upstream() -> None:
    """Task cancellation mid-stream through ASGI must release slot and close upstream once."""
    upstream = _FakeStreamingResponse([b"chunk-1", b"chunk-2"], hang_after=1)
    client = httpx.AsyncClient()
    try:
        forwarder = Forwarder(client, streaming_max_connections=1)
        req = _make_request("GET")
        resp = await forwarder._stream_response(
            req, _route("kb-stream-cancel"), upstream, "http://mem-knowledge:8080/stream"  # type: ignore[arg-type]
        )
        assert forwarder._active_streams == 1

        sent: list[dict] = []
        never_disconnect = asyncio.Event()

        async def receive():
            await never_disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        task = asyncio.create_task(resp(req.scope, receive, send))
        await upstream.yielded_event.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert any(m["type"] == "http.response.start" for m in sent)
        assert forwarder._active_streams == 0
        assert upstream.closed is True
        assert upstream.close_count == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_guarded_streaming_response_asgi_normal_completion_releases_slot_once() -> None:
    """Full ASGI streaming response delivers all chunks and cleans up exactly once."""
    upstream = _FakeStreamingResponse([b"chunk-1", b"chunk-2"])
    client = httpx.AsyncClient()
    try:
        forwarder = Forwarder(client, streaming_max_connections=1)
        req = _make_request("GET")
        resp = await forwarder._stream_response(
            req, _route("kb-stream-ok"), upstream, "http://mem-knowledge:8080/stream"  # type: ignore[arg-type]
        )
        sent: list[dict] = []
        never_disconnect = asyncio.Event()

        async def receive():
            await never_disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        await resp(req.scope, receive, send)

        body_chunks = [
            m["body"] for m in sent if m["type"] == "http.response.body" and m.get("body")
        ]
        assert body_chunks == [b"chunk-1", b"chunk-2"]
        assert forwarder._active_streams == 0
        assert upstream.closed is True
        assert upstream.close_count == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_forwarder_aclose_closes_http_client() -> None:
    """Forwarder.aclose() closes its underlying httpx.AsyncClient."""
    client = httpx.AsyncClient()
    forwarder = Forwarder(client)
    assert client.is_closed is False
    await forwarder.aclose()
    assert client.is_closed is True


@pytest.mark.asyncio
async def test_lifespan_shutdown_isolates_cleanup_failures(monkeypatch) -> None:
    """An error in an earlier lifespan cleanup step must not skip closing remaining resources."""
    from types import SimpleNamespace

    from fastapi import FastAPI

    from src import main as gateway_main

    events: list[str] = []

    async def init_redis():
        events.append("init_redis")

    async def close_redis():
        events.append("close_redis")

    class _FailingBackfill:
        async def aclose(self):
            events.append("backfill.aclose")
            raise RuntimeError("backfill shutdown failed")

    class _DummyForwarder:
        async def aclose(self):
            events.append("forwarder.aclose")

    class _DummyPool:
        async def aclose(self, grace_s: float = 0.0):
            events.append("pool.aclose")

    test_app = FastAPI()

    def fake_build_deps():
        test_app.state.identity_api_key_backfill = _FailingBackfill()
        test_app.state.forwarder = _DummyForwarder()
        test_app.state.grpc_pool = _DummyPool()
        return SimpleNamespace(resolver=SimpleNamespace())

    monkeypatch.setattr(gateway_main.gredis, "init_redis", init_redis)
    monkeypatch.setattr(gateway_main.gredis, "close_redis", close_redis)
    monkeypatch.setattr(gateway_main, "build_gateway_deps", fake_build_deps)
    monkeypatch.setattr(gateway_main.config, "active_routes_file", lambda: None)

    with pytest.raises(RuntimeError, match="backfill shutdown failed"):
        async with gateway_main.lifespan(test_app):
            pass

    assert events == [
        "init_redis",
        "backfill.aclose",
        "forwarder.aclose",
        "pool.aclose",
        "close_redis",
    ]


@pytest.mark.asyncio
async def test_lifespan_shutdown_times_out_hanging_cleanup_step(monkeypatch, caplog) -> None:
    """A hanging cleanup step must time out and still run all remaining shutdown steps."""
    from types import SimpleNamespace

    from fastapi import FastAPI

    from src import main as gateway_main

    events: list[str] = []
    never = asyncio.Event()

    async def init_redis():
        events.append("init_redis")

    async def close_redis():
        events.append("close_redis")

    class _HangingBackfill:
        async def aclose(self):
            events.append("backfill.aclose")
            await never.wait()

    class _DummyForwarder:
        async def aclose(self):
            events.append("forwarder.aclose")

    class _DummyPool:
        async def aclose(self, grace_s: float = 0.0):
            events.append("pool.aclose")

    test_app = FastAPI()

    def fake_build_deps():
        test_app.state.identity_api_key_backfill = _HangingBackfill()
        test_app.state.forwarder = _DummyForwarder()
        test_app.state.grpc_pool = _DummyPool()
        return SimpleNamespace(resolver=SimpleNamespace())

    monkeypatch.setattr(gateway_main, "_SHUTDOWN_STEP_TIMEOUT_S", 0.05)
    monkeypatch.setattr(gateway_main.gredis, "init_redis", init_redis)
    monkeypatch.setattr(gateway_main.gredis, "close_redis", close_redis)
    monkeypatch.setattr(gateway_main, "build_gateway_deps", fake_build_deps)
    monkeypatch.setattr(gateway_main.config, "active_routes_file", lambda: None)

    async def _run_lifespan() -> None:
        async with gateway_main.lifespan(test_app):
            pass

    with (
        caplog.at_level(logging.WARNING, logger="src.main"),
        pytest.raises(TimeoutError),
    ):
        await asyncio.wait_for(_run_lifespan(), timeout=1.0)

    assert events == [
        "init_redis",
        "backfill.aclose",
        "forwarder.aclose",
        "pool.aclose",
        "close_redis",
    ]
    assert any(
        "gateway shutdown step timed out" in rec.message
        and "identity_api_key_backfill.aclose" in rec.message
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_lifespan_shutdown_times_out_hanging_grpc_pool_and_closes_redis(
    monkeypatch, caplog
) -> None:
    """A hanging grpc_pool.aclose must respect grace_s + step timeout and still close Redis."""
    from types import SimpleNamespace

    from fastapi import FastAPI

    from src import main as gateway_main

    events: list[str] = []
    seen_grace: list[float] = []
    never = asyncio.Event()

    async def init_redis():
        events.append("init_redis")

    async def close_redis():
        events.append("close_redis")

    class _DummyForwarder:
        async def aclose(self):
            events.append("forwarder.aclose")

    class _HangingPool:
        async def aclose(self, grace_s: float = 0.0):
            seen_grace.append(grace_s)
            events.append("pool.aclose")
            await never.wait()

    test_app = FastAPI()

    def fake_build_deps():
        test_app.state.identity_api_key_backfill = None
        test_app.state.forwarder = _DummyForwarder()
        test_app.state.grpc_pool = _HangingPool()
        return SimpleNamespace(resolver=SimpleNamespace())

    monkeypatch.setenv("GRPC_SHUTDOWN_GRACE_S", "0.05")
    monkeypatch.setattr(gateway_main, "_SHUTDOWN_STEP_TIMEOUT_S", 0.05)
    monkeypatch.setattr(gateway_main.gredis, "init_redis", init_redis)
    monkeypatch.setattr(gateway_main.gredis, "close_redis", close_redis)
    monkeypatch.setattr(gateway_main, "build_gateway_deps", fake_build_deps)
    monkeypatch.setattr(gateway_main.config, "active_routes_file", lambda: None)

    async def _run_lifespan() -> None:
        async with gateway_main.lifespan(test_app):
            pass

    with (
        caplog.at_level(logging.WARNING, logger="src.main"),
        pytest.raises(TimeoutError),
    ):
        await asyncio.wait_for(_run_lifespan(), timeout=1.0)

    assert seen_grace == [0.05]
    assert events == [
        "init_redis",
        "forwarder.aclose",
        "pool.aclose",
        "close_redis",
    ]
    assert any(
        "gateway shutdown step timed out" in rec.message
        and "grpc_pool.aclose" in rec.message
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_lifespan_shutdown_preserves_cancellation_over_earlier_error(monkeypatch) -> None:
    """Cancellation during later shutdown must finish cleanup and re-raise CancelledError."""
    from types import SimpleNamespace

    from fastapi import FastAPI

    from src import main as gateway_main

    events: list[str] = []
    forwarder_started = asyncio.Event()
    never = asyncio.Event()

    async def init_redis():
        events.append("init_redis")

    async def close_redis():
        await asyncio.sleep(0)
        events.append("close_redis")

    class _FailingBackfill:
        async def aclose(self):
            events.append("backfill.aclose")
            raise RuntimeError("backfill shutdown failed")

    class _CancellableForwarder:
        async def aclose(self):
            events.append("forwarder.aclose")
            forwarder_started.set()
            await never.wait()

    class _DummyPool:
        async def aclose(self, grace_s: float = 0.0):
            await asyncio.sleep(0)
            events.append("pool.aclose")

    test_app = FastAPI()

    def fake_build_deps():
        test_app.state.identity_api_key_backfill = _FailingBackfill()
        test_app.state.forwarder = _CancellableForwarder()
        test_app.state.grpc_pool = _DummyPool()
        return SimpleNamespace(resolver=SimpleNamespace())

    monkeypatch.setattr(gateway_main.gredis, "init_redis", init_redis)
    monkeypatch.setattr(gateway_main.gredis, "close_redis", close_redis)
    monkeypatch.setattr(gateway_main, "build_gateway_deps", fake_build_deps)
    monkeypatch.setattr(gateway_main.config, "active_routes_file", lambda: None)

    async def _run_lifespan() -> None:
        async with gateway_main.lifespan(test_app):
            pass

    task = asyncio.create_task(_run_lifespan())
    await forwarder_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert events == [
        "init_redis",
        "backfill.aclose",
        "forwarder.aclose",
        "pool.aclose",
        "close_redis",
    ]


@pytest.mark.asyncio
async def test_grpc_forward_cancels_call_on_pre_first_frame_cancellation(monkeypatch) -> None:
    """Client cancellation while awaiting the first gRPC frame must cancel the upstream call."""
    from src.circuit import CircuitBreaker
    from src.grpc_forward import GrpcForwarder
    from src.stream_gate import StreamGate

    started = asyncio.Event()
    never = asyncio.Event()

    class _HangingCall:
        def __init__(self) -> None:
            self.cancelled = False

        async def read(self):
            started.set()
            await never.wait()

        def cancel(self) -> None:
            self.cancelled = True

    call = _HangingCall()

    class _FakeStub:
        def __init__(self, channel) -> None:
            pass

        def Chat(self, request, metadata=None, timeout=None, wait_for_ready=False):
            return call

    class _FakePool:
        async def channel(self, target: str):
            return object()

    monkeypatch.setattr("src.grpc_forward.chat_pb2_grpc.AppChatServiceStub", _FakeStub)

    grpc_forwarder = GrpcForwarder(
        pool=_FakePool(),  # type: ignore[arg-type]
        gate=StreamGate(1),
        circuit=CircuitBreaker(),
        default_protocol="grpc",
        default_target="app:50051",
    )
    route = TargetRoute(
        path_prefix="/api/chat",
        service="application-service",
        base_url="http://app:8080",
        aud="application-service",
        protocol="grpc",
        grpc_target="app:50051",
        grpc_method="Chat",
    )

    task = asyncio.create_task(grpc_forwarder.forward(_make_request("POST", "/api/chat"), route))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert call.cancelled is True
