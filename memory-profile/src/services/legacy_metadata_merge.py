"""Legacy profile fields kept readable during and after the metadata migration.

Ported from the API's ``legacy_metadata_merge``; only the merge hooks the graph
merge and reflection need are included.
"""

from __future__ import annotations

import json
from typing import Any

from src.services.metadata_merge import (
    LEGACY_METADATA_FIELDS,
    normalize_legacy_metadata_values,
)


# 说明：旧 API 的 LEGACY_METADATA_MERGE_CLAUSES 仅用于在 Cypher 里合并 keeper/loser 实体时同步旧画像
# 字段；
# 迁移到 memory-profile 后，实体去重合并在提取链路内存中完成（见 deduped_and_disamb.accurate_match）
# ，
# 用户归并的旧字段合并则在此用 Python 算好后经 SET n += $merged_properties 整批写回，
# 故不再需要该 Cypher 片段。
def merge_legacy_user_properties(
    target: dict[str, Any], source: dict[str, Any]
) -> dict[str, list[str]]:
    """只返回有历史内容的属性，保持目标在前，不为新用户补空字段。"""

    merged: dict[str, list[str]] = {}
    for field in LEGACY_METADATA_FIELDS:
        values = normalize_legacy_metadata_values(target.get(field))
        values += normalize_legacy_metadata_values(source.get(field))
        if not values:
            continue
        texts = [
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
            for value in values
        ]
        merged[field] = list(dict.fromkeys(texts))
    return merged


__all__ = ["merge_legacy_user_properties"]
