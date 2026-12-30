"""Resolve the active owner of a queued write.

The API's ``process_rag_memory`` checks the end user *at execution time*, after
the message may have waited in the queue:

1. an active row with the origin id wins (no merge happened);
2. otherwise the newest merge row's target wins when that target is still
   active;
3. otherwise the owner is gone (deleted) and the write must be abandoned —
   writing under the origin id would resurrect a deleted user and no read path
   filters on it.

``None`` therefore means "gone", not "unmerged". A malformed id is rejected by
the use case before this port is called.
"""

from __future__ import annotations

from typing import Protocol
from uuid import UUID


class WriteOwnerResolver(Protocol):
    def resolve_active(self, origin_id: UUID) -> UUID | None:
        """Return the active owner of ``origin_id``, or ``None`` when gone."""

        ...


__all__ = ["WriteOwnerResolver"]