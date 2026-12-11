"""OpenAI-compatible model facade routes.

These endpoints bypass the identity middleware on purpose: callers prove
themselves with the session-scoped ``dshr_`` bearer token, and failures are
rendered as OpenAI error bodies (never the MemoryBear envelope).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ...services.event_mapper import SSE_HEADERS
from ...services.facade_service import (
    FacadeError,
    aggregate_chunks,
    chunk_sse,
    invoke_headers,
    iter_openai_chunks,
    models_shell,
    openai_done,
    openai_error_body,
    request_model_id,
    resolve_claims,
    sse_error_frame,
    to_invoke_envelope,
)
from ..dependencies import get_runtime

router = APIRouter(tags=["Model Facade"])


@router.post("/chat/completions")
async def chat_completions(request: Request):
    runtime = get_runtime(request)
    secret = runtime.settings.agent_runtime_model_token_secret.get_secret_value()
    try:
        body = await _read_json(request)
        claims = resolve_claims(secret, request.headers.get("Authorization"))
        model = request_model_id(body)
        envelope = to_invoke_envelope(body, claims)
        upstream = await runtime.models.open_invoke(envelope, invoke_headers(claims))
        if body.get("stream"):
            return StreamingResponse(
                _relay_stream(upstream, model),
                media_type="text/event-stream",
                headers=SSE_HEADERS,
            )
        try:
            completion = await aggregate_chunks(
                iter_openai_chunks(upstream.aiter_lines(), model), model
            )
        finally:
            await upstream.aclose()
        return JSONResponse(completion)
    except FacadeError as exc:
        return JSONResponse(status_code=exc.status_code, content=openai_error_body(exc))


@router.get("/models")
async def facade_models(request: Request) -> JSONResponse:
    runtime = get_runtime(request)
    secret = runtime.settings.agent_runtime_model_token_secret.get_secret_value()
    try:
        claims = resolve_claims(secret, request.headers.get("Authorization"))
    except FacadeError as exc:
        return JSONResponse(status_code=exc.status_code, content=openai_error_body(exc))
    return JSONResponse(models_shell(claims))


async def _read_json(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except json.JSONDecodeError as exc:
        raise FacadeError(400, "request body is not valid JSON") from exc
    if not isinstance(body, dict):
        raise FacadeError(400, "request body must be a JSON object")
    return body


async def _relay_stream(upstream: httpx.Response, model: str) -> AsyncIterator[str]:
    try:
        async for chunk in iter_openai_chunks(upstream.aiter_lines(), model):
            yield chunk_sse(chunk)
        yield openai_done()
    except FacadeError as exc:
        yield sse_error_frame(exc)
    finally:
        await upstream.aclose()


__all__ = ["router"]
