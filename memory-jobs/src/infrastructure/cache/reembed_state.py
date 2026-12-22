"""Synchronous Redis coordination for the re-embed task domain.

Ported from the API's ``reembedding_engine.job_state``: the same key prefix,
TTLs and Lua compare-and-delete/CAS-refresh scripts, so both services can
operate on jobs started before a rollout. Redis stays coordination-only:
PostgreSQL rows remain the source of truth.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from src.application.ports.reembed import ReembedStateStore

logger = logging.getLogger(__name__)

#: Protects one fan-out; short TTL lets the reconciler re-dispatch a dead driver.
JOB_CLAIM_TTL_SECONDS = 30 * 60
#: Protects one end_user for one page at a time; renewed per page.
END_USER_CLAIM_TTL_SECONDS = 5 * 60
#: Driver/subtask liveness marker read by ``reconcile_active_jobs``.
JOB_HEARTBEAT_TTL_SECONDS = 10 * 60
#: Survives a multi-hour job (cursors only; losing one redoes a page).
STATE_CACHE_TTL_SECONDS = 7 * 24 * 3600

_KEY_PREFIX = "memory_reembed"

_REFRESH_IF_OWNED_SCRIPT = """
local current_value = redis.call('get', KEYS[1])
if current_value and current_value == ARGV[1] then
    redis.call('expire', KEYS[1], ARGV[2])
    return 1
