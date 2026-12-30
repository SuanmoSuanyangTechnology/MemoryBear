"""Project a retrieval summary into the text of one activity card."""

import re
import xml.etree.ElementTree as ET

_FIELDS = {"summary": "content", "entity": "name"}
_EMPTY_ANSWERS = {"no relevant information found", "信息不足", "未找到相关信息"}
_PROMPT = "You are a content compressor for Memory-Augmented Retrieval (RAG) systems."
# Accept comparisons in prose, but parse even an unfinished tag at a line boundary.
_MARKUP = re.compile(
    r"</|<[^\W\d][\w:.-]*(?:[/>]|\s*$|\s+[^<>]*>|\s+[\w:.-]+=)", re.MULTILINE
)


_ENVELOPE = re.compile(
    r"""```json|\{\s*(?:["']|\w+\s*:|$)|\[\s*[{"\]]|^\{(?:\s*\}|[^}]*$)""", re.IGNORECASE
)

_FENCE = re.compile(r"^(`{3,}|~{3,})([\w.+-]*)$")
_RULE = re.compile(r"^(?:[-*_]\s*){3,}$")
_HEADING = re.compile(r"^#{1,6}(?:\s+|$)")
_HEADING_CLOSE = re.compile(r"\s+#+$")
_QUOTE = re.compile(r"^(?:>\s+)+(?![\d=])")
_BULLET = re.compile(r"^[-*+]\s+")
# Keep identifiers such as user_id and __init__ intact.
_INLINE = re.compile(r"`+|\*+|~+|!?\[([^\[\]\n]*)\]\([^()\n]*\)")


def _extract_fragments(text: str) -> str | None:
    try:
        root = ET.fromstring(f"<root>{text}</root>")
    except (ET.ParseError, UnicodeError):
        return None

    parts = [root.text or ""]
    for block in root:
        # Only direct fields of top-level blocks are public. Never search descendants.
        field = _FIELDS.get(block.tag)
        if field:
            for element in block.findall(field):
                if len(element):
                    return None
                parts.append(element.text or "")
        parts.append(block.tail or "")
    return "\n".join(parts)


def _plain_inline(line: str) -> str:
    """Remove paired formatting while preserving unmatched markers and literal code."""
    parts: list[str] = []
    openings: dict[str, int] = {}
    cursor = 0
    for match in _INLINE.finditer(line):
        start, end = match.span()
        if start < cursor:
            continue
        parts.append(line[cursor:start])
        cursor = end
        marker = match.group()
        if marker.startswith("`"):
            close = line.find(marker, end)
            if close >= 0:
                parts.append(line[end:close])
                cursor = close + len(marker)
                continue
        elif match[1] is not None:
            parts.append(match[1])
            continue
        elif marker in ("*", "**", "***", "~~"):
            before = line[start - 1] if start else ""
            after = line[end : end + 1]
            # Preserve 2*3*4 and 2**3**4 without losing emphasis in 用户**偏好**高铁.
            if not (
                (marker == "*" and before.isalnum() and after.isalnum())
                or (marker == "**" and before.isdigit() and after.isdigit())
            ):
                if marker in openings and before and not before.isspace():
                    parts[openings.pop(marker)] = ""
                    continue
                if after and not after.isspace():
                    openings[marker] = len(parts)
        parts.append(marker)
    parts.append(line[cursor:])
    return "".join(parts)


def _plain_line(line: str) -> str:
    if _RULE.match(line):
        return ""
    line = _QUOTE.sub("", line)
    line = _BULLET.sub("", line)
    if _HEADING.match(line):
        line = _HEADING_CLOSE.sub("", _HEADING.sub("", line))
    return _plain_inline(line).strip()


def _plain_lines(lines: list[str]) -> list[str]:
    """Clean every line, leaving fenced blocks verbatim and losing their fences."""
    plain: list[str] = []
    fence: str | None = None
    for line in lines:
        marker = _FENCE.match(line)
        if fence is not None:
            if line.startswith(fence) and not line.strip(fence[0]):
                fence = None
            else:
                plain.append(line)
            continue
        if marker:
            fence = marker.group(1)
            continue
        cleaned = _plain_line(line)
        if cleaned:
            plain.append(cleaned)
    return plain


def sanitize_summary_display(raw: str | None) -> str | None:
    """Keep prose and whitelisted XML fields in order, or fall back to nodes."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if "<!" in text or "<?" in text or "\x00" in text:
        return None
    if _MARKUP.search(text):
        text = _extract_fragments(text)
        if text is None:
            return None

    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    if any(_ENVELOPE.search(line) or _PROMPT in line for line in lines):
        return None
    lines = _plain_lines(lines)
    body = "\n".join(lines)
    if not body or " ".join(lines).casefold().rstrip(".。").strip() in _EMPTY_ANSWERS:
        return None
    if _PROMPT in body or any(_ENVELOPE.search(line) for line in lines):
        return None
    return body
