"""User-card Tag input and output rules shared in behavior with the API reader."""

import hashlib
import json
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from src.application.profile_cache.metadata import (
    flatten_domain_specific_info,
    split_metadata_entry,
)
from src.application.profile_cache.scene_names import drop_deleted_scene_entries

# identity_background / relationships 中参与名片 Tag 的二级键；
# name、age、family、health、religion_or_politics、person 不参与
USER_CARD_TAG_IDENTITY_KEYS = frozenset({"from", "residence", "education", "occupation"})
USER_CARD_TAG_RELATION_KEYS = frozenset({"group", "object", "pet"})
USER_CARD_TAG_CANDIDATE_LIMIT = 20
USER_CARD_TAG_DISPLAY_LIMIT = 5
USER_CARD_TAG_MAX_LENGTH = 12
USER_CARD_TAG_LLM_TIMEOUT_SECONDS = 30
LEGACY_TAG_FIELDS = ("core_facts", "traits", "goals", "interests")

UserCardTagCategory = Literal[
    "identity_background",
    "relationships",
    "domain_specific_info",
]


class UserCardTagCandidate(BaseModel):
    """候选标签的类别对应输入画像的来源字段。"""

    name: str = Field(min_length=1)
    category: UserCardTagCategory


class UserCardTagOutput(BaseModel):
    """LLM 结构化输出，候选数量可以略多于最终展示数量。"""

    tags: list[UserCardTagCandidate] = Field(
        default_factory=list,
        max_length=USER_CARD_TAG_CANDIDATE_LIMIT,
    )

    @model_validator(mode="before")
    @classmethod
    def accept_top_level_tag_list(cls, value: Any) -> Any:
        """兼容模型直接返回 Tag 数组的情况，统一转换为标准对象结构。"""
        if isinstance(value, list):
            return {"tags": value}
        return value


class LegacyUserCardTagCandidate(UserCardTagCandidate):
    category: Literal[UserCardTagCategory, "core_facts", "traits", "goals", "interests"]


class LegacyUserCardTagOutput(UserCardTagOutput):
    tags: list[LegacyUserCardTagCandidate] = Field(
        default_factory=list, max_length=USER_CARD_TAG_CANDIDATE_LIMIT,
    )


def _clean_text(value: str) -> str:
    return " ".join(value.split())


def build_user_card_tag_input(
    meta_data: object,
    scene_names_by_id: dict[str, str] | None = None,
    *,
    legacy_metadata: bool = False,
) -> dict[str, list[str]]:
    """提取可展示的画像条目，并将场景 ID 替换为名称。"""
    metadata = meta_data if isinstance(meta_data, dict) else {}
    result: dict[str, list[str]] = {}
    for field, allowed_keys in (
        ("identity_background", USER_CARD_TAG_IDENTITY_KEYS),
        ("relationships", USER_CARD_TAG_RELATION_KEYS),
    ):
        entries = metadata.get(field)
        result[field] = [
            _clean_text(entry)
            for entry in (entries if isinstance(entries, list) else [])
            if (parsed := split_metadata_entry(entry)) and parsed[0] in allowed_keys
        ]

    scene_names = scene_names_by_id or {}
    domains = drop_deleted_scene_entries(metadata.get("domain_specific_info"), scene_names)
    result["domain_specific_info"] = [
        _clean_text(f"{scene_names.get(scene, scene)} | {field} | {content}")
        for scene, field, content in flatten_domain_specific_info(domains)
    ]
    if legacy_metadata:
        for field in LEGACY_TAG_FIELDS:
            values = metadata.get(field)
            result[field] = [
                text for value in (values if isinstance(values, list) else [])
                if isinstance(value, str) and (text := _clean_text(value))
            ]
    return result


def build_user_card_tag_source_fingerprint(tag_input: dict[str, list[str]]) -> str:
    """为规范化后的 LLM 输入生成稳定指纹，用于判断是否需要重新调用模型。"""
    source_json = json.dumps(
        tag_input,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(source_json.encode("utf-8")).hexdigest()


def validate_user_card_tags(candidates: Sequence[UserCardTagCandidate]) -> list[str]:
    """模型候选和已存标签使用同一套去重、长度及展示数量规则。"""
    return normalize_stored_user_card_tags([candidate.name for candidate in candidates])


def normalize_stored_user_card_tags(stored_tags: object) -> list[str]:
    """读取缓存时再次规范化，避免历史数据绕过当前展示约束。"""
    if not isinstance(stored_tags, list):
        return []

    tags: list[str] = []
    seen: set[str] = set()
    for value in stored_tags:
        if not isinstance(value, str):
            continue
        normalized = " ".join(value.split())
        key = normalized.casefold()
        if not normalized or len(normalized) > USER_CARD_TAG_MAX_LENGTH or key in seen:
            continue
        seen.add(key)
        tags.append(normalized)
        if len(tags) >= USER_CARD_TAG_DISPLAY_LIMIT:
            break
    return tags
