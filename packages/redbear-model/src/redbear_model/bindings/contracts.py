"""绑定查询只返回引用位置、能力和索引证据，不传应用配置、正文或凭据。"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

Owner = Literal["identity", "application", "knowledge", "memory"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Binding(Contract):
    model_id: UUID
    workspace_id: UUID | None
    source: str
    object_id: UUID
    slot: str
    family: str
    modality: str = "text"
    features: list[str] = Field(default_factory=list)
    label: str | None = None
    version: int | None = None
    via_group: UUID | None = None


class Query(Contract):
    tenant_id: UUID
    model_ids: list[UUID] | None = None
    workspace_ids: list[UUID] = Field(default_factory=list)
    actor_id: UUID | None = None
    workspace_id: UUID | None = None
    preview: bool = False
    history: bool = False
    impact: bool = False
    public: bool = False


class References(Contract):
    owner: Owner
    tenant_id: UUID
    complete: Literal[True]
    workspace_ids: list[UUID]
    bindings: list[Binding]
    visible: list[UUID] = Field(default_factory=list)
    prior: list[UUID] = Field(default_factory=list)
    locations: dict[UUID, list[str]] = Field(default_factory=dict)
    indexes: dict[str, list[str | int | None]] = Field(default_factory=dict)
    invalid: list[str] = Field(default_factory=list)
    impacts: list[dict[str, str]] = Field(default_factory=list)


class PlatformModel(Contract):
    tenant_id: UUID
    model_id: UUID


class PlatformApps(PlatformModel):
    complete: Literal[True]
    names: list[str]


class Apps(Contract):
    tenant_id: UUID
    app_ids: list[UUID] = Field(min_length=1)


class AppSpaces(Contract):
    tenant_id: UUID
    workspaces: dict[UUID, UUID | None]


class Resolve(Contract):
    workspace_ids: list[UUID] = Field(min_length=1)


class WorkspaceScope(Contract):
    tenant_id: UUID
    active: bool


class Validation(Contract):
    tenant_id: UUID
    bindings: list[Binding]
    restored: list[UUID] = Field(default_factory=list)
    public_model_ids: list[UUID] | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)


class EmbeddingSelection(Contract):
    tenant_id: UUID
    model_ids: list[UUID] = Field(min_length=1, max_length=2)


class EmbeddingInfo(Contract):
    name: str
    deprecated: bool = Field(strict=True)
    protected: bool = Field(strict=True)


class EmbeddingModels(Contract):
    tenant_id: UUID
    models: dict[UUID, EmbeddingInfo]


class Checked(Contract):
    tenant_id: UUID
    valid: Literal[True]
