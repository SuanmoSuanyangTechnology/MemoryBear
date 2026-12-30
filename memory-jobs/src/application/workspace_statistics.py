"""Periodic dispatch and refresh of a workspace's shared statistics history."""

import logging
import time
from collections import defaultdict
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Event, Thread
from uuid import UUID, uuid4

from src.application.ports.workspace_statistics import (
    WorkspaceGraphReader,
    WorkspaceReservation,
    WorkspaceSceneNameLookup,
    WorkspaceSnapshotStore,
    WorkspaceStatisticsReader,
)
from src.domain.workspace_statistics import MEMORY_TYPE_ORDER, count_profile_cards

logger = logging.getLogger(__name__)


@dataclass
class SnapshotAttempt:
    workspace_id: str
    inflight_token: str
    baseline_version: int | str | None = None
    baseline_captured: bool = False


@dataclass(frozen=True)
class SnapshotDispatchReport:
    dispatched: int
    skipped_inflight: int
    failed: int


def snapshot_version(history: list[dict]) -> int | str | None:
    if not history:
        return None
    value = history[0].get("generated_at")
    if type(value) is int or (isinstance(value, str) and value):
        return value
    raise ValueError("Workspace statistics snapshot has invalid generated_at")


class WorkspaceStatistics:
    def __init__(
        self,
        reader: WorkspaceStatisticsReader,
        graph: WorkspaceGraphReader,
        reservation: WorkspaceReservation,
        store: WorkspaceSnapshotStore,
        publish: Callable[[str, str], None],
        scene_names: WorkspaceSceneNameLookup,
    ) -> None:
        self.scene_names = scene_names
        self.reader = reader
        self.graph = graph
        self.reservation = reservation
        self.store = store
        self.publish = publish

    def release(self, workspace_id: str, token: str) -> None:
        try:
            self.reservation.release(workspace_id, token)
        except Exception:
            logger.exception(
                "Workspace statistics reservation release failed workspace=%s", workspace_id
            )

    def scan(self) -> SnapshotDispatchReport:
        dispatched = skipped = failed = 0
        after = None
        while batch := self.reader.workspaces(after):
            for workspace in batch:
                uid, token = str(workspace), uuid4().hex
                try:
                    acquired = self.reservation.reserve(uid, token)
                except Exception:
                    logger.exception("Snapshot reservation failed workspace=%s", uid)
                    failed += 1
                    continue
                if not acquired:
                    skipped += 1
                    continue
                try:
                    self.publish(uid, token)
                except Exception:
                    logger.exception("Snapshot publish failed workspace=%s", uid)
                    self.release(uid, token)
                    failed += 1
                else:
                    dispatched += 1
            if len(batch) < 500:
                break
            after = batch[-1]
        report = SnapshotDispatchReport(dispatched, skipped, failed)
        logger.info("Workspace statistics scan completed %s", report)
        if failed:
            raise RuntimeError(f"Failed to dispatch {failed} workspace statistics tasks")
        return report

    def snapshot(self, attempt: SnapshotAttempt) -> dict:
        if not self.reservation.is_owner(attempt.workspace_id, attempt.inflight_token):
            return {"status": "SKIPPED_STALE_INFLIGHT", "workspace_id": attempt.workspace_id}
        workspace = UUID(attempt.workspace_id)
        if not attempt.baseline_captured:
            attempt.baseline_version = snapshot_version(self.store.history(workspace))
            attempt.baseline_captured = True
        row, generated = self._refresh(workspace, attempt.baseline_version)
        return {
            "status": "SUCCESS" if generated else "SKIPPED_COALESCED",
            "workspace_id": attempt.workspace_id,
            "total_count": row["total_count"],
            "total_users": row["total_users"],
            "generated_at": row["generated_at"],
        }

    def _refresh(self, workspace: UUID, baseline: int | str | None) -> tuple[dict, bool]:
        history = self.store.history(workspace)
        if len(history) == 2:
            # The API validates the latest timestamp even on a forced refresh.
            value = history[0].get("generated_at")
            if isinstance(value, str):
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                datetime.fromtimestamp(value / 1000 if value > 1e10 else value, UTC)
        token = uuid4().hex
        deadline = time.monotonic() + 30
        while True:
            if history and snapshot_version(history) != baseline:
                return history[0], False
            if self.store.acquire(workspace, token):
                try:
                    with self._renew_lease(workspace, token) as check:
                        history = self.store.history(workspace)
                        check()
                        if history and snapshot_version(history) != baseline:
                            return history[0], False
                        counts = self.calculate(workspace, check)
                        check()
                        self.store.write(workspace, token, counts)
                        return self.store.history(workspace)[0], True
                finally:
                    try:
                        self.store.release(workspace, token)
                    except Exception:
                        logger.exception(
                            "Snapshot refresh lock release failed workspace=%s", workspace
                        )
            time.sleep(max(0, min(0.5, deadline - time.monotonic())))
            history = self.store.history(workspace)
            if time.monotonic() >= deadline:
                if history and snapshot_version(history) != baseline:
                    return history[0], False
                final = self.store.history(workspace)
                if final and snapshot_version(final) != baseline:
                    return final[0], False
                raise TimeoutError(
                    f"Workspace statistics refresh timed out: workspace_id={workspace}"
                )

    @contextmanager
    def _renew_lease(self, workspace: UUID, token: str):
        stopped, lost = Event(), Event()

        def renew() -> None:
            try:
                while not stopped.wait(30):
                    if not self.store.renew(workspace, token):
                        lost.set()
                        return
            except Exception:
                lost.set()
                logger.exception("Snapshot lease renewal failed workspace=%s", workspace)

        def check() -> None:
            if lost.is_set():
                raise RuntimeError(
                    f"Workspace statistics refresh lock lost: workspace_id={workspace}"
                )

        thread = Thread(target=renew, name="workspace-statistics-lease", daemon=True)
        thread.start()
        try:
            yield check
        finally:
            stopped.set()
            thread.join()

    def calculate(self, workspace: UUID, check: Callable[[], None]) -> dict:
        totals = dict.fromkeys(MEMORY_TYPE_ORDER, 0)
        user_count = 0
        now = datetime.now(UTC)
        after = None
        while batch := self.reader.users(workspace, after):
            check()
            page = self.reader.read_page(batch)
            totals["EXPLICIT_MEMORY"] += self._profile_count(page.profiles)
            for key, count in page.counts.items():
                totals[key] += count
            check()
            for key, count in self.graph.counts([str(uid) for uid in batch], now).items():
                totals[key] += count
            user_count += len(batch)
            if len(batch) < 1000:
                break
            after = batch[-1]
        total = sum(totals.values())
        return {
            "statistics": [
                {
                    "type": key,
                    "count": count,
                    "percentage": round(count / total * 100, 2) if total else 0.0,
                }
                for key, count in totals.items()
            ],
            "total_count": total,
            "total_users": user_count,
        }

    def _profile_count(self, cards: list[tuple[object, UUID]]) -> int:
        scene_ids: dict[UUID, set[UUID]] = defaultdict(set)
        for metadata, tenant in cards:
            domains = metadata.get("domain_specific_info") if isinstance(metadata, dict) else None
            if isinstance(domains, dict):
                for key in domains:
                    try:
                        scene_ids[tenant].add(UUID(key))
                    except (TypeError, ValueError, AttributeError):
                        continue
        names: dict[UUID, dict[str, str]] = defaultdict(dict)
        for tenant, ids in scene_ids.items():
            for key, name in self.scene_names.own_scene_names(sorted(ids), tenant).items():
                if not name.strip():
                    continue
                try:
                    UUID(name)
                except ValueError:
                    names[tenant][key] = name
        return sum(count_profile_cards(metadata, names[tenant]) for metadata, tenant in cards)
