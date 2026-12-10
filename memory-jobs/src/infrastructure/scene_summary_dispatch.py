"""Dispatch scene summary work to the shared memory-jobs contract."""

from __future__ import annotations

import logging
from typing import Any

from task_bridge.mem_router import QueueName, TaskName

logger = logging.getLogger(__name__)


SCENE_SUMMARY_TASK = TaskName.SCENE_SUMMARY_GENERATE.value
SCENE_SUMMARY_QUEUE = QueueName.MEMORY_JOBS.value


class SceneSummaryDispatchError(RuntimeError):
    pass


class CelerySceneSummaryDispatcher:
    """Enqueue scene-summary work without importing task modules."""

    def __init__(self, app: Any | None = None) -> None:
        self._app = app

    def dispatch(
        self,
        *,
        end_user_id: str,
        config_id: str,
        scene_start_message_id: str,
        close_before_message_id: str,
        close_reason: str = "SHIFTED",
    ) -> str:
        try:
            from celery import current_app

            app = self._app if self._app is not None else current_app
            result = app.send_task(
                SCENE_SUMMARY_TASK,
                kwargs={
                    "end_user_id": end_user_id,
                    "config_id": config_id,
                    "scene_start_message_id": scene_start_message_id,
                    "close_before_message_id": close_before_message_id,
                    "close_reason": close_reason,
                },
                queue=SCENE_SUMMARY_QUEUE,
                # Preserve the original priority instead of inheriting NORMAL=5.
                priority=0,
            )
        except Exception as exc:
            raise SceneSummaryDispatchError(str(exc)) from exc
        task_id = getattr(result, "id", None)
        if not task_id:
            # Without an id the task was not accepted; the caller must release
            # the summary claim so the API scanner can retry.
            raise SceneSummaryDispatchError(
                f"the broker returned no task id for {SCENE_SUMMARY_TASK!r}"
            )
        task_id = str(task_id)
        logger.info(
            "scene summary dispatched scene_start=%s close_before=%s task_id=%s",
            scene_start_message_id,
            close_before_message_id,
            task_id,
        )
        return task_id


__all__ = [
    "SCENE_SUMMARY_QUEUE",
    "SCENE_SUMMARY_TASK",
    "CelerySceneSummaryDispatcher",
    "SceneSummaryDispatchError",
]
