"""Request schemas for model supply, pricing and plaza endpoints."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class CatalogMetadataUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    published_at: int | None = Field(
        None, description="Model publication timestamp in Unix milliseconds"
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
    "CatalogMetadataUpdateRequest",
    "DefaultModelConfigUpdateRequest",
    "ListingUpdateRequest",
    "PriceUpdateRequest",
    "WorkspaceDefaultResolveRequest",
]
