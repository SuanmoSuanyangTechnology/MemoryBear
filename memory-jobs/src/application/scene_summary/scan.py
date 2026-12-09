"""Bounded idle scan, atomic claims and per-scene summary dispatch."""

import logging

from src.application.ports.scene_summary import SceneSummaryMessages, SceneSummaryScanStateProvider
from src.application.ports.shared.publishing import Priority, UnitPublisher
from src.application.scene_summary.dto import SceneSummaryScanReport

logger = logging.getLogger(__name__)


class ScanSceneSummaryIdleUseCase:
    def __init__(
        self,
        *,
        messages: SceneSummaryMessages,
        state: SceneSummaryScanStateProvider,
        publisher: UnitPublisher,
    ):
        self._messages = messages
        self._state = state
        self._publisher = publisher

    def execute(self, *, limit: int = 100, batch_size: int = 200, scan_budget: int = 2000):
        state = self._state.open()
        try:
            if not state.acquire():
                return SceneSummaryScanReport(
                    dict(
                        scanned=0,
                        candidates=0,
                        claimed=0,
                        dispatched=0,
                        dispatch_failed=0,
                        exhausted=False,
                        skipped_due_to_lock=True,
                    )
                )
            created_at, cursor_id = state.cursor()
            result = self._messages.scan_and_claim(
                limit=limit,
                batch_size=batch_size,
                scan_budget=scan_budget,
                after_created_at=created_at,
                after_id=cursor_id,
            )
            state.advance(result)
            dispatched = 0
            dispatch_failed = 0
            for candidate in result["claimed"]:
                try:
                    self._publisher.publish_scene_summary(
                        payload={**candidate, "close_reason": "IDLE_TIMEOUT"},
                        priority=Priority.BACKGROUND,
                    )
                    dispatched += 1
                except Exception:
                    dispatch_failed += 1
                    logger.exception(
                        "[SceneSummary] idle dispatch failed; releasing claim: scene=%s",
                        candidate["scene_start_message_id"],
                    )
                    self._messages.release_claim(
                        scene_start_message_id=candidate["scene_start_message_id"],
                        end_user_id=candidate["end_user_id"],
                    )
            report = dict(
                scanned=result["scanned"],
                candidates=len(result["candidates"]),
                claimed=len(result["claimed"]),
                dispatched=dispatched,
                dispatch_failed=dispatch_failed,
                exhausted=result["exhausted"],
                skipped_due_to_lock=False,
            )
            logger.info("[SceneSummary] idle scanner completed: %s", report)
            return SceneSummaryScanReport(report)
        finally:
            state.release()
