"""Dispatch the API's scene-summary task from memory-jobs.

The summary pipeline itself stays an API-owned subsystem (it needs the scene
community/LLM stack). What moves here is the *trigger*: exactly like the API's
fast-write task, memory-jobs claims the SHIFTED scene start and enqueues
``app.core.memory.generate_scene_summary`` on the API's heavy queue. If the
enqueue fails the claim is released so the API scanner can retry.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

SCENE_SUMMARY_TASK = "app.core.memory.generate_scene_summary"
SCENE_SUMMARY_QUEUE = "memory_heavy_tasks"


class SceneSummaryDispatchError(RuntimeError):
    pass


class CelerySceneSummaryDispatcher:
    """Enqueue the API scene-summary task without importing API code."""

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
                # The API supplied no priority (Celery's default is 0). Do not
                # inherit memory-jobs' raised NORMAL=5 on a foreign queue.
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
