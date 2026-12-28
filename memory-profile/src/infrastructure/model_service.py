"""Model-service invoke channel shared by the modules that call models.

Generation needs the chat family today (memory insight, user summary, interest
distribution); the same seam also exposes the embedding and rerank families so a
later module does not need a second client. Credentials, channel selection and
failover stay in the model service — this process never holds a provider key, it
only names the configuration and the tenant it acts for, exactly like the API
host does.

The HTTP pool is per event loop (httpx ``AsyncClient`` connections are bound to
the loop that created them) and is created lazily on first use.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
import json_repair
from langchain_core.messages import AIMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from memorybear_grpc.client import ChannelPool
from redbear_model.contracts import ModelType
from redbear_model.errors import provider_http_status
from redbear_model.runtime.grpc_remote import GrpcAsyncInvokeTransport
from redbear_model.runtime.remote import (
    AsyncInvokeTransport,
    InvokeRequest,
    InvokeTarget,
    InvokeTimeouts,
    RemoteRedBearChatModel,
)

from src.common.observability.context import get_trace_id
from src.config import ProfileSettings

logger = logging.getLogger(__name__)

#: 与 api ``MODEL_SOURCE_INTERNAL_API`` 同值：模型服务的内部调用面。
MODEL_SOURCE_INTERNAL_API = "in_api"
#: 与 api ``validate_backend._VALIDATE_PATH`` 同值。
MODEL_PROBE_PATH = "/internal/v1/models/validate"
#: api ``BizCode.MODEL_NOT_FOUND`` / ``NO_AVAILABLE_CHANNEL``.
_NO_CREDENTIAL_CODES = frozenset({4003, 4012})


@dataclass(frozen=True, slots=True)
class ModelProbeOutcome:
    """Neutral result of a stored-config liveness probe."""

    kind: str
    detail: str | None = None
    usage: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class RerankHit:
    """One reranked document: its position in the input batch plus the score."""

    index: int
    relevance_score: float


class StructResponse:
    """Fallback structured-output parser (api ``StructResponse`` 同语义)。

    Used when ``with_structured_output`` is unavailable for a provider: the raw
    completion text is repaired into JSON and validated against the schema.
    """

    def __init__(self, schema: dict[str, Any] | type) -> None:
        self.schema = schema

    def __ror__(self, other: AIMessage | str) -> Any:
        return self._convert(self.extract_text(other))

    @staticmethod
    def extract_text(other: AIMessage | str) -> str:
        if isinstance(other, str):
            return other
        if isinstance(other, AIMessage):
            return other.text
        raise RuntimeError(f"Unsupported struct type {type(other).__name__}")

    def _convert(self, text: str) -> Any:
        fixed_json = json_repair.repair_json(text, return_objects=True)
        schema = self.schema
        if isinstance(schema, type) and hasattr(schema, "model_validate"):
            return schema.model_validate(fixed_json)
        return fixed_json


class ProfileChatModel(RemoteRedBearChatModel):
    """Remote chat model with the ``call_structured`` vocabulary generation uses."""

    async def call_structured(
        self, input: Any, schema: dict[str, Any] | type, **kwargs: Any
    ) -> Any:
        """Structured output first; repair the paid response before any fallback call.

        The structured chain is invoked with ``include_raw=True`` (unless the caller
        asked for it) so a parse failure or a missing tool call is recovered from the
        already-returned raw message. Only a request rejected because the provider /
        model service does not support tool calling (``NotImplementedError`` or an
        ``INVALID_PARAMETER`` whose detail names tools/function calling) falls back to
        one prompt-only ``ainvoke``; rate limits, auth, content filters, timeouts and
        network errors propagate without a second call.
        """

        include_raw = bool(kwargs.pop("include_raw", False))
        try:
            chain = self.with_structured_output(schema, include_raw=True, **kwargs)
            outcome = await chain.ainvoke(input)
        except Exception as exc:
            if not _is_structured_output_rejected(exc):
                raise
            logger.warning(
                "call_structured: structured output rejected; falling back to prompt-only JSON",
            )
            return _parse_or_wrap(await self.ainvoke(input), schema, include_raw, cause=exc)
        if isinstance(outcome, Mapping) and "parsed" in outcome and "raw" in outcome:
            if include_raw:
                return outcome
            parsed = outcome.get("parsed")
            if parsed is not None:
                return parsed
            return _parse_raw_structured(outcome, schema)
        return outcome


#: 服务侧能力拒止与供应商工具拒止都归到 INVALID_PARAMETER（1003）。
_INVALID_PARAMETER_CODE = 1003
_STRUCTURED_REJECTION_STATUSES = frozenset({400, 404, 422})
_TOOL_CAPABILITY_MARKERS = (
    "模型未声明请求所需的能力",
    "不支持工具调用",
    "tools 暂不支持",
    "tool_choice 暂不支持",
    "does not support tool",
    "tool calling",
    "toolconfig",
    "function calling",
    "function_call",
    "工具调用",
)


def _error_code(exc: BaseException) -> int | None:
    for attr in ("code", "biz_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, str):
            value = value.strip()
            if value.upper() == "INVALID_PARAMETER":
                return _INVALID_PARAMETER_CODE
            if value.isdigit():
                return int(value)
            continue
        if isinstance(value, int):
            return value
    return None


def _is_structured_output_rejected(exc: BaseException) -> bool:
    """True only when the request was rejected for lacking tool-calling support."""

    if isinstance(exc, NotImplementedError):
        return True
    text = f"{exc} {getattr(exc, 'msg', '') or ''}".lower()
    if not any(marker in text for marker in _TOOL_CAPABILITY_MARKERS):
        return False
    code = _error_code(exc)
    if code is not None:
        return code == _INVALID_PARAMETER_CODE
    status = provider_http_status(exc)
    if status is None:
        status = getattr(exc, "http_status", None)
    return isinstance(status, int) and status > 0 and status in _STRUCTURED_REJECTION_STATUSES


def _validate_schema(value: Any, schema: Any) -> Any:
    if isinstance(schema, type) and hasattr(schema, "model_validate"):
        return schema.model_validate(value)
    if isinstance(schema, Mapping):
        try:
            import jsonschema
        except ModuleNotFoundError:
            # ``jsonschema`` is not a hard dependency; JSON-Schema callers can
            # still pass through, matching StructResponse's unvalidated return.
            return value
        jsonschema.validate(value, schema)
    return value


def _tool_name(schema: Any) -> str | None:
    try:
        return convert_to_openai_tool(schema)["function"]["name"]
    except Exception:
        name = getattr(schema, "__name__", None)
        return name if isinstance(name, str) and name else None


_WIRE_FUNCTION_FIELDS = {"name": "name", "args": "arguments"}


def _call_field(call: Any, name: str) -> Any:
    if isinstance(call, Mapping):
        if name in call:
            return call[name]
        function = call.get("function")
        if isinstance(function, Mapping):
            return function.get(_WIRE_FUNCTION_FIELDS.get(name, name))
        return None
    return getattr(call, name, None)


def _content_text(content: Any) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, Mapping):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return None


def _raw_text(raw: Any) -> str | None:
    if isinstance(raw, Mapping):
        return _content_text(raw.get("content"))
    text = getattr(raw, "text", None)
    if isinstance(text, str) and text:
        return text
    return _content_text(getattr(raw, "content", None))


def _raw_calls(raw: Any, attr: str) -> list[Any]:
    calls = _call_field(raw, attr) or []
    if calls:
        return list(calls)
    if attr == "tool_calls":
        additional = _call_field(raw, "additional_kwargs")
        if isinstance(additional, Mapping):
            wire_calls = additional.get("tool_calls")
            if wire_calls:
                return list(wire_calls)
    return []


def _matching_calls(raw: Any, attr: str, tool_name: str | None) -> list[Any]:
    if not tool_name:
        return []
    return [
        call for call in _raw_calls(raw, attr)
        if _call_field(call, "name") == tool_name
    ]


def _parse_raw_structured(outcome: Mapping[str, Any], schema: Any) -> Any:
    """Recover a structured result from the raw message of the single paid call."""

    raw = outcome.get("raw")
    tool_name = _tool_name(schema)
    initial_error = outcome.get("parsing_error")
    validation_error: Exception | None = None
    for attr in ("tool_calls", "invalid_tool_calls"):
        for call in _matching_calls(raw, attr, tool_name):
            args = _call_field(call, "args")
            if isinstance(args, Mapping):
                try:
                    return _validate_schema(dict(args), schema)
                except Exception as exc:
                    validation_error = exc
            elif isinstance(args, str) and args.strip():
                try:
                    return args | StructResponse(schema)
                except Exception as exc:
                    validation_error = exc
    raw_text = _raw_text(raw)
    if raw_text and raw_text.strip():
        try:
            return raw_text | StructResponse(schema)
        except Exception as exc:
            if validation_error is None and initial_error is None:
                initial_error = exc
    error = validation_error or initial_error
    if error is not None:
        if initial_error is not None and error is not initial_error:
            raise error from initial_error
        raise error
    raise ValueError("structured output returned no parsable content")


def _parse_or_wrap(
    response: Any, schema: Any, include_raw: bool, cause: BaseException | None = None
) -> Any:
    try:
        parsed = response | StructResponse(schema)
        error: Exception | None = None
    except Exception as exc:
        parsed, error = None, exc
    if include_raw:
        return {"raw": response, "parsed": parsed, "parsing_error": error}
    if error is not None:
        if cause is not None:
            raise error from cause
        raise error
    return parsed


class ModelServiceManager:
    """Lazily own the invoke transport (HTTP pool or gRPC channels) and build models."""

    def __init__(self, settings: ProfileSettings) -> None:
        self._settings = settings
        self._client: httpx.AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = asyncio.Lock()
        # grpc.aio channels are bound to the loop that created them, so pools
        # are keyed by loop (same lifecycle as mem-knowledge's ModelInvokeRuntime).
        # A pooled channel keeps a strong reference to its loop
        # (grpc.aio.Channel._loop), so a non-empty pool pins its key; only an
        # empty pool can expire, and it owns no resources.
        self._grpc_pools: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, ChannelPool
        ] = weakref.WeakKeyDictionary()
        self._grpc_pool_lock = threading.Lock()

    @property
    def _grpc_enabled(self) -> bool:
        return self._settings.model_service_protocol == "grpc"

    async def client(self) -> httpx.AsyncClient:
        current_loop = asyncio.get_running_loop()
        if self._client is not None and self._loop is not current_loop:
            raise RuntimeError("Model service client cannot be shared across event loops")
        async with self._lock:
            if self._client is None:
                base_url = self._settings.model_service_base_url.rstrip("/") + "/"
                self._client = httpx.AsyncClient(
                    base_url=base_url,
                    timeout=httpx.Timeout(
                        connect=self._settings.model_service_connect_timeout_seconds,
                        read=self._settings.model_service_idle_timeout_seconds,
                        write=self._settings.model_service_write_timeout_seconds,
                        pool=self._settings.model_service_pool_timeout_seconds,
                    ),
                    limits=httpx.Limits(
                        max_connections=self._settings.model_service_max_connections,
                        max_keepalive_connections=(
                            self._settings.model_service_max_keepalive_connections
                        ),
                    ),
                    trust_env=False,
                )
                self._loop = current_loop
            return self._client

    def _grpc_pool_for(self, loop: asyncio.AbstractEventLoop) -> ChannelPool:
        """One pool per event loop: grpc.aio channels are bound to their loop."""

        pool = self._grpc_pools.get(loop)
        if pool is not None:
            return pool
        with self._grpc_pool_lock:
            # Prune only on the (cold) creation path: a live loop reuses its
            # pool above, so the hot request path never walks the registry.
            self._prune_closed_loops_locked()
            pool = self._grpc_pools.get(loop)
            if pool is None:
                pool = ChannelPool(
                    max_message_bytes=self._settings.grpc_max_message_bytes,
                    keepalive_time_ms=self._settings.grpc_keepalive_time_ms,
                    keepalive_timeout_ms=self._settings.grpc_keepalive_timeout_ms,
                )
                self._grpc_pools[loop] = pool
        return pool

    def _prune_closed_loops(self) -> None:
        """Drop pools of closed loops: their channels are unusable and can't be closed."""

        with self._grpc_pool_lock:
            self._prune_closed_loops_locked()

    def _prune_closed_loops_locked(self) -> None:
        """Caller holds ``_grpc_pool_lock``; removes closed loops without closing."""

        for loop in [item for item in self._grpc_pools if item.is_closed()]:
            self._grpc_pools.pop(loop, None)
            # The pool's channels belong to that loop and cannot be awaited from
            # another one; dropping them here is the only safe option.
            logger.warning(
                "model_service grpc pool dropped for a closed event loop; "
                "its channels cannot be closed from another loop"
            )

    async def _transport(self) -> AsyncInvokeTransport:
        timeouts = InvokeTimeouts(
            connect_s=self._settings.model_service_connect_timeout_seconds,
            idle_s=self._settings.model_service_idle_timeout_seconds,
            write_s=self._settings.model_service_write_timeout_seconds,
            pool_s=self._settings.model_service_pool_timeout_seconds,
        )
        if self._grpc_enabled:
            return GrpcAsyncInvokeTransport(
                self._grpc_pool_for(asyncio.get_running_loop()),
                target_name=self._settings.model_service_grpc_target,
                timeouts=timeouts,
                call_budget_s=(
                    self._settings.model_service_invoke_grpc_call_budget_seconds
                ),
                margin_s=self._settings.model_service_invoke_grpc_margin_seconds,
            )
        return AsyncInvokeTransport(
            await self.client(),
            base_url=self._settings.model_service_base_url.rstrip("/"),
            timeouts=timeouts,
        )

    @staticmethod
    def _target(tenant_id: UUID) -> InvokeTarget:
        """Attribution for one call: this service, this tenant, this trace."""

        return InvokeTarget(
            tenant_id=tenant_id,
            source=MODEL_SOURCE_INTERNAL_API,
            trace_id=get_trace_id() or None,
        )

    async def chat_model(self, config_id: UUID, tenant_id: UUID) -> ProfileChatModel:
        """Build a model bound to one configuration and tenant.

        ``config_id`` names a ``model_configs`` row; the model service resolves
        its credentials and channels. Attribution carries this service's own
        request trace id so model-service usage stays traceable end to end.
        """

        return ProfileChatModel(
            config_id,
            transport=await self._transport(),
            target=self._target(tenant_id),
        )

    async def embed_texts(
        self, config_id: UUID, tenant_id: UUID, texts: Sequence[str]
    ) -> list[list[float]]:
        """Embed a text batch through the embedding family.

        An empty batch short-circuits: the invoke contract rejects an empty
        ``input`` list, and "no texts" means "no vectors", not an error.
        """

        if not texts:
            return []
        request = InvokeRequest(
            config_id=config_id,
            type=ModelType.EMBEDDING,
            params={"input": list(texts)},
            stream=False,
        )
        data = await (await self._transport()).call(
            request, self._target(tenant_id)
        )
        return [[float(value) for value in vector] for vector in data["vectors"]]

    async def rerank(
        self,
        config_id: UUID,
        tenant_id: UUID,
        *,
        query: str,
        documents: Sequence[str],
        top_n: int | None = None,
    ) -> list[RerankHit]:
        """Score ``documents`` against ``query`` through the rerank family."""

        if not documents:
            return []
        params: dict[str, Any] = {"query": query, "documents": list(documents)}
        if top_n is not None:
            params["top_n"] = top_n
        request = InvokeRequest(
            config_id=config_id,
            type=ModelType.RERANK,
            params=params,
            stream=False,
        )
        data = await (await self._transport()).call(
            request, self._target(tenant_id)
        )
        return [
            RerankHit(
                index=int(item["index"]),
                relevance_score=float(item["relevance_score"]),
            )
            for item in data["results"]
        ]

    async def probe_stored_config(
        self, config_id: UUID, tenant_id: UUID, model_type: str
    ) -> ModelProbeOutcome:
        """Ask the model service whether a stored configuration is callable.

        Only the configuration id and the slot-derived model type cross the
        wire; credentials and channel selection stay in the model service.
        """

        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Model-Tenant-ID": str(tenant_id),
            "X-Model-Source": MODEL_SOURCE_INTERNAL_API,
        }
        trace_id = get_trace_id()
        if trace_id:
            headers["X-Trace-Id"] = trace_id
        try:
            response = await (await self.client()).post(
                MODEL_PROBE_PATH,
                headers=headers,
                json={"model_config_id": str(config_id), "model_type": model_type},
            )
        except httpx.HTTPError as exc:
            return ModelProbeOutcome("unavailable", str(exc))
        try:
            envelope = response.json()
        except ValueError:
            return ModelProbeOutcome("unavailable", "invalid JSON response")
        if not isinstance(envelope, dict):
            return ModelProbeOutcome("unavailable", "invalid response envelope")
        if response.status_code == 200:
            data = envelope.get("data")
            data = data if isinstance(data, dict) else {}
            if data.get("valid"):
                usage = data.get("usage")
                return ModelProbeOutcome(
                    "valid", usage=usage if isinstance(usage, dict) else None
                )
            return ModelProbeOutcome(
                "probe_failed", str(data.get("error") or data.get("message") or "")
            )
        code = envelope.get("code")
        kind = "no_credential" if code in _NO_CREDENTIAL_CODES else "unavailable"
        detail = envelope.get("error") or envelope.get("msg")
        return ModelProbeOutcome(kind, str(detail) if detail else None)

    async def aclose(self) -> None:
        client = self._client
        current_loop = asyncio.get_running_loop()
        with self._grpc_pool_lock:
            pools = list(self._grpc_pools.items())
            self._grpc_pools = weakref.WeakKeyDictionary()
        self._client = None
        self._loop = None
        if client is not None:
            await client.aclose()
        for loop, pool in pools:
            # grpc.aio channels are bound to the loop that created them; awaiting
            # their close from another loop raises or hangs. Skip (loudly) instead
            # of swallowing the failure, and leave same-loop pools to close here.
            if loop.is_closed():
                logger.warning(
                    "model_service grpc pool close skipped: owning event loop is closed"
                )
                continue
            if loop is not current_loop:
                logger.warning(
                    "model_service grpc pool close skipped: owned by another running loop"
                )
                continue
            try:
                await pool.aclose()
            except Exception as exc:  # noqa: BLE001 - shutdown only logs
                logger.warning(
                    "model_service grpc pool close failed error=%s", type(exc).__name__
                )
