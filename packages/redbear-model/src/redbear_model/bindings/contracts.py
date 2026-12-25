"""绑定查询只返回引用位置，不传应用配置、正文或凭据。"""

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
    # 兼容旧服务的响应，新查询无需返回能力要求。
    modality: str = Field(default="text", exclude=True)
    features: list[str] = Field(default_factory=list, exclude=True)
    label: str | None = None
    version: int | None = None
    via_group: UUID | None = None


class Query(Contract):
    tenant_id: UUID
    model_ids: list[UUID] | None = None
    workspace_ids: list[UUID] = Field(default_factory=list)
    actor_id: UUID | None = None
    workspace_id: UUID | None = None
    # 兼容旧服务的查询格式。当前只查现有引用，不发送历史建库字段。
    history: bool = Field(default=False, exclude=True)
    impact: bool = False
    public: bool = False


class References(Contract):
    owner: Owner
    tenant_id: UUID
    complete: Literal[True]
    workspace_ids: list[UUID]
    bindings: list[Binding]
    visible: list[UUID] = Field(default_factory=list)
    prior: list[UUID] = Field(default_factory=list, exclude=True)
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
    public_model_ids: list[UUID] = Field(min_length=1)
    # 旧版公共模型查询会发送这两个空数组，不接受业务写入复核。
    bindings: list[Binding] = Field(default_factory=list, max_length=0)
    restored: list[UUID] = Field(default_factory=list, max_length=0)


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
