"""Shared vocabulary and response contracts for emotion classifiers."""

from types import MappingProxyType
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

_TAXONOMY = {
    "neutral": ("客观中性", "Objective Neutral", (("neutral", "中性", "Neutral"),)),
    "positive_acknowledgment": (
        "对回答或帮助的正向反馈",
        "Positive Acknowledgment",
        (
            ("approval", "认可", "Approval"),
            ("gratitude", "感谢", "Gratitude"),
            ("relief", "释然", "Relief"),
            ("realization", "顿悟", "Realization"),
        ),
    ),
    "positive_affect": (
        "积极情感与正向互动",
        "Positive Affect",
        (
            ("affection", "喜爱", "Affection"),
            ("dependency", "依赖", "Dependency"),
            ("hope", "期待", "Hope"),
            ("joy", "喜悦", "Joy"),
            ("pride", "自豪", "Pride"),
            ("touched", "感动", "Feeling Moved"),
            ("playfulness", "俏皮", "Playfulness"),
            ("caring", "关心", "Caring"),
        ),
    ),
    "conflict_repair": (
        "冲突与关系修复需求",
        "Conflict and Repair",
        (
            ("anger", "愤怒", "Anger"),
            ("frustration", "受挫", "Frustration"),
            ("impatience", "急躁", "Impatience"),
            ("disappointment", "失望", "Disappointment"),
            ("guardedness", "戒备", "Guardedness"),
            ("disapproval", "不认可", "Disapproval"),
            ("disgust", "厌恶", "Disgust"),
        ),
    ),
    "emotional_support": (
        "需要情绪支持的负向状态",
        "Emotional Support",
        (
            ("sadness", "悲伤", "Sadness"),
            ("loneliness", "孤独", "Loneliness"),
            ("anxiety", "焦虑", "Anxiety"),
            ("guilt", "内疚", "Guilt"),
            ("embarrassment", "尴尬", "Embarrassment"),
        ),
    ),
    "cognitive_guidance": (
        "认知求索与判断校正",
        "Cognitive Guidance",
        (
            ("confusion", "困惑", "Confusion"),
            ("skepticism", "怀疑", "Skepticism"),
            ("curiosity", "好奇", "Curiosity"),
        ),
    ),
    "casual_engagement": (
        "轻量休闲互动",
        "Casual Engagement",
        (
            ("gaming", "游戏互动", "Gaming"),
            ("boredom", "无聊", "Boredom"),
        ),
    ),
}

PRIMARY_TO_LEAVES = MappingProxyType(
    {
        primary: tuple(code for code, _, _ in leaves)
        for primary, (_, _, leaves) in _TAXONOMY.items()
    }
)
LEAF_TO_PRIMARY = MappingProxyType(
    {code: primary for primary, leaves in PRIMARY_TO_LEAVES.items() for code in leaves}
)
PRIMARY_NAMES = MappingProxyType(
    {code: (zh, en) for code, (zh, en, _) in _TAXONOMY.items()}
)
LEAF_NAMES = MappingProxyType(
    {code: (zh, en) for _, _, leaves in _TAXONOMY.values() for code, zh, en in leaves}
)
# The existing V1 analytics responses still expose this enum.
V1_EMOTION_CODES = (
    "neutral",
    "joy",
    "relief",
    "anxiety",
    "sadness",
    "anger",
    "frustration",
    "loneliness",
    "confusion",
    "hope",
)
LEGACY_EMOTION_ALIASES = MappingProxyType({"fear": "anxiety", "surprise": "neutral"})
# Classifier results and reply strategies have different invalidation cycles.
EMOTION_POLICY_VERSION = "v3"
EMOTION_TAXONOMY_VERSION = "v2"


def normalize_emotion_leaf(value: object) -> str | None:
    """Normalize a stored label, including the two aliases from the old six-class model."""
    if not isinstance(value, str):
        return None
    code = value.strip().lower()
    return code if code in LEAF_TO_PRIMARY else LEGACY_EMOTION_ALIASES.get(code)


