"""Request models and public MCP market configuration responses."""

import datetime
import uuid
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer
from pydantic_core import MISSING

from app.core.utils.datetime_utils import to_timestamp_ms
from app.schemas.response_schema import ApiResponse

if TYPE_CHECKING:
    from app.models.mcp_market_config_model import McpMarketConfig as ConfigRecord


class McpMarketConfigBase(BaseModel):
    mcp_market_id: uuid.UUID
    token: str | None = Field(default=None, repr=False, json_schema_extra={"writeOnly": True})
    status: int | None = None
    tenant_id: uuid.UUID | None = None
    created_by: uuid.UUID | None = None


class McpMarketConfigCreate(McpMarketConfigBase):
    token: str = Field(min_length=1, repr=False, json_schema_extra={"writeOnly": True})


class McpMarketConfigUpdate(BaseModel):
    token: str | None = Field(default=None, repr=False, json_schema_extra={"writeOnly": True})
    status: Annotated[int, Field(strict=True, ge=0, le=1)] | MISSING = MISSING

    def changes(self, config: "ConfigRecord") -> dict[str, str | int]:
        fields = self.model_dump(exclude_unset=True)
        token = (fields.pop("token", None) or "").strip()
        if token:
            fields["token"] = token
        return {key: value for key, value in fields.items() if value != getattr(config, key)}


class McpMarketConfig(McpMarketConfigBase):
    id: uuid.UUID
    created_at: datetime.datetime

    model_config = ConfigDict(from_attributes=True)

    @field_serializer("created_at", when_used="json")
    def _serialize_created_at(self, dt: datetime.datetime):
        return to_timestamp_ms(dt)


class McpMarketConfigView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    mcp_market_id: uuid.UUID
    tenant_id: uuid.UUID
    created_by: uuid.UUID
    created_at: int = Field(description="UTC Unix timestamp in milliseconds")
    status: Literal[0, 1]
    token: None
    has_token: bool
    token_masked: Literal["****"] | None


class EmptyConfigData(BaseModel):
    model_config = ConfigDict(extra="forbid")


class McpMarketConfigCreateResponse(ApiResponse):
    data: McpMarketConfigView


class McpMarketConfigResponse(ApiResponse):
    data: McpMarketConfigView | EmptyConfigData


def to_mcp_market_config_view(config: "ConfigRecord") -> McpMarketConfigView:
    has_token = bool(config.token and config.token.strip())
    return McpMarketConfigView(
        id=config.id,
        mcp_market_id=config.mcp_market_id,
        tenant_id=config.tenant_id,
        created_by=config.created_by,
        created_at=to_timestamp_ms(config.created_at),
        status=1 if config.status == 1 else 0,
        token=None,
        has_token=has_token,
        token_masked="****" if has_token else None,
    )
