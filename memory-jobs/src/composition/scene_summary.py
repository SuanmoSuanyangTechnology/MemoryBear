"""Assemble summary work and idle scanning with the existing scene adapters."""

from src.application.scene_summary.generate import GenerateSceneSummaryUseCase
from src.application.scene_summary.scan import ScanSceneSummaryIdleUseCase
from src.composition.shared import SharedDependencies
from src.infrastructure.llm.embedding_factory import ModelServiceEmbeddingFactory
from src.infrastructure.lock.scene_summary_state import RedisSceneSummaryScanStateProvider
from src.infrastructure.persistence.neo4j.scene_community_storage import SceneStorage
from src.infrastructure.persistence.postgres.scene_community_outbox import (
    SqlAlchemySceneCommunityOutbox,
)
from src.infrastructure.persistence.postgres.scene_summary_config import (
    PostgresSceneSummaryConfiguration,
)
from src.infrastructure.persistence.postgres.scene_summary_display import (
    PostgresSceneSummaryDisplay,
)
from src.infrastructure.persistence.postgres.scene_summary_messages import (
    PostgresSceneSummaryMessages,
)
from src.infrastructure.prompts.scene_summary import FrozenSceneSummaryPrompts
from src.infrastructure.scene_summary_models import (
    SummaryChatModelFactory,
    SummaryEmbeddingModelFactory,
)
from src.runtime import JobsRuntime


class SceneSummaryWiring:
    def __init__(self, runtime: JobsRuntime, shared: SharedDependencies):
        self._runtime = runtime
        self._shared = shared
        self._messages = PostgresSceneSummaryMessages(runtime.postgres)
        self._storage = SceneStorage(
            runtime.neo4j, outbox_repository=SqlAlchemySceneCommunityOutbox(runtime.postgres)
        )

    def generate(self) -> GenerateSceneSummaryUseCase:
        runtime = self._runtime
        return GenerateSceneSummaryUseCase(
            configuration=PostgresSceneSummaryConfiguration(runtime.postgres),
            messages=self._messages,
            writer=self._storage,
            chat_models=SummaryChatModelFactory(self._shared.chat_models),
            embeddings=SummaryEmbeddingModelFactory(
                ModelServiceEmbeddingFactory(runtime.model_service)
            ),
            prompts=FrozenSceneSummaryPrompts(),
            display=PostgresSceneSummaryDisplay(runtime.postgres),
            publisher=self._shared.publisher,
            max_message_chars=self._shared.settings.memory_message_max_content_chars,
        )

    def scan(self) -> ScanSceneSummaryIdleUseCase:
        return ScanSceneSummaryIdleUseCase(
            messages=self._messages,
            state=RedisSceneSummaryScanStateProvider(self._runtime.result_backend_redis),
            publisher=self._shared.publisher,
        )


def build_scene_summary_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> SceneSummaryWiring:
    return SceneSummaryWiring(runtime, shared)
