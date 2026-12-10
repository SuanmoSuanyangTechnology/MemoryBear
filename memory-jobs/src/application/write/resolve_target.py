"""Redirect one write to its merge target when the origin was merged.

The API checks this at the start of the fast and graph write tasks, and the two
paths must agree: a document written under a merged-away id is unreachable from
the read paths (they filter on the target id), i.e. the memory is lost.
"""

from __future__ import annotations

import uuid

from src.application.ports.write.identity import (
    IdentityResolutionRejected,
    MergeResolver,
)


def parse_end_user_id(value: str) -> uuid.UUID:
    """Validate caller identity without depending on a persistence adapter."""

    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise IdentityResolutionRejected(f"invalid end_user_id: {value!r}") from exc


class ResolveWriteTargetUseCase:
    """Return the effective end-user id for a queued write."""

    def __init__(self, resolver: MergeResolver) -> None:
        self._resolver = resolver

    def execute(self, end_user_id: str) -> str:
        origin = parse_end_user_id(end_user_id)
        target: uuid.UUID | None = self._resolver.resolve(origin)
        return str(target) if target is not None else str(origin)


__all__ = ["ResolveWriteTargetUseCase", "parse_end_user_id"]
