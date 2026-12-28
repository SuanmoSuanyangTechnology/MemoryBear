import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSON, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship, synonym

from ..utils.datetime_utils import utcnow_naive
from .base import ServiceBase


class BaseModel(ServiceBase):
    """基础模型（抽象类，提取公共字段）"""
    __abstract__ = True  # 标记为抽象类，不生成表
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    created_at = Column(DateTime, default=utcnow_naive, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=True, default=utcnow_naive, onupdate=utcnow_naive, comment="更新时间")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, comment="是否激活")


class ModelType(StrEnum):
    """模型类型枚举"""
    LLM = "llm"
    EMBEDDING = "embedding"
    RERANK = "rerank"
    ASR = "asr"
    # TTS = "tts"
    # SPEECH2TEXT = "speech2text"
    IMAGE = "image"
    # AUDIO = "audio"
    VIDEO = "video"

    @classmethod
    def _missing_(cls, value):
        """存量字符串读侧归一：`"chat"` → LLM（DB/YAML 旧行兼容）；`"asr"` → ASR（大小写容忍）。"""
        if isinstance(value, str):
            if value.lower() == "chat":
                return cls.LLM
            if value.lower() == "asr":
                return cls.ASR
        return None

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema, handler):
        schema = handler(core_schema)
        schema["enum"] = list(dict.fromkeys([*schema.get("enum", []), "asr"]))
        return schema


# 存量类型读侧兼容（2e：CHAT 成员已删；旧 YAML/旧镜像仍可能传/落 "chat"）：
# 集合/SQL 比较一律用本常量，勿再引 ModelType.CHAT
LEGACY_CHAT_TYPE = "chat"
# LLM 族（含存量 chat）：集合判断 / SQL IN 共用；元组顺序即 SQL 字面量顺序
LLM_FAMILY_TYPES = (ModelType.LLM.value, LEGACY_CHAT_TYPE)


class ModelCapability(StrEnum):
    """deprecated（契约 v2 起拆为三列，读侧旧列兼容窗口内保留，M10 随列删）"""
    VISION = "vision"
    AUDIO = "audio"
    VIDEO = "video"
    THINKING = "thinking"
    THINKING_ONLY = "thinking_only"
    JSON_OUTPUT = "json_output"
    FUNCTION_CALL = "function_call"


class Modality(StrEnum):
    """模态（契约 v2 三列 input/output_modalities 值域，与 redbear-model 包同口径）"""
    TEXT = "text"
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"


class ModelFeature(StrEnum):
    """能力特征（契约 v2 三列 features 值域，与 redbear-model 包同口径）"""
    THINKING = "thinking"
    THINKING_ONLY = "thinking_only"
    JSON_OUTPUT = "json_output"
    FUNCTION_CALL = "function_call"


class ModelProvider(StrEnum):
    """模型提供商枚举"""
    OPENAI = "openai"
    SPEEDBEAR = "speedbear"
    MINIMAX = "minimax"
    # ANTHROPIC = "anthropic"
    # GOOGLE = "google"
    # BAIDU = "baidu"
    DASHSCOPE = "dashscope"
    # ZHIPU = "zhipu"
    # MOONSHOT = "moonshot"
    # DEEPSEEK = "deepseek"
    OLLAMA = "ollama"
    XINFERENCE = "xinference"
    GPUSTACK = "gpustack"
    BEDROCK = "bedrock"
    VOLCANO = "volcano"
    COMPOSITE = "composite"


class LoadBalanceStrategy(StrEnum):
    """API Key负载均衡策略枚举"""
    ROUND_ROBIN = "round_robin"  # 轮询
    NONE = "none"  # 无


