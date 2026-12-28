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
from memorybear_grpc.client import ChannelPool
from redbear_model.contracts import ModelType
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
        """Structured output first; repair the single paid response before falling back.

        The structured chain runs with ``include_raw=True`` so a failed or missing
        parse is repaired from the already-returned raw message instead of paying for
        another call. Only a provider/model-service rejection of tool calling
        (``NotImplementedError`` or the model-service's fixed capability rejection
        text) falls back to one prompt-only call; every other error propagates.

        With ``include_raw=True`` the result is the ``raw`` / ``parsed`` /
        ``parsing_error`` mapping (also on the ``prompt_only`` and fallback paths),
        unless the provider does not honor ``include_raw``; otherwise the validated
        object is returned. A parse failure after the paid call raises instead of
        issuing a second call.
        """

        include_raw = bool(kwargs.pop("include_raw", False))
        try:
            chain = self.with_structured_output(schema, include_raw=True, **kwargs)
            outcome = await chain.ainvoke(input)
        except Exception as exc:
            if not _is_structured_output_rejected(exc):
                raise
            logger.warning(
                "call_structured: structured output unsupported; falling back to prompt-only JSON",
            )
            return _parse_or_wrap(await self.ainvoke(input), schema, include_raw, cause=exc)
        if isinstance(outcome, Mapping):
            return _resolve_outcome(outcome, schema, include_raw)
        if outcome is None:
            logger.warning("call_structured: structured output returned no outcome")
        return outcome


#: model-service 拒止工具调用时使用的固定文案（model-service ``invoke_service.py``）。
_STRUCTURED_UNSUPPORTED_MESSAGES = (
    "模型未声明请求所需的能力",
    "当前模型运行时不支持工具调用",
    "tools 暂不支持",
    "tool_choice 暂不支持",
)


def _is_structured_output_rejected(exc: BaseException) -> bool:
    if isinstance(exc, NotImplementedError):
        return True
    text = f"{exc} {getattr(exc, 'msg', '') or ''}"
    if not any(message in text for message in _STRUCTURED_UNSUPPORTED_MESSAGES):
        return False
    code = getattr(exc, "code", None)
    if code is None:
        return True
    return str(code).upper() in {"1003", "INVALID_PARAMETER"}


def _get(obj: Any, key: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _raw_text(raw: Any) -> str:
    """Text content of a raw message (string, AIMessage or Mapping form)."""

    if isinstance(raw, str):
        return raw
    text = _get(raw, "text")
    if isinstance(text, str) and text:
        return text
    content = _get(raw, "content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block["text"]
            for block in content
            if isinstance(block, Mapping) and isinstance(block.get("text"), str)
        )
    return ""


def _raw_payloads(raw: Any) -> list[Any]:
    """Candidate payloads from one raw message; tool-call args before text.

    ``with_structured_output`` binds exactly one tool (the schema), so any
    returned tool call belongs to this schema; no name matching is needed.
    """

    payloads: list[Any] = []
    for container in (raw, _get(raw, "additional_kwargs")):
        for attr in ("tool_calls", "invalid_tool_calls"):
            calls = _get(container, attr)
            if not isinstance(calls, (list, tuple)):
                continue
            for call in calls:
                args = _get(call, "args")
                if args is None:
                    args = _get(_get(call, "function"), "arguments")
                if isinstance(args, (Mapping, str)) and args != "":
                    payloads.append(args)
    text = _raw_text(raw)
    if text.strip():
        payloads.append(text)
    return payloads


def _validate(value: Any, schema: Any) -> Any:
    if isinstance(schema, type) and hasattr(schema, "model_validate"):
        return schema.model_validate(value)
    return value


def _recover_from_raw(raw: Any, schema: Any, parsing_error: Any) -> Any:
    error: Exception | None = parsing_error if isinstance(parsing_error, Exception) else None
    for payload in _raw_payloads(raw):
        try:
            if isinstance(payload, Mapping):
                return _validate(payload, schema)
            return payload | StructResponse(schema)
        except Exception as exc:
            error = exc
    if error is not None:
        raise error
    raise ValueError("structured output returned no parsable content")


def _resolve_outcome(outcome: Mapping[str, Any], schema: Any, include_raw: bool) -> Any:
    parsed = outcome.get("parsed")
    parsing_error = outcome.get("parsing_error")
    if parsed is None:
        try:
            parsed = _recover_from_raw(outcome.get("raw"), schema, parsing_error)
        except Exception as exc:
            if include_raw:
                return {**outcome, "parsed": None, "parsing_error": parsing_error or exc}
            raise
    if include_raw:
        return {**outcome, "parsed": parsed, "parsing_error": None}
    return parsed


def _parse_or_wrap(
    response: Any, schema: Any, include_raw: bool, cause: BaseException | None = None
) -> Any:
    try:
        parsed = _recover_from_raw(response, schema, None)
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
