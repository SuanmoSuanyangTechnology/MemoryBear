"""Suggestions group normalized leaves by primary. Keywords remain leaf-specific.

EMOTION_CODES is the legacy V1 vocabulary, not the set of eligible evidence.
"""

import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

from redbear_model.emotion.contracts import (
    LEAF_TO_PRIMARY,
    LEGACY_EMOTION_ALIASES,
    PRIMARY_TO_LEAVES,
    V1_EMOTION_CODES,
    leaf_display_name,
    normalize_emotion_leaf,
    primary_display_name,
    primary_of,
    v1_code,
)
from redbear_model.emotion.taxonomy import primary_polarity

EMOTION_CODES = V1_EMOTION_CODES

EMOTION_NAMES_ZH: Mapping[str, str] = MappingProxyType(
    {
        "neutral": "中性",
        "joy": "开心",
        "relief": "缓解",
        "anxiety": "焦虑",
        "sadness": "难过",
        "anger": "生气",
        "frustration": "挫败",
        "loneliness": "孤独",
        "confusion": "困惑",
        "hope": "期待",
    }
)

EMOTION_NAMES_EN: Mapping[str, str] = MappingProxyType(
    {
        "neutral": "Neutral",
        "joy": "Joy",
        "relief": "Relief",
        "anxiety": "Anxiety",
        "sadness": "Sadness",
        "anger": "Anger",
        "frustration": "Frustration",
        "loneliness": "Loneliness",
        "confusion": "Confusion",
        "hope": "Hope",
    }
)

POSITIVE_EMOTIONS: frozenset[str] = frozenset({"joy", "relief", "hope"})

NEGATIVE_EMOTIONS: frozenset[str] = frozenset(
    {"anxiety", "sadness", "anger", "frustration", "loneliness"}
)

NEUTRAL_EMOTIONS: frozenset[str] = frozenset({"neutral", "confusion"})

#: 分层报表的 7 个一级编码（声明顺序即展示顺序）。
PRIMARY_EMOTION_CODES: tuple[str, ...] = tuple(PRIMARY_TO_LEAVES)

__all__ = [
    "EMOTION_CODES",
    "EMOTION_NAMES_EN",
    "EMOTION_NAMES_ZH",
    "EMOTION_LEXICON",
    "NEGATIVE_EMOTIONS",
    "NEUTRAL_EMOTIONS",
    "POSITIVE_EMOTIONS",
    "PRIMARY_EMOTION_CODES",
    "emotion_display_name",
    "emotion_valence",
    "leaf_display_name",
    "match_emotion_keywords",
    "normalize_emotion_leaf",
    "normalize_emotion_type",
    "normalize_emotion_type_or_raw",
    "primary_display_name",
    "primary_of",
    "primary_polarity",
    "v1_code",
]

LEGACY_EMOTION_MAP = LEGACY_EMOTION_ALIASES

_CODE_SET: frozenset[str] = frozenset(EMOTION_CODES)

EmotionValence = Literal["positive", "negative", "neutral"]


def normalize_emotion_type(value: object) -> str | None:
    """把任意输入归一化为 10 类 code。

    Args:
        value: 原始情绪值（可能是 10 类、旧 6 类、未知值或非 str）。

    Returns:
        10 类 code；旧值按 ``LEGACY_EMOTION_MAP`` 映射；非 str、空串或未知值返回 None。不抛异常。
    """
    if not isinstance(value, str):
        return None
    key = value.strip().lower()
    if not key:
        return None
    if key in _CODE_SET:
        return key
    return LEGACY_EMOTION_MAP.get(key)


def normalize_emotion_type_or_raw(value: object) -> object:
    """已知值（10 类或旧值）归一化为 code；None 返回 None；未知值原样返回（供既有兜底入口使用）。"""
    if value is None:
        return None
    code = normalize_emotion_type(value)
    return code if code is not None else value