_V1_EMOTION_CODE_SET: frozenset[str] = frozenset(V1_EMOTION_CODES)


def primary_of(value: object) -> str | None:
    """The normalized leaf's primary, alias-aware; ``None`` for a value outside the taxonomy."""
    leaf = normalize_emotion_leaf(value)
    return None if leaf is None else LEAF_TO_PRIMARY[leaf]


def v1_code(value: object) -> str | None:
    """The legacy ten-bucket view of a stored value.

    The twenty leaves added by the hierarchical taxonomy have no legacy bucket, so
    they return ``None`` and every V1 read drops them instead of inventing a label.
    """
    leaf = normalize_emotion_leaf(value)
    return leaf if leaf in _V1_EMOTION_CODE_SET else None


def primary_display_name(value: object, language: str = "zh") -> str | None:
    """Localized name of a primary code; a leaf code is resolved through its primary."""
    code = value.strip().lower() if isinstance(value, str) else ""
    name = PRIMARY_NAMES.get(code)
    if name is None:
        primary = primary_of(value)
        if primary is None:
            return None
        name = PRIMARY_NAMES[primary]
    return name[1] if language == "en" else name[0]


def leaf_display_name(value: object, language: str = "zh") -> str | None:
    """Localized name of a leaf code, alias-aware."""
    leaf = normalize_emotion_leaf(value)
    if leaf is None:
        return None
    name = LEAF_NAMES[leaf]
    return name[1] if language == "en" else name[0]


def emotion_filter_values(value: str) -> tuple[str, ...]:
    """Expand a parent or leaf to the values stored on memory records."""
    code = value.strip().lower()
    leaves = PRIMARY_TO_LEAVES.get(code)
    if leaves is None:
        leaf = normalize_emotion_leaf(code)
        if leaf is None:
            return ()
        leaves = (leaf,)
    aliases = tuple(old for old, leaf in LEGACY_EMOTION_ALIASES.items() if leaf in leaves)
    return leaves + aliases


def emotion_policy_cache_key(tenant_id: object, app_id: object) -> str:
    return f"emotion_reply_policy:{EMOTION_POLICY_VERSION}:{tenant_id}:{app_id}"


EmotionScore = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]

# Public API contract only: the classifier output keeps full precision because the
# same value is cached in Redis and written to Neo4j/Elasticsearch.
REPLY_SCORE_DECIMALS = 4


def round_reply_score(value: float | None) -> float | None:
    """Round a reply-side confidence to the contract precision; ``None`` stays ``None``."""
    return None if value is None else round(value, REPLY_SCORE_DECIMALS)


class EmotionDecision(BaseModel):
    """Canonical parent/leaf labels and scores from GPUStack or the LLM."""

    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    primary_label: str
    secondary_label: str
    primary_score: EmotionScore
    secondary_score: EmotionScore

    @model_validator(mode="after")
    def check_decision(self) -> Self:
        if LEAF_TO_PRIMARY.get(self.secondary_label) != self.primary_label:
            raise ValueError("emotion labels are not a recognized parent/leaf pair")
        return self


class GpuStackResponse(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    final_decision: EmotionDecision


class FastWriteEmotionResult(BaseModel):
    """Canonical leaf and its classification score."""

    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    emotion: str
    # Score of the selected secondary emotion within its primary category.
    score: EmotionScore

    @classmethod
    def from_decision(cls, decision: EmotionDecision) -> Self:
        return cls.model_construct(
            emotion=decision.secondary_label,
            score=decision.secondary_score,
        )

    @field_validator("emotion")
    @classmethod
    def check_leaf(cls, code: str) -> str:
        if code not in LEAF_TO_PRIMARY:
            raise ValueError("unrecognized emotion leaf")
        return code

    @property
    def primary_label(self) -> str:
        return LEAF_TO_PRIMARY[self.emotion]
