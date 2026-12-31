"""Blocking model-service invoke channel used by the generation tasks.

Generation never holds a provider credential: it names a ``model_configs`` row
and the tenant it acts for, and the model service picks the channel, decrypts
the credential and emits usage. This is the synchronous twin of
``memory-profile/src/infrastructure/model_service.py``; the HTTP pool is a
thread-safe ``httpx.Client`` so a ``--pool=threads`` worker shares one pool.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import httpx
import json_repair
from langchain_core.messages import AIMessage
from memorybear_grpc.client import SyncChannelPool
from redbear_model.runtime.grpc_remote import GrpcSyncInvokeTransport
from redbear_model.runtime.remote import (
    InvokeTarget,
    InvokeTimeouts,
    RemoteRedBearChatModel,
    SyncInvokeTransport,
)
from redbear_model.runtime.remote_embedding import RemoteRedBearEmbeddings

from src.common.context import get_task_id
from src.config import JobsSettings
from src.infrastructure.llm.embedding_text_limits import LimitedEmbeddingModel

logger = logging.getLogger(__name__)

#: 与 api ``MODEL_SOURCE_INTERNAL_API`` 同值：模型服务的内部调用面。
MODEL_SOURCE_INTERNAL_API = "in_api"


class StructResponse:
    """Fallback structured-output parser (api ``StructResponse`` 同语义).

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


class SyncChatModel(RemoteRedBearChatModel):
    """Remote chat model with the blocking ``call_structured`` vocabulary."""

    def call_structured(
        self, input: Any, schema: dict[str, Any] | type, *, prompt_only: bool = False, **kwargs: Any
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
        if prompt_only:
            return _parse_or_wrap(self.invoke(input), schema, include_raw)
        try:
            chain = self.with_structured_output(schema, include_raw=True, **kwargs)
            outcome = chain.invoke(input)
        except Exception as exc:
            if not _is_structured_output_rejected(exc):
                raise
            logger.warning(
                "call_structured: structured output unsupported; falling back to prompt-only JSON",
            )
            return _parse_or_wrap(self.invoke(input), schema, include_raw, cause=exc)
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
    """Own the invoke transport (HTTP pool or gRPC channel) and build models over it."""

    def __init__(self, settings: JobsSettings) -> None:
        self._settings = settings
        self._client: httpx.Client | None = None
        self._grpc_pool: SyncChannelPool | None = None
        self._lock = threading.Lock()

    @property
    def initialized(self) -> bool:
        if self._settings.model_service_protocol == "grpc":
            return self._grpc_pool is not None
        return self._client is not None

    @property
    def _grpc_enabled(self) -> bool:
        return self._settings.model_service_protocol == "grpc"

    def client(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        with self._lock:
            if self._client is None:
                self._client = httpx.Client(
                    base_url=self._settings.model_service_base_url.rstrip("/") + "/",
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
            return self._client

    def _grpc(self) -> SyncChannelPool:
        """Process-level sync pool: sync channels are thread-safe and not loop-bound."""

        if self._grpc_pool is not None:
            return self._grpc_pool
        with self._lock:
            if self._grpc_pool is None:
                self._grpc_pool = SyncChannelPool(
                    max_message_bytes=self._settings.grpc_max_message_bytes,
                    keepalive_time_ms=self._settings.grpc_keepalive_time_ms,
                    keepalive_timeout_ms=self._settings.grpc_keepalive_timeout_ms,
                )
            return self._grpc_pool

    def _transport(self, timeout_seconds: float | None = None) -> SyncInvokeTransport:
        """Build a transport, optionally with one call's idle budget.

        Interest distribution runs under a whole-call time budget, so each LLM
        call gets its own ``idle_s``; everything else uses the process defaults.
        In gRPC mode the same per-call budget becomes the RPC deadline (``call``
        is the only path used here — no sync caller streams).
        """

        per_call_budget = (
            None if timeout_seconds is None else max(1.0, timeout_seconds)
        )
        idle_s = (
            self._settings.model_service_idle_timeout_seconds
            if per_call_budget is None
            else per_call_budget
        )
        timeouts = InvokeTimeouts(
            connect_s=self._settings.model_service_connect_timeout_seconds,
            idle_s=idle_s,
            write_s=self._settings.model_service_write_timeout_seconds,
            pool_s=self._settings.model_service_pool_timeout_seconds,
        )
        if self._grpc_enabled:
            return GrpcSyncInvokeTransport(
                self._grpc(),
                target_name=self._settings.model_service_grpc_target,
                timeouts=timeouts,
                call_budget_s=(
                    self._settings.model_service_invoke_grpc_call_budget_seconds
                    if per_call_budget is None
                    else per_call_budget
                ),
                # A per-call budget may be as small as the configured margin
                # (interest fallback); cap the reserve at half the budget so a
                # caller-bound upstream deadline can never collapse the RPC
                # deadline to ~0.
                margin_s=(
                    self._settings.model_service_invoke_grpc_margin_seconds
                    if per_call_budget is None
                    else min(
                        self._settings.model_service_invoke_grpc_margin_seconds,
                        max(0.001, per_call_budget / 2.0),
                    )
                ),
            )
        return SyncInvokeTransport(
            self.client(),
            base_url=self._settings.model_service_base_url.rstrip("/"),
            timeouts=timeouts,
        )

    @staticmethod
    def _target(tenant_id: UUID) -> InvokeTarget:
        """Attribution for one call: this service, this tenant, this task."""

        return InvokeTarget(
            tenant_id=tenant_id,
            source=MODEL_SOURCE_INTERNAL_API,
            trace_id=get_task_id() or None,
        )

    def chat_model(
        self,
        config_id: UUID,
        tenant_id: UUID,
        *,
        timeout_seconds: float | None = None,
        default_params: dict[str, Any] | None = None,
    ) -> SyncChatModel:
        """Build a model bound to one configuration and tenant."""

        return SyncChatModel(
            config_id,
            transport=self._transport(timeout_seconds),
            target=self._target(tenant_id),
            default_params=default_params,
        )

    def embedding_model(
        self,
        config_id: UUID,
        tenant_id: UUID,
        *,
        timeout_seconds: float | None = None,
    ) -> LimitedEmbeddingModel:
        """Build an embedding model bound to one configuration and tenant.

        The embedding twin of :meth:`chat_model`: both ride the same invoke seam,
        so neither side ever needs the provider credential. Document inputs are
        capped at ``EMBEDDING_MAX_TEXT_CHARS`` before they reach the model
        service; query inputs are not.
        """

        return LimitedEmbeddingModel(
            RemoteRedBearEmbeddings(
                config_id,
                transport=self._transport(timeout_seconds),
                target=self._target(tenant_id),
            )
        )

    def reset_after_fork(self) -> None:
        """Drop a parent-owned pool without closing the parent's sockets."""

        self._client = None
        # The parent's channel belongs to the parent process; closing it here
        # would tear down the parent's transport.
        self._grpc_pool = None

    def close(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            client.close()
        pool = self._grpc_pool
        self._grpc_pool = None
        if pool is not None:
            pool.close()
