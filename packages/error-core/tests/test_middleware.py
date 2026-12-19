from __future__ import annotations

import asyncio
from typing import Any

import pytest

from error_core.middleware import LanguageContextMiddleware
from error_core.translations import (
    get_current_locale,
    reset_current_locale,
    set_current_locale,
)

try:
    from fastapi import Request as FastAPIRequest
except ImportError:  # pragma: no cover - optional dev dependency
    FastAPIRequest = Any  # type: ignore[misc, assignment]


def _http_scope(
    path: str = "/ping",
    *,
    query_string: bytes = b"",
    headers: list[tuple[bytes, bytes]] | tuple[tuple[bytes, bytes], ...] | None = None,
    state: Any = None,
    include_headers: bool = True,
) -> dict[str, Any]:
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_string,
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    }
    if include_headers:
        scope["headers"] = list(headers) if headers is not None else []
    if state is not None:
        scope["state"] = state
    return scope


async def _empty_receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


def test_middleware_locale_precedence_and_subclass_default_hooks() -> None:
    async def scenario() -> None:
        observed: list[tuple[str | None, str | None]] = []

        async def app(scope, receive, send) -> None:
            observed.append((scope["state"]["language"], get_current_locale()))
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok", "more_body": False})

        class MethodDefaultMiddleware(LanguageContextMiddleware):
            def default_locale(self) -> str:
                return "en"

        configured_default = "en"

        class StaticDefaultMiddleware(LanguageContextMiddleware):
            default_locale = staticmethod(lambda: configured_default)

        cases = [
            (
                LanguageContextMiddleware(app),
                _http_scope(
                    query_string=b"lang=en",
                    headers=[
                        (b"x-language-type", b"zh"),
                        (b"accept-language", b"zh-CN,zh;q=0.9"),
                    ],
                ),
                "en",
            ),
            (
                LanguageContextMiddleware(app),
                _http_scope(
                    query_string=b"lang=fr&lang=en-US",
                    headers=[(b"x-language-type", b"zh")],
                ),
                "en",
            ),
            (
                LanguageContextMiddleware(app),
                _http_scope(
                    query_string=b"lang=fr",
                    headers=[
                        (b"x-language-type", b"en-GB"),
                        (b"accept-language", b"zh-CN"),
                    ],
                ),
                "en",
            ),
            (
                LanguageContextMiddleware(app),
                _http_scope(
                    headers=[
                        (b"x-language-type", b"invalid"),
                        (b"accept-language", b"fr;q=0.9"),
                        (b"Accept-Language", b"en-US;q=0.8, zh;q=0.5"),
                    ]
                ),
                "en",
            ),
            (
                LanguageContextMiddleware(app),
                _http_scope(
                    query_string=b"lang=%FF",
                    headers=[(b"accept-language", b"en;q=abc, zh-CN;q=0.4")],
                ),
                "zh",
            ),
            (
                MethodDefaultMiddleware(app),
                _http_scope(include_headers=False),
                "en",
            ),
            (
                StaticDefaultMiddleware(app),
                _http_scope(headers=[(b"accept-language", b"fr-FR,de;q=0.8")]),
                "en",
            ),
        ]

        for middleware, scope, expected in cases:
            observed.clear()
            messages: list[dict[str, Any]] = []

            async def send(
                message: dict[str, Any], bucket: list[dict[str, Any]] = messages
            ) -> None:
                bucket.append(message)

            await middleware(scope, _empty_receive, send)
            assert observed == [(expected, expected)]
            assert get_current_locale() is None
            start_headers = [
                (k.decode("latin-1").lower(), v.decode("latin-1"))
                for k, v in messages[0]["headers"]
            ]
            assert ("content-language", expected) in start_headers

    asyncio.run(scenario())


def test_middleware_preserves_downstream_content_language_and_does_not_mutate_message() -> None:
    async def scenario() -> None:
        original_headers = ((b"Content-Language", b"zh"), (b"content-type", b"text/plain"))
        start_msg: dict[str, Any] = {
            "type": "http.response.start",
            "status": 200,
            "headers": original_headers,
        }

        async def app_with_header(scope, receive, send) -> None:
            await send(start_msg)
            await send({"type": "http.response.body", "body": b"ok"})

        sent: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        mw = LanguageContextMiddleware(app_with_header)
        await mw(_http_scope(headers=[(b"x-language-type", b"en")]), _empty_receive, send)

        lang_headers = [
            (k.decode().lower(), v.decode())
            for k, v in sent[0]["headers"]
            if k.decode().lower() == "content-language"
        ]
        assert lang_headers == [("content-language", "zh")]
        assert start_msg["headers"] is original_headers

        # Also verify adding Content-Language does not mutate caller's header list.
        plain_headers = [(b"content-type", b"text/plain")]
        plain_start: dict[str, Any] = {
            "type": "http.response.start",
            "status": 200,
            "headers": plain_headers,
        }

        async def app_without_header(scope, receive, send) -> None:
            await send(plain_start)
            await send({"type": "http.response.body", "body": b"ok"})

        sent.clear()
        await LanguageContextMiddleware(app_without_header)(
            _http_scope(headers=[(b"x-language-type", b"en")]), _empty_receive, send
        )
        assert plain_headers == [(b"content-type", b"text/plain")]
        assert (b"content-language", b"en") in sent[0]["headers"]

    asyncio.run(scenario())