class ModelConfig(BaseModel):
    """模型配置表"""
    __tablename__ = "model_configs"
    __table_args__ = (
        Index(
            "uq_custom_channel_model",
            "tenant_id",
            "channel_id",
            text("lower(btrim(name))"),
            unique=True,
            postgresql_where=text(
                "channel_id IS NOT NULL AND NOT is_legacy_channel AND custom_removed_at IS NULL"
            ),
        ),
        Index(
            "uq_platform_tenant_model",
            "tenant_id",
            "model_id",
            "provider",
            unique=True,
            postgresql_where=text("channel_id IS NULL"),
        ),
        Index(
            "uq_platform_public_model",
            "model_id",
            unique=True,
            postgresql_where=text(
                "channel_id IS NULL AND is_public AND model_id IS NOT NULL"
            ),
        ),
    )

    custom_removed_at: Mapped[datetime | None] = mapped_column(DateTime)
    # 仅新建成员可确认从未交付建库向量。存量 NULL 表示历史未知。
    custom_indexed: Mapped[bool | None] = mapped_column(Boolean)

    model_id = Column(UUID(as_uuid=True), ForeignKey("model_bases.id"), nullable=True, index=True, comment="基础模型ID")
    channel_id = Column(UUID(as_uuid=True), nullable=True, index=True, comment="Custom model connection ID; null for platform configs")
    # 自定义连接和模型广场共用同一个归属字段。
    custom_channel_id = synonym("channel_id")
    is_legacy_channel: Mapped[bool] = mapped_column(
        Boolean, server_default="false", comment="存量绑定，仅使用所属手动渠道并沿用原供应商适配器"
    )
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True, comment="租户ID")
    logo = Column(String(255), nullable=True, comment="模型logo图片URL")
    name = Column(String, nullable=False, comment="模型显示名称")
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="模型展示名称（空则回退 name）")
    provider = Column(String, nullable=False, comment="供应商", server_default=ModelProvider.COMPOSITE)
    type = Column(String, nullable=False, index=True, comment="模型类型")
    is_composite = Column(Boolean, default=False, server_default="false", nullable=False, comment="是否为组合模型")
    description = Column(String, comment="模型描述")
    
    # 模型配置参数
    capability = Column(ARRAY(String), default=list, nullable=False, server_default=text("'{}'::varchar[]"),
                        comment="模型能力列表（如['vision', 'audio', 'video', 'thinking']）")
    is_omni = Column(Boolean, default=False, nullable=False, server_default="false", comment="是否为Omni模型（使用特殊API调用）")
    input_modalities = Column(ARRAY(String), default=list, nullable=False, server_default=text("'{}'::varchar[]"),
                              comment="输入模态（如['text','image','audio','video']）")
    output_modalities = Column(ARRAY(String), default=list, nullable=False, server_default=text("'{}'::varchar[]"),
                               comment="输出模态（如['text','image','audio']）")
    features = Column(ARRAY(String), default=list, nullable=False, server_default=text("'{}'::varchar[]"),
                      comment="能力特征（如['thinking','json_output','function_call']）")
    config: Mapped[dict | None] = mapped_column(JSON, comment="模型配置参数")
    # - temperature : 控制生成文本的随机性。值越高，输出越随机、越有创造性；值越低，输出越确定、越保守。
    # - top_p : 一种替代 temperature 的采样方法，控制模型从概率最高的词中选择的范围。
    # - presence_penalty : 对新出现的主题进行惩罚，鼓励模型谈论已经提到过的话题。
    # - frequency_penalty : 对高频词进行惩罚，降低重复相同词语的可能性。
    # - stop 或 stop_sequences : 一个或多个字符串序列，当模型生成这些序列时会停止输出。
    # - 特定于提供商的参数 : 比如某些模型可能支持的 stream (流式输出) 开关、 seed (随机种子) 等。
    
    # # 模型能力参数
    # max_tokens = Column(String, comment="最大token数")
    # context_length = Column(String, comment="上下文长度")
    
    # 状态管理
    is_public = Column(Boolean, default=False, nullable=False, comment="是否公开")
    load_balance_strategy = Column(String, nullable=True, comment="负载均衡策略", default=LoadBalanceStrategy.NONE,
                                   server_default=LoadBalanceStrategy.NONE)
    
    # 关联关系
    model_base = relationship("ModelBase", back_populates="configs")

    def __repr__(self):
        return f"<ModelConfig(id={self.id}, name={self.name}, type={self.type})>"


