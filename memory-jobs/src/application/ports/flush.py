"""Ports for the fallback write sweep (the API's ``flush_conversation``).

The sweep is a producer, not an executor: it reads the host's conversation and
message tables, claims the conversation cursor, and admits one graph-write unit
per pending user message through the dispatch admission. The admitted unit keeps
the API's own task name and queue, so the API worker runs the same pipeline it
ran before; only the scheduling moved here.

Every collaborator is behind a protocol so the ported policy is testable without
a database or a broker.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class ConversationFlushState:
    """The columns one flush decision needs from ``conversations``."""

    write_cursor: int
    end_user_id: str
    workspace_id: str


class ConversationSweepState(Protocol):
    """Redis markers shared with the API's ingest and flush paths."""

    def pending_candidates(self) -> list[str] | None:
        """Conversation ids armed by an ingest; ``None`` means the read failed.

        The caller falls back to the database scan on ``None`` and on an empty
        result, exactly like the API's sweeper.
        """

    def is_active(self, conversation_id: str) -> bool:
        """Whether the conversation is still inside its activity window.

        A failed marker read raises: the sweep treats that as "cannot decide",
        skips the conversation, and counts it separately from a real "active"
        so a Redis outage does not look like load.
        """

    def unmark_pending(self, conversation_id: str) -> None: ...

    def mark_pending(self, conversation_id: str) -> None: ...


class FlushStore(Protocol):
    """Read/write access to the host's conversation and message tables."""

    def conversation(self, conversation_id: str) -> ConversationFlushState | None: ...

    def candidate_conversation_ids(self) -> list[str]:
        """Conversations whose max seq is ahead of their write cursor."""

    def pending_messages(
        self, conversation_id: str, write_cursor: int
    ) -> list[dict[str, Any]]:
        """``{message_seq, role, should_memorize}`` rows past the cursor.

        Rows MUST come back ordered by ``message_seq`` ascending, with rows
        that share a seq adjacent (the reference store breaks ties by
        ``created_at`` then ``id``). The sweep groups adjacent rows with
        ``itertools.groupby``: a collided seq split into two runs would become
        two groups, and the second claim would see the cursor already past it
        and silently drop those rows.
        """

    def seq_group(
        self, conversation_id: str, message_seq: int
    ) -> list[dict[str, Any]]:
        """All rows sharing one seq, oldest first (dirty history may collide)."""

    def advance_write_cursor(self, conversation_id: str, message_seq: int) -> bool:
        """Advance the cursor monotonically; ``False`` means it was not behind."""

    def claim_write_cursor(
        self, conversation_id: str, message_seq: int
    ) -> int | None:
        """Claim one seq and return the cursor it replaced.

        ``None`` means the cursor was already at or past ``message_seq`` (or the
        conversation is gone), so there is nothing to claim. The returned value
        is the exact pre-claim cursor, read under the same row lock as the
        update, which makes a later :meth:`release_write_cursor` safe even when
        another sweep is working on the same conversation.
        """

    def release_write_cursor(
        self, conversation_id: str, message_seq: int, previous_cursor: int
    ) -> bool:
        """Undo a claim that admitted nothing.

        Conditional on the cursor still being exactly at ``message_seq``: if
        another sweep advanced past it, the release does nothing and the caller
        keeps the original claim (never moves the cursor backwards over work
        that may already have been dispatched).
        """

    def context_before(
        self, conversation_id: str, target_seq: int, window_size: int
    ) -> list[dict[str, Any]]: ...

    def context_after(
        self, conversation_id: str, target_seq: int, window_size: int
    ) -> list[dict[str, Any]]: ...

    def cursor_complete(self, conversation_id: str) -> bool: ...

    def workspace_config_id(self, workspace_id: str) -> str | None: ...

    def end_user_tenant_id(self, end_user_id: str) -> str | None:
        """The tenant the end user's workspace belongs to (API resolver)."""


class GraphWriteRejected(Exception):
    """The admission layer could not queue the unit now.

    Covers both the gate refusing it (queue full or per-user QPS) and the
    coordination store being temporarily unreachable. Either way it is an
    expected outcome under load, not a failure: the caller stops the
    conversation and leaves it armed so the next sweep retries the groups that
    were not reached.

    ``definitive`` is ``False`` when the admission layer cannot tell whether the
    message was queued (for example a Redis command timeout, where the script
    may have executed before the reply was lost). The caller must not roll back
    a cursor claim for such a result: retrying could dispatch the same group
    twice.
    """

    def __init__(self, message: str, *, definitive: bool = True) -> None:
        super().__init__(message)
        self.definitive = definitive


class GraphWriteSubmitter(Protocol):
    """Admit one graph-write unit and return its producer-facing tracker id."""

    def submit(
        self,
        task_name: str,
        *,
        user_id: str,
        params: Mapping[str, Any],
        queue: str,
        priority: int,
        qps: float = 0.0,
    ) -> str: ...


class WriteQps(Protocol):
    """The tenant's write QPS; ``0`` means unlimited (API fallback)."""

    def write_qps(self, tenant_id: str | None) -> float: ...


__all__ = [
    "ConversationFlushState",
    "ConversationSweepState",
    "FlushStore",
    "GraphWriteRejected",
    "GraphWriteSubmitter",
    "WriteQps",
]