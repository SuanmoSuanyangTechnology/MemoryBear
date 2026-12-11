"""OpenAI-compatible model facade in front of model-service invoke.

The remote runtime's worker speaks the OpenAI Chat Completions protocol; the
MemoryBear model service speaks its strict invoke envelope with an SSE
``chunk*/usage/done`` frame order. This module owns both translations and never
lets provider credentials (or model-service envelopes) leak to the engine.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx

from ..config import AgentRuntimeSettings
from .event_mapper import iter_sse_frames
from .model_token import InvalidModelToken, ModelTokenClaims, verify_model_token

_ALLOWED_PARAMS = frozenset(
    {
        "messages",
        "tools",
        "tool_choice",
        "response_format",
        "temperature",
        "top_p",
        "top_k",
        "max_tokens",
        "stop",
        "seed",
        "repetition_penalty",
        "frequency_penalty",
        "presence_penalty",
        "enable_search",
        "deep_thinking",
        "thinking_budget_tokens",
        "json_output",
    }
)


class FacadeError(Exception):
    """OpenAI-shaped error surfaced to the engine / worker."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        error_type: str = "invalid_request_error",
        code: str | int | None = None,
    ) -> None:
        self.status_code = status_code
        self.message = message
        self.error_type = error_type
        self.code = code
        super().__init__(message)


def openai_error_body(error: FacadeError) -> dict[str, Any]:
    payload: dict[str, Any] = {"message": error.message, "type": error.error_type}
    if error.code is not None:
        payload["code"] = error.code
    return {"error": payload}


def resolve_claims(secret: str, authorization: str | None) -> ModelTokenClaims:
    if not authorization or not authorization.startswith("Bearer "):
        raise FacadeError(401, "missing bearer token", error_type="authentication_error")
    token = authorization[len("Bearer ") :].strip()
    try:
        return verify_model_token(secret, token)
    except InvalidModelToken as exc:
        raise FacadeError(401, str(exc), error_type="authentication_error") from exc


def request_model_id(body: dict[str, Any]) -> str:
    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise FacadeError(400, "model is required")
    return model


def to_invoke_envelope(body: dict[str, Any], claims: ModelTokenClaims) -> dict[str, Any]:
    """Translate an OpenAI Chat Completions body into the invoke envelope."""

    model = request_model_id(body)
    if model != claims.model_config_id:
        raise FacadeError(400, "model mismatch")

    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise FacadeError(400, "messages is required")

    messages: list[dict[str, Any]] = []
    for message in raw_messages:
        if not isinstance(message, dict):
            raise FacadeError(400, "each message must be an object")
        role = message.get("role")
        if not isinstance(role, str) or not role:
            raise FacadeError(400, "each message must carry a role")
        converted: dict[str, Any] = {"role": role, "content": message.get("content", "")}
        if role in ("assistant", "ai"):
            tool_calls = message.get("tool_calls")
            if tool_calls:
                converted["tool_calls"] = _convert_tool_calls(tool_calls)
        elif role == "tool":
            tool_call_id = message.get("tool_call_id")
            if not isinstance(tool_call_id, str) or not tool_call_id:
                raise FacadeError(400, "tool message must carry tool_call_id")
            converted["tool_call_id"] = tool_call_id
        messages.append(converted)

    params: dict[str, Any] = {"messages": messages}
    for key in _ALLOWED_PARAMS - {"messages"}:
        if key in body and body[key] is not None:
            params[key] = body[key]

    return {
        "config_id": claims.model_config_id,
        "type": "llm",
        "stream": True,
        "params": params,
    }


def _convert_tool_calls(raw_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_calls, list):
        raise FacadeError(400, "assistant tool_calls must be a list")
    converted: list[dict[str, Any]] = []
    for call in raw_calls:
        if not isinstance(call, dict):
            raise FacadeError(400, "each tool_call must be an object")
        function = call.get("function") or {}
        name = function.get("name") or call.get("name")
        if not isinstance(name, str) or not name:
            raise FacadeError(400, "tool_call must carry a function name")
        raw_arguments = function.get("arguments", call.get("args"))
        if isinstance(raw_arguments, str):
            try:
                arguments = json.loads(raw_arguments) if raw_arguments else {}
            except json.JSONDecodeError as exc:
                raise FacadeError(400, "tool_call arguments is not valid JSON") from exc
        elif isinstance(raw_arguments, dict):
            arguments = raw_arguments
        elif raw_arguments is None:
            arguments = {}
        else:
            raise FacadeError(400, "tool_call arguments must be an object or JSON string")
        converted.append(
            {
                "name": name,
                "args": arguments,
                "id": str(call.get("id") or ""),
                "type": "tool_call",
            }
        )
    return converted


