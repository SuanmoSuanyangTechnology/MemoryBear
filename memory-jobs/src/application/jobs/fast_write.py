"""Inbound job for one fast-write unit."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

from src.application.ports.jobs import JobHandler, JobSpec, ResourceClass
from src.application.ports.write.identity import IdentityResolutionRejected
from src.application.write.fast.fast_write import FastWriteResult
from src.application.write.resolve_target import ResolveWriteTargetUseCase

logger = logging.getLogger(__name__)


class FastWriteJob(JobHandler):
    """Run one admitted fast-write unit in this worker."""

    #: API parity: the fast task acknowledges before running (``acks_late=False``).
    #: The PG activity projection appends one row per run and is not idempotent,
    #: so a crashed worker must not redeliver the unit.
    spec = JobSpec(resource_class=ResourceClass.LLM_BOUND, acks_late=False)

    def __init__(
        self,
        run: Callable[[Mapping[str, Any]], FastWriteResult],
        resolve_target: ResolveWriteTargetUseCase | None = None,
    ) -> None:
        self._run = run
        self._resolve_target = resolve_target

    def handle(
        self, payload: Mapping[str, Any], *, attempt_token: str
    ) -> FastWriteResult:
        del attempt_token
        if self._resolve_target is not None:
            # Resolve at execution time, not publication time: a queued user's
            # identity may have been merged while waiting for this worker.
            # A malformed id is deterministic: writing under it would be
            # unreachable from every read path, so fail the unit instead.
            # A transient lookup failure still falls back, like the API.
            try:
                resolved = self._resolve_target.execute(payload.get("end_user_id"))
            except IdentityResolutionRejected as exc:
                logger.warning(
                    "fast write rejected end_user_id=%r: %s",
                    payload.get("end_user_id"),
                    exc,
                )
                raise
            except Exception as exc:  # noqa: BLE001 - transient lookup must not drop a write
                logger.warning(
                    "fast write merge resolution failed, using original id: %s", exc
                )
            else:
                # ``execute`` falls back to the origin id, so this is normally
                # non-empty; keep the original if an adapter ever returns None.
                if resolved:
                    payload = {**payload, "end_user_id": resolved}
        return self._run(payload)


__all__ = ["FastWriteJob"]
