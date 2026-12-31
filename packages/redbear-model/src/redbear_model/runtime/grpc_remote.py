"""gRPC invoke transports: the binary counterpart of the SSE frame contract.

The service streams typed frames over ``ModelInvokeService.Invoke``; payloads
stay JSON so the semantics (frame order, seq, error vocabulary) have exactly
one definition. Only the carriage changes. The async and sync twins share the
frame decoder, sequence check and RPC error mapping below.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Iterator
from typing import Any

import grpc
from memorybear.model.v1 import invoke_pb2, invoke_pb2_grpc
from memorybear_grpc.client import (
    CLIENT_FRAMES,
    STREAM_CANCELLED,
    ChannelPool,
    SyncChannelPool,
)
from memorybear_grpc.errors import http_status_for_grpc, parse_error_trailers
from memorybear_grpc.metadata import deadline_for, upstream_remaining

from redbear_model.errors import (
    RemoteInvokeCancelledError,
    RemoteInvokeError,
    RemoteInvokeFailedError,
    RemoteInvokeIdleTimeoutError,
    RemoteInvokeProtocolError,
    RemoteInvokeUnavailableError,
)

from .remote import (
    DONE_STATUSES,
    AsyncInvokeTransport,
    InvokeChunkFrame,
    InvokeDoneFrame,
    InvokeFrame,
    InvokeRequest,
    InvokeResultFrame,
    InvokeTarget,
    InvokeTimeouts,
    InvokeUsageFrame,
    SyncInvokeTransport,
    envelope_failure,
)

_METADATA_KEY_RE = re.compile(r"^[a-z0-9_.-]+$")


def _ascii_metadata(headers: dict[str, str]) -> tuple[tuple[str, str], ...]:
    """gRPC metadata keys are lowercase ASCII; drop anything that cannot travel."""

    values: list[tuple[str, str]] = []
    for key, value in headers.items():
        lowered = key.lower()
        if not _METADATA_KEY_RE.match(lowered):
            continue
        try:
            value.encode("ascii")
        except UnicodeEncodeError:
            continue
        values.append((lowered, value))
    return tuple(values)


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def _loads_json(raw: bytes, kind: str) -> Any:
    try:
        return json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise RemoteInvokeProtocolError(f"malformed {kind} frame JSON: {exc}") from exc


def _rpc_error(exc: grpc.RpcError) -> RemoteInvokeError:
    if exc.code() == grpc.StatusCode.CANCELLED:
        # Cancellation is never a business failure: the server aborts silently
        # when the caller disconnects, and a cancelled call must stay silent
        # even if a peer attached trailers.
        return RemoteInvokeCancelledError("remote invoke rpc cancelled")
    parsed = parse_error_trailers(exc.trailing_metadata() or ())
    if parsed is not None:
        status, raw = parsed
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            return envelope_failure(payload, status)
    if exc.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
        return RemoteInvokeUnavailableError("remote invoke deadline exceeded")
    status = http_status_for_grpc(exc.code())
    if 400 <= status < 500:
        # Interceptors abort without an HTTP envelope; keep 4xx failures
        # distinguishable instead of collapsing them into 503.
        return RemoteInvokeFailedError(
            code=None, message=exc.details() or "", http_status=status
        )
    return RemoteInvokeUnavailableError(
        f"remote invoke rpc failed: {exc.code().name}"
    )


def _decode_frame(frame: Any) -> InvokeFrame:
    kind = frame.WhichOneof("payload")
    if kind == "chunk":
        message = _loads_json(frame.chunk.message_json, "chunk")
        if not isinstance(message, dict):
            raise RemoteInvokeProtocolError("chunk frame payload must be an object")
        return InvokeChunkFrame(message=message, seq=frame.seq)
    if kind == "result":
        return InvokeResultFrame(data=_loads_json(frame.result.data_json, "result"))
    if kind == "usage":
        event = _loads_json(frame.usage.event_json, "usage")
        if not isinstance(event, dict):
            raise RemoteInvokeProtocolError("usage frame payload must be an object")
        return InvokeUsageFrame(event=event)
    if kind == "done":
        if frame.done.status not in DONE_STATUSES:
            raise RemoteInvokeProtocolError(
                f"unknown done status: {frame.done.status!r}"
            )
        return InvokeDoneFrame(status=frame.done.status)
    if kind == "error":
        # New structured fields win; legacy servers still populate only code/message.
        detail = frame.error.detail or frame.error.message
        raise RemoteInvokeFailedError(
            code=frame.error.biz_code or frame.error.code,
            msg=frame.error.user_msg or None,
            detail=detail,
            retryable=frame.error.retryable,
        )
    raise RemoteInvokeProtocolError("invoke frame carries no payload")


def _request_frame(request: InvokeRequest, *, stream: bool) -> invoke_pb2.InvokeRequest:
    return invoke_pb2.InvokeRequest(
        config_id=str(request.config_id),
        type=request.type.value,
        stream=stream,
        params_json=_json_bytes(request.params),
    )


class _Sequence:
    """Frames carry one global, gap-free counter starting at zero."""

    def __init__(self) -> None:
        self._next = 0

    def check(self, frame: Any) -> None:
        if frame.seq != self._next:
            raise RemoteInvokeProtocolError(
                f"frame seq {frame.seq} != expected {self._next}"
            )
        self._next += 1


class GrpcAsyncInvokeTransport(AsyncInvokeTransport):
    """Async invoke transport over a pooled gRPC channel.

    Subclasses ``AsyncInvokeTransport`` for the adapter's isinstance check
    only; no HTTP state is inherited (``__init__`` is not chained).
    """

    def __init__(
        self,
        pool: ChannelPool,
        *,
        target_name: str,
        timeouts: InvokeTimeouts | None = None,
        call_budget_s: float = 180.0,
        margin_s: float = 30.0,
    ) -> None:
        self._pool = pool
        self._target_name = target_name
        self._timeouts = timeouts or InvokeTimeouts()
        self._call_budget_s = call_budget_s
        self._margin_s = margin_s

    def _stream_deadline(self) -> float | None:
        """Stream total = min(configured stream budget, live upstream budget)."""

        total = self._timeouts.total_s
        remaining = upstream_remaining()
        if remaining is None:
            return total
        capped = max(0.001, remaining - self._margin_s)
        return capped if total is None else min(total, capped)

    def _call_deadline(self) -> float:
        return deadline_for(budget_s=self._call_budget_s, margin_s=self._margin_s)

    async def _open(
        self, request: InvokeRequest, target: InvokeTarget, *, stream: bool
    ) -> Any:
        remaining = upstream_remaining()
        if remaining is not None and remaining <= self._margin_s:
            # The margin is reserved for the response trip/orchestration; a
            # downstream call started with no usable budget can never succeed.
            raise RemoteInvokeUnavailableError(
                "upstream deadline exhausted before model invoke"
            )
        channel = await self._pool.channel(self._target_name)
        stub = invoke_pb2_grpc.ModelInvokeServiceStub(channel)
        return stub.Invoke(
            _request_frame(request, stream=stream),
            metadata=_ascii_metadata(target.headers()),
            timeout=self._stream_deadline() if stream else self._call_deadline(),
            wait_for_ready=False,
        )

    async def _read(self, call: Any) -> Any:
        try:
            return await asyncio.wait_for(call.read(), timeout=self._timeouts.idle_s)
        except TimeoutError as exc:
            raise RemoteInvokeIdleTimeoutError(self._timeouts.idle_s) from exc
        except grpc.aio.AioRpcError as exc:
            raise _rpc_error(exc) from exc

    async def stream(
        self, request: InvokeRequest, target: InvokeTarget
    ) -> AsyncIterator[InvokeFrame]:
        call = await self._open(request, target, stream=True)
        sequence = _Sequence()
        try:
            while True:
                frame = await self._read(call)
                if frame is grpc.aio.EOF:
                    raise RemoteInvokeProtocolError(
                        "stream ended before the done frame"
                    )
                CLIENT_FRAMES.labels(
                    self._target_name, frame.WhichOneof("payload") or "none"
                ).inc()
                sequence.check(frame)
                decoded = _decode_frame(frame)
                yield decoded
                if isinstance(decoded, InvokeDoneFrame):
                    return
        except (asyncio.CancelledError, GeneratorExit):
            STREAM_CANCELLED.labels(self._target_name, "client").inc()
            raise
        finally:
            call.cancel()

    async def call(self, request: InvokeRequest, target: InvokeTarget) -> Any:
        result, _ = await self._call_with_usage(request, target)
        return result

    async def _call_with_usage(
        self, request: InvokeRequest, target: InvokeTarget
    ) -> tuple[Any, InvokeUsageFrame | None]:
        """保留本次非流式调用的可选用量帧，不混入业务响应。"""
        call = await self._open(request, target, stream=False)
        sequence = _Sequence()
        has_result = False
        result: Any = None
        usage = None
        try:
            while True:
                frame = await self._read(call)
                if frame is grpc.aio.EOF:
                    raise RemoteInvokeProtocolError(
                        "stream ended before the done frame"
                    )
                CLIENT_FRAMES.labels(
                    self._target_name, frame.WhichOneof("payload") or "none"
                ).inc()
                sequence.check(frame)
                decoded = _decode_frame(frame)
                if isinstance(decoded, InvokeChunkFrame):
                    raise RemoteInvokeProtocolError(
                        "non-stream invoke carried a chunk frame"
                    )
                if isinstance(decoded, InvokeResultFrame):
                    if has_result:
                        raise RemoteInvokeProtocolError(
                            "invoke carried more than one result frame"
                        )
                    result = decoded.data
                    has_result = True
                elif isinstance(decoded, InvokeUsageFrame):
                    usage = decoded
                elif isinstance(decoded, InvokeDoneFrame):
                    if not has_result:
                        raise RemoteInvokeProtocolError(
                            "done frame arrived before the result frame"
                        )
                    return result, usage
        except (asyncio.CancelledError, GeneratorExit):
            STREAM_CANCELLED.labels(self._target_name, "client").inc()
            raise
        finally:
            call.cancel()


class GrpcSyncInvokeTransport(SyncInvokeTransport):
    """Synchronous invoke transport over a shared sync channel.

    Subclasses ``SyncInvokeTransport`` for the adapter's isinstance check only;
    no HTTP state is inherited (``__init__`` is not chained).

    Knowledge-service sync call sites (embedding, rerank, ASR, sync LLM) are
    non-streaming, so ``call`` is the hot path: it uses ``call_budget_s`` as the
    RPC deadline, capped by the upstream budget when one is bound. ``stream``
    keeps the shared frame contract but has no per-frame idle watchdog; sync
    callers that need idle semantics must use the async transport.
    """

    def __init__(
        self,
        pool: SyncChannelPool,
        *,
        target_name: str,
        timeouts: InvokeTimeouts | None = None,
        call_budget_s: float = 180.0,
        margin_s: float = 30.0,
    ) -> None:
        self._pool = pool
        self._target_name = target_name
        self._timeouts = timeouts or InvokeTimeouts()
        self._call_budget_s = call_budget_s
        self._margin_s = margin_s

    def _stream_deadline(self) -> float | None:
        total = self._timeouts.total_s
        remaining = upstream_remaining()
        if remaining is None:
            return total
        capped = max(0.001, remaining - self._margin_s)
        return capped if total is None else min(total, capped)

    def _call_deadline(self) -> float:
        return deadline_for(budget_s=self._call_budget_s, margin_s=self._margin_s)

    def _open(
        self, request: InvokeRequest, target: InvokeTarget, *, stream: bool
    ) -> Any:
        remaining = upstream_remaining()
        if remaining is not None and remaining <= self._margin_s:
            raise RemoteInvokeUnavailableError(
                "upstream deadline exhausted before model invoke"
            )
        channel = self._pool.channel(self._target_name)
        stub = invoke_pb2_grpc.ModelInvokeServiceStub(channel)
        return stub.Invoke(
            _request_frame(request, stream=stream),
            metadata=_ascii_metadata(target.headers()),
            timeout=self._stream_deadline() if stream else self._call_deadline(),
            wait_for_ready=False,
        )

    @staticmethod
    def _read(call: Any) -> Any:
        try:
            return next(call)
        except StopIteration as exc:
            raise RemoteInvokeProtocolError(
                "stream ended before the done frame"
            ) from exc
        except grpc.RpcError as exc:
            raise _rpc_error(exc) from exc

    def stream(
        self, request: InvokeRequest, target: InvokeTarget
    ) -> Iterator[InvokeFrame]:
        call = self._open(request, target, stream=True)
        sequence = _Sequence()
        try:
            while True:
                frame = self._read(call)
                CLIENT_FRAMES.labels(
                    self._target_name, frame.WhichOneof("payload") or "none"
                ).inc()
                sequence.check(frame)
                decoded = _decode_frame(frame)
                yield decoded
                if isinstance(decoded, InvokeDoneFrame):
                    return
        except GeneratorExit:
            STREAM_CANCELLED.labels(self._target_name, "client").inc()
            raise
        finally:
            call.cancel()

    def call(self, request: InvokeRequest, target: InvokeTarget) -> Any:
        result, _ = self._call_with_usage(request, target)
        return result

    def _call_with_usage(
        self, request: InvokeRequest, target: InvokeTarget
    ) -> tuple[Any, InvokeUsageFrame | None]:
        """与异步实现一致，用量只属于本次 RPC，不能挂在共享连接上。"""
        call = self._open(request, target, stream=False)
        sequence = _Sequence()
        has_result = False
        result: Any = None
        usage = None
        try:
            while True:
                frame = self._read(call)
                CLIENT_FRAMES.labels(
                    self._target_name, frame.WhichOneof("payload") or "none"
                ).inc()
                sequence.check(frame)
                decoded = _decode_frame(frame)
                if isinstance(decoded, InvokeChunkFrame):
                    raise RemoteInvokeProtocolError(
                        "non-stream invoke carried a chunk frame"
                    )
                if isinstance(decoded, InvokeResultFrame):
                    if has_result:
                        raise RemoteInvokeProtocolError(
                            "invoke carried more than one result frame"
                        )
                    result = decoded.data
                    has_result = True
                elif isinstance(decoded, InvokeUsageFrame):
                    usage = decoded
                elif isinstance(decoded, InvokeDoneFrame):
                    if not has_result:
                        raise RemoteInvokeProtocolError(
                            "done frame arrived before the result frame"
                        )
                    return result, usage
        finally:
            call.cancel()


__all__ = ["GrpcAsyncInvokeTransport", "GrpcSyncInvokeTransport"]
