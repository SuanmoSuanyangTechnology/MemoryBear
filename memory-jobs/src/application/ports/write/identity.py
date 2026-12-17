"""The write-target resolution port.

A queued write may name a user that was merged into another account while the
message waited. Writing under the origin id loses the memory: every read path
filters on the merge target. The adapter answers "what is the newest active
target of this origin id", the use case validates the caller's id.

Only ``end_user_merge.origin_id`` rows are addressable from a queued UUID. Rows
created from an external ``origin_other_id`` have a NULL ``origin_id`` and are
reached by the API's other_id lookup, not by this write-time resolver.
"""

from __future__ import annotations

from typing import Protocol
from uuid import UUID


class IdentityResolutionRejected(ValueError):
    """The end user id cannot be resolved (malformed, deterministic failure)."""


class MergeResolver(Protocol):
    def resolve(self, origin_id: UUID) -> UUID | None:
        """Return the merge target, or ``None`` when there is no mapping or the
        target is no longer active.

        ``None`` mirrors the API's write-time resolver: the caller falls back to
        the origin id. A malformed caller id is rejected by the use case, not
        reported as ``None`` here.
        """
        ...


__all__ = ["IdentityResolutionRejected", "MergeResolver"]