def _completion_chunk(
    completion_id: str,
    created: int,
    model: str,
    *,
    delta: dict[str, Any] | None = None,
    finish_reason: str | None = None,
    usage: dict[str, int] | None = None,
) -> dict[str, Any]:
    chunk: dict[str, Any] = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": (
            [{"index": 0, "delta": delta or {}, "finish_reason": finish_reason}]
            if usage is None
            else []
        ),
    }
    if usage is not None:
        chunk["usage"] = usage
    return chunk


def _tool_delta_entries(message: dict[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    chunks = message.get("tool_call_chunks")
    if isinstance(chunks, list) and chunks:
        for position, call in enumerate(chunks):
            if not isinstance(call, dict):
                continue
            index = call.get("index")
            if not isinstance(index, int):
                index = position
            entry: dict[str, Any] = {
                "index": index,
                "type": "function",
                "function": {},
            }
            if call.get("id"):
                entry["id"] = call["id"]
            if call.get("name"):
                entry["function"]["name"] = call["name"]
            arguments = call.get("args")
            if isinstance(arguments, str) and arguments:
                entry["function"]["arguments"] = arguments
            elif isinstance(arguments, dict):
                entry["function"]["arguments"] = json.dumps(arguments, ensure_ascii=False)
            entries.append(entry)
        return entries

    whole_calls = message.get("tool_calls")
    if isinstance(whole_calls, list) and whole_calls:
        for position, call in enumerate(whole_calls):
            if not isinstance(call, dict):
                continue
            function = call.get("function") if isinstance(call.get("function"), dict) else call
            arguments = function.get("arguments", call.get("args"))
            if isinstance(arguments, dict):
                arguments = json.dumps(arguments, ensure_ascii=False)
            entry = {
                "index": position,
                "type": "function",
                "function": {
                    "name": function.get("name") or "",
                    "arguments": arguments if isinstance(arguments, str) else "",
                },
            }
            if call.get("id"):
                entry["id"] = call["id"]
            entries.append(entry)
        return entries
    return entries


async def iter_openai_chunks(
    lines: AsyncIterator[str], model: str
) -> AsyncIterator[dict[str, Any]]:
    """Convert model-service invoke SSE lines into OpenAI chunk objects."""

    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    usage: dict[str, int] | None = None
    tool_call_seen = False

    async for event_name, data_text in iter_sse_frames(lines):
        if event_name == ":" or not data_text:
            continue
        try:
            payload = json.loads(data_text)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue

        if event_name == "chunk":
            message = payload.get("message")
            if not isinstance(message, dict):
                continue
            delta: dict[str, Any] = {}
            additional = message.get("additional_kwargs") or {}
            reasoning = (
                additional.get("reasoning_content")
                if isinstance(additional, dict)
                else None
            )
            if isinstance(reasoning, str) and reasoning:
                delta["reasoning_content"] = reasoning
            content = message.get("content")
            if isinstance(content, str) and content:
                delta["content"] = content
            elif isinstance(content, list) and content:
                delta["content"] = content
            tool_deltas = _tool_delta_entries(message)
            if tool_deltas:
                tool_call_seen = tool_call_seen or any(
                    entry.get("id") or entry.get("function", {}).get("name")
                    for entry in tool_deltas
                )
                delta["tool_calls"] = tool_deltas
            if not delta:
                continue
            yield _completion_chunk(completion_id, created, model, delta=delta)
            continue

        if event_name == "usage":
            usage = {
                "prompt_tokens": _as_int(payload.get("input_tokens")),
                "completion_tokens": _as_int(payload.get("output_tokens")),
            }
            usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
            continue

        if event_name == "error":
            message = payload.get("error") or payload.get("msg") or "upstream model error"
            raise FacadeError(
                502,
                str(message),
                error_type="upstream_error",
                code=payload.get("code"),
            )

        if event_name == "done":
            break

    yield _completion_chunk(
        completion_id,
        created,
        model,
        delta={},
        finish_reason="tool_calls" if tool_call_seen else "stop",
    )
    if usage is not None:
        yield _completion_chunk(completion_id, created, model, usage=usage)


def chunk_sse(chunk: dict[str, Any]) -> str:
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


def sse_error_frame(error: FacadeError) -> str:
    body = json.dumps(openai_error_body(error), ensure_ascii=False)
    return f"event: error\ndata: {body}\n\n"


def openai_done() -> str:
    return "data: [DONE]\n\n"


async def aggregate_chunks(
    chunks: AsyncIterator[dict[str, Any]], model: str
) -> dict[str, Any]:
    """Consume OpenAI chunks into a ``chat.completion`` object (non-stream)."""

    completion_id = ""
    created = 0
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: dict[int, dict[str, str]] = {}
    finish_reason = "stop"
    usage: dict[str, int] | None = None

    async for chunk in chunks:
        completion_id = chunk.get("id") or completion_id
        created = chunk.get("created") or created
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            reasoning = delta.get("reasoning_content")
            if isinstance(reasoning, str) and reasoning:
                reasoning_parts.append(reasoning)
            content = delta.get("content")
            if isinstance(content, str):
                content_parts.append(content)
            for entry in delta.get("tool_calls") or []:
                index = entry.get("index")
                if not isinstance(index, int):
                    continue
                slot = tool_calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                if entry.get("id"):
                    slot["id"] = entry["id"]
                function = entry.get("function") or {}
                if function.get("name"):
                    slot["name"] = function["name"]
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    slot["arguments"] += arguments
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]

    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(content_parts) if content_parts else None,
    }
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = [
            {
                "id": slot["id"],
                "type": "function",
                "function": {
                    "name": slot["name"],
                    "arguments": slot["arguments"] or "{}",
                },
            }
            for _, slot in sorted(tool_calls.items())
        ]

    response: dict[str, Any] = {
        "id": completion_id or f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": created or int(time.time()),
        "model": model,
        "choices": [
            {"index": 0, "message": message, "finish_reason": finish_reason}
        ],
    }
    if usage is not None:
        response["usage"] = usage
    return response


