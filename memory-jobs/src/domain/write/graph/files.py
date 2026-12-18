"""File input / perceptual snapshot values (API parity)."""

from __future__ import annotations

import uuid
from enum import IntEnum, StrEnum
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator


class FileType(StrEnum):
    IMAGE = "image"
    DOCUMENT = "document"
    AUDIO = "audio"
    VIDEO = "video"

    @classmethod
    def trans(cls, value: str) -> FileType:
        if value.startswith("image"):
            return cls.IMAGE
        if value.startswith("document"):
            return cls.DOCUMENT
        if value.startswith("audio"):
            return cls.AUDIO
        if value.startswith("video"):
            return cls.VIDEO
        raise RuntimeError("Unsupport file type")


class TransferMethod(StrEnum):
    LOCAL_FILE = "local_file"
    REMOTE_URL = "remote_url"


class FileInput(BaseModel):
    type: FileType = Field(..., description="文件类型: image/document/audio/video")
    transfer_method: TransferMethod = Field(
        ..., description="传输方式: local_file/remote_url"
    )
    upload_file_id: uuid.UUID | None = Field(None)
    url: str | None = Field(None)
    file_type: str | None = Field(None)
    name: str | None = Field(None)
    size: int | None = Field(None, ge=0)

    _content = None

    def __init__(self, **data: Any) -> None:
        raw_type = data.get("type")
        if isinstance(raw_type, str) and not data.get("file_type"):
            try:
                normalized_type = FileType.trans(raw_type)
            except (AttributeError, RuntimeError, TypeError, ValueError):
                pass
            else:
                if raw_type != normalized_type.value:
                    data["file_type"] = raw_type
        if "transfer_method" not in data:
            if "upload_file_id" in data or "file_id" in data:
                data["transfer_method"] = TransferMethod.LOCAL_FILE
            elif "url" in data and not str(data.get("url", "")).startswith("blob:"):
                data["transfer_method"] = TransferMethod.REMOTE_URL
            else:
                data["transfer_method"] = TransferMethod.LOCAL_FILE
        if str(data.get("url", "")).startswith("blob:"):
            data.pop("url", None)
        if "file_id" in data and "upload_file_id" not in data:
            data["upload_file_id"] = data.pop("file_id")
        super().__init__(**data)

    def set_content(self, content: bytes) -> None:
        self._content = content

    def get_content(self) -> bytes | None:
        return self._content

    @field_validator("type", mode="before")
    @classmethod
    def validate_type(cls, value: Any) -> Any:
        if isinstance(value, FileType):
            return value
        try:
            return FileType.trans(value)
        except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError(
                "type 仅支持 image、document、audio 或 video 及其子类型"
            ) from exc

    @field_validator("url")
    @classmethod
    def normalize_url(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @model_validator(mode="after")
    def validate_transfer_fields(self) -> FileInput:
        if self.transfer_method == TransferMethod.LOCAL_FILE:
            if self.upload_file_id is None:
                raise ValueError(
                    "transfer_method 为 local_file 时，upload_file_id 不能为空"
                )
            return self
        if not self.url:
            raise ValueError("transfer_method 为 remote_url 时，url 不能为空")
        parsed = urlparse(self.url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(
                "transfer_method 为 remote_url 时，url 必须是合法的 HTTP(S) URL"
            )
        return self


class PerceptualType(IntEnum):
    VISION = 1
    AUDIO = 2
    TEXT = 3
    CONVERSATION = 4

    @staticmethod
    def trans_from_file_type(file_type: FileType | str) -> PerceptualType:
        type_map = {
            FileType.IMAGE: PerceptualType.VISION,
            FileType.AUDIO: PerceptualType.AUDIO,
            FileType.VIDEO: PerceptualType.VISION,
            FileType.DOCUMENT: PerceptualType.TEXT,
        }
        return type_map.get(file_type, PerceptualType.TEXT)


class FileStorageKind(IntEnum):
    LOCAL = 1
    REMOTE = 2


class PerceptualSnapshot:
    """In-memory perceptual record passed to the graph builder."""

    __slots__ = (
        "id",
        "end_user_id",
        "perceptual_type",
        "file_path",
        "file_name",
        "file_ext",
        "summary",
        "meta_data",
        "created_time",
    )

    def __init__(self, **kwargs: Any) -> None:
        for key in self.__slots__:
            setattr(self, key, kwargs.get(key))


__all__ = [
    "FileInput",
    "FileStorageKind",
    "FileType",
    "PerceptualSnapshot",
    "PerceptualType",
    "TransferMethod",
]