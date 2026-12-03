"""GDS topology evaluation, preserving the API scan and commit ordering."""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, field_validator

from src.application.outbox.enqueue import EnqueueOutboxEventsUseCase
from src.application.ports.gds_topology import (
    GdsCandidateReader,
    GdsGraphProvider,
    MemoryValueEventWriter,
)
from src.application.ports.outbox.outbox_write import OutboxEventDraft, OutboxWriteError
from src.application.ports.shared.coordination import UserCoordinationProvider
from src.application.ports.shared.publishing import UnitPublisher

logger = logging.getLogger(__name__)
PAGE_SIZE = 500
_LABELS = frozenset({"Statement", "MemorySummary", "Chunk", "ExtractedEntity", "Perceptual"})


class _OutboxNodeId(BaseModel):
    """The API's OutboxEventInput.node_id validation, before enqueue wrapping."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    node_id: str

    @field_validator("node_id")
    @classmethod
    def nonblank_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("node_id must not be blank")
        return value


@dataclass(frozen=True, slots=True)
class GdsTopologyScanReport:
    dispatched: int
    dispatched_user_ids: list[str]
    skip_inflight: int


@dataclass(frozen=True, slots=True)
class GdsTopologyResult:
    values: dict[str, Any]


class OutboxEnqueueError(RuntimeError):
    """The graph committed but the independent outbox transaction failed."""

    primary_committed = True

    def __init__(self, event_ids: list[UUID], reason: str) -> None:
        self.event_ids = tuple(event_ids)
        self.reason = reason
        super().__init__(f"Primary committed; Outbox enqueue failed ({reason})")


class ScanGdsTopologyUseCase:
    def __init__(
        self,
        *,
        candidates: GdsCandidateReader,
        coordination: UserCoordinationProvider,
        publisher: UnitPublisher,
        active_hours: int,
        inflight_ttl: int,
    ) -> None:
        self._candidates = candidates
        self._coordination = coordination
        self._publisher = publisher
        self._active_hours = active_hours
        self._inflight_ttl = inflight_ttl

    def execute(self) -> GdsTopologyScanReport:
        started = time.time()
        coordination = self._coordination.connect()
        if coordination is None:
            raise RuntimeError("Redis unavailable: gds topology scan requires inflight locks")
        dispatched = 0
        sample: list[str] = []
        recent: deque[str] = deque(maxlen=10)
        skip_inflight = 0
        for workspace_id in self._candidates.active_workspace_ids():
            active_since = datetime.now(UTC).replace(tzinfo=None) - timedelta(
                hours=self._active_hours
            )
            after_id: UUID | None = None
            while True:
                try:
                    user_ids = self._candidates.active_user_ids_page(
                        workspace_id, active_since, after_id=after_id, limit=PAGE_SIZE
                    )
                except Exception:
                    logger.exception(
                        "GDS scan page failed workspace=%s after_id=%s", workspace_id, after_id
                    )
                    break
                if not user_ids:
                    break
                for user_id in user_ids:
                    uid = str(user_id)
                    try:
                        token = uuid4().hex
                        if not coordination.reserve(uid, token, self._inflight_ttl):
                            skip_inflight += 1
                            continue
                        # A publish failure deliberately leaves the reservation until its TTL.
                        self._publisher.publish_gds_topology(end_user_id=uid, inflight_token=token)
                        dispatched += 1
                        recent.append(uid)
                        if len(sample) < 100:
                            sample.append(uid)
                        if dispatched % 10 == 0:
                            logger.info(
                                "GDS scan dispatched=%s recent=%s", dispatched, list(recent)
                            )
                    except Exception:
                        logger.exception("GDS scan dispatch failed user=%s", uid)
                after_id = user_ids[-1]
                if len(user_ids) < PAGE_SIZE:
                    break
        logger.info(
            "GDS scan dispatched=%s sample=%s skip_inflight=%s elapsed=%.1fs",
            dispatched,
            sample,
            skip_inflight,
            time.time() - started,
        )
        return GdsTopologyScanReport(dispatched, sample, skip_inflight)


class ComputeGdsTopologyUseCase:
    def __init__(
        self,
        *,
        coordination: UserCoordinationProvider,
        graphs: GdsGraphProvider,
        outbox: EnqueueOutboxEventsUseCase,
        display: MemoryValueEventWriter,
    ) -> None:
        self._coordination = coordination
        self._graphs = graphs
        self._outbox = outbox
        self._display = display

    def execute(
        self, end_user_id: str, inflight_token: str | None, task_id: str | None
    ) -> GdsTopologyResult:
        if not end_user_id:
            raise ValueError("end_user_id is required")
        started = time.time()
        coordination = self._coordination.connect()
        if coordination is None:
            return GdsTopologyResult({"status": "skipped_no_redis", "end_user_id": end_user_id})
        if not inflight_token:
            return GdsTopologyResult({"status": "skipped_no_token", "end_user_id": end_user_id})
        if coordination.current_token(end_user_id) != inflight_token:
            return GdsTopologyResult(
                {"status": "skipped_stale_inflight", "end_user_id": end_user_id}
            )

        try:
            lock = coordination.write_lock(end_user_id)
            if not lock.acquire():
                result: dict[str, Any] = {"status": "lock_timeout"}
            else:
                try:
                    result = self._compute(end_user_id)
                finally:
                    lock.release()
            result["end_user_id"] = end_user_id
            result["elapsed_time"] = time.time() - started
            result["task_id"] = task_id
            if (
                result.get("status") == "success"
                and int(result.get("node_properties_written") or 0) > 0
            ):
                try:
                    self._display.save(end_user_id, result, task_id)
                except Exception:
                    logger.warning(
                        "GDS value display write failed user=%s", end_user_id, exc_info=True
                    )
            return GdsTopologyResult(result)
        except Exception:
            logger.exception("GDS compute failed user=%s", end_user_id)
            raise
        finally:
            try:
                coordination.release(end_user_id, inflight_token)
            except Exception:
                logger.warning("GDS inflight release failed user=%s", end_user_id, exc_info=True)

    def _compute(self, end_user_id: str) -> dict[str, Any]:
        with self._graphs.open() as graph:
            try:
                projection_rows = graph.project(end_user_id)
                affected_rows = (
                    projection_rows[0].get("affectedNodes", []) if projection_rows else []
                )
                affected_nodes: list[tuple[str, str]] = []
                for row in affected_rows:
                    label = row["label"]
                    if label not in _LABELS:
                        raise ValueError(f"Unknown GDS node label: {label}")
                    affected_nodes.append((label, str(row["node_id"])))
                try:
                    score_rows = graph.write_scores(end_user_id)
                except Exception as exc:
                    logger.warning("GDS eigenvector.write failed user=%s: %s", end_user_id, exc)
                    return {"status": "skipped", "reason": "eigenvector_failed", "error": str(exc)}
                summary = score_rows[0] if score_rows else {}
                if len(set(affected_nodes)) != len(affected_nodes):
                    raise RuntimeError("GDS projection returned duplicate node identities")
                written = int(summary.get("nodePropertiesWritten", 0) or 0)
                if written != len(affected_nodes):
                    raise RuntimeError(
                        "GDS write count does not match projected nodes: "
                        f"written={written} affected={len(affected_nodes)}"
                    )
            finally:
                try:
                    graph.clear(end_user_id)
                except Exception as exc:
                    logger.warning("GDS graph.drop failed user=%s: %s", end_user_id, exc)

        # The API validates event inputs before entering the enqueue boundary.
        # A malformed business ID is not a PostgreSQL enqueue failure.
        events = [
            OutboxEventDraft(
                id=uuid4(), label=label, node_id=_OutboxNodeId(node_id=node_id).node_id
            )
            for label, node_id in affected_nodes
        ]
        try:
            event_ids = self._outbox.execute(events)
        except Exception as exc:
            # Same safe_error contract as the API: no SQL, parameters or exception body.
            # Valid drafts can fail the shared writer's validation only on an
            # event-ID conflict, called OutboxConflictError by the API.
            reason = (
                "OutboxConflictError" if isinstance(exc, OutboxWriteError) else type(exc).__name__
            )
            status = getattr(exc, "status_code", None)
            if isinstance(status, int):
                reason += f" (HTTP {status})"
            raise OutboxEnqueueError([event.id for event in events], reason[:4096]) from None
        counts: dict[str, int] = {}
        for label, _ in affected_nodes:
            counts[label] = counts.get(label, 0) + 1
        return {
            "status": "success",
            "node_properties_written": summary.get("nodePropertiesWritten", 0),
            "did_converge": summary.get("didConverge"),
            "ran_iterations": summary.get("ranIterations"),
            "outbox_events": len(event_ids),
            "affected_counts_by_label": counts,
        }
