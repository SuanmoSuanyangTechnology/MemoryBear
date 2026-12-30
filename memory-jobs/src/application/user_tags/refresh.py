"""Scan and conditionally refresh user-card Tags."""

from collections.abc import Iterator
from uuid import UUID

from src.application.ports.profile_cache.scene_names import SceneNameLookup
from src.application.ports.shared.chat_model_factory import ChatModelFactory
from src.application.ports.shared.prompts import PromptCatalog
from src.application.ports.shared.publishing import UnitPublisher
from src.application.ports.shared.reservation import Reservation
from src.application.ports.shared.uow import UnitOfWork
from src.application.ports.task_context import TaskScope
from src.application.ports.user_tags import UserTagsRepository
from src.application.profile_cache.scene_names import load_scene_names
from src.application.shared.background import (
    BackgroundDispatchReport,
    BackgroundWorkResult,
    dispatch_users,
    release_reservation,
)
from src.application.user_tags.rules import (
    USER_CARD_TAG_LLM_TIMEOUT_SECONDS,
    LegacyUserCardTagOutput,
    UserCardTagOutput,
    build_user_card_tag_input,
    build_user_card_tag_source_fingerprint,
    normalize_stored_user_card_tags,
    validate_user_card_tags,
)
from src.domain.shared.ids import ModelConfigId

_PAGE_SIZE = 500


class UserTagsUseCases:
    def __init__(
        self,
        repository: UserTagsRepository,
        reservation: Reservation,
        publisher: UnitPublisher,
        uow: UnitOfWork,
        models: ChatModelFactory,
        prompts: PromptCatalog,
        scenes: SceneNameLookup,
    ) -> None:
        self._repository = repository
        self._reservation = reservation
        self._publisher = publisher
        self._uow = uow
        self._models = models
        self._prompts = prompts
        self._scenes = scenes

    def scan(self) -> BackgroundDispatchReport:
        return dispatch_users(self._candidates(), self._reservation, self._publish)

    def _candidates(self) -> Iterator[tuple[str, str]]:
        after_id = None
        while page := self._repository.page(after_id, _PAGE_SIZE):
            for user_id, workspace_id in page:
                yield str(user_id), str(workspace_id)
            after_id = page[-1][0]

    def _publish(
        self, user_id: str, workspace_id: str | None, token: str, dispatch_index: int
    ) -> None:
        assert workspace_id is not None
        self._publisher.publish_user_tags(
            end_user_id=user_id,
            workspace_id=workspace_id,
            inflight_token=token,
            dispatch_index=dispatch_index,
        )

    def refresh(self, workspace_id: UUID, user_id: UUID, token: str) -> BackgroundWorkResult:
        uid = str(user_id)
        running = self._reservation.start(uid, token)
        if running is None:
            return BackgroundWorkResult("stale", {"end_user_id": uid})
        try:
            source = self._repository.source(workspace_id, user_id)
            if source is None:
                return BackgroundWorkResult("skipped_source", {"end_user_id": uid, "tags_count": 0})

            scene_names = load_scene_names(source.metadata, self._scenes, source.tenant_id)
            tag_input = build_user_card_tag_input(
                source.metadata, scene_names, legacy_metadata=source.legacy_metadata
            )
            fingerprint = build_user_card_tag_source_fingerprint(tag_input)
            unchanged = source.cached_tags is not None and source.fingerprint == fingerprint
            tags = normalize_stored_user_card_tags(source.cached_tags) if unchanged else []
            if not unchanged and any(tag_input.values()):
                scope = TaskScope(workspace_id, source.tenant_id.value, user_id, actor_id=None)
                with self._uow.read() as repos:
                    context = repos.task_context.context(scope)
                if not context.get("model_id"):
                    raise ValueError("No LLM configured for user-card Tags")
                model = self._models.chat_model(
                    ModelConfigId(UUID(context["model_id"])),
                    source.tenant_id,
                    timeout_seconds=USER_CARD_TAG_LLM_TIMEOUT_SECONDS,
                )
                schema = LegacyUserCardTagOutput if source.legacy_metadata else UserCardTagOutput
                response = model.call_structured(
                    [{"role": "user", "content": self._prompts.user_card_tags(tag_input)}],
                    schema,
                )
                tags = validate_user_card_tags(schema.model_validate(response).tags)

            applied = self._reservation.renew(uid, running) and self._repository.update(
                workspace_id, user_id, source.updated_at, tags, fingerprint
            )
            status = "unchanged" if unchanged else "refreshed"
            return BackgroundWorkResult(
                status if applied else "superseded", {"end_user_id": uid, "tags_count": len(tags)}
            )
        finally:
            release_reservation(self._reservation, uid, running)
