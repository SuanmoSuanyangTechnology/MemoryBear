"""The editor must echo a version, but it must never be serialized as draft data."""
from pydantic import BaseModel, Field


class AppVersion(BaseModel):
    config_version: int = Field(
        ..., strict=True, ge=1, le=9223372036854775807, exclude=True,
        description="加载当前应用时获取的配置版本号",
    )
