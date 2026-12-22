"""Handlers for the re-embed job tasks (ported from the API workers)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from src.application.jobs.payload import required_text
from src.application.ports.jobs import JobHandler, JobSpec, ResourceClass
from src.application.ports.reembed import ReembedTaskResult
from src.application.reembed.service import ReembedService


#: The API task built ``hostname:pid:uuid`` as the Redis claim owner; the
#: executor's attempt token (the Celery task id) is that owner here and must be
#: present, so a broken invocation fails loudly instead of minting a throwaway
#: owner that could make a retry look like a competing worker.
def _owner(attempt_token: str) -> str:
    if not attempt_token:
        raise ValueError("attempt_token is required")
    return attempt_token


class RunReembedJobJob(JobHandler):
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=True)

    def __init__(self, service: ReembedService) -> None:
        self._service = service

    @staticmethod
    def bind_payload(job_id: str) -> dict[str, Any]:
        return {"job_id": job_id}

    def handle(
        self, payload: Mapping[str, Any], *, attempt_token: str
    ) -> ReembedTaskResult:
        job_id = required_text(payload, "job_id")
        return self._service.run_job(job_id, _owner(attempt_token))


class ProcessReembedEndUserJob(JobHandler):
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=False)

    def __init__(self, service: ReembedService) -> None:
        self._service = service

    @staticmethod
    def bind_payload(job_id: str, end_user_id: str) -> dict[str, Any]:
        return {"job_id": job_id, "end_user_id": end_user_id}

    def handle(
        self, payload: Mapping[str, Any], *, attempt_token: str
    ) -> ReembedTaskResult:
        job_id = required_text(payload, "job_id")
        end_user_id = required_text(payload, "end_user_id")
        return self._service.process_end_user(
            job_id, end_user_id, _owner(attempt_token)
        )


class ScanReembedJobsJob(JobHandler):
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=False)

    def __init__(self, service: ReembedService) -> None:
        self._service = service

    @staticmethod
    def bind_payload() -> dict[str, Any]:
        return {}

    def handle(
        self, payload: Mapping[str, Any], *, attempt_token: str
    ) -> ReembedTaskResult:
        del payload, attempt_token
        return self._service.reconcile_active_jobs()


__all__ = [
    "ProcessReembedEndUserJob",
    "RunReembedJobJob",
    "ScanReembedJobsJob",
]
