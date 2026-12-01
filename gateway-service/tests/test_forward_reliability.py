"""Reliability tests for HTTP forwarder retries and buffered response cleanup."""

from __future__ import annotations

import asyncio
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
    ) -> None:
        self.status_code = status_code
        self.headers = httpx.Headers(headers or {"content-type": "application/json"})
        self._body = body
        self._aread_side_effect = aread_side_effect
        self.closed = False

    async def aread(self) -> bytes:
        if self._aread_side_effect is not None:
            raise self._aread_side_effect
        return self._body

    async def aclose(self) -> None:
        self.closed = True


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
            forwarder._buffered_response(_route("kb-cancel"), upstream)  # type: ignore[arg-type]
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
            _route("kb-ok"), upstream  # type: ignore[arg-type]
        )
        assert resp.status_code == 200
        assert resp.body == b'{"status":"ok"}'
        assert resp.headers["x-request-id"] == "req-1"
        assert upstream.closed is True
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
    def __init__(self, chunks: list[bytes]) -> None:
        super().__init__(
            status_code=200,
            headers={"content-type": "text/event-stream"},
        )
        self._chunks = chunks
        self.close_count = 0

    async def aiter_raw(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True
        self.close_count += 1


@pytest.mark.asyncio
async def test_stream_response_releases_slot_and_upstream_when_closed_before_first_read() -> None:
    """Closing a StreamingResponse before first __anext__ must not leak StreamGate or upstream."""
    upstream = _FakeStreamingResponse([b"data: one\n\n", b"data: two\n\n"])
    client = httpx.AsyncClient()
    try:
        forwarder = Forwarder(client, streaming_max_connections=1)
        resp = await forwarder._stream_response(
            _make_request("GET"), _route("kb-stream"), upstream, "http://mem-knowledge:8080/x"  # type: ignore[arg-type]
        )
        assert forwarder._active_streams == 1

        # Close the body iterator without ever calling __anext__ (simulates early disconnect).
        await resp.body_iterator.aclose()  # type: ignore[union-attr]

        assert forwarder._active_streams == 0
        assert upstream.closed is True
        assert upstream.close_count == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_stream_response_normal_consumption_releases_slot_and_closes_upstream_once() -> None:
    """Normal full stream consumption yields all chunks and cleans up exactly once."""
    upstream = _FakeStreamingResponse([b"chunk-1", b"chunk-2"])
    client = httpx.AsyncClient()
    try:
        forwarder = Forwarder(client, streaming_max_connections=1)
        resp = await forwarder._stream_response(
            _make_request("GET"), _route("kb-stream-ok"), upstream, "http://mem-knowledge:8080/x"  # type: ignore[arg-type]
        )
        received = [chunk async for chunk in resp.body_iterator]
        assert received == [b"chunk-1", b"chunk-2"]
        assert forwarder._active_streams == 0
        assert upstream.closed is True
        assert upstream.close_count == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_forwarder_aclose_closes_underlying_http_client() -> None:
    """Forwarder.aclose() must close its owned httpx.AsyncClient."""
    client = httpx.AsyncClient()
    forwarder = Forwarder(client)
    assert client.is_closed is False
    await forwarder.aclose()
    assert client.is_closed is True
