"""Knowledge request and response schemas copied from the legacy API."""

import datetime
import uuid
from typing import Annotated

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    field_serializer,
    field_validator,
)
from typing_extensions import TypedDict

from ...models.owned import KnowledgeType, PermissionType
from ...models.references import LoadBalanceStrategy, ModelType
from ...rag.wiki.config import MAX_EXTRACT_PROMPT_LENGTH, MAX_LANGUAGE_LENGTH
from ...utils.datetime_utils import to_timestamp_ms


class UserSummary(BaseModel):
    """Legacy user response fields required by Knowledge and Share responses."""

    id: uuid.UUID
    username: str
    email: str
    is_active: bool
    is_superuser: bool
    created_at: int
    last_login_at: int | None = None
    current_workspace_id: uuid.UUID | None = None
    current_workspace_name: str | None = None
    role: str | None = None
    preferred_language: str | None = "zh"
    phone: str | None = None
    permissions: list[str] | None = None

    model_config = ConfigDict(from_attributes=True)

    @field_validator("created_at", "last_login_at", mode="before")
    @classmethod
    def _datetime_to_ms(cls, value: object) -> object:
        if isinstance(value, datetime.datetime):
            return to_timestamp_ms(value)
        if isinstance(value, (int, float)):
            return int(value)
        return value


class ModelConfigSummary(BaseModel):
    """Legacy model fields without API key objects or credentials."""

    id: uuid.UUID
    name: str
    display_name: str | None = None
    type: ModelType
    logo: str | None = None
    description: str | None = None
    provider: str
    config: dict | None = {}
    is_active: bool = True
    is_public: bool = False
    load_balance_strategy: str | None = LoadBalanceStrategy.NONE.value
    input_modalities: list[str] | None = None
    output_modalities: list[str] | None = None
    features: list[str] | None = None
    model_id: uuid.UUID | None = None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    is_deprecated: bool = False

    model_config = ConfigDict(from_attributes=True)

    @field_serializer("created_at", "updated_at", when_used="json")
    def _serialize_time(self, value: datetime.datetime) -> int | None:
        return to_timestamp_ms(value)


class KnowledgeChunkPolicy(BaseModel):
    parent_child_mode: bool | None
    max_file_size: int = Field(ge=1, description="知识库单文件上传大小上限，单位为字节")
    allowed_extensions: list[str] = Field(
        description="普通知识库文件允许上传的小写后缀，含前导点。目录返回空数组。"
    )


class KnowledgeBase(BaseModel):
    workspace_id: uuid.UUID | None = None
    created_by: uuid.UUID | None = None
    parent_id: uuid.UUID | None = None
    name: str
    description: str | None = None
    avatar: str | None = None
    type: KnowledgeType | None = None
    permission_id: PermissionType | None = None
    embedding_id: uuid.UUID | None = None
    reranker_id: uuid.UUID | None = None
    llm_id: uuid.UUID | None = None
    image2text_id: uuid.UUID | None = None
    audio2text_id: uuid.UUID | None = None
    video2text_id: uuid.UUID | None = None
    doc_num: int | None = None
    chunk_num: int | None = None
    parser_id: str | None = None
    parser_config: dict | None = None
    external_id: str | None = Field(None, min_length=1, max_length=36)


class _LegacyWikiFields(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra="allow")
    enabled: Annotated[bool, Field(strict=True)]
    language: Annotated[
        str,
        BeforeValidator(lambda value: value.strip() if isinstance(value, str) else value),
        Field(strict=True, min_length=1, max_length=MAX_LANGUAGE_LENGTH),
    ]
    extract_prompt: Annotated[str, Field(strict=True, max_length=MAX_EXTRACT_PROMPT_LENGTH)]


class _LegacyWikiValidation(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra="allow")
    wiki: _LegacyWikiFields | None


_LEGACY_WIKI_VALIDATOR = TypeAdapter(_LegacyWikiValidation)


class KnowledgeCreate(KnowledgeBase):
    @field_validator("parser_config")
    @classmethod
    def _validate_wiki_config(cls, value: dict | None) -> dict | None:
        # 只验证已有 Wiki 约束，返回原字典；共享旧配置不能被新建规则重写。
        if value is not None:
            _LEGACY_WIKI_VALIDATOR.validate_python(value)
        return value

    image2text_id: uuid.UUID | None = Field(
        None,
        description=(
            "Image understanding model config ID. A non-null value is used directly; "
            "omitted or null inherits a compatible workspace vision model and remains "
            "null when none is available."
        ),
    )
    audio2text_id: uuid.UUID | None = Field(
        None,
        description=(
            "Audio transcription model config ID. A non-null value is used directly; "
            "omitted or null inherits a compatible workspace audio model and remains "
            "null when none is available."
        ),
    )
    video2text_id: uuid.UUID | None = Field(
        None,
        description=(
            "Video understanding model config ID. A non-null value is used directly; "
            "omitted or null inherits a compatible workspace video model and remains "
            "null when none is available."
        ),
    )


class KnowledgeUpdate(BaseModel):
    parent_id: uuid.UUID | None = Field(None)
    name: str | None = Field(None)
    description: str | None = Field(None)
    avatar: str | None = Field(None)
    type: KnowledgeType | None = Field(None)
    permission_id: PermissionType | None = Field(None)
    embedding_id: uuid.UUID | None = Field(None)
    reranker_id: uuid.UUID | None = Field(None)
    llm_id: uuid.UUID | None = Field(None)
    image2text_id: uuid.UUID | None = Field(None)
    audio2text_id: uuid.UUID | None = Field(None)
    video2text_id: uuid.UUID | None = Field(None)
    doc_num: int | None = Field(None)
    chunk_num: int | None = Field(None)
    parser_id: str | None = Field(None)
    parser_config: dict | None = Field(None)
    status: int | None = Field(None)


class Knowledge(KnowledgeBase):
    id: uuid.UUID
    status: int
    created_at: datetime.datetime
    updated_at: datetime.datetime
    created_user: UserSummary
    embedding: ModelConfigSummary | None = None
    reranker: ModelConfigSummary | None = None
    llm: ModelConfigSummary | None = None
    image2text: ModelConfigSummary | None = None
    audio2text: ModelConfigSummary | None = None
    video2text: ModelConfigSummary | None = None

    model_config = ConfigDict(from_attributes=True)

    @field_serializer("created_at", "updated_at", when_used="json")
    def _serialize_time(self, value: datetime.datetime) -> int | None:
        return to_timestamp_ms(value)


PUBLIC_KNOWLEDGE_MODEL_FIELDS = frozenset(
    {"embedding", "reranker", "llm", "image2text", "audio2text", "video2text"}
)
PUBLIC_MODEL_FORBIDDEN_FIELDS = frozenset({"api_keys", "api_key", "api_base", "config"})


def _project_public_model(model: object) -> object:
    if not isinstance(model, dict):
        return model
    return {
        key: value
        for key, value in model.items()
        if key not in PUBLIC_MODEL_FORBIDDEN_FIELDS
    }


def project_public_knowledge_data(data: dict) -> dict:
    """Copy one knowledge node and remove only model credential/config fields."""
    public = dict(data)
    for field in PUBLIC_KNOWLEDGE_MODEL_FIELDS:
        if field in public:
            public[field] = _project_public_model(public[field])
    if isinstance(public.get("children"), list):
        public["children"] = [
            project_public_knowledge_data(child)
            for child in public["children"]
        ]
    return public