class ModelBase(ServiceBase):
    """基础模型信息表（模型广场）"""
    __tablename__ = "model_bases"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    logo = Column(String(255), nullable=True, comment="模型logo图片URL")
    name = Column(String, nullable=False, comment="模型唯一标识（如gpt-3.5-turbo）")
    type = Column(String, nullable=False, index=True, comment="模型类型")
    provider = Column(String, nullable=False, index=True)
    description = Column(Text, comment="模型描述")
    is_deprecated = Column(Boolean, default=False, nullable=False, comment="是否弃用")
    is_official = Column(Boolean, default=True, comment="是否供应商官方模型（区分自定义）")
    tags = Column(ARRAY(String), default=list, nullable=False, comment="模型标签（如['聊天', '创作']）")
    add_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="模型被用户添加的次数")
    created_at = Column(DateTime, default=utcnow_naive, comment="创建时间", )
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive, comment="Local modification timestamp")
    capability = Column(ARRAY(String), default=list, nullable=False, server_default=text("'{}'::varchar[]"),
                        comment="模型能力列表（如['vision', 'audio', 'video']）")
    is_omni = Column(Boolean, default=False, nullable=False, server_default="false", comment="是否为Omni模型（使用特殊API调用）")
    input_modalities = Column(ARRAY(String), default=list, nullable=False, server_default=text("'{}'::varchar[]"),
                              comment="输入模态（如['text','image','audio','video']）")
    output_modalities = Column(ARRAY(String), default=list, nullable=False, server_default=text("'{}'::varchar[]"),
                               comment="输出模态（如['text','image','audio']）")
    features = Column(ARRAY(String), default=list, nullable=False, server_default=text("'{}'::varchar[]"),
                      comment="能力特征（如['thinking','json_output','function_call']）")

    # Supply catalog fields written and migrated by model-service.
    upstream_catalog_id = Column(UUID(as_uuid=True), nullable=True, comment="SpeedBear upstream catalog UUID")
    upstream_provider = Column(String(100), nullable=True, comment="Upstream vendor; only redbear is official")
    billing_type = Column(String(32), nullable=True, comment="Upstream billing type")
    upstream_metadata = Column(JSONB, nullable=True, comment="Read-only upstream display, category, protocol and lifecycle data")
    cost_prices = Column(JSONB, nullable=True, comment="Current cost price rules from SpeedBear pricing")
    cost_synced_at = Column(DateTime, nullable=True, comment="Last successful cost collection time")
    listing_status = Column(String(20), nullable=False, default="not_listed", server_default="not_listed", comment="Local listing status")
    listed_at = Column(DateTime, nullable=True, comment="Last local listing time")
    listed_by = Column(UUID(as_uuid=True), nullable=True, comment="Last local listing operator")
    upstream_missing_at = Column(DateTime, nullable=True, comment="First time this catalog item was missing from the full list")
    context_length = Column(Integer, nullable=True, comment="Context window from limit.context")
    max_output_tokens = Column(Integer, nullable=True, comment="Maximum output tokens from limit.output")
    published_at = Column(DateTime, nullable=True, comment="Model publication date manually recorded in TE")

    # 关联关系
    configs = relationship("ModelConfig", back_populates="model_base", cascade="all, delete-orphan")

    __table_args__ = (
        UniqueConstraint("name", "provider", name="uk_model_name_provider"),
        UniqueConstraint("upstream_catalog_id", name="uq_model_bases_upstream_catalog_id"),
    )

    def __repr__(self):
        return f"<ModelBase(name={self.name}, provider={self.provider}, type={self.type})>"


class ModelChannel(BaseModel):
    """渠道凭据登记表（负责本地鉴权、选路与启停）。

    继承 BaseModel 获取 id/created_at/updated_at/is_active；软停用 = is_active=False（只影响新解析）。
    """
    __tablename__ = "model_channels"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, comment="凭据归属租户"
    )
    provider: Mapped[str] = mapped_column(
        String(50), nullable=False, comment="供应商（不允许 composite）"
    )
    model_names: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
        comment="覆盖模型集；专用渠道空清单不匹配",
    )
    api_base: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="执行端点；空=provider 默认 base_url（不参与覆盖匹配）")
    credential_encrypted: Mapped[str] = mapped_column(Text, nullable=False, comment="信封 v{ver}:iv:tag:ct")
    credential_sha256: Mapped[str] = mapped_column(String(64), nullable=False, comment="凭据指纹（幂等合并键）")
    credential_masked: Mapped[str] = mapped_column(String(255), nullable=False, comment="展示用掩码 sk-****abcd")
    priority = Column(Integer, nullable=False, default=0, server_default="0", comment="同精确度主备权重")
    cooldown_until_ms = Column(BigInteger, nullable=True, comment="熔断预留（阶段一恒空）")
    source = Column(
        String(20),
        nullable=False,
        default="manual",
        server_default="manual",
        comment="manual|platform|custom",
    )
    protocol: Mapped[str | None] = mapped_column(String(32))

    @property
    def connection_name(self) -> str:
        """旧渠道没有连接名时用供应商和渠道编号展示，不改写地址或备注。"""
        return self.extra.get("connection_name") or f"{self.provider}-{str(self.id)[:8]}"

    extra: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"), comment="speedbear 等企业语义")
    remark = Column(Text, nullable=True)
    created_by = Column(UUID(as_uuid=True), nullable=True, comment="登记人弱引用（不建 FK）")

    __table_args__ = (
        CheckConstraint(
            "(source = 'custom') = (protocol IS NOT NULL)", name="ck_channel_protocol"
        ),
        UniqueConstraint("provider", "tenant_id", "api_base", "credential_sha256",
                         name="uq_channel_credential", postgresql_nulls_not_distinct=True),
        Index("ix_channel_tenant_provider", "tenant_id", "provider"),
        Index("uq_speedbear_platform_tenant", "tenant_id", unique=True,
              postgresql_where=text("provider = 'speedbear' AND source = 'platform'")),
    )

    def __repr__(self):
        return f"<ModelChannel(id={self.id}, provider={self.provider}, tenant_id={self.tenant_id})>"
