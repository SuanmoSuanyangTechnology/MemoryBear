"""The write-target resolution port.

A queued write may name a user that was merged into another account while the
message waited. Writing under the origin id loses the memory: every read path
filters on the merge target. The adapter answers "what is the newest active
target of this origin id", the use case validates the caller's id.
"""

from __future__ import annotations

from typing import Protocol
from uuid import UUID


class IdentityResolutionRejected(ValueError):
    """The end user id cannot be resolved (malformed, deterministic failure)."""


class MergeResolver(Protocol):
    def resolve(self, origin_id: UUID) -> UUID | None: ...


__all__ = ["IdentityResolutionRejected", "MergeResolver"]