def emotion_valence(value: object) -> EmotionValence | None:
    """先归一化再返回效价（positive / negative / neutral）；未知值返回 None。"""
    code = normalize_emotion_type(value)
    if code is None:
        return None
    if code in POSITIVE_EMOTIONS:
        return "positive"
    if code in NEGATIVE_EMOTIONS:
        return "negative"
    return "neutral"


def emotion_display_name(value: object, language: str = "zh") -> str | None:
    """先归一化再返回显示名；language == "en" 用英文名，其他用中文名；未知值返回 None。"""
    code = normalize_emotion_type(value)
    if code is None:
        return None
    names = EMOTION_NAMES_EN if language == "en" else EMOTION_NAMES_ZH
    return names[code]


#: Keyword lexicon used to derive Statement emotion keywords from the text.
#: Only the normalized emotion's own list is matched (never across buckets).
EMOTION_LEXICON: Mapping[str, Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {
        "neutral": MappingProxyType(
            {
                "zh": ("平静", "淡定", "无所谓", "还行", "一般般"),
                "en": ("calm", "okay", "indifferent", "so-so"),
            }
        ),
        "joy": MappingProxyType(
            {
                "zh": (
                    "开心", "高兴", "快乐", "愉快", "兴奋", "喜欢", "满意",
                    "幸福", "太好了", "激动", "哈哈",
                ),
                "en": (
                    "happy", "glad", "joy", "excited", "delighted", "pleased",
                    "love", "awesome", "great",
                ),
            }
        ),
        "relief": MappingProxyType(
            {
                "zh": (
                    "松了一口气", "放心", "安心", "解脱", "踏实", "总算",
                    "终于", "轻松", "释然", "缓解",
                ),
                "en": ("relieved", "relief", "phew", "at ease", "reassured", "finally"),
            }
        ),
        "anxiety": MappingProxyType(
            {
                "zh": (
                    "焦虑", "担心", "紧张", "害怕", "不安", "恐惧", "忐忑",
                    "担忧", "着急", "压力", "慌",
                ),
                "en": (
                    "anxious", "worried", "nervous", "afraid", "scared",
                    "stressed", "stress", "panic", "fear",
                ),
            }
        ),
        "sadness": MappingProxyType(
            {
                "zh": (
                    "难过", "伤心", "悲伤", "失落", "心痛", "痛苦", "不开心",
                    "郁闷", "低落", "遗憾", "想哭", "哭",
                ),
                "en": ("sad", "upset", "unhappy", "heartbroken", "depressed", "crying", "cry"),
            }
        ),
        "anger": MappingProxyType(
            {
                "zh": (
                    "生气", "愤怒", "气死", "恼火", "火大", "讨厌", "受够了",
                    "可恶", "不爽", "发火", "烦死",
                ),
                "en": ("angry", "mad", "furious", "annoyed", "irritated", "pissed", "hate"),
            }
        ),
        "frustration": MappingProxyType(
            {
                "zh": (
                    "挫败", "沮丧", "无奈", "失望", "灰心", "泄气", "白费",
                    "搞不定", "卡住", "崩溃", "失败",
                ),
                "en": (
                    "frustrated", "frustrating", "disappointed", "stuck",
                    "give up", "failed", "hopeless",
                ),
            }
        ),
        "loneliness": MappingProxyType(
            {
                "zh": ("孤独", "寂寞", "孤单", "一个人", "没人陪", "冷清", "想念"),
                "en": ("lonely", "alone", "isolated", "lonesome"),
            }
        ),
        "confusion": MappingProxyType(
            {
                "zh": ("困惑", "迷茫", "不懂", "不明白", "搞不清", "疑惑", "纠结", "懵"),
                "en": ("confused", "confusing", "puzzled", "unsure", "don't understand"),
            }
        ),
        "hope": MappingProxyType(
            {
                "zh": ("期待", "希望", "盼望", "憧憬", "但愿", "期盼", "向往", "愿望"),
                "en": ("hope", "hopeful", "looking forward", "look forward", "wish", "can't wait"),
            }
        ),
        # 以下 20 个叶子没有独立的历史桶，词典按叶子编码补齐（与 API 的
        # ``emotion_buckets.EMOTION_LEXICON`` 同一份词表、同一组编码）。
        "approval": MappingProxyType(
            {
                "zh": ("说得对", "认可", "有道理"),
                "en": ("correct", "makes sense", "well done"),
            }
        ),
        "gratitude": MappingProxyType(
            {
                "zh": ("谢谢", "感谢", "多亏"),
                "en": ("thanks", "thank you", "grateful"),
            }
        ),
        "realization": MappingProxyType(
            {
                "zh": ("恍然大悟", "原来如此", "终于明白"),
                "en": ("now I understand", "now I get it"),
            }
        ),
        "affection": MappingProxyType(
            {
                "zh": ("喜欢", "很亲切", "想念"),
                "en": ("fond of", "love", "adore"),
            }
        ),
        "dependency": MappingProxyType(
            {
                "zh": ("离不开", "只想依赖", "不能没有"),
                "en": ("cannot live without", "need you"),
            }
        ),
        "pride": MappingProxyType(
            {
                "zh": ("自豪", "骄傲", "我做到了"),
                "en": ("proud", "pride", "I did it"),
            }
        ),
        "touched": MappingProxyType(
            {
                "zh": ("感动", "动容", "眼眶红了"),
                "en": ("moved", "touched", "heartwarming"),
            }
        ),
        "playfulness": MappingProxyType(
            {
                "zh": ("开个玩笑", "逗你", "哈哈"),
                "en": ("just kidding", "teasing", "joking"),
            }
        ),
        "caring": MappingProxyType(
            {
                "zh": ("保重", "照顾好", "多休息"),
                "en": ("take care", "rest well", "hope you are okay"),
            }
        ),
        "impatience": MappingProxyType(
            {
                "zh": ("快点", "等不及", "等太久"),
                "en": ("hurry up", "impatient", "taking too long"),
            }
        ),
        "disappointment": MappingProxyType(
            {
                "zh": ("失望", "泄气", "落空"),
                "en": ("disappointed", "let down"),
            }
        ),
        "guardedness": MappingProxyType(
            {
                "zh": ("不放心", "不信任", "隐私"),
                "en": ("distrust", "guarded", "privacy"),
            }
        ),
        "disapproval": MappingProxyType(
            {
                "zh": ("不认可", "不同意", "不合理"),
                "en": ("disagree", "disapprove", "unacceptable"),
            }
        ),
        "disgust": MappingProxyType(
            {
                "zh": ("恶心", "厌恶", "嫌恶"),
                "en": ("disgusted", "repulsive", "disgusting"),
            }
        ),
        "guilt": MappingProxyType(
            {
                "zh": ("愧疚", "内疚", "自责"),
                "en": ("guilty", "guilt", "remorse"),
            }
        ),
        "embarrassment": MappingProxyType(
            {
                "zh": ("尴尬", "难堪", "丢脸"),
                "en": ("embarrassed", "awkward", "humiliated"),
            }
        ),
        "skepticism": MappingProxyType(
            {
                "zh": ("存疑", "不太可信", "怀疑"),
                "en": ("skeptical", "dubious", "questionable"),
            }
        ),
        "curiosity": MappingProxyType(
            {
                "zh": ("好奇", "想深入了解", "有点兴趣"),
                "en": ("curious", "intrigued", "fascinated"),
            }
        ),
        "gaming": MappingProxyType(
            {
                "zh": ("来一局", "猜谜", "轮到你"),
                "en": ("play a game", "your turn", "riddle"),
            }
        ),
        "boredom": MappingProxyType(
            {
                "zh": ("无聊", "打发时间", "没劲"),
                "en": ("bored", "boring", "kill time"),
            }
        ),
    }
)


