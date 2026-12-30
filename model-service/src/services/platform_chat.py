"""SpeedBear 推理的协议转换。先读取原始用量，再裁剪调用方响应。"""

from __future__ import annotations

import asyncio
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from langchain_core.messages import (
    AIMessageChunk,
    BaseMessage,
    convert_to_messages,
    convert_to_openai_messages,
)
from langchain_core.messages.tool import tool_call_chunk
from langchain_core.utils.function_calling import convert_to_openai_tool
from redbear_model import ModelFeature
from redbear_model.contracts import ModelConfigSnapshot
from redbear_model.providers.openai import _reasoning_effort
from redbear_model.runtime import normalize_runtime_flags
from redbear_model.runtime.remote import _normalize_tool_choice, parse_sse_events_async

from ..schemas.invoke_schema import EmbeddingParams, LLMParams, RerankParams
from .invoke_runner import upstream_finished
from .invoke_service import _embedding_data, _tool_calls_dump

PlatformParams = LLMParams | EmbeddingParams | RerankParams
UsageMode = Literal["cumulative", "delta"]


def chat_request(
    base: httpx.URL,
    entry: ModelConfigSnapshot,
    params: LLMParams,
    messages: list[BaseMessage],
    *,
    stream: bool,
) -> httpx.Request:
    body = params.model_dump(
        exclude_none=True,
        include={
            "temperature",
            "top_p",
            "max_tokens",
            "stop",
            "seed",
            "frequency_penalty",
            "presence_penalty",
            "response_format",
        },
    )
    body.update(model=entry.name, stream=stream, messages=convert_to_openai_messages(messages))
    if stream:
        body["stream_options"] = {"include_usage": True}
    if params.tools:
        body["tools"] = [convert_to_openai_tool(tool) for tool in params.tools]
        if params.tool_choice is not None:
            names = [tool["function"]["name"] for tool in body["tools"]]
            body["tool_choice"] = _normalize_tool_choice(params.tool_choice, names)
    deep, budget, json_output = normalize_runtime_flags(
        entry.profile.features,
        bool(params.deep_thinking),
        params.thinking_budget_tokens,
        bool(params.json_output),
        entry.name,
    )
    if ModelFeature.THINKING in entry.profile.features:
        body["reasoning_effort"] = (_reasoning_effort(budget) or "minimal") if deep else "none"
    if deep and ModelFeature.THINKING in entry.profile.features:
        body.pop("response_format", None)
    elif json_output:
        body.setdefault("response_format", {"type": "json_object"})
    return httpx.Request("POST", str(base).rstrip("/") + "/api/v1/chat/completions", json=body)


_STATUS_ECHO = re.compile(r"\d{3}")
_CODE_MAX = 128


def safe_request_id(value: object, key: str) -> str | None:
    if (
        isinstance(value, str)
        and re.fullmatch(r"[\w.-]{1,128}", value, re.ASCII)
        and (not key or key not in value)
    ):
        return value
    return None


def safe_provider_code(value: object, key: str) -> str | None:
    if not isinstance(value, str):
        return None
    code = value.strip()
    if (
        not code
        or len(code) > _CODE_MAX
        or not code.isprintable()
        or (key and key in code)
        or _STATUS_ECHO.fullmatch(code)
    ):
        return None
    return code


