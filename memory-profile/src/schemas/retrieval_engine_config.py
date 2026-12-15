"""Wire models for memory retrieval engine configuration."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class RetrievalEngineSettings(BaseModel):
    memory_recall_limit: int = Field(strict=True, ge=0, le=50)
    entity_recall_limit: int = Field(strict=True, ge=0)


class RetrievalEngineUpdate(RetrievalEngineSettings):
    model_config = ConfigDict(extra="forbid")

    config_id: UUID

    @model_validator(mode="after")
    def _check_entity_recall_limit(self) -> "RetrievalEngineUpdate":
        if self.entity_recall_limit > self.memory_recall_limit:
            raise ValueError("entity_recall_limit must be <= memory_recall_limit")
        return self


class RetrievalEngineData(RetrievalEngineSettings):
    is_default: bool
