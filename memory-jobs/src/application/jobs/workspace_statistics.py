"""Handlers for the scheduled workspace statistics tasks."""

from src.application.ports.jobs import JobSpec, ResourceClass
from src.application.workspace_statistics import SnapshotAttempt, WorkspaceStatistics


class ScanWorkspaceStatistics:
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=False)

    def __init__(self, statistics: WorkspaceStatistics):
        self.statistics = statistics

    @staticmethod
    def bind_payload() -> dict:
        return {}

    def handle(self, payload, *, attempt_token):
        return self.statistics.scan()


class RefreshWorkspaceSnapshot:
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=False)

    def __init__(self, statistics: WorkspaceStatistics):
        self.statistics = statistics

    @staticmethod
    def bind_payload(
        workspace_id: str,
        inflight_token: str,
        baseline_version: int | str | None = None,
        baseline_captured: bool = False,
    ) -> dict:
        return dict(
            workspace_id=workspace_id,
            inflight_token=inflight_token,
            baseline_version=baseline_version,
            baseline_captured=baseline_captured,
        )

    def execute(self, attempt: SnapshotAttempt) -> dict:
        return self.statistics.snapshot(attempt)

    def finish(self, attempt: SnapshotAttempt) -> None:
        self.statistics.release(attempt.workspace_id, attempt.inflight_token)

    def handle(self, payload, *, attempt_token):
        attempt = SnapshotAttempt(**payload)
        try:
            return self.execute(attempt)
        finally:
            self.finish(attempt)
