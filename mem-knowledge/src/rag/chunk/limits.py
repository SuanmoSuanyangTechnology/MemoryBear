"""解析完成后的最终长度检查，覆盖视觉增强和外部链接带入的正文。"""

from typing import Any

from .hierarchy import GroupedChildChunks, validate_parent_child_result
from .token_utils import split_characters, split_chunk_text

# 字符模式额外限制实际参与向量化的正文，不读取模型目录或用户的历史 token 设置。
CHUNK_TOKEN_CEILING = 1024


def enforce_input_limits(parsed, config: dict[str, Any]):
    size = config.get("max_chars")
    if size is None:
        return parsed

    hierarchical = isinstance(parsed, tuple)
    if hierarchical:
        items, parents, mapping = parsed
        validate_parent_child_result(items, parents, mapping)
    else:
        items = parsed

    children = GroupedChildChunks() if hierarchical else []
    new_mapping = {}
    for index, item in enumerate(items):
        text = item["content_with_weight"]
        parts = split_characters(text, size)
        parts = [part for value in parts for part in split_chunk_text(value, CHUNK_TOKEN_CEILING)]
        for part in parts:
            if not part.strip():
                continue
            if hierarchical:
                new_mapping[len(children)] = mapping[index]
            children.append(item if part == text else {**item, "content_with_weight": part})

    if hierarchical:
        validate_parent_child_result(children, parents, new_mapping)
        return children, parents, new_mapping
    return children