end
return 0
"""

_DELETE_IF_EQUAL_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


def _key(job_id: str, suffix: str) -> str:
    return f"{_KEY_PREFIX}:{job_id}:{suffix}"


def _escape_glob(value: str) -> str:
    """Escape Redis SCAN MATCH glob metacharacters."""

    return "".join(f"\\{ch}" if ch in "\\*?[]" else ch for ch in value)


def cursor_key(job_id: str, end_user_id: str, label: str) -> str:
    return _key(job_id, f"cursor:{end_user_id}:{label}")


def claim_key(job_id: str) -> str:
    return _key(job_id, "claim")


def heartbeat_key(job_id: str) -> str:
    return _key(job_id, "heartbeat")


def end_user_claim_key(job_id: str, end_user_id: str) -> str:
    return _key(job_id, f"user:{end_user_id}")


class RedisReembedStateStore(ReembedStateStore):
    """Redis-backed coordination store over the shared blocking client."""

    def __init__(self, client_provider: Callable[[], Any]) -> None:
        self._client_provider = client_provider

    def _client(self):
        try:
            client = self._client_provider()
        except Exception as exc:  # noqa: BLE001 - coordination degrades safely
            logger.warning(
                "Redis unavailable; memory re-embed coordination is degraded: %s",
                type(exc).__name__,
            )
            return None
        if client is None:
            logger.warning(
                "Redis is unavailable; memory re-embed coordination is degraded"
            )
        return client

    def _safe(self, operation: Callable[[Any], Any], default: Any, description: str):
        client = self._client()
        if client is None:
            return default
        try:
            return operation(client)
        except Exception as exc:  # noqa: BLE001 - best-effort coordination
            logger.warning("memory re-embed %s failed: %s", description, exc)
            return default

    @staticmethod
    def _decode(value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, bytes):
            return value.decode()
        return str(value)

    # ------------------------------------------------------------------ claims

    def claim_job(self, job_id: str, owner: str) -> str:
        def claim(client):
            # Normally the first SET decides the owner and the GET reports a
            # competing holder. The extra round only covers the race where the
            # key expired between them; if that round also loses, return the
            # actual holder (never ``owner``) so a lost claim cannot look like
            # ownership and start a duplicate fan-out.
            for _ in range(2):
                if client.set(
                    claim_key(job_id),
                    owner,
                    ex=JOB_CLAIM_TTL_SECONDS,
                    nx=True,
                ):
                    return owner
                existing = self._decode(client.get(claim_key(job_id)))
                if existing is not None:
                    return existing
            return ""
        # Redis unavailable or the command failed degrades to allowing
        # fan-out (duplicate work over stalling), matching API claim_job.
        return str(self._safe(claim, owner, "job claim"))

    def release_job_claim(self, job_id: str, owner: str) -> bool:
        return bool(
            self._safe(
                lambda client: client.eval(
                    _DELETE_IF_EQUAL_SCRIPT,
                    1,
                    claim_key(job_id),
                    owner,
                ),
                False,
                "job claim release",
            )
        )

    def touch_job_heartbeat(self, job_id: str) -> None:
        self._safe(
            lambda client: client.set(
                heartbeat_key(job_id), "1", ex=JOB_HEARTBEAT_TTL_SECONDS
            ),
            None,
            "job heartbeat",
        )

    def clear_job_heartbeat(self, job_id: str) -> None:
        self._safe(
            lambda client: client.delete(heartbeat_key(job_id)),
            None,
            "job heartbeat revoke",
        )

    def has_job_heartbeat(self, job_id: str) -> bool | None:
        client = self._client()
        if client is None:
            return None
        try:
            return client.get(heartbeat_key(job_id)) is not None
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory re-embed heartbeat read failed: %s", exc)
            return None

    def claim_end_user(
        self, job_id: str, end_user_id: str, owner: str
    ) -> bool:
        return bool(
            self._safe(
                lambda client: client.set(
                    end_user_claim_key(job_id, end_user_id),
                    owner,
                    ex=END_USER_CLAIM_TTL_SECONDS,
                    nx=True,
                ),
                True,
                "end_user claim",
            )
        )

    def refresh_end_user_claim(
        self, job_id: str, end_user_id: str, owner: str
    ) -> bool:
        # API parity: without Redis the worker proceeds (duplicate work is
        # wasted cost, not corruption); only a live Redis losing ownership
        # stops it.
        client = self._client()
        if client is None:
            return True
        try:
            return bool(
                client.eval(
                    _REFRESH_IF_OWNED_SCRIPT,
                    1,
                    end_user_claim_key(job_id, end_user_id),
                    owner,
                    END_USER_CLAIM_TTL_SECONDS,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "memory re-embed end_user claim refresh failed: %s", exc
            )
            # Coordination failure degrades to duplicate work rather than
            # aborting a live rebuild as "lost ownership"; only a successful
            # script result of 0 means another worker actually holds the claim.
            return True

    def release_end_user_claim(
        self, job_id: str, end_user_id: str, owner: str
    ) -> bool:
        return bool(
            self._safe(
                lambda client: client.eval(
                    _DELETE_IF_EQUAL_SCRIPT,
                    1,
                    end_user_claim_key(job_id, end_user_id),
                    owner,
                ),
                False,
                "end_user claim release",
            )
        )

    # ----------------------------------------------------------------- cursors

    def set_label_cursor(
        self, job_id: str, end_user_id: str, label: str, cursor: str
    ) -> None:
        key = cursor_key(job_id, end_user_id, label)
        self._safe(
            lambda client: client.set(key, cursor, ex=STATE_CACHE_TTL_SECONDS),
            None,
            "label cursor write",
        )

    def get_label_cursor(
        self, job_id: str, end_user_id: str, label: str
    ) -> str | None:
        return self._safe(
            lambda client: self._decode(
                client.get(cursor_key(job_id, end_user_id, label))
            ),
            None,
            "label cursor read",
        )

    def clear_label_cursors(self, job_id: str, end_user_id: str) -> None:
        def drop(client):
            safe_job_id = _escape_glob(job_id)
            safe_end_user_id = _escape_glob(end_user_id)
            pattern = (
                f"{_KEY_PREFIX}:{safe_job_id}:cursor:{safe_end_user_id}:*"
            )
            for key in client.scan_iter(match=pattern, count=100):
                client.delete(key)

        self._safe(drop, None, "label cursor cleanup")


__all__ = [
    "END_USER_CLAIM_TTL_SECONDS",
    "JOB_CLAIM_TTL_SECONDS",
    "JOB_HEARTBEAT_TTL_SECONDS",
    "STATE_CACHE_TTL_SECONDS",
    "RedisReembedStateStore",
    "claim_key",
    "cursor_key",
    "end_user_claim_key",
    "heartbeat_key",
]
