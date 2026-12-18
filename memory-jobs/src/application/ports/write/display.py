"""Ports for the normal write's PostgreSQL display side effects (API parity).

Both writes are best-effort projections of an already-committed graph:

* engine display events (EXTRACTION / CROSS_MODAL / EMOTION / PERMANENT_ADDED)
  are written once after Neo4j commits;
* after summaries commit, the fast Dialogue activity row is atomically replaced
  by one WRITE row per summary.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class EngineDisplayEvent:
    """One engine-display event; ``operation_id`` is stable when replayed."""

    engine_type: str
    details: Mapping[str, Any]
    operation_id: UUID | None = None


class EngineDisplayWriter(Protocol):
    """Persist engine-display events, idempotent on the unique constraint."""

    def save_events(
        self,
        *,
        end_user_id: str,
        events: Sequence[EngineDisplayEvent],
    ) -> None: ...


class DialogueSummaryDisplay(Protocol):
    """Replace a fast Dialogue activity row with summary activity rows."""

    def replace_dialogue_with_summaries(
        self,
        *,
        summaries: Sequence[Any],
        end_user_id: str,
        workspace_id: str | None,
    ) -> bool: ...


__all__ = [
    "DialogueSummaryDisplay",
    "EngineDisplayEvent",
    "EngineDisplayWriter",
]