def test_middleware_guards_non_dict_scope_state() -> None:
    async def scenario() -> None:
        seen_state: dict[str, Any] = {}

        async def app(scope, receive, send) -> None:
            seen_state.update(scope["state"])
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        scope = _http_scope(headers=[(b"x-language-type", b"en")])
        scope["state"] = None

        async def send(message: dict[str, Any]) -> None:
            pass

        await LanguageContextMiddleware(app)(scope, _empty_receive, send)
        assert seen_state == {"language": "en"}
        assert scope["state"] == {"language": "en"}

    asyncio.run(scenario())


def test_middleware_streams_chunks_immediately_and_keeps_locale_during_streaming() -> None:
    async def scenario() -> None:
        first_chunk_delivered = asyncio.Event()
        chunk_locales: list[str | None] = []
        received_chunks: list[bytes] = []

        async def streaming_app(scope, receive, send) -> None:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")],
                }
            )
            chunk_locales.append(get_current_locale())
            await send(
                {"type": "http.response.body", "body": b"data: chunk-1\n\n", "more_body": True}
            )
            # Would deadlock if middleware buffered chunks before forwarding.
            await asyncio.wait_for(first_chunk_delivered.wait(), timeout=1.0)
            chunk_locales.append(get_current_locale())
            await send(
                {"type": "http.response.body", "body": b"data: chunk-2\n\n", "more_body": False}
            )

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.body":
                received_chunks.append(message["body"])
                if message["body"] == b"data: chunk-1\n\n":
                    first_chunk_delivered.set()

        outer = set_current_locale("zh")
        try:
            await LanguageContextMiddleware(streaming_app)(
                _http_scope(headers=[(b"accept-language", b"en-US,en;q=0.9")]),
                _empty_receive,
                send,
            )
            assert received_chunks == [b"data: chunk-1\n\n", b"data: chunk-2\n\n"]
            assert chunk_locales == ["en", "en"]
            assert get_current_locale() == "zh"
        finally:
            reset_current_locale(outer)

    asyncio.run(scenario())


def test_middleware_resets_locale_on_exception_and_cancellation() -> None:
    async def scenario() -> None:
        async def failing(scope, receive, send) -> None:
            assert get_current_locale() == "en"
            raise RuntimeError("downstream failure")

        async def cancelling(scope, receive, send) -> None:
            assert get_current_locale() == "en"
            raise asyncio.CancelledError()

        async def send(message: dict[str, Any]) -> None:
            pass

        outer = set_current_locale("zh")
        try:
            with pytest.raises(RuntimeError, match="downstream failure"):
                await LanguageContextMiddleware(failing)(
                    _http_scope(headers=[(b"x-language-type", b"en")]),
                    _empty_receive,
                    send,
                )
            assert get_current_locale() == "zh"

            with pytest.raises(asyncio.CancelledError):
                await LanguageContextMiddleware(cancelling)(
                    _http_scope(headers=[(b"x-language-type", b"en")]),
                    _empty_receive,
                    send,
                )
            assert get_current_locale() == "zh"
        finally:
            reset_current_locale(outer)

    asyncio.run(scenario())


def test_middleware_isolates_concurrent_async_requests() -> None:
    async def scenario() -> None:
        both_entered = asyncio.Event()
        entered = 0

        async def app(scope, receive, send) -> None:
            nonlocal entered
            before = get_current_locale()
            entered += 1
            if entered == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=1.0)
            after = get_current_locale()
            assert before == after == scope["state"]["language"]
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send(
                {
                    "type": "http.response.body",
                    "body": f"{before}:{after}".encode(),
                    "more_body": False,
                }
            )

        mw = LanguageContextMiddleware(app)

        async def invoke(lang: bytes) -> tuple[str, bytes]:
            messages: list[dict[str, Any]] = []

            async def send(message: dict[str, Any]) -> None:
                messages.append(message)

            await mw(
                _http_scope(headers=[(b"x-language-type", lang)]),
                _empty_receive,
                send,
            )
            header_map = {k.decode().lower(): v.decode() for k, v in messages[0]["headers"]}
            return header_map["content-language"], messages[1]["body"]

        res_en, res_zh = await asyncio.gather(invoke(b"en"), invoke(b"zh"))
        assert res_en == ("en", b"en:en")
        assert res_zh == ("zh", b"zh:zh")
        assert get_current_locale() is None

    asyncio.run(scenario())


