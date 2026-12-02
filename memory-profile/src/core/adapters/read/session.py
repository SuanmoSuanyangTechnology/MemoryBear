"""Redis conversation-history adapter for the streaming read.

Ported from the host's ``app/utils/tmp_session.py::ChatSessionCache``. The key,
TTL, value encoding and list operations are wire-compatible with the API host on
purpose: management-facing streaming reads and API-side conversation turns must
see the same history, which means memory-profile has to run against the *same*
Redis logical database (design §6.2 / risk R3).

Compatibility contract:

* key   ``chat:session:{session_id}``
* owner ``chat:session:{session_id}:owner`` stores the ``end_user_id`` that
  first wrote the session, so another authenticated host cannot replay it.
  Sessions written by the legacy host before memory-profile claimed them have
  no owner marker; they stay readable until their one-hour TTL expires, and
  memory-profile claims ownership on its first append to that session.
* TTL   3600 seconds, refreshed on every append (never on read)
* value JSON list: one ``{"role": ..., "content": ...}`` object per entry,
  appended with ``RPUSH`` and read with ``LRANGE 0 -1`` (oldest first)

Cache failures are *not* swallowed here: the streaming use case decides how a
broken history degrades (the host's validation service lets the error reach the
SSE error event instead of answering with half an empty conversation).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from src.core.domain.ports import SessionHistoryPort

if TYPE_CHECKING:  # pragma: no cover - type-only imports
    from src.infrastructure.redis import RedisManager
    from src.runtime import ProfileRuntime

logger = logging.getLogger(__name__)

SESSION_KEY_PREFIX = "chat:session:"
SESSION_OWNER_SUFFIX = ":owner"
SESSION_TTL_SECONDS = 3600


class RedisSessionHistory(SessionHistoryPort):
    """``SessionHistoryPort`` over the host's Redis chat-session cache."""

    def __init__(
        self,
        redis: RedisManager,
        *,
        ttl: int = SESSION_TTL_SECONDS,
    ) -> None:
        self._redis = redis
        self._ttl = ttl

    async def history(
        self, session_id: str, *, end_user_id: str
    ) -> list[dict[str, str]]:
        """Return the stored turns, oldest first (empty when the key is absent).

        A session owned by another host is treated as absent instead of being
        replayed into this host's answer prompt.
        """

        client = await self._redis.client()
        if not await self._owned_by(client, session_id, end_user_id):
            return []
        raw = await client.lrange(self._key(session_id), 0, -1)
        return [json.loads(item) for item in raw]

    async def append(
        self,
        session_id: str,
        messages: Sequence[Mapping[str, str]],
        *,
        end_user_id: str,
    ) -> None:
        """Append ``messages`` in order and refresh the session TTL.

        Entries without both ``role`` and ``content`` are dropped, exactly like
        the host's ``append_many``; an empty batch touches neither Redis nor the
        TTL. A session already claimed by another host is left untouched.
        """

        entries = [
            json.dumps(dict(message), ensure_ascii=False)
            for message in messages
            if "role" in message and "content" in message
        ]
        if not entries:
            return
        client = await self._redis.client()
        if not await self._claim(client, session_id, end_user_id):
            logger.warning(
                "session_append_skipped session=%s end_user=%s messages=%d",
                session_id,
                end_user_id,
                len(entries),
            )
            return
        key = self._key(session_id)
        await client.rpush(key, *entries)
        await client.expire(key, self._ttl)

    async def _owned_by(self, client, session_id: str, end_user_id: str) -> bool:
        if not end_user_id:
            logger.warning(
                "session_owner_missing_end_user session=%s", session_id
            )
            return False
        owner = _owner_text(await client.get(self._owner_key(session_id)))
        if owner is None or owner == end_user_id:
            # No owner yet: legacy host-written session; keep wire compatibility.
            return True
        logger.warning(
            "session_owner_mismatch session=%s requested=%s owner=%s",
            session_id,
            end_user_id,
            owner,
        )
        return False

    async def _claim(self, client, session_id: str, end_user_id: str) -> bool:
        """Claim a new session for ``end_user_id`` or refresh an existing claim."""

        if not end_user_id:
            logger.warning(
                "session_owner_missing_end_user session=%s", session_id
            )
            return False
        owner_key = self._owner_key(session_id)
        created = await client.set(
            owner_key, end_user_id, nx=True, ex=self._ttl
        )
        if created:
            return True
        owner = _owner_text(await client.get(owner_key))
        if owner is None:
            # The key can expire between SET NX and GET; only a fresh NX claim
            # decides ownership in that window.
            claimed = await client.set(
                owner_key, end_user_id, nx=True, ex=self._ttl
            )
            if not claimed:
                logger.warning(
                    "session_owner_claim_lost session=%s requested=%s",
                    session_id,
                    end_user_id,
                )
            return bool(claimed)
        if owner != end_user_id:
            logger.warning(
                "session_owner_mismatch session=%s requested=%s owner=%s",
                session_id,
                end_user_id,
                owner,
            )
            return False
        await client.expire(owner_key, self._ttl)
        return True

    @staticmethod
    def _key(session_id: str) -> str:
        return f"{SESSION_KEY_PREFIX}{session_id}"

    @staticmethod
    def _owner_key(session_id: str) -> str:
        return f"{SESSION_KEY_PREFIX}{session_id}{SESSION_OWNER_SUFFIX}"


def _owner_text(value) -> str | None:
    if value is None:
        return None
    return value.decode() if isinstance(value, bytes) else str(value)


def build_session_history(runtime: ProfileRuntime) -> RedisSessionHistory:
    """Composition entry point of the :class:`SessionHistoryPort`.

    ``runtime`` is the process :class:`~src.runtime.ProfileRuntime`; only its
    ``redis`` manager is used, so a fake runtime with a ``redis`` attribute is
    enough in tests.
    """

    return RedisSessionHistory(runtime.redis)


__all__ = [
    "SESSION_KEY_PREFIX",
    "SESSION_TTL_SECONDS",
    "RedisSessionHistory",
    "build_session_history",
]