"""自定义连接请求。上游标识和能力声明独立于旧模型表单。"""

from typing import Annotated, Literal
from urllib.parse import unquote, urlsplit
from uuid import UUID

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NaiveDatetime,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)
from redbear_model.runtime.custom_http import validate_target

from ..models.models_model import Modality

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class ModelDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: Name | None = None
    type: Literal["", "llm", "embedding", "rerank", "image", "video", "asr"] = ""
    input_modalities: list[Modality] = Field(default_factory=list)
    output_modalities: list[Modality] = Field(default_factory=list)
    features: list[Literal["thinking", "json_output", "function_call"]] = Field(
        default_factory=list
    )
    is_active: bool = True

    @property
    def capability(self) -> list[str]:
        tags = {"image": "vision", "audio": "audio", "video": "video"}
        return [tag for modality, tag in tags.items() if modality in self.input_modalities] + [
            feature
            for feature in ("thinking", "json_output", "function_call")
            if feature in self.features
        ]


class CustomModel(ModelDeclaration):
    upstream_model_id: Identifier
    upstream_name: Identifier | None = None
    # 兼容直接回传的发现结果，保存时供应商仍取自连接。
    owned_by: Identifier | None = Field(default=None, exclude=True)


Address = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]


class TargetValidation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("api_base", check_fields=False)
    @classmethod
    def validate_base(cls, value: str) -> str:
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.port == 0
            or parts.netloc.endswith(":")
            or any(c in value for c in ("?", "#", "\\"))
            or any(c.isspace() or not c.isprintable() for c in value)
            or "%" in parts.netloc
        ):
            raise ValueError("无效的服务地址")
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL as exc:
            raise ValueError("无效的服务地址") from exc
        validate_target(url)
        if any(part in (".", "..") for part in unquote(parts.path).split("/")):
            raise ValueError("无效的服务路径")
        normalized = str(url).rstrip("/")
        if len(normalized) > 512:
            raise ValueError("服务地址过长")
        return normalized

    @field_validator("api_key", check_fields=False)
    @classmethod
    def validate_key(cls, key: SecretStr | None) -> SecretStr:
        raw = key.get_secret_value() if key is not None else ""
        if not raw or not raw.isascii() or not raw.isprintable() or " " in raw or "***" in raw:
            raise ValueError("请提供新的 API Key")
        return SecretStr(raw)


class ConnectionTarget(TargetValidation):
    protocol: Literal["openai"]
    api_base: Address


class DiscoverModels(ConnectionTarget):
    connection_id: UUID | None = None
    api_key: SecretStr | None = None


class CreateConnection(ConnectionTarget):
    api_key: SecretStr
    connection_name: Name
    models: list[CustomModel] = Field(default_factory=list)
    is_active: bool = True


class EditRequest(BaseModel):
    version: NaiveDatetime

    @model_validator(mode="before")
    @classmethod
    def reject_null(cls, values: object) -> object:
        if isinstance(values, dict) and None in values.values():
            raise ValueError("请省略不修改的字段")
        return values


class EditConnection(EditRequest, TargetValidation):
    connection_name: Name | None = None
    api_base: Address | None = None
    api_key: SecretStr | None = None
    models: list[CustomModel] | None = None
    is_active: bool | None = None


class EditModel(EditRequest, ModelDeclaration):
    pass
