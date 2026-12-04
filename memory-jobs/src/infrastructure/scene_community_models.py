"""Resolve model references at the same boundary as the API clients."""

from typing import Any
from uuid import UUID

from src.application.ports.scene_community import SceneCommunityModels
from src.application.ports.shared.chat_model import ChatModel, ChatResponse
from src.infrastructure.model_service import ModelServiceManager
from src.infrastructure.persistence.postgres.scene_community_config import resolve_scene_model
from src.infrastructure.postgres import PostgresManager


class SceneCommunityChatModel(ChatModel):
    # The provider's Pydantic metaclass cannot directly inherit a Protocol.
    def __init__(self, model: ChatModel) -> None:
        self._model = model

    def invoke(self, input: Any, **kwargs: Any) -> ChatResponse:
        return self._model.invoke(input, **kwargs)

    def call_structured(self, input: Any, schema: dict[str, Any] | type, **kwargs: Any) -> Any:
        return self._model.call_structured(input, schema, **kwargs)


class SceneCommunityModelService(SceneCommunityModels):
    def __init__(self, postgres: PostgresManager, models: ModelServiceManager) -> None:
        self._postgres = postgres
        self._models = models

    def validate_models(
        self, llm_model_id: UUID, embedding_model_id: UUID, tenant_id: UUID
    ) -> None:
        with self._postgres.session() as session:
            resolve_scene_model(session, llm_model_id, "llm", tenant_id, required=True)
            resolve_scene_model(session, embedding_model_id, "embedding", tenant_id, required=True)

    def chat_model(self, config_id: UUID, tenant_id: UUID) -> ChatModel:
        return SceneCommunityChatModel(self._models.chat_model(config_id, tenant_id))

    def embed_texts(
        self, embedding_model_id: UUID, tenant_id: UUID, texts: list[str]
    ) -> list[list[float]]:
        return self._models.embedding_model(
            embedding_model_id, tenant_id
        ).embed_documents(texts)
