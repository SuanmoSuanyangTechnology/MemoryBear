"""Bounded concurrent-stream gate shared by the HTTP and gRPC forwarders."""

from __future__ import annotations

from .metrics import gateway_streaming_active_connections


class StreamGate:
    """One concurrency budget for every streaming response leaving the gateway.

    Both transports hold a slot for the whole stream lifetime (not just until
    response headers): releasing earlier would let the real concurrency and the
    active-connection gauge drift to zero while streams are still running.

    acquire/release are synchronous on purpose: they must not suspend, so no
    cancellation point exists between checking the budget and updating the
    count. A release interrupted mid-await would strand the slot until a
    process restart (cancellation is delivered at suspension points only, and
    the single event loop makes check-then-set races impossible).
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._active = 0

    @property
    def active(self) -> int:
        return self._active

    def acquire(self) -> bool:
        if self._active >= self._limit:
            return False
        self._active += 1
        gateway_streaming_active_connections.inc()
        return True

    def release(self) -> None:
        if self._active <= 0:
            return
        self._active -= 1
        gateway_streaming_active_connections.dec()
