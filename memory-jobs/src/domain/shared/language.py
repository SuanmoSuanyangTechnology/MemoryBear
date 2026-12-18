"""Supported output languages and normal-write language detection.

``Language.parse`` is the domain's single interpretation of a client language
tag. It keeps the behaviour the service has always had: BCP-47 and the
POSIX-style ``en_US`` form both resolve to their primary subtag, and anything
unsupported falls back to Chinese.
"""

from __future__ import annotations

import logging
import re
from enum import StrEnum

logger = logging.getLogger(__name__)

SUPPORTED_LANGUAGES = frozenset({"zh", "en"})
DEFAULT_LANGUAGE = "zh"

_CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]+")
_URL_RE = re.compile(r"^(?:https?://|www\.)", re.IGNORECASE)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_ENGLISH_FUNCTION_WORDS = {
    "a",
    "an",
    "and",
    "are",
    "can",
    "for",
    "i",
    "is",
    "me",
    "my",
    "of",
    "please",
    "that",
    "the",
    "this",
    "to",
    "we",
    "you",
    "your",
}


class Language(StrEnum):
    ZH = "zh"
    EN = "en"

    @classmethod
    def parse(cls, value: str | None) -> Language:
        """Return the supported primary language; default to Chinese."""

        if not value:
            return cls.ZH
        first = value.split(",", 1)[0].split(";", 1)[0].strip().lower()
        # Accept both BCP-47 (``en-US``) and the POSIX/misconfigured form (``en_US``).
        primary = first.replace("_", "-").split("-", 1)[0]
        return cls.EN if primary == cls.EN.value else cls.ZH


def validate_language(language: object) -> str:
    """Return an exact supported language code (``zh``/``en``), else ``zh``.

    API parity: ``app/core/language_utils.py::validate_language``. Unlike
    ``Language.parse``, BCP-47/POSIX tags such as ``en-US`` are *not* reduced
    to their primary subtag; they are unsupported and fall back to Chinese.
    """

    if language is None:
        return DEFAULT_LANGUAGE
    if hasattr(language, "value"):
        language = language.value
    lang = str(language).lower().strip()
    if lang in SUPPORTED_LANGUAGES:
        return lang
    logger.warning(
        "Invalid language parameter %r, falling back to %r",
        language,
        DEFAULT_LANGUAGE,
    )
    return DEFAULT_LANGUAGE


def detect_memory_language(text: str) -> str:
    """Return ``zh`` or ``en``, preferring Chinese without clear evidence.

    API parity: ``app/core/memory/utils/language_utils.py``.
    """

    content = (text or "").strip()
    if not content or _CJK_RE.search(content):
        return "zh"
    if (
        not _LATIN_RE.search(content)
        or _URL_RE.match(content)
        or _EMAIL_RE.fullmatch(content)
    ):
        return "zh"

    latin_words = _LATIN_WORD_RE.findall(content)
    has_english_sentence_evidence = len(latin_words) >= 4 or (
        len(latin_words) >= 3
        and any(word.lower() in _ENGLISH_FUNCTION_WORDS for word in latin_words)
    )
    if not has_english_sentence_evidence:
        return "zh"

    try:
        import langid

        detected = langid.classify(content)[0]
    except Exception:
        return "zh"
    return detected if detected in ("zh", "en") else "zh"


__all__ = ["Language", "detect_memory_language", "validate_language"]