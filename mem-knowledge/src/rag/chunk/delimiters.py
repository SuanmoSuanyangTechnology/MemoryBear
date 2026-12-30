"""Multi-delimiter matching for the text and structured-stream mergers.

Each matched delimiter follows the original single-delimiter rules: ``。`` and
``；`` stay at the end of the preceding segment, every other delimiter is
dropped, and segments with no content before the delimiter are skipped.
"""

import re

RETAINED_DELIMITERS = frozenset({"。", "；"})


def parse_delimiters(delimiter: str | list[str] | None) -> list[str]:
    """Decode the stored delimiter string (backticks group multi-char values)."""
    if not delimiter:
        return []
    if isinstance(delimiter, str):
        values: list[str] = []
        start = 0
        for match in re.finditer(r"`([^`]+)`", delimiter):
            values.extend(delimiter[start : match.start()])
            values.append(match.group(1))
            start = match.end()
        values.extend(delimiter[start:])
    else:
        values = list(delimiter)
    return [value for value in dict.fromkeys(values) if value]


def compile_delimiters(delimiter: str | list[str] | None) -> re.Pattern[str] | None:
    """Match any delimiter literally; the longest wins at the same position."""
    values = sorted(parse_delimiters(delimiter), key=len, reverse=True)
    if not values:
        return None
    return re.compile("|".join(re.escape(value) for value in values))


def segment_end(match: re.Match[str]) -> int:
    return match.end() if match.group() in RETAINED_DELIMITERS else match.start()


def split_by_delimiters(text: str, delimiter: str | list[str] | None) -> list[str]:
    pattern = compile_delimiters(delimiter)
    if pattern is None:
        return [text]
    parts: list[str] = []
    start = 0
    for match in pattern.finditer(text):
        if match.start() > start:
            parts.append(text[start : segment_end(match)])
        start = match.end()
    if start < len(text):
        parts.append(text[start:])
    return parts if any(part.strip() for part in parts) else [text]
