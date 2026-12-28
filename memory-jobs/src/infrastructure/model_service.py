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
from typing import Any
from uuid import UUID

import httpx
import json_repair
from langchain_core.messages import AIMessage
from memorybear_grpc.client import SyncChannelPool
from redbear_model.errors import provider_http_status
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
        """Structured output first; repair the paid response before any fallback call.

        The structured chain is invoked with ``include_raw=True`` (unless the caller
        asked for it) so a parse failure or a missing tool call is recovered from the
        already-returned raw message. Only a request rejected by the model service /
        provider as unsupported (``NotImplementedError``, HTTP 400/422,
        ``INVALID_PARAMETER``) falls back to one prompt-only ``invoke``; rate limits,
        auth, timeouts and network errors propagate without a second call.
        """

        if prompt_only:
            return self.invoke(input) | StructResponse(schema)
        include_raw = bool(kwargs.pop("include_raw", False))
        try:
            chain = self.with_structured_output(schema, include_raw=True, **kwargs)
            outcome = chain.invoke(input)
        except Exception as exc:
            if not _is_structured_output_rejected(exc):
                raise
            logger.warning(
                "call_structured: structured output rejected; falling back to prompt-only JSON",
            )
            return self.invoke(input) | StructResponse(schema)
        if include_raw:
            return outcome
        if not isinstance(outcome, dict):
            return outcome
        parsed = outcome.get("parsed")
        if parsed is not None:
            return parsed
        return _parse_raw_structured(outcome, schema)


#: 服务侧把不可解析的结构化请求归到 INVALID_PARAMETER（1003），仅这类拒止值得降级。
_INVALID_PARAMETER_CODE = 1003
_STRUCTURED_REJECTION_STATUSES = frozenset({400, 422})


def _is_structured_output_rejected(exc: BaseException) -> bool:
    """True only when the structured-output request itself was rejected as unsupported."""

    if isinstance(exc, NotImplementedError):
        return True
    status = provider_http_status(exc)
    if status is None:
        status = getattr(exc, "http_status", None)
    if isinstance(status, int) and status in _STRUCTURED_REJECTION_STATUSES:
        return True
    for attr in ("code", "biz_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, bool):
            continue
        if isinstance(value, str):
            value = value.strip()
            if value == "INVALID_PARAMETER":
                return True
            value = int(value) if value.isdigit() else None
        if value == _INVALID_PARAMETER_CODE:
            return True
    return False


def _validate_schema(value: Any, schema: Any) -> Any:
    if isinstance(schema, type) and hasattr(schema, "model_validate"):
        return schema.model_validate(value)
    return value


def _parse_raw_structured(outcome: dict[str, Any], schema: Any) -> Any:
    """Recover a structured result from the raw message of the single paid call."""

    raw = outcome.get("raw")
    last_error = outcome.get("parsing_error")
    for call in getattr(raw, "tool_calls", None) or []:
        args = call.get("args") if isinstance(call, dict) else None
        if isinstance(args, dict) and args:
            try:
                return _validate_schema(args, schema)
            except Exception as exc:
                last_error = last_error or exc
    for call in getattr(raw, "invalid_tool_calls", None) or []:
        args = call.get("args") if isinstance(call, dict) else None
        if isinstance(args, str) and args.strip():
            try:
                return args | StructResponse(schema)
            except Exception as exc:
                last_error = last_error or exc
    if raw is not None:
        try:
            return raw | StructResponse(schema)
        except Exception as exc:
            last_error = last_error or exc
    if last_error is not None:
        raise last_error
    raise ValueError("structured output returned no parsable content")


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
