"""Response contracts shared by the migrated management endpoints."""

from __future__ import annotations

import time
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field


class PageMeta(BaseModel):
    page: int = Field(..., description="当前页码，从1开始")
    pagesize: int = Field(..., description="每页数量")
    total: int = Field(..., description="总条数")
    hasnext: bool = Field(..., description="是否有下一页")


class PageData(BaseModel):
    page: PageMeta = Field(..., description="分页元数据")
    items: list = Field(..., description="分页数据列表")


class ApiResponse(BaseModel):
    code: int = Field(0, description="业务状态码，0=成功，非0=各类业务异常")
    msg: str = Field("OK", description="给人看的简短提示")
    data: Any | None = Field(None, description="具体数据")
    error: str = Field("", description="失败时的字段级错误信息，成功时为空字符串")
    time: int = Field(
        default_factory=lambda: int(time.time() * 1000),
        description="Unix时间戳（毫秒）",
    )


class KnowledgeModelOption(BaseModel):
    id: UUID = Field(description="模型配置 ID")
    name: str = Field(description="模型名称")
    display_name: str | None = Field(description="展示名称，为空时使用 name")
    provider: str = Field(description="供应商")
    type: str = Field(description="模型类型，存量 chat 等同 llm")
    input_modalities: list[str] = Field(description="支持的输入模态")
    output_modalities: list[str] = Field(description="支持的输出模态")
    features: list[str] = Field(description="模型功能")
    logo: str | None = Field(description="模型图标地址")
    is_public: bool = Field(description="是否为公共模型")
    is_deprecated: bool = Field(description="是否已弃用，候选均为 false")


class KnowledgeModelOptions(BaseModel):
    llm: list[KnowledgeModelOption] = Field(description="语言模型")
    embedding: list[KnowledgeModelOption] = Field(description="向量模型")
    rerank: list[KnowledgeModelOption] = Field(description="重排模型")
    vision: list[KnowledgeModelOption] = Field(description="图像理解模型")
    asr: list[KnowledgeModelOption] = Field(description="语音转写模型")
    video: list[KnowledgeModelOption] = Field(description="视频理解模型")


class KnowledgeModelOptionsResponse(ApiResponse):
    data: KnowledgeModelOptions


__all__ = ["ApiResponse", "KnowledgeModelOptionsResponse", "PageData", "PageMeta"]
