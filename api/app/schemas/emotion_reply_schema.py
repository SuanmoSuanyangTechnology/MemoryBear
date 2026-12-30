"""情绪回应对外接口的请求与响应数据。"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from redbear_model.emotion.contracts import round_reply_score

from app.schemas.response_schema import ApiResponse


class EmotionReplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: Annotated[
        str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=2000)
    ]


class EmotionReplyData(BaseModel):
    emotion_code: str | None = None
    score: float | None = None
    tone: str | None = None
    do: list[str] = Field(default_factory=list)
    avoid: list[str] = Field(default_factory=list)
    prompt_injection: str | None = None

    @field_validator("score")
    @classmethod
    def keep_reply_precision(cls, value: float | None) -> float | None:
        """接口口径为四位小数；存储侧（Redis/Neo4j/ES）保留模型原始值。"""
        return round_reply_score(value)


class EmotionReplyResponse(ApiResponse):
    data: EmotionReplyData