def _provider_code(body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    containers: list[dict] = []
    error = body.get("error")
    if isinstance(error, dict):
        containers.append(error)
    containers.append(body)
    for name in ("data", "detail"):
        nested = body.get(name)
        if isinstance(nested, dict):
            containers.append(nested)
    for container in containers:
        for name in ("error_code", "code"):
            code = container.get(name)
            if isinstance(code, str):
                stripped = code.strip()
                if stripped and not _STATUS_ECHO.fullmatch(stripped):
                    return stripped
    return None


def _safe_request_id(key: str, *values: object) -> str | None:
    for value in values:
        safe = safe_request_id(value, key)
        if safe is not None:
            return safe
    return None


def _upstream_failure(
    message: str, *, provider_code: str | None, provider_request_id: str | None
) -> ValueError:
    failure = ValueError(message)
    if provider_code is not None:
        failure.provider_code = provider_code
    if provider_request_id is not None:
        failure.provider_request_id = provider_request_id
    return failure


class UpstreamStatus(Exception):
    """只保留分类所需的机器字段，不传递响应正文和鉴权头。"""

    def __init__(
        self,
        status: int,
        body: object,
        *,
        provider_request_id: str | None = None,
        provider_code: str | None = None,
        key: str = "",
    ) -> None:
        super().__init__(status)
        self.status_code = status
        error = body.get("error") if isinstance(body, dict) else None
        code = error.get("error_code") if isinstance(error, dict) else None
        self.error_code = code.strip() if isinstance(code, str) else None
        self.provider_code = safe_provider_code(
            provider_code or self.error_code or _provider_code(body), key
        )
        self.provider_request_id = provider_request_id
        self.sampling: tuple[str, str | None] | None = None
        message = error.get("message") if isinstance(error, dict) else None
        if status == 400 and self.error_code == "INVALID_REQUEST" and isinstance(message, str):
            match = re.fullmatch(
                r"invalid (temperature|top_p): only ([0-2](?:\.[0-9]{1,6})?) "
                r"is allowed for this model",
                message,
            )
            if match:
                self.sampling = (match[1], match[2])
            elif match := re.fullmatch(
                r"Parameter '(temperature|top_p)'=[0-2](?:\.[0-9]{1,6})? "
                r"is not supported for [a-zA-Z0-9_.-]{1,128} model\.",
                message,
            ):
                # 上游回显的数值可能与出站值不同，只提示参数名。
                self.sampling = (match[1], None)


@dataclass
class InferenceResult:
    data: dict[str, Any] | None = None
    error_type: str | None = None
    error: Exception | None = None
    started: bool = False
    input_tokens: int | None = None
    output_tokens: int | None = None
    receipt: dict[str, str | int] = field(default_factory=dict)
    provider_code: str | None = None
    provider_request_id: str | None = None

    def keep_request_id(self, request_id: object, key: str) -> None:
        safe = safe_request_id(request_id, key)
        if safe is not None:
            self.receipt["request_id"] = safe
            self.provider_request_id = safe

    def keep_provider_code(self, code: object, key: str) -> None:
        safe = safe_provider_code(code, key)
        if safe is not None and self.provider_code is None:
            self.provider_code = safe


def _known(tokens: dict[str, Any], *names: str) -> int | None:
    values = [tokens[name] for name in names if name in tokens]
    if not values or any(type(v) is not int or not 0 <= v < 2**63 for v in values):
        return None
    return values[0] if len(set(values)) == 1 else None


_OMNI_INPUT_KEYS = ("omni_text_input", "omni_audio_input", "omni_image_video_input")
_OMNI_OUTPUT_KEYS = ("omni_text_only_output", "omni_multimodal_output", "omni_audio_output")
_OMNI_KEYS = _OMNI_INPUT_KEYS + _OMNI_OUTPUT_KEYS


def _count_or_zero(details: dict[str, Any], name: str) -> int | None:
    value = details.get(name, 0)
    if type(value) is not int or not 0 <= value < 2**63:
        return None
    return value


def _parse_cached_tokens(
    result: InferenceResult, tokens: dict[str, Any], prompt_tokens: int | None
) -> None:
    if "reason" in result.receipt:
        return
    details = tokens.get("prompt_tokens_details")
    candidates: list[Any] = []
    if isinstance(details, dict) and "cached_tokens" in details:
        candidates.append(details["cached_tokens"])
    if "cached_tokens" in tokens:
        candidates.append(tokens["cached_tokens"])
    if not candidates:
        return
    if any(
        type(value) is not int or not 0 <= value < 2**63 for value in candidates
    ) or len(set(candidates)) != 1:
        result.receipt["reason"] = "conflicting_cache_tokens"
        return
    cached = candidates[0]
    if prompt_tokens is not None and cached > prompt_tokens:
        result.receipt["reason"] = "conflicting_cache_tokens"
        return
    result.receipt["cached_tokens"] = cached


def _parse_modality_usage(
    result: InferenceResult,
    tokens: dict[str, Any],
    incoming: int | None,
    outgoing: int | None,
) -> None:
    if "reason" in result.receipt:
        return
    prompt_details = tokens.get("prompt_tokens_details")
    completion_details = tokens.get("completion_tokens_details")
    if not isinstance(prompt_details, dict) or not isinstance(completion_details, dict):
        result.receipt["reason"] = "missing_modality_usage"
        return
    if not prompt_details and not completion_details:
        result.receipt["reason"] = "missing_modality_usage"
        return
    text_in = _count_or_zero(prompt_details, "text_tokens")
    audio_in = _count_or_zero(prompt_details, "audio_tokens")
    image_in = _count_or_zero(prompt_details, "image_tokens")
    video_in = _count_or_zero(prompt_details, "video_tokens")
    text_out = _count_or_zero(completion_details, "text_tokens")
    reasoning_out = _count_or_zero(completion_details, "reasoning_tokens")
    image_out = _count_or_zero(completion_details, "image_tokens")
    video_out = _count_or_zero(completion_details, "video_tokens")
    audio_out = _count_or_zero(completion_details, "audio_tokens")
    values = (
        text_in,
        audio_in,
        image_in,
        video_in,
        text_out,
        reasoning_out,
        image_out,
        video_out,
        audio_out,
    )
    if any(value is None for value in values):
        result.receipt["reason"] = "invalid_modality_usage"
        return
    image_video_in = image_in + video_in
    multimodal_out = image_out + video_out
    # 上游可能将推理量包含在文本中，也可能单列；以扣除非文本后的总量校验两种口径。
    text_only_out = outgoing - multimodal_out - audio_out if outgoing is not None else None
    if (
        text_in + audio_in + image_video_in != incoming
        or text_only_out is None
        or reasoning_out > text_only_out
        or text_only_out not in (text_out, text_out + reasoning_out)
    ):
        result.receipt["reason"] = "conflicting_modality_usage"
        return
    result.receipt.update(
        {
            "unit": "token",
            "omni_text_input": text_in,
            "omni_audio_input": audio_in,
            "omni_image_video_input": image_video_in,
            "omni_text_only_output": text_only_out,
            "omni_multimodal_output": multimodal_out,
            "omni_audio_output": audio_out,
        }
    )


def _read_usage(
    result: InferenceResult, tokens: object, *, require_modality: bool = False
) -> dict[str, int] | None:
    if not isinstance(tokens, dict):
        tokens = {}
    incoming = result.input_tokens = _known(tokens, "prompt_tokens", "input_tokens")
    outgoing = result.output_tokens = _known(tokens, "completion_tokens", "output_tokens")
    counts = None
    if tokens.get("unit", "token") != "token":
        result.receipt["reason"] = "unknown_unit"
    elif incoming is None or outgoing is None:
        result.receipt["reason"] = "missing_or_invalid_usage"
    elif "total_tokens" in tokens and _known(tokens, "total_tokens") != incoming + outgoing:
        result.receipt["reason"] = "conflicting_total"
    else:
        counts = {
            "input_tokens": incoming,
            "output_tokens": outgoing,
            "total_tokens": incoming + outgoing,
        }
    if "reason" in result.receipt:
        for name in (
            "prompt_tokens",
            "input_tokens",
            "completion_tokens",
            "output_tokens",
            "total_tokens",
        ):
            value = _known(tokens, name)
            if value is not None:
                result.receipt[name] = value
    elif counts is not None:
        _parse_cached_tokens(result, tokens, incoming)
        if require_modality:
            _parse_modality_usage(result, tokens, incoming, outgoing)
    return counts


def _known_input(tokens: dict[str, Any], names: tuple[str, ...]) -> int | None:
    values: list[int] = []
    seen = 0
    for name in names:
        if name not in tokens:
            continue
        seen += 1
        value = tokens[name]
        if type(value) is not int or not 0 <= value < 2**63:
            return None
        # Rerank reports inapplicable input_tokens as 0; prompt/total stay authoritative.
        if name == "input_tokens" and value == 0:
            continue
        values.append(value)
    if values:
        return values[0] if len(set(values)) == 1 else None
    return 0 if seen else None


def _input_usage(result: InferenceResult, tokens: object, fields: frozenset[str]) -> None:
    if not isinstance(tokens, dict):
        tokens = {}
    names: tuple[str, ...] = ("prompt_tokens", "input_tokens")
    if "total_tokens" in fields:
        names += ("total_tokens",)
    selected = tuple(name for name in names if name in fields)
    # 同义字段的非零值必须一致；上游重排会把不适用的 input_tokens 置 0。
    if not fields:
        result.receipt["reason"] = "unverified_usage"
    elif tokens.get("unit", "token") != "token":
        result.receipt["reason"] = "unknown_unit"
    elif any(name in tokens for name in selected):
        result.input_tokens = _known_input(tokens, selected)
    if result.input_tokens is None:
        result.receipt.setdefault("reason", "missing_or_invalid_usage")
        for name in ("prompt_tokens", "input_tokens", "total_tokens"):
            value = _known(tokens, name)
            if value is not None:
                result.receipt[name] = value


def _number(value: object) -> bool:
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


def _vectors(rows: object, count: int) -> dict[str, Any] | None:
    if not isinstance(rows, list) or len(rows) != count or not rows:
        return None
    vectors: list[list[float] | None] = [None] * count
    dimension = None
    for row in rows:
        index = row["index"]
        vector = row["embedding"]
        if (
            type(index) is not int
            or not 0 <= index < count
            or vectors[index] is not None
            or not isinstance(vector, list)
            or not vector
            or not all(map(_number, vector))
            or (dimension is not None and dimension != len(vector))
        ):
            return None
        dimension = len(vector)
        vectors[index] = vector
    return _embedding_data(vectors)


def _ranked(rows: object, count: int) -> dict[str, Any] | None:
    if not isinstance(rows, list):
        return None
    results = []
    seen = set()
    for row in rows:
        index, score = row["index"], row["relevance_score"]
        if type(index) is not int or not 0 <= index < count or index in seen or not _number(score):
            return None
        seen.add(index)
        results.append({"index": index, "relevance_score": score})
    return {"results": results}


def inference_result(
    response: httpx.Response,
    key: str,
    params: PlatformParams,
    fields: frozenset[str],
    billing_type: str | None = None,
) -> InferenceResult:
    result = InferenceResult(error_type="InvalidProviderResponseError")
    if not response.is_success:
        result.error_type = (
            "ChannelSwitchExhaustedError"
            if response.status_code in (401, 403, 429) or response.is_server_error
            else "HTTPStatusError"
        )
    try:
        raw = response.json()
    except ValueError:
        raw = {}
    error_body = raw.get("error") if isinstance(raw, dict) else None
    request_id = _safe_request_id(
        key,
        response.headers.get("x-request-id"),
        raw.get("id") if isinstance(raw, dict) else None,
        raw.get("request_id") if isinstance(raw, dict) else None,
        error_body.get("request_id") if isinstance(error_body, dict) else None,
    )
    if not response.is_success:
        result.error = UpstreamStatus(
            response.status_code, raw, provider_request_id=request_id, key=key
        )
        result.provider_code = result.error.provider_code
        result.provider_request_id = result.error.provider_request_id
    if not isinstance(raw, dict):
        raw = {}
    result.keep_request_id(request_id, key)
    result.keep_provider_code(_provider_code(raw), key)
    if response.is_success and raw.get("error") is not None and result.error is None:
        result.error = _upstream_failure(
            "provider error response",
            provider_code=result.provider_code,
            provider_request_id=result.provider_request_id,
        )
    if not isinstance(params, LLMParams):
        _input_usage(result, raw.get("usage"), fields)
        if response.is_success and raw.get("error") is None:
            try:
                if isinstance(params, EmbeddingParams):
                    result.data = _vectors(raw["data"], len(params.input or []))
                else:
                    result.data = _ranked(raw["results"], len(params.documents or []))
            except (KeyError, TypeError, OverflowError):
                return result
            if result.data is not None:
                result.error_type = None
        return result
    counts = _read_usage(
        result, raw.get("usage"), require_modality=billing_type == "omni"
    )
    if not response.is_success or raw.get("error") is not None:
        return result
    try:
        choice = raw["choices"][0]
        message = choice["message"]
        if message.get("role") != "assistant" or (
            message.get("content") is None and not message.get("tool_calls")
        ):
            return result
        parsed = convert_to_messages(
            [
                {
                    "role": "assistant",
                    "content": message.get("content"),
                    "tool_calls": message.get("tool_calls", []),
                }
            ]
        )[0]
        extra = {}
        if isinstance(message.get("reasoning_content"), str):
            extra["reasoning_content"] = message["reasoning_content"]
        data = {
            "content": parsed.content,
            "tool_calls": _tool_calls_dump(parsed),
            "additional_kwargs": extra,
            "response_metadata": {"finish_reason": choice.get("finish_reason")},
            "usage_metadata": counts,
        }
        if json.dumps(key, ensure_ascii=False)[1:-1] in json.dumps(
            data, ensure_ascii=False, allow_nan=False
        ):
            return result
    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
        return result
    result.data, result.error_type = data, None
    return result


def _stream_usage(
    result: InferenceResult,
    tokens: object,
    mode: UsageMode | None,
    *,
    require_modality: bool = False,
) -> None:
    frame = InferenceResult()
    complete = _read_usage(frame, tokens, require_modality=require_modality) is not None
    frame_receipt = dict(frame.receipt)
    if mode == "delta":
        for name in ("input_tokens", "output_tokens"):
            value = getattr(frame, name)
            if value is None:
                continue
            previous = getattr(result, name)
            total = value if previous is None else previous + value
            if total >= 2**63:
                result.receipt["reason"] = "conflicting_total"
            else:
                setattr(result, name, total)
        if require_modality:
            for name in _OMNI_KEYS:
                value = frame_receipt.pop(name, None)
                if type(value) is not int:
                    continue
                previous = result.receipt.get(name)
                total = value if type(previous) is not int else previous + value
                if total >= 2**63:
                    result.receipt["reason"] = "conflicting_total"
                else:
                    result.receipt[name] = total
            if frame_receipt.pop("unit", None) == "token":
                result.receipt["unit"] = "token"
    else:
        # 一帧内的两个累计值才是一份完整证据，不拼接不同时点的残缺值。
        if complete and (
            (
                result.input_tokens is not None
                and frame.input_tokens is not None
                and result.input_tokens > frame.input_tokens
            )
            or (
                result.output_tokens is not None
                and frame.output_tokens is not None
                and result.output_tokens > frame.output_tokens
            )
        ):
            result.receipt["reason"] = "conflicting_usage"
            return
        if complete or result.input_tokens is None:
            result.input_tokens = frame.input_tokens
        if complete or result.output_tokens is None:
            result.output_tokens = frame.output_tokens
        if complete and "reason" not in frame_receipt:
            for stale in (
                "missing_modality_usage",
                "invalid_modality_usage",
                "conflicting_modality_usage",
                "conflicting_cache_tokens",
            ):
                if result.receipt.get("reason") == stale:
                    result.receipt.pop("reason", None)
    result.receipt.update(frame_receipt)
    if mode not in ("cumulative", "delta"):
        result.receipt["reason"] = "unknown_usage_mode"


def _chunk(choice: dict[str, Any]) -> dict[str, Any]:
    delta = choice["delta"]
    extra = {}
    if isinstance(delta.get("reasoning_content"), str):
        extra["reasoning_content"] = delta["reasoning_content"]
    tools = [
        tool_call_chunk(
            index=tool["index"],
            id=tool.get("id"),
            name=tool["function"].get("name"),
            args=tool["function"].get("arguments"),
        )
        for tool in delta.get("tool_calls") or ()
    ]
    reason = choice.get("finish_reason")
    return AIMessageChunk(
        content=delta.get("content") or "",
        additional_kwargs=extra,
        tool_call_chunks=tools,
        response_metadata={"finish_reason": reason} if reason else {},
    ).model_dump(mode="json")


async def read_stream(
    response: httpx.Response,
    key: str,
    result: InferenceResult,
    sink: asyncio.Queue[dict[str, Any]],
    first: asyncio.Timeout,
    idle_s: float | None,
    mode: UsageMode | None,
    billing_type: str | None = None,
) -> None:
    """首块后只计块间空闲。中途退出也保留已看到的原始实耗。"""
    events = parse_sse_events_async(response.aiter_lines())
    result.keep_request_id(response.headers.get("x-request-id"), key)
    tails: dict[str, str] = {}
    pending_usage = False
    saw_content = False
    stopped = False

    def check_piece(field: str, piece: str | None) -> None:
        if not piece:
            return
        text = tails.get(field, "") + piece
        if key in text:
            raise ValueError("invalid stream")
        tails[field] = text[-len(key) :]

    while True:
        async with asyncio.timeout(idle_s if result.started else None):
            event, data = await anext(events)
        if data.strip() == "[DONE]":
            if not result.started:
                raise ValueError("empty stream")
            incoming, outgoing = result.input_tokens, result.output_tokens
            if pending_usage or incoming is None or outgoing is None:
                result.receipt.setdefault("reason", "missing_or_invalid_usage")
            elif "reason" not in result.receipt:
                # LangChain 调用方只消费消息块。仅交付一次最终用量，避免累计值重复相加。
                final = AIMessageChunk(
                    content="",
                    usage_metadata={
                        "input_tokens": incoming,
                        "output_tokens": outgoing,
                        "total_tokens": incoming + outgoing,
                    },
                )
                await sink.put(final.model_dump(mode="json"))
            result.data = {}
            return
        raw = json.loads(data)
        if not isinstance(raw, dict):
            raise ValueError("invalid stream")
        if "request_id" not in result.receipt:
            result.keep_request_id(raw.get("id"), key)
        if "request_id" not in result.receipt:
            result.keep_request_id(raw.get("request_id"), key)
        result.keep_provider_code(_provider_code(raw), key)
        minimax = mode == "cumulative" and raw.get("model") in ("minimax-m3", "minimax-m3.1-flash")
        usage = raw.get("usage")
        # 中间分片的全零占位不代表实耗，仍需要后续完整累计帧才能计费。
        if minimax and usage == {"total_tokens": 0, "total_characters": 0}:
            usage = None
        if usage is not None:
            _stream_usage(
                result,
                usage,
                mode,
                require_modality=billing_type == "omni",
            )
            # 后续累计值可覆盖前面的正文，增量帧无法补回缺失的那一帧。
            if mode != "delta":
                pending_usage = False
        if event == "error" or raw.get("error") is not None:
            raise _upstream_failure(
                "provider stream error",
                provider_code=result.provider_code,
                provider_request_id=result.provider_request_id,
            )
        # 部分网关的尾帧只有 usage，未返回实耗时也可能发送空占位。
        if "usage" in raw and raw.get("choices") in (None, []):
            continue
        # Kimi 在 stop 和最终用量之间可能还有一帧不带 usage 的空 choices。
        if stopped and raw.get("model") == "kimi-k3" and raw.get("choices") == []:
            continue
        choice = raw["choices"][0]
        # MiniMax 在 stop 分片之后重发完整回答。上面已读取用量，不能再次输出正文。
        if (
            minimax
            and stopped
            and saw_content
            and raw.get("object") == "chat.completion"
            and "delta" not in choice
            and isinstance(choice.get("message"), dict)
            and choice.get("finish_reason") == "stop"
            and raw.get("base_resp", {}).get("status_code", 0) == 0
        ):
            continue
        message = _chunk(choice)
        stopped = choice.get("finish_reason") == "stop"
        content = message["content"]
        saw_content = saw_content or bool(content)
        reasoning = message["additional_kwargs"].get("reasoning_content")
        tools = message["tool_call_chunks"]
        if usage is None and (content or reasoning or tools):
            pending_usage = True
        if isinstance(content, str):
            check_piece("content", content)
        check_piece("reasoning", reasoning)
        for tool in tools:
            for part in ("args", "name", "id"):
                check_piece(f"{tool['index']}.{part}", tool.get(part))
        if json.dumps(key)[1:-1] in json.dumps(message, allow_nan=False):
            raise ValueError("invalid stream")
        if not result.started:
            result.started = True
            first.reschedule(None)
            upstream_finished()
        await sink.put(message)
