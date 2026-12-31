"""Pure ASGI language negotiation middleware shared by FastAPI services."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any
from urllib.parse import parse_qsl

from .i18n import resolve_locale
from .translations import reset_current_locale, set_current_locale

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def _extract_query_lang(scope: Scope) -> str | None:
    raw_query = scope.get("query_string")
    if not raw_query:
        return None
    query = (
        raw_query.decode("latin-1")
        if isinstance(raw_query, (bytes, bytearray))
        else str(raw_query)
    )
    selected: str | None = None
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key == "lang":
            selected = value
    return selected


def _extract_language_headers(scope: Scope) -> tuple[str | None, str | None]:
    language_type: str | None = None
    accepted_values: list[str] = []
    for raw_name, raw_value in scope.get("headers") or ():
        name = raw_name.lower()
        if name == b"x-language-type" and language_type is None:
            language_type = raw_value.decode("latin-1")
        elif name == b"accept-language":
            accepted_values.append(raw_value.decode("latin-1"))
    accepted = ", ".join(accepted_values) if accepted_values else None
    return language_type, accepted


class LanguageContextMiddleware:
    """Resolve the request language without buffering and echo it on responses.

    Services override :meth:`default_locale` to supply their configured
    fallback language.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    def default_locale(self) -> str:
        return "zh"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope["type"]
        if scope_type not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        language_type, accepted = _extract_language_headers(scope)
        language = resolve_locale(
            explicit=_extract_query_lang(scope),
            language_type=language_type,
            accepted=accepted,
            default=self.default_locale(),
        )

        state = scope.get("state")
        if not isinstance(state, dict):
            state = {}
            scope["state"] = state
        state["language"] = language

        token = set_current_locale(language)
        if scope_type != "http":
            try:
                await self.app(scope, receive, send)
            finally:
                reset_current_locale(token)
            return

        encoded_language = language.encode("latin-1")

        async def send_with_language(message: Message) -> None:
            if message["type"] == "http.response.start":
                existing = message.get("headers") or ()
                if not any(name.lower() == b"content-language" for name, _ in existing):
                    raw_headers = list(existing)
                    raw_headers.append((b"content-language", encoded_language))
                    await send({**message, "headers": raw_headers})
                    return
            await send(message)

        try:
            await self.app(scope, receive, send_with_language)
        finally:
            reset_current_locale(token)


__all__ = ["LanguageContextMiddleware"]