def _compile_english_word(word: str) -> re.Pattern[str]:
    """英文词/短语按整词、不区分大小写匹配；短语内空白匹配任意空白。"""
    pattern = r"\s+".join(re.escape(part) for part in word.split())
    return re.compile(rf"(?<![A-Za-z]){pattern}(?![A-Za-z])", re.IGNORECASE)


def _check_consistency() -> None:
    """Import-time check, ported from the API's ``_check_consistency``.

    A new code that misses a name/lexicon/valence entry would otherwise fail at
    request time (`_EN_PATTERNS[code]` KeyError) instead of at import.
    """

    codes = set(EMOTION_CODES)
    if len(codes) != len(EMOTION_CODES):
        raise RuntimeError("emotion_vocabulary inconsistent: duplicate EMOTION_CODES")
    if not (codes == set(EMOTION_NAMES_ZH) == set(EMOTION_NAMES_EN)):
        raise RuntimeError(
            "emotion_vocabulary inconsistent: names keys != EMOTION_CODES"
        )
    if set(EMOTION_LEXICON) != set(LEAF_TO_PRIMARY):
        raise RuntimeError(
            "emotion_vocabulary inconsistent: lexicon must cover all emotion leaves"
        )
    if (
        (POSITIVE_EMOTIONS & NEGATIVE_EMOTIONS)
        or (POSITIVE_EMOTIONS & NEUTRAL_EMOTIONS)
        or (NEGATIVE_EMOTIONS & NEUTRAL_EMOTIONS)
        or (POSITIVE_EMOTIONS | NEGATIVE_EMOTIONS | NEUTRAL_EMOTIONS) != codes
    ):
        raise RuntimeError(
            "emotion_vocabulary inconsistent: valence sets must partition EMOTION_CODES"
        )
    if not set(LEGACY_EMOTION_MAP.values()) <= codes or set(LEGACY_EMOTION_MAP) & codes:
        raise RuntimeError(
            "emotion_vocabulary inconsistent: legacy map must map non-codes into EMOTION_CODES"
        )
    for code, entry in EMOTION_LEXICON.items():
        if not entry.get("zh") or not entry.get("en"):
            raise RuntimeError(
                f"emotion_vocabulary inconsistent: lexicon for {code!r} needs zh and en words"
            )


