from __future__ import annotations

import asyncio
import logging

import httpx

from observability_core.middleware import TraceIdMiddleware
from observability_core.request_logging import RequestLoggingFastAPI, RequestLoggingMiddleware


def test_request_logging_middleware_tolerates_none_scope_state_on_error(caplog) -> None:
    async def scenario() -> None:
        async def failing_app(scope, receive, send) -> None:
            raise RuntimeError("boom")

        middleware = RequestLoggingMiddleware(failing_app, service_name="gateway-service")
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/broken",
            "headers": [],
            "state": None,
        }

        async def receive() -> dict:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict) -> None:
            pass

        with caplog.at_level(logging.INFO, logger="observability_core.request_logging"):
            try:
                await middleware(scope, receive, send)
            except RuntimeError as exc:
                assert str(exc) == "boom"
            else:
                raise AssertionError("expected original RuntimeError, not AttributeError")

        messages = [record.getMessage() for record in caplog.records]
        assert any(
            "service=gateway-service" in msg
            and "trace_id=<unresolved>" in msg
            and "status=500" in msg
            and "completion=error" in msg
            for msg in messages
        ), messages

    asyncio.run(scenario())


def test_request_logging_fastapi_logs_resolved_trace_id_with_asgi_trace_middleware(
    caplog,
) -> None:
    async def scenario() -> None:
        app = RequestLoggingFastAPI(request_logging_service="application-service")
        app.add_middleware(TraceIdMiddleware)

        @app.get("/items/{item_id}")
        async def get_item(item_id: str):
            return {"item_id": item_id}

        valid_tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        with caplog.at_level(logging.INFO, logger="observability_core.request_logging"):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get(
                    "/items/42",
                    headers={"X-Trace-Id": "bad trace!", "traceparent": valid_tp},
                )

        assert resp.status_code == 200
        assert resp.headers["x-trace-id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
        assert resp.headers["traceparent"] == valid_tp
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            "service=application-service" in msg
            and "trace_id=4bf92f3577b34da6a3ce929d0e0e4736" in msg
            and "route=/items/{item_id}" in msg
            and "completion=complete" in msg
            for msg in messages
        ), messages

    asyncio.run(scenario())
