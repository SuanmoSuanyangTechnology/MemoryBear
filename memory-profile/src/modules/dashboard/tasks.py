"""Publish the dashboard page's background work after the response."""

import logging
from dataclasses import dataclass

from sqlalchemy import select
from task_bridge.mem_router import QueueName, TaskName, TaskPriority

from src.middleware.auth import MemoryPrincipal
from src.models.references import Workspace
from src.runtime import ProfileRuntime

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DashboardTask:
    name: str
    queue: str
    payload_fields: tuple[str, ...]
    priority: int | None = None


# Keep the API address available until its queued initialization work drains.
_IMPLICIT_EMOTIONS = DashboardTask(
    "app.tasks.init_implicit_emotions_for_users", "memory_heavy_tasks", ("end_user_ids",)
)
_IMPLICIT_EMOTIONS_JOBS = DashboardTask(
    TaskName.IMPLICIT_EMOTIONS_INIT_FOR_USERS.value,
    QueueName.MEMORY_JOBS.value,
    ("workspace_id", "end_user_ids"),
    TaskPriority.NORMAL,
)
_INTEREST = DashboardTask(
    TaskName.INTEREST_DISTRIBUTION_INIT_FOR_USERS.value,
    QueueName.MEMORY_JOBS.value,
    ("workspace_id", "end_user_ids"),
    TaskPriority.NORMAL,
)
_COMMUNITY = DashboardTask(
    "app.tasks.init_community_clustering_for_users",
    "memory_heavy_tasks",
    ("end_user_ids", "workspace_id"),
)


async def publish_dashboard_tasks(
    runtime: ProfileRuntime, context: MemoryPrincipal, end_user_ids: list[str]
) -> None:
    async with runtime.postgres.session() as session:
        storage_type = await session.scalar(
            select(Workspace.storage_type).where(Workspace.id == context.workspace_id)
        )
    if storage_type not in (None, "neo4j"):
        return

    workspace_id = str(context.workspace_id)
    log_args = (context.trace_id, workspace_id, len(end_user_ids))
    page = {"workspace_id": workspace_id, "end_user_ids": end_user_ids}
    target = runtime.settings.dashboard_implicit_emotions_target
    implicit = {"api": (_IMPLICIT_EMOTIONS,), "paused": (), "jobs": (_IMPLICIT_EMOTIONS_JOBS,)}
    task_groups = (
        ("init_tasks", (*implicit[target], _INTEREST)),
        ("cluster_task", (_COMMUNITY,)),
    )
    for group, tasks in task_groups:
        try:
            redis = await runtime.dashboard_redis.client()
            if not await redis.set(
                f"dashboard:{group}:throttle:{workspace_id}", "1", nx=True, ex=60
            ):
                continue
        except Exception:
            logger.exception(
                "Dashboard throttle failed trace=%s workspace=%s hosts=%s group=%s",
                *log_args,
                group,
            )
            continue

        for task in tasks:
            payload = {field: page[field] for field in task.payload_fields}
            try:
                if task.queue == QueueName.MEMORY_JOBS.value:
                    task_id = await runtime.task_bridge.submit(
                        task.name, kwargs=payload, queue=task.queue, priority=task.priority
                    )
                else:
                    task_id = await runtime.api_tasks.submit(
                        task.name, kwargs=payload, queue=task.queue
                    )
            except Exception:
                logger.exception(
                    "Dashboard publish failed trace=%s workspace=%s hosts=%s task=%s",
                    *log_args,
                    task.name,
                )
            else:
                logger.info(
                    "Dashboard published trace=%s workspace=%s hosts=%s task=%s task_id=%s",
                    *log_args,
                    task.name,
                    task_id,
                )
