"""Redis markers the fallback write sweep shares with the write faces.

Both keys are owned by the API historically and are still written by the API's
ingest paths and by memory-profile's write faces, so this adapter reproduces the
exact key names:

* ``pending_conversations`` — the set an ingest arms when a conversation has
  rows the sliding window has not dispatched yet;
* ``conv_active:<conversation_id>`` — the marker that tells the sweeper the
  conversation is still in use. Its TTL is written by the ingest paths; this
  adapter only reads it.

A read failure is reported as ``None`` from :meth:`pending_candidates` so the
sweeper can fall back to its database scan, exactly like the API's task.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from redis import Redis

from src.application.ports.flush import ConversationSweepState

logger = logging.getLogger(__name__)

CONV_ACTIVE_KEY_PREFIX = "conv_active:"
PENDING_CONVERSATIONS_SET_KEY = "pending_conversations"


class RedisConversationSweepState(ConversationSweepState):
    """Read and maintain the two marker keys on the business Redis."""

    def __init__(self, client_provider: Callable[[], Redis]) -> None:
        self._client_provider = client_provider

    def pending_candidates(self) -> list[str] | None:
        try:
            members = self._client_provider().smembers(
                PENDING_CONVERSATIONS_SET_KEY
            )
        except Exception:  # noqa: BLE001 - the caller falls back to PostgreSQL
            logger.warning(
                "flush sweep: pending set unreadable",
                exc_info=True,
                extra={"event": "flush_pending_set_unreadable"},
            )
            return None
        return [str(member) for member in members]

    def is_active(self, conversation_id: str) -> bool:
        # Deliberately not swallowed: the sweep needs to tell "the marker
        # exists" from "the marker could not be read" and reports the latter
        # as ``check_failed``.
        return bool(
            self._client_provider().exists(
                f"{CONV_ACTIVE_KEY_PREFIX}{conversation_id}"
            )
        )

    def unmark_pending(self, conversation_id: str) -> None:
        try:
            self._client_provider().srem(
                PENDING_CONVERSATIONS_SET_KEY, conversation_id
            )
        except Exception:  # noqa: BLE001 - a missed cleanup only costs a rescan
            logger.warning(
                "flush sweep: pending marker removal failed conversation=%s",
                conversation_id,
                exc_info=True,
                extra={"event": "flush_pending_unmark_failed"},
            )

    def mark_pending(self, conversation_id: str) -> None:
        try:
            self._client_provider().sadd(
                PENDING_CONVERSATIONS_SET_KEY, conversation_id
            )
        except Exception:  # noqa: BLE001 - the next database scan still covers it
            # A failed re-arm drops the conversation from the set until the next
            # ingest arms it again, and the database fallback only runs while
            # the set is empty. Error level (not warning) so the event is
            # alertable: a missed flush is otherwise invisible.
            logger.error(
                "flush sweep: pending marker re-arm failed conversation=%s",
                conversation_id,
                exc_info=True,
                extra={"event": "flush_pending_mark_failed"},
            )


__all__ = [
    "CONV_ACTIVE_KEY_PREFIX",
    "PENDING_CONVERSATIONS_SET_KEY",
    "RedisConversationSweepState",
]