_check_consistency()


# 模块导入时预编译：{code: ((小写词, pattern), ...)}
_EN_PATTERNS: Mapping[str, tuple[tuple[str, re.Pattern[str]], ...]] = MappingProxyType(
    {
        code: tuple((word.lower(), _compile_english_word(word)) for word in entry["en"])
        for code, entry in EMOTION_LEXICON.items()
    }
)


def match_emotion_keywords(
    text: str | None, emotion_type: str | None, limit: int = 3
) -> list[str]:
    """在原文中匹配给定情绪类别词表里出现的关键词。

    只匹配归一化后那一类的词表（不跨类）；类别按叶子编码归一化，旧别名（fear →
    anxiety 等）照常命中。中文按子串查找；英文按整词、不区分大小写匹配，
    返回词表中的小写形式。按长度降序去包含（命中区间落在已选更长词区间内则丢弃，
    如已选「不开心」时丢弃「开心」），再按首次出现位置升序、同位置长度降序排序，
    小写去重后取前 ``limit`` 个。
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        return []
    if not isinstance(text, str) or not text:
        return []
    code = normalize_emotion_leaf(emotion_type)
    if code is None:
        return []

    # 候选：(词, 起始位置, 结束位置)
    candidates: list[tuple[str, int, int]] = []
    for word in EMOTION_LEXICON[code]["zh"]:
        pos = text.find(word)
        if pos >= 0:
            candidates.append((word, pos, pos + len(word)))
    for word, pattern in _EN_PATTERNS[code]:
        match = pattern.search(text)
        if match:
            candidates.append((word, match.start(), match.end()))

    # 按命中长度降序去包含
    candidates.sort(key=lambda c: (-(c[2] - c[1]), c[1]))
    selected: list[tuple[str, int, int]] = []
    for word, start, end in candidates:
        if any(s <= start and end <= e for _, s, e in selected):
            continue
        selected.append((word, start, end))

    selected.sort(key=lambda c: (c[1], -(c[2] - c[1])))
    result: list[str] = []
    seen: set[str] = set()
    for word, _, _ in selected:
        key = word.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(key)
        if len(result) >= limit:
            break
    return result
