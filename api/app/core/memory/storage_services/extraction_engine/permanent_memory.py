"""Temporary local rules for marking permanent-memory candidates.

This module intentionally belongs to ``memory-jobs``. The rules are a temporary
fallback until permanent-memory keywords become user-configurable.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

_LATIN = re.compile(r"[A-Za-z0-9_]")

# Explicit requests to save the current information. These are matched against
# the original user message so one instruction can cover its extracted facts.
_STRONG_KEYWORDS = (
    "请记住",
    "你记住",
    "帮我记住",
    "请帮我记住",
    "麻烦记住",
    "麻烦你记住",
    "务必记住",
    "请牢记",
    "永远记住",
    "帮我记下来",
    "帮我保存下来",
    "保存这条记忆",
    "加入长期记忆",
    "加入永久记忆",
)

# High-value content keywords. These are matched against each extracted
# statement, so an ordinary statement does not mark unrelated statements from
# the same user message.
_CONTENT_KEYWORDS = (
    "生日",
    "出生日期",
    "出生于",
    "结婚纪念日",
    "领证纪念日",
    "相识纪念日",
    "恋爱纪念日",
    "领证日期",
    "婚礼日期",
    "毕业日期",
    "退休日期",
    "领证",
    "结婚",
    "举办婚礼",
    "毕业于",
    "生下",
    "定居于",
)

_EXCLUSIONS = (
    "不要记住",
    "不用记住",
    "不必记住",
    "不要保存",
    "不用保存",
    "别保存",
    "不要记录",
    "不用记录",
    "删除这条记忆",
    "忘掉这件事",
    "记得提醒我",
    "别忘了提醒我",
    "你记得吗",
    "你还记得吗",
    "你记住了吗",
)

_STRONG_PATTERNS = (
    r"^\s*(?:(?:请(?:帮我)?|你|帮我|麻烦(?:你)?|务必|永远)记住|请牢记)(?=$|[，。！、：,:!\s])",
    r"^\s*(?:帮我(?:记下来|保存下来)|(?:请)?保存这条记忆|(?:请)?加入(?:长期|永久)记忆)(?=$|[，。！、：,:!\s])",
)

_CONTENT_PATTERNS = (
    r"^\s*(?:用户|我)(?:的)?(?:(?:父亲|母亲|爸爸|妈妈|儿子|女儿|丈夫|妻子)(?:的)?)?(?:生日|出生日期)\s*(?:是|为)\s*"
    r"(?:(?:19|20)\d{2}年)?(?:0?[1-9]|1[0-2])月(?:0?[1-9]|[12]\d|3[01])[日号]\s*[。！.!]?\s*$",
    r"^\s*(?:用户|我)(?:的(?:父亲|母亲|爸爸|妈妈|儿子|女儿|丈夫|妻子))?出生于\s*"
    r"(?:19|20)\d{2}年(?:0?[1-9]|1[0-2])月(?:0?[1-9]|[12]\d|3[01])[日号]\s*[。！.!]?\s*$",
    r"^\s*(?:用户|我(?:们)?)(?:的)?(?:结婚纪念日|领证纪念日|相识纪念日|恋爱纪念日)\s*(?:是|为)\s*"
    r"(?:(?:19|20)\d{2}年)?(?:0?[1-9]|1[0-2])月(?:0?[1-9]|[12]\d|3[01])[日号]\s*[。.!！]?\s*$",
    r"^\s*(?:用户|我)(?:的)?(?:领证日期|婚礼日期|毕业日期|退休日期)\s*(?:是|为)\s*"
    r"(?:19|20)\d{2}年(?:0?[1-9]|1[0-2])月(?:0?[1-9]|[12]\d|3[01])[日号]\s*[。.!！]?\s*$",
    r"^\s*(?:用户|我)(?:(?:已经|刚刚)(?:正式)?|正式)(?:领证|结婚|毕业|退休)(?:了)?\s*[。.!！]?\s*$",
    r"^\s*(?:用户|我)(?:已经|刚刚)(?:生下(?:了)?(?:一个)?(?:孩子|宝宝|儿子|女儿)|收养(?:了)?(?:一个)?(?:孩子|宝宝|儿子|女儿))\s*[。.!！]?\s*$",
    r"^\s*(?:用户|我)(?:(?:计划|打算|决定|定于|将于|于)(?:在|于)?|在)?"
    r"(?:19|20)\d{2}年(?:(?:0?[1-9]|1[0-2])月(?:(?:0?[1-9]|[12]\d|3[01])[日号])?)?"
    r"(?:领证|结婚|举办婚礼|毕业|退休)(?:了)?\s*[。.!！]?\s*$",
    r"^\s*(?:用户|我)(?:已经|计划|决定|将)(?:(?:移民到|定居在)[\u4e00-\u9fff]{2,12}|"
    r"在[\u4e00-\u9fff]{2,12}定居)\s*[。.!！]?\s*$",
    r"^\s*(?:用户|我)对(?![^，。！？；\n]*(?:不过敏|无过敏|没(?:有)?(?:严重)?过敏|没有|未|不会|不再|是否|不确定|可能|疑似|也许))"
    r"[^，。！？；,.!?;\s]{1,20}?(?:会|有)?(?:严重)?过敏\s*[。！.!]?\s*$",
)


@dataclass(frozen=True)
class PermanentRuleMatchResult:
    matched: bool
    matched_terms: tuple[str, ...]
    excluded: bool = False


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value or "").strip().casefold()


def _keyword_hit(keyword: str, text: str) -> bool:
    if _LATIN.search(keyword):
        return re.search(
            rf"(?<![A-Za-z0-9_]){re.escape(keyword)}(?![A-Za-z0-9_])", text
        ) is not None
    return keyword in text


@lru_cache(maxsize=1)
def _normalized_exclusions() -> tuple[str, ...]:
    return tuple(_normalize(item) for item in _EXCLUSIONS)


@lru_cache(maxsize=1)
def _normalized_strong_keywords() -> tuple[str, ...]:
    return tuple(_normalize(item) for item in _STRONG_KEYWORDS)


@lru_cache(maxsize=1)
def _normalized_content_keywords() -> tuple[str, ...]:
    return tuple(_normalize(item) for item in _CONTENT_KEYWORDS)


@lru_cache(maxsize=1)
def _compiled_patterns() -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(pattern) for pattern in (*_STRONG_PATTERNS, *_CONTENT_PATTERNS))


def _match(
    text: str,
    *,
    keywords: tuple[str, ...],
    pattern_start: int,
    pattern_end: int,
) -> PermanentRuleMatchResult:
    normalized = _normalize(text)
    if not normalized:
        return PermanentRuleMatchResult(False, ())

    exclusions = tuple(
        term for term in _normalized_exclusions() if _keyword_hit(term, normalized)
    )
    if exclusions:
        return PermanentRuleMatchResult(False, exclusions, excluded=True)

    terms = [term for term in keywords if _keyword_hit(term, normalized)]
    for index, pattern in enumerate(
        _compiled_patterns()[pattern_start:pattern_end], start=pattern_start + 1
    ):
        if pattern.search(normalized) is not None:
            terms.append(f"pattern#{index}")
    return PermanentRuleMatchResult(bool(terms), tuple(terms))


def _match_strong_instruction(text: str) -> PermanentRuleMatchResult:
    return _match(
        text,
        keywords=_normalized_strong_keywords(),
        pattern_start=0,
        pattern_end=len(_STRONG_PATTERNS),
    )


def _match_statement(text: str) -> PermanentRuleMatchResult:
    return _match(
        text,
        keywords=_normalized_strong_keywords() + _normalized_content_keywords(),
        pattern_start=0,
        pattern_end=len(_STRONG_PATTERNS) + len(_CONTENT_PATTERNS),
    )


def match_statement_permanent(
    *, target_content: str, statement_text: str
) -> PermanentRuleMatchResult:
    """Match one extracted statement using the temporary local rule set."""
    target_result = _match_strong_instruction(target_content)
    if target_result.excluded:
        return target_result

    statement_result = _match_statement(statement_text)
    if statement_result.excluded:
        return statement_result

    if not (target_result.matched or statement_result.matched):
        return PermanentRuleMatchResult(False, ())

    terms = tuple(dict.fromkeys((*target_result.matched_terms, *statement_result.matched_terms)))
    return PermanentRuleMatchResult(True, terms)
