"""Knowledge document request and response schemas copied from the legacy API."""

import datetime
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator

from ...utils.datetime_utils import (
    normalize_progress_message_timestamps,
    to_timestamp_ms,
)
from ...utils.progress import without_graph_notices


class DocumentBase(BaseModel):
    kb_id: uuid.UUID
    created_by: uuid.UUID | None = None
    file_id: uuid.UUID
    file_name: str
    file_ext: str
    file_size: int
    file_meta: dict
    parser_id: str
    parser_config: dict


class DocumentCreate(DocumentBase):
    pass


class DocumentUpdate(BaseModel):
    """系统字段只接受当前值回传。run=2 仅用于取消正在排队或运行的任务。"""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def ignore_display_fields(cls, data: object) -> object:
        # 兼容老客户端原样提交详情。只忽略展示字段，任务与文件数据交给服务层复核。
        if not isinstance(data, dict):
            return data
        display = {
            "id", "kb_id", "created_by", "created_at", "updated_at",
            "parent_child_mode", "file_folder", "wiki_count",
        }
        return {key: value for key, value in data.items() if key not in display}

    file_id: uuid.UUID | None = Field(None, description="原件 ID，只允许回传当前值")
    file_name: str | None = Field(None)
    file_ext: str | None = Field(None)
    file_size: int | None = Field(None)
    file_meta: dict | None = Field(None)
    parser_id: str | None = Field(None)
    parser_config: dict | None = Field(None)
    chunk_num: int | None = Field(None)
    progress: float | None = Field(None)
    progress_msg: str | None = Field(None)
    process_begin_at: datetime.datetime | None = Field(None)
    process_duration: float | None = Field(None)
    run: int | None = Field(None, description="回传当前值，或传 2 取消任务")
    status: int | None = Field(None, ge=0, le=1)


class Document(DocumentBase):
    id: uuid.UUID
    parent_child_mode: bool = False
    chunk_num: int
    progress: float
    progress_msg: str
    process_begin_at: datetime.datetime
    process_duration: float
    run: int
    status: int
    created_at: datetime.datetime
    updated_at: datetime.datetime

    model_config = ConfigDict(from_attributes=True)

    @field_serializer("created_at", "updated_at", "process_begin_at", when_used="json")
    def _serialize_time(self, value: datetime.datetime) -> int | None:
        return to_timestamp_ms(value)

    @field_serializer("progress_msg", when_used="json")
    def _serialize_progress_msg(self, value: str) -> str | None:
        return without_graph_notices(
            normalize_progress_message_timestamps(value, self.process_begin_at)
        )
