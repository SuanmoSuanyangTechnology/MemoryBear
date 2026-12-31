"""字符配置单独保存，旧记录没有此扩展时始终使用原 token 配置。"""

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .entities import CommonConfiguration, ConfigurationError

# 只在已有 JSONB 扩展中保存明确启用的字符策略，不重新解释历史数值。
CHARACTER_EXTENSION = "chunk_characters_v1"
CHARACTER_PATHS = ("max_chars", "overlap_chars", "parent.max_chars")


class CharacterLimits(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    max_chars: int = Field(default=512, ge=1, le=4096)
    overlap_chars: int = Field(default=80, ge=0, le=1024)
    parent_max_chars: int = Field(default=1024, ge=1, le=8192)


def character_limits(config: CommonConfiguration) -> CharacterLimits | None:
    raw = config.extras.get(CHARACTER_EXTENSION)
    return CharacterLimits.model_validate(raw) if raw is not None else None


def update_character_limits(
    values: dict[str, Any],
    submitted: Mapping[str, Any],
    prefix: str,
) -> None:
    extras = values["extras"]
    chars = {
        path: submitted[prefix + path] for path in CHARACTER_PATHS if prefix + path in submitted
    }
    # 旧客户端明确提交 token 上限时，解除继承的字符策略。未涉及长度的补丁保持原单位。
    if not chars:
        if prefix + "max_tokens" in submitted:
            extras.pop(CHARACTER_EXTENSION, None)
        if CHARACTER_EXTENSION not in extras:
            return
    if "max_chars" in chars and chars["max_chars"] is None:
        if any(v is not None for v in chars.values()):
            raise ConfigurationError("mixed_units", prefix + "max_chars")
        extras.pop(CHARACTER_EXTENSION, None)
        return

    saved = extras.get(CHARACTER_EXTENSION)
    if not saved and "max_chars" not in chars:
        raise ConfigurationError("required", prefix + "max_chars")
    base = dict(saved or {})
    for path, value in chars.items():
        if type(value) is not int:
            raise ConfigurationError("invalid_integer", prefix + path)
        base[path.replace(".", "_")] = value
    size = base["max_chars"]
    if "max_chars" in chars and "overlap_chars" not in chars:
        base["overlap_chars"] = min(base.get("overlap_chars", 80), size // 2)
    try:
        limits = CharacterLimits.model_validate(base)
    except ValidationError as exc:
        field = exc.errors(include_input=False)[0]["loc"][0]
        path = "parent.max_chars" if field == "parent_max_chars" else str(field)
        raise ConfigurationError("out_of_range", prefix + path) from None
    if limits.overlap_chars * 2 > size:
        raise ConfigurationError("overlap_exceeds_half", prefix + "overlap_chars")
    if (
        values["chunk_method"] == "parent_child"
        and values["parent_chunk_mode"] == "paragraph"
        and limits.parent_max_chars < size
    ):
        raise ConfigurationError("parent_shorter_than_child", prefix + "parent.max_chars")
    extras[CHARACTER_EXTENSION] = limits.model_dump()
