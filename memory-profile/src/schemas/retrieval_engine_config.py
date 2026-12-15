"""Wire models for memory retrieval engine configuration."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class RetrievalEngineSettings(BaseModel):
    memory_recall_limit: int = Field(strict=True, ge=5, le=50)
    entity_recall_limit: int = Field(strict=True, ge=0, le=10)


class RetrievalEngineUpdate(RetrievalEngineSettings):
    model_config = ConfigDict(extra="forbid")

    config_id: UUID


class RetrievalEngineData(RetrievalEngineSettings):
    is_default: bool
