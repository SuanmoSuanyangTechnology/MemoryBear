"""Manager-only batch selections and per-document results."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class DocumentBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    document_ids: list[UUID] = Field(min_length=1, max_length=200)

    @field_validator("document_ids")
    @classmethod
    def unique_documents(cls, ids: list[UUID]) -> list[UUID]:
        # Field length applies to the raw selection, before deduplication.
        return list(dict.fromkeys(ids))


class DocumentMoveBatch(DocumentBatch):
    parent_id: UUID


class DocumentFailure(BaseModel):
    document_id: UUID
    code: str
    message: str


class DocumentBatchResult(BaseModel):
    success_count: int
    failure_count: int
    failures: list[DocumentFailure]
