"""Inbound job for one graph-write unit."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

from src.application.ports.jobs import JobHandler, JobSpec, ResourceClass
from src.application.ports.write.graph import WriteGraphPayload, WriteGraphResult
from src.application.ports.write.identity import IdentityResolutionRejected
from src.application.write.resolve_target import ResolveWriteTargetUseCase

logger = logging.getLogger(__name__)


class WriteGraphJob(JobHandler):
    """Run one admitted graph-write unit in this worker.

    Ported from the API's ``app.tasks.write_message_task``: resolve the merged
    target at execution time, then run the extraction → commit → projection
    pipeline. The transport options copy that task exactly (``acks_late=False``,
    no retries), so a crashed worker never replays a half-committed graph and a
    failed unit is not retried into a duplicate write.
    """

    #: API parity: ``write_message_task`` is declared ``acks_late=False,
    #: max_retries=0`` — the graph commit is not replayable.
    spec = JobSpec(
        resource_class=ResourceClass.LLM_BOUND,
        retryable=False,
        acks_late=False,
        store_result=True,
    )

    def __init__(
        self,
        run: Callable[[WriteGraphPayload], WriteGraphResult],
        resolve_target: ResolveWriteTargetUseCase | None = None,
    ) -> None:
        self._run = run
        self._resolve_target = resolve_target

    def handle(
        self, payload: Mapping[str, Any], *, attempt_token: str
    ) -> WriteGraphResult:
        del attempt_token
        unit = WriteGraphPayload.from_mapping(payload)

        if self._resolve_target is not None:
            # Resolve at execution time: a user may have been merged while this
            # unit waited, and the write must land on the surviving subject.
            try:
                resolved = self._resolve_target.execute(unit.end_user_id)
            except IdentityResolutionRejected as exc:
                # A malformed id is deterministic; writing under it would be
                # unreachable from every read path.
                logger.warning(
                    "graph write rejected end_user_id=%r: %s", unit.end_user_id, exc
                )
                raise
            except Exception as exc:  # noqa: BLE001
                # A transient lookup failure falls back to the origin id, exactly
                # like the API's merge-resolution fallback.
                logger.warning(
                    "graph write merge resolution failed, using original id: %s", exc
                )
            else:
                if resolved and resolved != unit.end_user_id:
                    unit = WriteGraphPayload.from_mapping(
                        {**_as_mapping(payload), "end_user_id": resolved}
                    )

        return self._run(unit)


def _as_mapping(payload: Mapping[str, Any]) -> dict[str, Any]:
    """``WriteGraphPayload`` is frozen; rebuild it from the original mapping."""

    return {key: value for key, value in payload.items()}


__all__ = ["WriteGraphJob"]
