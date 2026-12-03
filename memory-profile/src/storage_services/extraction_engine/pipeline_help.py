"""提取流水线结果汇总工具函数。"""

import re
from collections import defaultdict

from src.common.datetime_utils import to_iso_z, utcnow_naive


def _format_predicate(predicate):
    """格式化谓词为中文"""
    predicate_map = {
        'COLLABORATES_WITH': '同事',
        'MENTIONS': '提到',
        'DEVELOPED': '开发',
        'PART_OF': '参与',
        'LOCATED_IN': '位于',
        'WORKS_AT': '工作于',
        'PURCHASED': '购买',
        'INTERESTED_IN': '感兴趣'
    }
    return predicate_map.get(predicate, predicate.lower().replace('_', ' '))


_ENTITY_TYPE_TRANSLATION = {
    'Person': '人物',
    'Organization': '组织',
    'Location': '地点',
    'Product': '产品',
    'Event': '事件',
    'Technology': '技术',
    'Activity': '活动',
    'Exercise': '运动',
}


def build_extracted_result_summary(
    *,
    chunk_nodes,
    entity_nodes,
    dialog_data_list,
    dedup_details: dict | None = None,
    perceptual_summary: dict | None = None,
) -> dict:
    """在内存中直接构建 pilot_run 最终结果结构，不读写磁盘文件。"""
    initial_name_counts: dict[str, int] = {}
    for entity in entity_nodes or []:
        name = str(getattr(entity, "name", "") or "").strip()
        if name:
            initial_name_counts[name] = initial_name_counts.get(name, 0) + 1

    details = dedup_details or {}
    exact_merge_total = 0
    fuzzy_merge_total = 0
    llm_merge_total = 0
    dedup_impact: dict[tuple[str, str], int] = {}
    llm_same_name_additions: dict[str, int] = {}

    for info in (details.get("exact_merge_map") or {}).values():
        merged_ids = info.get("merged_ids") or set()
        if not merged_ids:
            continue
        merge_len = len(merged_ids)
        exact_merge_total += merge_len
        name = str(info.get("name") or "").strip()
        ent_type = str(info.get("entity_type") or "").strip()
        if name and ent_type:
            key = (name, ent_type)
            dedup_impact[key] = dedup_impact.get(key, 0) + merge_len

    for raw in details.get("fuzzy_merge_records") or []:
        line = str(raw).strip()
        if line.startswith("[模糊] ") and "<- 合并实体" in line:
            fuzzy_merge_total += 1
            m = re.search(r"规范实体[^\(]*\(([^|]+)\|([^|]+)\|([^\)]+)\)", line)
            if m:
                key = (m.group(2).strip(), m.group(3).strip())
                dedup_impact[key] = dedup_impact.get(key, 0) + 1

    for raw in details.get("llm_decision_records") or []:
        line = str(raw).strip()
        if (line.startswith("[LLM融合]") or line.startswith("[LLM合并]")) and "<- 合并实体" in line:
            llm_merge_total += 1
            m = re.search(r"规范实体[^\(]*\(([^|]+)\|([^|]+)\|([^\)]+)\)", line)
            if m:
                key = (m.group(2).strip(), m.group(3).strip())
                dedup_impact[key] = dedup_impact.get(key, 0) + 1
        elif line.startswith("[LLM去重]"):
            llm_merge_total += 1
            m = re.search(r"同名类型相似\s*([^（(]+)[（(][^）)]+[）)]\|([^（(]+)[（(][^）)]+[）)]", line)
            if m:
                left = m.group(1).strip()
                right = m.group(2).strip()
                if left and right and left == right:
                    llm_same_name_additions[left] = llm_same_name_additions.get(left, 0) + 1

    all_triplets = []
    entities_by_type: dict[str, list[str]] = defaultdict(list)
    for dialog in dialog_data_list or []:
        for chunk in getattr(dialog, "chunks", []) or []:
            for statement in getattr(chunk, "statements", []) or []:
                triplet_info = getattr(statement, "triplet_extraction_info", None)
                if not triplet_info:
                    continue
                all_triplets.extend(getattr(triplet_info, "triplets", []) or [])
                for entity in getattr(triplet_info, "entities", []) or []:
                    ent_type = getattr(entity, "type", None)
                    ent_name = getattr(entity, "name", None)
                    if ent_type and ent_name:
                        entities_by_type[ent_type].append(ent_name)

    core_entities_data = []
    for entity_type, names in sorted(
        ((k, list(dict.fromkeys(v))) for k, v in entities_by_type.items()),
        key=lambda x: -len(x[1]),
    ):
        core_entities_data.append({
            "type": entity_type,
            "type_cn": _ENTITY_TYPE_TRANSLATION.get(entity_type, entity_type),
            "count": len(names),
            "entities": names[:5],
        })

    triplet_samples = []
    for triplet in all_triplets[:7]:
        predicate = getattr(triplet, "predicate", "") or ""
        triplet_samples.append({
            "subject": getattr(triplet, "subject_name", "") or "",
            "predicate": predicate,
            "predicate_cn": _format_predicate(predicate),
            "object": getattr(triplet, "object_name", "") or "",
        })

    summary_json: dict = {
        "generated_at": to_iso_z(utcnow_naive()),
        "entities": {
            "extracted_count": len(entity_nodes or []),
        },
        "dedup": {
            "total_merged_count": exact_merge_total + fuzzy_merge_total + llm_merge_total,
            "breakdown": {
                "exact": exact_merge_total,
                "fuzzy": fuzzy_merge_total,
                "llm": llm_merge_total,
            },
            "impact": [
                {
                    "name": nm,
                    "type": tp,
                    "appear_count": (
                        initial_name_counts.get(nm, 0)
                        + llm_same_name_additions.get(nm, 0)
                    ) or merge_cnt,
                    "merge_count": merge_cnt,
                }
                for (nm, tp), merge_cnt in dedup_impact.items()
            ],
        },
        "memory": {"chunks": len(chunk_nodes) if chunk_nodes is not None else 0},
        "triplets": {"count": len(all_triplets)},
        "core_entities": core_entities_data,
        "triplet_samples": triplet_samples,
    }
    if perceptual_summary is not None:
        summary_json["perceptual"] = perceptual_summary
    return summary_json
