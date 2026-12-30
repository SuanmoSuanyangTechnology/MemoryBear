"""Preserve the API's fixed retry interval and original failure on exhaustion."""

from src.application.emotion_stats import EmotionSyncFailed
from src.application.jobs.emotion_stats import SyncEmotionStatsForUserJob
from src.interfaces.tasks.base import JobTask
from src.interfaces.tasks.serialization import serialize


def run_emotion_sync(task: JobTask, handler: SyncEmotionStatsForUserJob, payload: dict) -> dict:
    try:
        result = handler.handle(payload, attempt_token=str(task.request.id or ""))
    except EmotionSyncFailed as exc:
        raise task.retry(exc=exc.__cause__, countdown=60) from exc
    return {**serialize(result), "task_id": task.request.id}
