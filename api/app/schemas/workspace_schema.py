import datetime
import uuid
from typing import Generic, Optional, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    field_serializer,
)

from app.core.utils.datetime_utils import to_timestamp_ms
from app.models.workspace_model import InviteStatus, WorkspaceRole
from app.schemas.response_schema import PageMeta


class WorkspaceBase(BaseModel):
    name: str
    description: str | None = None
    icon: str | None = None
    iconType: str | None = None
    storage_type: str | None = None
    is_default_config: bool = False
    llm: str | None = None
    embedding: str | None = None
    rerank: str | None = None
    vision: str | None = None
    audio: str | None = None
    video: str | None = None


class WorkspaceCreate(WorkspaceBase):
    pass


class WorkspaceUpdate(BaseModel):
    name: str | None = Field(None)
    description: str | None = Field(None)
    icon: str | None = Field(None)
    iconType: str | None = Field(None)
    storage_type: str | None = Field(None)
    llm: str | None = Field(None)
    embedding: str | None = Field(None)
    rerank: str | None = Field(None)


class WorkspaceRetentionPolicyResponse(BaseModel):
    retention_days: int | None = Field(
        default=None,
        ge=1,
        le=3650,
        description="临时身份保留天数，null 表示永不过期",
    )
    end_user_count: int | None = Field(
        default=None,
        ge=0,
        description="当前工作空间中至少有一条记忆的有效临时 EndUser 数量",
    )


class WorkspaceRetentionPolicyUpdate(BaseModel):
    retention_days: int | None = Field(
        default=None,
        ge=1,
        le=3650,
        description="临时身份保留天数，null 表示永不过期",
    )


class Workspace(WorkspaceBase):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tenant_id: uuid.UUID
    created_at: datetime.datetime

    @field_serializer("created_at", when_used="json")
    def _serialize_created_at(self, dt: datetime.datetime):
        return to_timestamp_ms(dt)


class WorkspaceResponse(WorkspaceBase):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tenant_id: uuid.UUID
    created_at: datetime.datetime
    is_active: bool

    @field_serializer("created_at", when_used="json")
    def _serialize_created_at(self, dt: datetime.datetime):
        return to_timestamp_ms(dt)


class WorkspaceMemberBase(BaseModel):
    user_id: uuid.UUID
    role: WorkspaceRole


class WorkspaceMemberCreate(WorkspaceMemberBase):
    pass


class WorkspaceMemberUpdate(BaseModel):
    id: uuid.UUID
    role: WorkspaceRole


class WorkspaceMember(WorkspaceMemberBase):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    email: str


