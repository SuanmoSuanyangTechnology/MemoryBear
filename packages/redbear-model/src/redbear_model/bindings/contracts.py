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
    tenant_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    include_embedding: bool = Field(default=False, exclude_if=lambda value: not value)


class WorkspaceScope(Contract):
    tenant_id: UUID
    active: bool
    embedding: str | None = Field(default=None, exclude_if=lambda value: value is None)


class Validation(Contract):
    tenant_id: UUID
    bindings: list[Binding]
    restored: list[UUID] = Field(default_factory=list)
    public_model_ids: list[UUID] | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)


class EmbeddingSwitch(Contract):
    tenant_id: UUID
    workspace_id: UUID
    model_id: UUID


class EmbeddingSelection(Contract):
    tenant_id: UUID
    model_ids: list[UUID] = Field(min_length=1, max_length=100)
    check_projections: bool = Field(default=False, exclude_if=lambda value: not value)


class EmbeddingInfo(Contract):
    name: str
    deprecated: bool = Field(strict=True)
    protected: bool = Field(strict=True)
    legacy_projection: bool | None = Field(default=None, strict=True, exclude_if=lambda v: v is None)


class EmbeddingModels(Contract):
    tenant_id: UUID
    models: dict[UUID, EmbeddingInfo]


class Checked(Contract):
    tenant_id: UUID
    valid: Literal[True]


class ModelLookup(Contract):
    tenant_id: UUID
    model_ids: list[UUID] = Field(max_length=100)
    names: list[str] = Field(max_length=100)
    platform: bool = False


class ModelCandidate(Contract):
    id: UUID
    name: str
    provider: str
    type: str
    custom: bool = False
    input_modalities: list[str] = Field(default_factory=list)
    output_modalities: list[str] = Field(default_factory=list)
    features: list[str] = Field(default_factory=list)
    capability: list[str] = Field(default_factory=list)
    is_omni: bool = False


class ModelCandidates(Contract):
    tenant_id: UUID
    models: list[ModelCandidate]
    platform_channel_id: UUID | None = None
