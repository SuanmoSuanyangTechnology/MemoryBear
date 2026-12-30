from __future__ import annotations

import asyncio
import logging

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from starlette.middleware.base import BaseHTTPMiddleware

from observability_core.middleware import TraceIdMiddleware
from observability_core.request_logging import RequestLoggingMiddleware
from observability_core.trace import (
    get_trace_id,
    get_traceparent,
    reset_trace_id,
    reset_traceparent,
    resolve_trace,
    set_trace_id,
    set_traceparent,
    traceparent_trace_id,
)

VALID_TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
VALID_TRACEPARENT = f"00-{VALID_TRACE_ID}-00f067aa0ba902b7-01"


def test_resolve_trace_falls_back_to_traceparent_when_x_trace_id_is_invalid() -> None:
    trace_id, traceparent = resolve_trace(
        {
            "X-Trace-Id": "invalid trace with spaces!",
            "traceparent": f"  {VALID_TRACEPARENT}  ",
        }
    )
    assert trace_id == VALID_TRACE_ID
    assert traceparent == VALID_TRACEPARENT


def test_resolve_trace_supports_case_insensitive_plain_dict_headers() -> None:
    trace_id, traceparent = resolve_trace(
        {
            "x-trace-id": "req-abc_123",
            "Traceparent": VALID_TRACEPARENT,
        }
    )
    assert trace_id == "req-abc_123"
    assert traceparent == VALID_TRACEPARENT


def test_traceparent_rejects_control_chars_and_malformed_future_version_suffixes() -> None:
    future_valid = f"01-{VALID_TRACE_ID}-00f067aa0ba902b7-01-extra-01"
    assert traceparent_trace_id(future_valid) == VALID_TRACE_ID
    future_visible_punct = f"01-{VALID_TRACE_ID}-00f067aa0ba902b7-01-~extra!1;k=v"
    assert traceparent_trace_id(future_visible_punct) == VALID_TRACE_ID
    assert resolve_trace({"traceparent": future_visible_punct}) == (
        VALID_TRACE_ID,
        future_visible_punct,
    )
    assert traceparent_trace_id(f"01-{VALID_TRACE_ID}-00f067aa0ba902b7-01-") is None
    assert (
        traceparent_trace_id(f"01-{VALID_TRACE_ID}-00f067aa0ba902b7-01-\r\nX-Injected: 1") is None
    )
    assert traceparent_trace_id(f"01-{VALID_TRACE_ID}-00f067aa0ba902b7-01-del\x7f") is None
    assert traceparent_trace_id(f"01-{VALID_TRACE_ID}-00f067aa0ba902b7-01-has space") is None
    assert traceparent_trace_id(f"01-{VALID_TRACE_ID}-00f067aa0ba902b7-01-" + "a" * 300) is None
    assert traceparent_trace_id(f"00-{VALID_TRACE_ID}-00f067aa0ba902b7-01-extra") is None
    assert traceparent_trace_id(f"ff-{VALID_TRACE_ID}-00f067aa0ba902b7-01") is None


def test_trace_middleware_is_pure_asgi_not_base_http_middleware() -> None:
    assert not issubclass(TraceIdMiddleware, BaseHTTPMiddleware)


def test_trace_middleware_isolates_outer_traceparent_and_resets_after_request() -> None:
    async def scenario() -> None:
        app = FastAPI()
        app.add_middleware(TraceIdMiddleware)
        observed: list[tuple[str, str, str | None, str | None]] = []

        @app.get("/check")
        async def check(request: Request):
            observed.append(
                (
                    get_trace_id(),
                    get_traceparent(),
                    request.state.trace_id,
                    request.state.traceparent,
                )
            )
            return {"ok": True}

        outer_id_tok = set_trace_id("outer-trace")
        outer_tp_tok = set_traceparent(VALID_TRACEPARENT)
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get("/check", headers={"X-Trace-Id": "inner-trace"})
            assert resp.status_code == 200
            assert resp.headers["x-trace-id"] == "inner-trace"
            assert "traceparent" not in resp.headers
            assert observed == [("inner-trace", "", "inner-trace", None)]
            assert get_trace_id() == "outer-trace"
            assert get_traceparent() == VALID_TRACEPARENT
        finally:
            reset_traceparent(outer_tp_tok)
            reset_trace_id(outer_id_tok)

    asyncio.run(scenario())