# 简版嵌套模型用于成员详情的关系序列化
class UserShort(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    username: str
    email: EmailStr


class WorkspaceShort(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


class WorkspaceMemberDetail(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    role: WorkspaceRole
    is_active: bool
    user: UserShort
    workspace: WorkspaceShort


# 成员管理表格视图项（扁平化字段，便于前端表格渲染）
class WorkspaceMemberItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    username: str
    account: EmailStr
    role: WorkspaceRole  # 原始角色值：manager | member
    last_login_at: datetime.datetime | None = None

    # 将最后登录时间序列化为毫秒时间戳，便于前端统一格式化
    @field_serializer("last_login_at", when_used="json")
    def _serialize_last_login(self, dt: datetime.datetime | None):
        return to_timestamp_ms(dt)

    # # 动态计算角色中文标签
    # @computed_field
    # def role_label(self) -> str:
    #     return "管理员" if self.role == WorkspaceRole.manager else "成员"


# Workspace Invite Schemas
class WorkspaceInviteCreate(BaseModel):
    email: EmailStr = Field(..., description="被邀请者邮箱")
    role: WorkspaceRole = Field(..., description="邀请角色：manager 或 member")
    expires_in_days: int = Field(default=7, ge=1, le=30, description="邀请有效期天数，默认7天")


class WorkspaceInviteResponse(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    email: str
    role: WorkspaceRole
    status: InviteStatus
    expires_at: datetime.datetime
    accepted_at: datetime.datetime | None
    created_by_user_id: uuid.UUID
    created_at: datetime.datetime
    invite_token: str | None = Field(None, description="邀请令牌，仅在创建时返回")

    @field_serializer("expires_at", when_used="json")
    def _serialize_expires_at(self, dt: datetime.datetime):
        return to_timestamp_ms(dt)

    @field_serializer("created_at", when_used="json")
    def _serialize_created_at(self, dt: datetime.datetime):
        return to_timestamp_ms(dt)

    model_config = ConfigDict(from_attributes=True)

    @field_serializer("accepted_at", when_used="json")
    def _serialize_accepted_at(self, dt: datetime.datetime):
        return to_timestamp_ms(dt)


class InviteValidateResponse(BaseModel):
    workspace_name: str
    workspace_id: uuid.UUID
    email: str
    role: WorkspaceRole
    is_expired: bool
    is_valid: bool


class InviteAcceptRequest(BaseModel):
    token: str = Field(..., description="邀请令牌")


class WorkspaceModelsUpdate(BaseModel):
    """工作空间模型配置更新请求"""
    is_default_config: Optional[bool] = Field(default=None, description="是否使用默认配置")
    llm: Optional[uuid.UUID] = Field(default=None, description="LLM模型ID")
    embedding: Optional[uuid.UUID] = Field(default=None, description="嵌入模型ID")
    rerank: Optional[uuid.UUID] = Field(default=None, description="重排序模型ID")
    vision: Optional[uuid.UUID] = Field(default=None, description="视觉模型")
    audio: Optional[uuid.UUID] = Field(default=None, description="音频模型")
    video: Optional[uuid.UUID] = Field(default=None, description="视频模型")


class WorkspaceModelsConfig(BaseModel):
    """工作空间模型配置响应"""
    model_config = ConfigDict(from_attributes=True)

    llm: Optional[str] = Field(default=None, description="LLM模型ID")
    embedding: Optional[str] = Field(default=None, description="嵌入模型ID")
    rerank: Optional[str] = Field(default=None, description="重排序模型ID")
    vision: Optional[str] = Field(default=None, description="视觉模型")
    audio: Optional[str] = Field(default=None, description="音频模型")
    video: Optional[str] = Field(default=None, description="视频模型")
    is_default_config: bool = Field(default=False, description="是否使用默认配置")
    default_config_updated: bool = Field(default=False, description="默认配置是否已更新")
    default_config_notice: str | None = Field(default=None, description="默认配置更新提示")


class WorkspaceModelsResponse(WorkspaceModelsConfig):
    """模型配置 + embedding 切换状态（``reembed_job_id``）。

    用在两个接口上，该字段含义一致：

    - ``GET /workspace_models``：作为顶层 ``data`` 返回；
    - ``PUT /workspace_models``：嵌在 ``data.workspace`` 里返回，值是该请求提交后
      仍在途的重算任务——本次新建的那个，或此前就在跑的那个。

    ``POST /workspace_models/validate`` 是纯预演、不落库，仍用基类
    ``WorkspaceModelsConfig``，不带这个字段。
    """

    reembed_job_id: str | None = Field(
        default=None,
        description=(
            "正在切换 embedding 模型时的存量记忆向量重算任务 id，"
            "null 表示未在切换；可拿去查 "
            "GET /api/workspaces/workspace_reembed/{job_id} 的进度"
        ),
    )


class WorkspaceModelOptionItem(BaseModel):
    """候选/默认模型条目（能力载体为契约 v2 三列，与 `_serialize_model_option` 输出对齐）。"""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    provider: str
    type: str
    input_modalities: list[str] = Field(default_factory=list)
    output_modalities: list[str] = Field(default_factory=list)
    features: list[str] = Field(default_factory=list)
    logo: str | None = None
    is_public: bool = False
    is_deprecated: bool = False


class WorkspaceDefaultModelPresetUpdate(BaseModel):
    llm: uuid.UUID = Field(..., description="默认LLM模型ID")
    embedding: uuid.UUID = Field(..., description="默认Embedding模型ID")
    rerank: uuid.UUID = Field(..., description="默认Rerank模型ID")
    vision: uuid.UUID = Field(..., description="默认视觉模型ID")
    audio: uuid.UUID = Field(..., description="默认音频模型ID")
    video: uuid.UUID = Field(..., description="默认视频模型ID")


class WorkspaceDefaultModelPresetResponse(BaseModel):
    llm: WorkspaceModelOptionItem
    embedding: WorkspaceModelOptionItem
    rerank: WorkspaceModelOptionItem
    vision: WorkspaceModelOptionItem
    audio: WorkspaceModelOptionItem
    video: WorkspaceModelOptionItem


class MemoryReembedJobResponse(BaseModel):
    """存量记忆向量重算任务的状态与进度。"""

    id: uuid.UUID
    workspace_id: uuid.UUID
    status: str = Field(..., description="pending/running/succeeded/failed")
    old_model_name: str | None = Field(None, description="变更前的 embedding 底层模型名")
    new_model_name: str | None = Field(None, description="变更后的 embedding 底层模型名")
    total_end_users: int = 0
    processed_end_users: int = 0
    failed_nodes: int = 0
    end_users: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "按状态分组的 end_user 计数，键与 end-user 列表端点的 summary 一致"
            "（queued/running/succeeded/failed，恒四键）。划分标准是**有没有被处理过**："
            "queued 只含从未被处理过的行；跑过且未终态的（正在跑、失败后仍有重试余额"
            "会被自动重派、worker 猝死后待回收）都算 running；failed 指终态失败"
            "（重试余额耗尽，可人工重试）。"
        ),
    )
    error: str | None = None
    created_at: datetime.datetime
    started_at: datetime.datetime | None = None
    finished_at: datetime.datetime | None = None

    @field_serializer("created_at", "started_at", "finished_at", when_used="json")
    def _serialize_times(self, dt: datetime.datetime | None):
        return None if dt is None else to_timestamp_ms(dt)


class MemoryReembedEndUserItem(BaseModel):
    """任务内单个 end_user 的重算状态。"""

    end_user_id: str
    name: str | None = Field(None, description="终端用户名称")
    external_id: str | None = Field(None, description="外部用户 ID")
    status: str = Field(
        ...,
        description=(
            "queued（从未被处理过，还没轮到它）/ "
            "running（处理中：正在跑，或失败后仍有重试余额、会被自动重派）/ "
            "succeeded（成功）/ failed（终态失败：重试余额耗尽，可人工重试）"
        ),
    )
    attempts: int = 0
    max_attempts: int = 0
    total_nodes: int = Field(0, description="该用户的分母（扇出时快照）")
    processed_nodes: int = Field(
        0, description="最近一次执行的写入量；人工重试过的行只反映最后一次"
    )
    failed_nodes: int = 0
    last_error: str | None = None
    updated_at: datetime.datetime | None = None

    @field_serializer("updated_at", when_used="json")
    def _serialize_updated_at(self, dt: datetime.datetime | None):
        return None if dt is None else to_timestamp_ms(dt)


class MemoryReembedEndUserListResponse(BaseModel):
    """某个重算任务下按 end_user 的状态列表。

    ``page`` 用项目统一的 :class:`~app.schemas.response_schema.PageMeta`（而**不是**
    曾经那三个扁平的 ``page``/``pagesize``/``total``）：扁平的 ``page: int`` 与标准
    结构里的 ``page: PageMeta`` 同名不同型，按标准分页写的客户端会读不出来，也拿不到
    ``hasnext``。``job_id``/``job_status``/``summary`` 是分页结构之外的同级领域字段，
    与 ``PermanentMemoryList``（``page`` + ``quota`` + ``items``）同一形态。

    ``job_id`` 可空：无当前任务时（从未重算，或最新那一条已过期——终态且结束超过
    ``REEMBED_CURRENT_JOB_VISIBLE_SECONDS``）返回的是空分页信封，此时没有真
    job_id，调用方靠它是否为 ``None`` 区分"无任务"与"任务里恰好没有行"。
    """

    job_id: uuid.UUID | None = Field(
        None, description="任务 id；无当前任务时为 null"
    )
    job_status: str = Field("", description="任务状态；无当前任务时为空串")
    page: PageMeta = Field(..., description="分页信息（page/pagesize/total/hasnext）")
    summary: dict[str, int] = Field(
        default_factory=dict,
        description="整个任务的四态计数（queued/running/succeeded/failed），不受 status 过滤影响",
    )
    items: list[MemoryReembedEndUserItem] = Field(default_factory=list)


class MemoryReembedRetryResponse(BaseModel):
    """人工重试的结果。"""

    retried: int = Field(0, description="本次重新排队的 end_user 数")
    reopened: bool = Field(
        False, description="是否把终态失败的任务重新打开（重试生效的前提）"
    )
    job_status: str
    end_user_ids: list[str] = Field(default_factory=list)


class CommunityModelOptionItem(WorkspaceModelOptionItem):
    display_name: str | None = Field(default=None, exclude_if=lambda value: value is None)


_Option = TypeVar("_Option", bound=WorkspaceModelOptionItem)


class WorkspaceModelOptionsResponse(BaseModel, Generic[_Option]):
    llm: list[_Option]
    embedding: list[_Option]
    rerank: list[_Option]
    vision: list[_Option]
    audio: list[_Option]
    video: list[_Option]


class WorkspaceModelsValidationResponse(BaseModel):
    workspace: WorkspaceModelsConfig
    valid: bool = Field(default=True, description="当前模型配置是否可用")
    warnings: list[dict] = Field(default_factory=list, description="模型校验告警")
