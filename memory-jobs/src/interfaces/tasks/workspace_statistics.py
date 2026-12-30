"""Celery continuation for the snapshot's single delayed retry."""

from dataclasses import asdict

from src.application.jobs.workspace_statistics import RefreshWorkspaceSnapshot
from src.application.workspace_statistics import SnapshotAttempt
from src.interfaces.tasks.base import JobTask


def run_snapshot(task: JobTask, handler: RefreshWorkspaceSnapshot, payload: dict) -> dict:
    attempt = SnapshotAttempt(**payload)
    scheduled = False
    try:
        return handler.execute(attempt)
    except Exception as exc:
        if task.request.retries >= task.max_retries:
            raise
        # Celery retains the task ID. Clear positional args for positional producers;
        # the continuation includes the version observed by the failed attempt.
        retry = task.retry(exc=exc, args=(), kwargs=asdict(attempt), countdown=60, throw=False)
        scheduled = True
        raise retry from exc
    finally:
        if not scheduled:
            handler.finish(attempt)