def test_trace_middleware_preserves_context_across_streaming_and_avoids_duplicate_headers() -> None:
    async def scenario() -> None:
        app = FastAPI()
        app.add_middleware(TraceIdMiddleware)
        seen_during_stream: list[tuple[str, str]] = []

        @app.get("/stream")
        async def stream():
            async def body():
                for idx in range(2):
                    await asyncio.sleep(0)
                    seen_during_stream.append((get_trace_id(), get_traceparent()))
                    yield f"chunk-{idx}\n".encode()

            return StreamingResponse(
                body(),
                media_type="text/event-stream",
                headers={"X-Trace-Id": "downstream-placeholder"},
            )

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/stream",
            "raw_path": b"/stream",
            "query_string": b"",
            "headers": [
                (b"x-trace-id", b"invalid trace!"),
                (b"traceparent", VALID_TRACEPARENT.encode()),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("test", 80),
        }
        messages: list[dict] = []

        disconnected = asyncio.Event()

        async def receive() -> dict:
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            messages.append(message)

        await app(scope, receive, send)

        assert seen_during_stream == [
            (VALID_TRACE_ID, VALID_TRACEPARENT),
            (VALID_TRACE_ID, VALID_TRACEPARENT),
        ]
        assert get_trace_id() == ""
        assert get_traceparent() == ""

        start = messages[0]
        assert start["type"] == "http.response.start"
        trace_headers = [
            (k.decode().lower(), v.decode())
            for k, v in start["headers"]
            if k.decode().lower() in ("x-trace-id", "traceparent")
        ]
        assert trace_headers.count(("x-trace-id", VALID_TRACE_ID)) == 1
        assert sum(1 for k, _ in trace_headers if k == "x-trace-id") == 1
        assert ("traceparent", VALID_TRACEPARENT) in trace_headers

    asyncio.run(scenario())


def test_trace_middleware_does_not_turn_streaming_send_error_into_cancellation(caplog) -> None:
    async def scenario() -> None:
        app = FastAPI()

        @app.get("/stream")
        async def stream():
            async def body():
                yield b"chunk-1"
                await asyncio.sleep(10)
                yield b"chunk-2"

            return StreamingResponse(body(), media_type="text/event-stream")

        app.add_middleware(RequestLoggingMiddleware, service_name="gateway-service")
        app.add_middleware(TraceIdMiddleware)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/stream",
            "raw_path": b"/stream",
            "query_string": b"",
            "headers": [(b"x-trace-id", b"trace-disconnect")],
            "client": ("127.0.0.1", 12345),
            "server": ("test", 80),
        }

        async def receive() -> dict:
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.body" and message.get("body") == b"chunk-1":
                raise ConnectionResetError("client dropped")

        with caplog.at_level(logging.INFO, logger="observability_core.request_logging"):
            try:
                await app(scope, receive, send)
            except ConnectionResetError:
                pass
            else:
                raise AssertionError("expected ConnectionResetError to propagate")

        assert get_trace_id() == ""
        assert get_traceparent() == ""
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            "trace_id=trace-disconnect" in msg and "completion=error" in msg for msg in messages
        ), messages

    asyncio.run(scenario())


def test_trace_middleware_passes_through_non_http_scopes() -> None:
    async def scenario() -> None:
        called = False

        async def inner(scope, receive, send) -> None:
            nonlocal called
            called = True
            assert scope["type"] == "lifespan"

        middleware = TraceIdMiddleware(inner)

        async def receive() -> dict:
            return {"type": "lifespan.startup"}

        async def send(message: dict) -> None:
            pass

        await middleware({"type": "lifespan"}, receive, send)
        assert called

    asyncio.run(scenario())


def test_trace_middleware_resets_context_on_error_and_cancellation() -> None:
    async def scenario() -> None:
        async def failing(scope, receive, send) -> None:
            assert get_trace_id() == "err-trace"
            raise RuntimeError("handler error")

        async def cancelling(scope, receive, send) -> None:
            assert get_trace_id() == "cancel-trace"
            raise asyncio.CancelledError()

        async def receive() -> dict:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict) -> None:
            pass

        outer_id = set_trace_id("outer-keep")
        outer_tp = set_traceparent(VALID_TRACEPARENT)
        try:
            try:
                await TraceIdMiddleware(failing)(
                    {"type": "http", "headers": [(b"x-trace-id", b"err-trace")]},
                    receive,
                    send,
                )
            except RuntimeError:
                pass
            else:
                raise AssertionError("expected RuntimeError")
            assert get_trace_id() == "outer-keep"
            assert get_traceparent() == VALID_TRACEPARENT

            try:
                await TraceIdMiddleware(cancelling)(
                    {"type": "http", "headers": [(b"x-trace-id", b"cancel-trace")]},
                    receive,
                    send,
                )
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("expected CancelledError")
            assert get_trace_id() == "outer-keep"
            assert get_traceparent() == VALID_TRACEPARENT
        finally:
            reset_traceparent(outer_tp)
            reset_trace_id(outer_id)

    asyncio.run(scenario())
