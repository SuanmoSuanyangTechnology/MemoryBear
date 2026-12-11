"""Response contracts shared by the internal endpoints (OpenAPI docs)."""

from __future__ import annotations

import time
from typing import Any

from pydantic import BaseModel, Field


class ApiResponse(BaseModel):
    code: int = Field(0, description="业务状态码，0=成功，非0=各类业务异常")
    msg: str = Field("OK", description="给人看的简短提示")
    data: Any | None = Field(None, description="具体数据")
    error: str = Field("", description="失败时的诊断信息，成功时为空字符串")
    time: int = Field(
        default_factory=lambda: int(time.time() * 1000),
        description="Unix时间戳（毫秒）",
    )


__all__ = ["ApiResponse"]
