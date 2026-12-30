from __future__ import annotations

from functools import lru_cache


@lru_cache(maxsize=1)
def get_encoder():
    """Load the ingestion encoder on first token-counting use."""

    import tiktoken

    return tiktoken.get_encoding("cl100k_base")


def num_tokens_from_string(value: str) -> int:
    # 上传正文中的特殊标记是普通文本，不能让整段计数变为零。
    return len(get_encoder().encode_ordinary(value))


def split_characters(text: str, limit: int, overlap: int = 0) -> list[str]:
    """按 Unicode 码点切片，最后一片不再生成只有重叠内容的片段。"""
    if not 0 <= overlap < limit:
        raise ValueError("invalid character window")
    if len(text) <= limit:
        return [text] if text else []
    parts = []
    for start in range(0, len(text), limit - overlap):
        parts.append(text[start:start + limit])
        if start + limit >= len(text):
            break
    return parts


def split_chunk_text(text: str, limit: int) -> list[str]:
    """按完整 UTF-8 字符切分。单个字符已超限时，保留这个字符。"""
    if limit < 1:
        raise ValueError("limit must be at least 1")
    encoder = get_encoder()
    tokens = encoder.encode_ordinary(text)
    if len(tokens) <= limit:
        return [text] if text else []

    # 字节级 token 可能从同一字符的中间开始。按字符偏移取原文，避免截断或替换。
    _, offsets = encoder.decode_with_offsets(tokens)
    offsets.append(len(text))
    chunks: list[str] = []
    start = 0
    for index in range(limit, len(tokens) + limit, limit):
        end = offsets[min(index, len(tokens))]
        if end <= start:
            continue
        piece = text[start:end]
        # 独立片段的分词可能变化，只在当前窗口内按字符细分。
        chunks.extend(split_by_token_limit(piece, limit, disallowed_special=()))
        start = end
    return chunks


def truncate(value: str, max_len: int) -> str:
    encoder = get_encoder()
    return encoder.decode(encoder.encode_ordinary(value)[:max_len], errors="ignore")


def split_by_token_limit(value: str, max_tokens: int, *, disallowed_special="all") -> list[str]:
    """Split text without losing characters while keeping each part within a token limit."""

    if max_tokens < 1:
        raise ValueError("max_tokens must be at least 1")
    encoder = get_encoder()
    if len(encoder.encode(value, disallowed_special=disallowed_special)) <= max_tokens:
        return [value] if value else []

    chunks: list[str] = []
    start = 0
    while start < len(value):
        low = start + 1
        high = len(value)
        end = low
        while low <= high:
            middle = (low + high) // 2
            if (
                len(encoder.encode(value[start:middle], disallowed_special=disallowed_special))
                <= max_tokens
            ):
                end = middle
                low = middle + 1
            else:
                high = middle - 1
        chunks.append(value[start:end])
        start = end
    return chunks


__all__ = [
    "get_encoder",
    "num_tokens_from_string",
    "split_by_token_limit",
    "split_characters",
    "split_chunk_text",
    "truncate",
]
