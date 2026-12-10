"""Run scheduled refreshes and initialize a Dashboard page in one task."""

import logging
from collections import Counter
from collections.abc import Iterator
from datetime import datetime
from time import monotonic
from uuid import UUID, uuid4

from src.application.emotion.generate import GenerateEmotionSuggestionsUseCase
from src.application.implicit_emotions.generate import GenerateImplicitProfile
from src.application.ports.implicit_emotions import (
    ImplicitEmotionsRepository,
    MemoryWriteWatermarks,
)
from src.application.ports.shared.publishing import UnitPublisher
from src.application.ports.shared.reservation import Reservation
from src.application.ports.shared.uow import UnitOfWork
from src.application.shared.background import (
    BackgroundDispatchReport,
    BackgroundWorkResult,
    dispatch_users,
    release_reservation,
)
from src.domain.shared.clock import as_utc_aware, utc_now_naive

logger = logging.getLogger(__name__)
_PAGE_SIZE = 200
_REFRESH_BUDGET_SECONDS = 540
_INITIALIZE_BUDGET_SECONDS = 3300


class ImplicitEmotionsUseCases:
    def __init__(
        self,
        repository: ImplicitEmotionsRepository,
        watermarks: MemoryWriteWatermarks,
        reservation: Reservation,
        publisher: UnitPublisher,
        uow: UnitOfWork,
        profiles: GenerateImplicitProfile,
        emotions: GenerateEmotionSuggestionsUseCase,
    ) -> None:
        self._repository = repository
        self._watermarks = watermarks
        self._reservation = reservation
        self._publisher = publisher
        self._uow = uow
        self._profiles = profiles
        self._emotions = emotions

    def scan(self) -> BackgroundDispatchReport:
        today = utc_now_naive().replace(hour=0, minute=0, second=0, microsecond=0)
        return dispatch_users(self._candidates(today), self._reservation, self._publish_refresh)

    def _candidates(self, today: datetime) -> Iterator[tuple[str, None]]:
        seen: set[str] = set()
        try:
            yield from self._stored_candidates(seen)
        except Exception:
            logger.exception("Implicit profile stored-user scan failed; continuing with new users")

        after_user_id = None
        while True:
            try:
                users = self._repository.new_page(after_user_id, _PAGE_SIZE, today)
            except Exception:
                logger.exception("Implicit profile new-user scan failed")
                return
            if not users:
                return
            for user in users:
                user_id = str(user)
                if user_id not in seen:
                    yield user_id, None
            after_user_id = users[-1]

    def _stored_candidates(self, seen: set[str]) -> Iterator[tuple[str, None]]:
        after_id = None
        while batch := self._repository.stored_page(after_id, _PAGE_SIZE):
            watermarks = self._watermarks.last_done([user_id for user_id, _ in batch])
            for index, (user_id, refreshed_at) in enumerate(batch):
                if user_id in seen:
                    continue
                if watermarks is None or _newer_watermark(watermarks[index], refreshed_at):
                    seen.add(user_id)
                    yield user_id, None
            after_id = batch[-1][0]

    def _publish_refresh(
        self, user_id: str, workspace_id: str | None, token: str, _dispatch_index: int
    ) -> None:
        self._publisher.publish_implicit_emotions(
            end_user_id=user_id, workspace_id=workspace_id, inflight_token=token, mode="refresh"
        )

    def initialize(self, workspace_id: UUID, user_ids: list[UUID]) -> BackgroundWorkResult:
        deadline = monotonic() + _INITIALIZE_BUDGET_SECONDS
        counts: Counter[str] = Counter()
        for user_id in dict.fromkeys(user_ids):
            if monotonic() >= deadline:
                raise TimeoutError("Dashboard implicit-emotions initialization budget exceeded")
            uid = str(user_id)
            token = uuid4().hex
            if not self._reservation.reserve(uid, token):
                counts["skip_inflight"] += 1
                continue

            try:
                result = self.refresh(
                    user_id, workspace_id, token, "initialize", batch_deadline=deadline
                )
            except Exception:
                counts["failed"] += 1
                release_reservation(self._reservation, uid, token)
                logger.exception("Dashboard implicit-emotions initialization failed user=%s", uid)
            else:
                counts[result.status] += 1

        skip_inflight = counts["skip_inflight"] + counts["stale"]
        details = {
            "initialized": counts["success"] + counts["partial"],
            "skipped": skip_inflight + counts["skipped_existing"] + counts["skipped_scope"],
            "skip_inflight": skip_inflight,
            "skip_existing": counts["skipped_existing"],
            "skip_scope": counts["skipped_scope"],
            "failed": counts["failed"],
        }
        logger.info("Dashboard implicit-emotions initialization completed: %s", details)
        if details["failed"] and not (details["initialized"] or details["skipped"]):
            raise RuntimeError(f"All {details['failed']} users failed to initialize implicit emotions")
        return BackgroundWorkResult("SUCCESS", details)

    def refresh(
        self,
        user_id: UUID,
        workspace_id: UUID | None,
        token: str,
        mode: str,
        *,
        batch_deadline: float | None = None,
    ) -> BackgroundWorkResult:
        uid = str(user_id)
        result: dict[str, object] = {"end_user_id": uid}
        running = self._reservation.start(uid, token)
        if running is None:
            return BackgroundWorkResult("stale", result)

        deadline = (
            batch_deadline if batch_deadline is not None else monotonic() + _REFRESH_BUDGET_SECONDS
        )

        def heartbeat() -> None:
            if monotonic() >= deadline:
                raise TimeoutError("Implicit profile execution budget exceeded")
            if not self._reservation.renew(uid, running):
                raise RuntimeError("Implicit profile reservation lost")

        try:
            scope = self._repository.scope(user_id, workspace_id)
            if scope is None:
                return BackgroundWorkResult("skipped_scope", result)
            if mode == "initialize" and self._repository.exists(uid):
                return BackgroundWorkResult("skipped_existing", result)

            try:
                with self._uow.read() as repos:
                    context = repos.task_context.context(scope)
                profile = self._profiles.execute(context, heartbeat)
                heartbeat()
                self._repository.save_profile(context, profile)
            except Exception as exc:
                logger.error("Implicit profile failed user=%s error=%s", uid, type(exc).__name__)
                result["implicit_success"] = False
            else:
                result["implicit_success"] = True

            try:
                heartbeat()
                with self._uow.read() as repos:
                    context = repos.task_context.context(scope)
                self._emotions.generate_and_save(
                    context, "zh", before_write=heartbeat, background=True
                )
            except Exception as exc:
                logger.error("Emotion suggestions failed user=%s error=%s", uid, type(exc).__name__)
                result["emotion_success"] = False
            else:
                result["emotion_success"] = True

            if not result["implicit_success"] and not result["emotion_success"]:
                raise RuntimeError(f"Both implicit-profile outputs failed for user {uid}")
            status = (
                "success"
                if all((result["implicit_success"], result["emotion_success"]))
                else "partial"
            )
            return BackgroundWorkResult(status, result)
        finally:
            release_reservation(self._reservation, uid, running)


def _newer_watermark(raw: str | None, refreshed_at: datetime | None) -> bool:
    if raw is None:
        return False
    try:
        completed = as_utc_aware(datetime.fromisoformat(raw))
    except (TypeError, ValueError):
        logger.warning("Invalid implicit profile write watermark")
        return False
    refreshed = as_utc_aware(refreshed_at)
    return completed is not None and (refreshed is None or completed > refreshed)
