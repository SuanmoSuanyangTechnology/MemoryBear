"""Locale parsing shared by HTTP middleware and gRPC servicers."""

from __future__ import annotations

import math
import re

SUPPORTED_LOCALES = frozenset({"zh", "en"})
_LANGUAGE_TAG = re.compile(
    r"^(zh|en)"
    r"(?:-[A-Za-z]{4})?"
    r"(?:-(?:[A-Za-z]{2}|[0-9]{3}))?"
    r"(?:-(?:[A-Za-z0-9]{5,8}|[0-9][A-Za-z0-9]{3}))*"
    r"(?:-[A-WY-Za-wy-z0-9](?:-[A-Za-z0-9]{2,8})+)*"
    r"(?:-x(?:-[A-Za-z0-9]{1,8})+)?$",
    re.IGNORECASE,
)
_QVALUE_PATTERN = re.compile(r"^(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)$")


def normalize_locale(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    match = _LANGUAGE_TAG.fullmatch(value.strip())
    return match.group(1).lower() if match else None


def _parse_quality(parameters: list[str]) -> float | None:
    quality: float | None = None
    seen_q = False
    for raw_parameter in parameters:
        parameter = raw_parameter.strip()
        if not parameter:
            continue
        name, sep, raw_value = parameter.partition("=")
        if not sep or name.strip().lower() != "q":
            continue
        if seen_q:
            return None
        seen_q = True
        value = raw_value.strip()
        if not _QVALUE_PATTERN.fullmatch(value):
            return None
        parsed = float(value)
        if not math.isfinite(parsed) or parsed < 0.0 or parsed > 1.0:
            return None
        quality = parsed
    return 1.0 if not seen_q else quality


def parse_accept_language(header: str | None) -> str | None:
    if not isinstance(header, str) or not header.strip():
        return None
    candidates: list[tuple[float, int, str]] = []
    for index, item in enumerate(header.split(",")):
        parts = item.strip().split(";")
        language = normalize_locale(parts[0])
        if not language:
            continue
        quality = _parse_quality(parts[1:])
        if quality is not None and quality > 0.0:
            candidates.append((quality, -index, language))
    if not candidates:
        return None
    return max(candidates)[2]


def resolve_locale(
    explicit: str | None = None,
    language_type: str | None = None,
    accepted: str | None = None,
    preference: str | None = None,
    default: str = "zh",
) -> str:
    """query ``lang`` > ``X-Language-Type`` > ``Accept-Language`` > preference > default."""

    for candidate in (explicit, language_type):
        selected = normalize_locale(candidate)
        if selected:
            return selected
    selected = parse_accept_language(accepted)
    if selected:
        return selected
    return normalize_locale(preference) or normalize_locale(default) or "zh"


__all__ = [
    "SUPPORTED_LOCALES",
    "normalize_locale",
    "parse_accept_language",
    "resolve_locale",
]
