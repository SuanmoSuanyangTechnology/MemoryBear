"""Request schemas for model supply, pricing and plaza endpoints."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class CatalogMetadataUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    published_at: int | None = Field(
        None, description="Model publication timestamp in Unix milliseconds"
    )
    updated_at: int | None = Field(
        None, description="Expected catalog updated_at in Unix milliseconds"
    )


class CatalogFeaturesUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    features: list[str] | None = Field(
        None, description="Manual feature overrides; null clears the override"
    )
    updated_at: int | None = Field(
        None, description="Expected catalog updated_at in Unix milliseconds"
    )


class PriceUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pricing_mode: Literal["markup", "override"]
    markup_rate: Decimal | int | float | str | None = None
    sale_prices: dict[str, Any] | None = None
    effective_at: int = Field(..., description="Effective timestamp in Unix milliseconds")
    remark: str | None = Field(None, max_length=1000)


class ListingUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    listing_status: Literal["listed", "not_listed"]


class BatchListingUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_base_ids: list[UUID] = Field(min_length=1, max_length=100)
    listing_status: Literal["listed", "not_listed"]

    @field_validator("model_base_ids")
    @classmethod
    def _unique_ids(cls, value: list[UUID]) -> list[UUID]:
        if len(set(value)) != len(value):
            raise ValueError("model_base_ids 不得重复")
        return value


class DefaultModelConfigUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    llm: UUID
    embedding: UUID
    rerank: UUID
    vision: UUID
    audio: UUID
    video: UUID


class WorkspaceDefaultResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    selection: dict[str, UUID | None] = Field(default_factory=dict)


__all__ = [
    "CatalogFeaturesUpdateRequest",
    "CatalogMetadataUpdateRequest",
    "DefaultModelConfigUpdateRequest",
    "ListingUpdateRequest",
    "PriceUpdateRequest",
    "WorkspaceDefaultResolveRequest",
]
