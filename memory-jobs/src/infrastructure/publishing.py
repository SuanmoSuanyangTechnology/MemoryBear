"""Celery adapter for the unit-publisher port.

The adapter sends by task name through ``current_app`` — the app the worker was
started with — so infrastructure never imports the interface layer's task
modules (nor their registration side effects). Routing, priority and countdown
reach Celery exactly as they would through ``apply_async``.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from celery import current_app
from task_bridge.mem_router import TaskName, TaskPriority

from src.application.ports.shared.publishing import Priority, UnitPublisher
from src.infrastructure.stagger import stagger_delay

logger = logging.getLogger(__name__)

#: The application's semantic levels mapped onto the shared broker contract.
_TRANSPORT_PRIORITY = {
    Priority.INTERACTIVE: int(TaskPriority.INTERACTIVE),
    Priority.NORMAL: int(TaskPriority.NORMAL),
    Priority.BACKGROUND: int(TaskPriority.BACKGROUND),
}


class TaskSender(Protocol):
    """The slice of the Celery app this adapter uses."""

    def send_task(self, name: str, **options: Any) -> Any: ...


class CeleryUnitPublisher(UnitPublisher):
    def __init__(self, app: TaskSender | None = None) -> None:
        self._app = app

    def _sender(self) -> TaskSender:
        # ``current_app`` is a proxy, not a snapshot: resolve it at send time so
        # the publisher binds to the app the process configured, no matter when
        # the container happened to be built.
        return self._app if self._app is not None else current_app

    def publish_automatic_forgetting(self, *, end_user_id: str, inflight_token: str) -> None:
        self._sender().send_task(
            TaskName.FORGETTING_RUN_FOR_USER.value,
            kwargs={"end_user_id": end_user_id, "inflight_token": inflight_token},
            priority=int(TaskPriority.BACKGROUND),
        )

    def publish_gds_topology(self, *, end_user_id: str, inflight_token: str) -> None:
        self._sender().send_task(
            TaskName.GDS_TOPOLOGY_COMPUTE.value,
            kwargs={"end_user_id": end_user_id, "inflight_token": inflight_token},
            # The API supplied no priority (Celery's default is 0). Do not
            # inherit memory-jobs' raised NORMAL=5 or its staggered dispatch.
            priority=0,
        )

    def publish_workspace_snapshot(self, workspace_id: str, inflight_token: str) -> None:
        self._sender().send_task(
            TaskName.WORKSPACE_STATISTICS_SNAPSHOT.value,
            kwargs={"workspace_id": workspace_id, "inflight_token": inflight_token},
            priority=int(TaskPriority.BACKGROUND),
        )

    def publish_ai_personality(
        self, *, end_user_id: str, workspace_id: str, expected_source_version: str, lock_token: str
    ) -> None:
        self._sender().send_task(
            TaskName.AI_PERSONALITY_EXTRACT.value,
            kwargs={
                "end_user_id": end_user_id,
                "workspace_id": workspace_id,
                "expected_source_version": expected_source_version,
                "lock_token": lock_token,
            },
            priority=int(TaskPriority.BACKGROUND),
        )

    def publish_user_tags(
        self, *, end_user_id: str, workspace_id: str, inflight_token: str, dispatch_index: int
    ) -> None:
        self._sender().send_task(
            TaskName.USER_TAGS_REFRESH.value,
            kwargs={
                "end_user_id": end_user_id,
                "workspace_id": workspace_id,
                "inflight_token": inflight_token,
            },
            countdown=stagger_delay(dispatch_index),
            priority=int(TaskPriority.BACKGROUND),
        )

    def publish_expired_end_user_delete(
        self, *, end_user_id: str, inflight_token: str
    ) -> None:
        self._sender().send_task(
            TaskName.EXPIRED_END_USER_DELETE.value,
            kwargs={"end_user_id": end_user_id, "inflight_token": inflight_token},
            priority=int(TaskPriority.BACKGROUND),
        )

    def publish_draft_data_clean(self, *, end_user_id: str) -> None:
        self._sender().send_task(
            TaskName.DRAFT_DATA_CLEAN.value,
            kwargs={"end_user_id": end_user_id},
            priority=int(TaskPriority.BACKGROUND),
        )

    def publish_profile_cache(
        self,
        *,
        end_user_id: str,
        workspace_id: str,
        language: str,
        refresh_insight: bool,
        refresh_summary: bool,
        priority: Priority,
        dispatch_index: int,
    ) -> None:
        self._sender().send_task(
            TaskName.PROFILE_CACHE_GENERATE.value,
            kwargs={
                "end_user_id": end_user_id,
                "workspace_id": workspace_id,
                "language": language,
                "refresh_insight": refresh_insight,
                "refresh_summary": refresh_summary,
            },
            countdown=stagger_delay(dispatch_index),
            priority=_TRANSPORT_PRIORITY[priority],
        )

    def publish_emotion_stats(self, *, end_user_id: str, inflight_token: str) -> None:
        self._sender().send_task(
            TaskName.EMOTION_STATS_SYNC_FOR_USER.value,
            kwargs={"end_user_id": end_user_id, "inflight_token": inflight_token},
            priority=int(TaskPriority.BACKGROUND),
        )

    def publish_implicit_emotions(
        self,
        *,
        end_user_id: str,
        workspace_id: str | None,
        inflight_token: str,
        mode: str,
    ) -> None:
        self._sender().send_task(
            TaskName.IMPLICIT_EMOTIONS_REFRESH.value,
            kwargs={
                "end_user_id": end_user_id,
                "workspace_id": workspace_id,
                "inflight_token": inflight_token,
                "mode": mode,
            },
            priority=int(TaskPriority.BACKGROUND),
        )

    def publish_interest_distribution(
        self,
        *,
        end_user_id: str,
        workspace_id: str,
        language: str,
        limit: int,
        write_cache: bool,
        priority: Priority,
        dispatch_index: int,
    ) -> None:
        self._sender().send_task(
            TaskName.INTEREST_DISTRIBUTION_GENERATE.value,
            kwargs={
                "end_user_id": end_user_id,
                "workspace_id": workspace_id,
                "language": language,
                "limit": limit,
                "write_cache": write_cache,
            },
            countdown=stagger_delay(dispatch_index),
            priority=_TRANSPORT_PRIORITY[priority],
        )

    def publish_metadata_migration(
        self,
        *,
        end_user_id: str,
        workspace_id: str,
        language: str,
        priority: str,
        dispatch_index: int,
    ) -> None:
        self._sender().send_task(
            TaskName.METADATA_MIGRATION_DO.value,
            kwargs={"end_user_id": end_user_id, "workspace_id": workspace_id, "language": language},
            countdown=stagger_delay(dispatch_index),
            priority=_TRANSPORT_PRIORITY[Priority.BACKGROUND],
        )

    def publish_scene_community(
        self,
        *,
        end_user_id: str,
        trigger: str,
        priority: Priority,
    ) -> str:
        task = self._sender().send_task(
            TaskName.SCENE_COMMUNITY_INCREMENTAL.value,
            kwargs={"end_user_id": end_user_id, "trigger": trigger},
            priority=_TRANSPORT_PRIORITY[priority],
            retry=True,
        )
        return str(task.id)

    def publish_scene_summary(self, *, payload: dict[str, object], priority: Priority) -> str:
        task = self._sender().send_task(
            TaskName.SCENE_SUMMARY_GENERATE.value,
            kwargs=payload,
            priority=_TRANSPORT_PRIORITY[priority],
            retry=True,
        )
        if not getattr(task, "id", None):
            raise RuntimeError("the broker returned no task id for scene summary")
        return str(task.id)

    def publish_reembed_job(self, *, job_id: str) -> str | None:
        """Enqueue the re-embed driver; ``None`` when the broker rejected it."""

        try:
            task = self._sender().send_task(
                TaskName.REEMBED_RUN_JOB.value,
                kwargs={"job_id": job_id},
                priority=int(TaskPriority.NORMAL),
                retry=True,
            )
        except (AttributeError, TypeError):
            # Wrong executor/wiring is a bug, not a broker outage.
            raise
        except Exception as exc:  # noqa: BLE001 - reconciler owns the retry
            logger.error(
                "memory re-embed dispatch failed: job=%s error=%s",
                job_id,
                exc,
                exc_info=True,
            )
            return None
        task_id = getattr(task, "id", None)
        return str(task_id) if task_id else None

    def publish_reembed_end_user(
        self, *, job_id: str, end_user_id: str
    ) -> str | None:
        """Enqueue one end_user unit; ``None`` when the broker rejected it."""

        try:
            task = self._sender().send_task(
                TaskName.REEMBED_END_USER.value,
                kwargs={"job_id": job_id, "end_user_id": end_user_id},
                priority=int(TaskPriority.NORMAL),
                retry=True,
            )
        except (AttributeError, TypeError):
            raise
        except Exception as exc:  # noqa: BLE001 - reconciler owns the retry
            logger.error(
                "memory re-embed end_user dispatch failed: job=%s end_user=%s error=%s",
                job_id,
                end_user_id,
                exc,
                exc_info=True,
            )
            return None
        task_id = getattr(task, "id", None)
        return str(task_id) if task_id else None