def models_shell(claims: ModelTokenClaims) -> dict[str, Any]:
    return {
        "object": "list",
        "data": [
            {
                "id": claims.model_config_id,
                "object": "model",
                "created": 0,
                "owned_by": "memorybear",
            }
        ],
    }


def invoke_headers(claims: ModelTokenClaims) -> dict[str, str]:
    return {
        "X-Model-Tenant-ID": claims.tenant_id,
        "X-Model-Workspace-ID": claims.workspace_id,
        "X-Model-Actor-ID": claims.user_id,
        "X-Model-Source": "agent-runtime",
    }


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


@dataclass
class ModelServiceClient:
    """Owns the model-service connections for one process."""

    def __init__(self, settings: AgentRuntimeSettings) -> None:
        self._client = httpx.AsyncClient(
            base_url=settings.agent_runtime_model_service_base_url.rstrip("/"),
            timeout=httpx.Timeout(
                settings.agent_runtime_model_service_timeout_s,
                connect=settings.agent_runtime_model_service_connect_timeout_s,
            ),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def open_invoke(
        self, envelope: dict[str, Any], headers: dict[str, str]
    ) -> httpx.Response:
        request = self._client.build_request(
            "POST", "/internal/v1/invoke", json=envelope, headers=headers
        )
        try:
            response = await self._client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise FacadeError(
                503,
                f"model service unreachable: {exc}",
                error_type="service_unavailable",
            ) from exc
        if response.status_code >= 400:
            body = await _read_body(response)
            raise FacadeError(
                response.status_code if response.status_code < 500 else 502,
                _envelope_message(body) or f"model service error {response.status_code}",
                error_type="upstream_error",
            )
        return response

    async def get_models(self, headers: dict[str, str]) -> httpx.Response:
        try:
            return await self._client.get(
                "/internal/v1/models",
                params={"type": "LLM", "is_available": "true"},
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise FacadeError(
                503,
                f"model service unreachable: {exc}",
                error_type="service_unavailable",
            ) from exc


async def _read_body(response: httpx.Response) -> bytes:
    try:
        return await response.aread()
    finally:
        await response.aclose()


def _envelope_message(body: bytes) -> str:
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return body.decode("utf-8", errors="replace")[:300]
    if isinstance(payload, dict):
        return str(payload.get("msg") or payload.get("error") or "")
    return ""


__all__ = [
    "FacadeError",
    "ModelServiceClient",
    "aggregate_chunks",
    "chunk_sse",
    "invoke_headers",
    "iter_openai_chunks",
    "models_shell",
    "openai_done",
    "openai_error_body",
    "request_model_id",
    "resolve_claims",
    "sse_error_frame",
    "to_invoke_envelope",
]
