"""Model calls shared by scene summaries and scene communities."""

from typing import Protocol
from uuid import UUID

from src.application.ports.shared.chat_model import ChatModel


class SceneModels(Protocol):
    def validate_models(
        self, llm_model_id: UUID, embedding_model_id: UUID, tenant_id: UUID
    ) -> None: ...

    def chat_model(self, config_id: UUID, tenant_id: UUID) -> ChatModel: ...

    def embed_texts(
        self, config_id: UUID, tenant_id: UUID, texts: list[str]
    ) -> list[list[float]]: ...
