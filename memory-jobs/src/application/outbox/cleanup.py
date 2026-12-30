"""Delete storage-outbox rows past their retention window, in bounded batches.

The API's ``cleanup_outbox_events`` task deletes at most ``batch_size`` processed
rows and ``batch_size`` failed rows per call, then repeats while either window is
still full. The loop is capped at the use case's ``max_iterations`` (the module
default is :data:`MAX_CLEANUP_ITERATIONS`, deployments set
``OUTBOX_CLEANUP_MAX_ITERATIONS``) and, independently, at
:data:`MAX_CLEANUP_SECONDS` of wall-clock time, so one run has a bounded duration
on a large backlog; the next run simply continues from the oldest rows, because
deletion is idempotent and each call commits its own short transaction.

Processed and failed rows use separate windows (``retention_days`` and
``failed_retention_days``): a failure is the only trace of a projection that never
landed, so operators keep it longer.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from src.application.ports.outbox.outbox import CleanupReport, OutboxStore

logger = logging.getLogger(__name__)

#: Default cap of ``store.cleanup`` round-trips per run. Deployments raise or
#: lower it through ``OUTBOX_CLEANUP_MAX_ITERATIONS``: a backlog drains faster
#: with a larger cap, at the cost of a longer single task.
MAX_CLEANUP_ITERATIONS = 500

#: Wall-clock budget of one run. The task registration derives its time limits
#: from this value (``soft = budget + margin``, ``hard = soft + margin``), so the
#: budget and the limits cannot drift apart. 1140 s gives a backfill run roughly
#: twice the window of the BULK class default (600/540) while staying well under
#: the global ``JOBS_TASK_TIME_LIMIT`` the broker's visibility timeout is derived
#: from.
MAX_CLEANUP_SECONDS = 1140.0

#: Headroom between the budget and the task's soft limit, and between the soft
#: and hard limits. Thread-pool workers cannot interrupt a running thread on the
#: soft limit, so the budget must leave room for the in-flight round-trip to
#: finish and the task to return its counters instead of being killed.
CLEANUP_TIME_MARGIN_SECONDS = 60



class CleanupOutboxUseCase:
    """Drain both retention windows, one bounded transaction per call."""

    def __init__(
        self,
        store: OutboxStore,
        *,
        batch_size: int,
        max_iterations: int = MAX_CLEANUP_ITERATIONS,
        time_budget_seconds: float | None = MAX_CLEANUP_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not 1 <= batch_size <= 1000:
            raise ValueError("batch_size must be between 1 and 1000")
        if not 1 <= max_iterations <= 10000:
            raise ValueError("max_iterations must be between 1 and 10000")
        if time_budget_seconds is not None and time_budget_seconds <= 0:
            raise ValueError("time_budget_seconds must be positive or None")
        self._store = store
        self._batch_size = batch_size
        self._max_iterations = max_iterations
        self._time_budget_seconds = time_budget_seconds
        self._clock = clock

    def execute(self) -> CleanupReport:
        processed = 0
        failed = 0
        started = self._clock()
        calls = 0
        #: Duration of the slowest round-trip so far. A round-trip cannot be
        #: interrupted once started, so the budget must reserve room for one
        #: more of that size instead of only checking the elapsed time.
        slowest = 0.0
        # Bounded task duration: each call commits its own short transaction.
        for _ in range(self._max_iterations):
            if (
                self._time_budget_seconds is not None
                and self._clock() - started + slowest >= self._time_budget_seconds
            ):
                logger.warning(
                    "outbox cleanup stopped on its time budget processed=%s "
                    "failed=%s calls=%s time_budget_seconds=%s slowest_round_trip=%s",
                    processed,
                    failed,
                    calls,
                    self._time_budget_seconds,
                    round(slowest, 3),
                    extra={"event": "outbox_cleanup_budget_exhausted"},
                )
                break
            round_trip_started = self._clock()
            counts = self._store.cleanup(self._batch_size)
            slowest = max(slowest, self._clock() - round_trip_started)
            calls += 1
            processed_batch = int(counts.get("processed", 0))
            failed_batch = int(counts.get("failed", 0))
            processed += processed_batch
            failed += failed_batch
            if processed_batch < self._batch_size and failed_batch < self._batch_size:
                break

        report = CleanupReport(processed=processed, failed=failed)
        logger.info(
            "outbox cleanup completed processed=%s failed=%s batch_size=%s",
            report.processed,
            report.failed,
            self._batch_size,
            extra={"event": "outbox_cleanup_completed"},
        )
        return report


__all__ = [
    "CLEANUP_TIME_MARGIN_SECONDS",
    "MAX_CLEANUP_ITERATIONS",
    "MAX_CLEANUP_SECONDS",
    "CleanupOutboxUseCase",
]