def test_middleware_handles_websocket_and_passes_through_lifespan() -> None:
    async def scenario() -> None:
        ws_observed: list[tuple[str, str | None]] = []
        ws_messages: list[dict[str, Any]] = []

        async def ws_app(scope, receive, send) -> None:
            ws_observed.append((scope["state"]["language"], get_current_locale()))
            await send({"type": "websocket.accept"})

        async def ws_send(message: dict[str, Any]) -> None:
            ws_messages.append(message)

        outer = set_current_locale("zh")
        try:
            await LanguageContextMiddleware(ws_app)(
                {
                    "type": "websocket",
                    "query_string": b"lang=en",
                    "headers": [(b"accept-language", b"zh-CN")],
                },
                _empty_receive,
                ws_send,
            )
            assert ws_observed == [("en", "en")]
            assert ws_messages == [{"type": "websocket.accept"}]
            assert get_current_locale() == "zh"

            # Lifespan passes straight through without mutating scope or locale.
            lifespan_called = False
            lifespan_scope: dict[str, Any] = {"type": "lifespan"}

            async def lifespan_app(scope, receive, send) -> None:
                nonlocal lifespan_called
                lifespan_called = True
                assert "state" not in scope
                assert get_current_locale() == "zh"

            await LanguageContextMiddleware(lifespan_app)(
                lifespan_scope, _empty_receive, ws_send
            )
            assert lifespan_called
            assert get_current_locale() == "zh"
        finally:
            reset_current_locale(outer)

    asyncio.run(scenario())


def test_middleware_is_pure_asgi_and_streams_sse_with_fastapi() -> None:
    fastapi = pytest.importorskip("fastapi")
    httpx = pytest.importorskip("httpx")
    starlette_base = pytest.importorskip("starlette.middleware.base")
    starlette_responses = pytest.importorskip("starlette.responses")

    assert not issubclass(LanguageContextMiddleware, starlette_base.BaseHTTPMiddleware)

    async def scenario() -> None:
        app = fastapi.FastAPI()
        app.add_middleware(LanguageContextMiddleware)

        first_chunk_seen = asyncio.Event()
        stream_locales: list[str | None] = []

        @app.get("/check")
        async def check(request: FastAPIRequest):
            return {
                "state_language": request.state.language,
                "context_locale": get_current_locale(),
            }

        @app.get("/sse")
        async def sse():
            async def body():
                stream_locales.append(get_current_locale())
                yield b"data: first\n\n"
                await asyncio.wait_for(first_chunk_seen.wait(), timeout=1.0)
                stream_locales.append(get_current_locale())
                yield b"data: second\n\n"

            return starlette_responses.StreamingResponse(
                body(), media_type="text/event-stream"
            )

        @app.get("/sse-disconnect")
        async def sse_disconnect():
            async def body():
                yield b"data: first\n\n"
                await asyncio.sleep(10)
                yield b"data: second\n\n"

            return starlette_responses.StreamingResponse(
                body(), media_type="text/event-stream"
            )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/check", headers={"Accept-Language": "en-US,en;q=0.9"})
            assert resp.status_code == 200
            assert resp.headers["content-language"] == "en"
            assert resp.json() == {"state_language": "en", "context_locale": "en"}

        assert get_current_locale() is None

        # Direct ASGI invocation verifies non-buffered SSE delivery and locale persistence.
        messages: list[dict[str, Any]] = []
        disconnected = asyncio.Event()

        async def receive() -> dict[str, Any]:
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            messages.append(message)
            if (
                message["type"] == "http.response.body"
                and message.get("body") == b"data: first\n\n"
            ):
                first_chunk_seen.set()

        await app(
            _http_scope("/sse", headers=[(b"x-language-type", b"en")]),
            receive,
            send,
        )
        assert stream_locales == ["en", "en"]
        assert get_current_locale() is None
        start_headers = {k.decode().lower(): v.decode() for k, v in messages[0]["headers"]}
        assert start_headers["content-language"] == "en"

        # Client disconnect error propagates intact instead of task-group cancellation.
        async def failing_send(message: dict[str, Any]) -> None:
            if (
                message["type"] == "http.response.body"
                and message.get("body") == b"data: first\n\n"
            ):
                raise ConnectionResetError("client closed")

        with pytest.raises(ConnectionResetError, match="client closed"):
            await app(
                _http_scope("/sse-disconnect", headers=[(b"x-language-type", b"en")]),
                receive,
                failing_send,
            )
        assert get_current_locale() is None

    asyncio.run(scenario())
