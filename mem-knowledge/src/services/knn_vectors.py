"""同模型重建只复制已生效修订的向量。物理 ID 和删除保护沿用分块索引 Worker。"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from redbear_model import QWEN3_VL_EMBEDDING_DIMENSION

from ..rag.models.retrieval_unit import build_retrieval_units
from ..rag.retrieval.elasticsearch_queries import build_vector_knn_query, build_vector_script_query
from ..rag.vdb.snapshot import require_complete, search_with_vectors
from ..rag.vdb.vector_policy import supports_hnsw, vector_field
from ..repositories.chunks import Claim
from .chunk_indexing import PLAIN_SLOT, ProjectionError, _operations, _scope

DIMENSIONS = QWEN3_VL_EMBEDDING_DIMENSION


def index_field(client, index: str) -> dict[str, Any]:
    response = client.indices.get_field_mapping(index=index, fields="vector", include_defaults=True)
    return vector_field(response, index)


def _read_vector(hit: dict) -> list[float] | None:
    values = hit.get("fields", {}).get("vector")
    if not values:
        return None
    vector = values[0] if isinstance(values[0], list) else values
    if len(vector) != DIMENSIONS or not all(math.isfinite(x) for x in vector) or not any(vector):
        raise ProjectionError("迁移向量维度或取值异常")
    return vector


def _live_filter() -> dict:
    return {
        "bool": {
            "must_not": [
                {"term": {"projection_deleted": True}},
                {"terms": {"chunk_type": ["parent", "source"]}},
                {"terms": {"metadata.chunk_type": ["parent", "source"]}},
            ]
        }
    }


def read_units(client, index: str, claims: Sequence[Claim]) -> dict[str, dict[str, dict]]:
    """每批只查一个文档。每块最多有一个原文、一个文本和十个图片单元。"""
    keys = {c.data.chunk_id: c for c in claims}
    query = _scope(claims[0], list(keys))
    query["bool"]["filter"].append(_live_filter())
    response = search_with_vectors(
        client, index=index,
        query=query,
        size=min(10_000, len(keys) * 13),
        source_excludes=["vector"],
        track_total_hits=True,
        allow_partial_search_results=False,
    )
    require_complete(response, "knn_copy")
    hits = response["hits"]
    if hits["total"]["value"] != len(hits["hits"]):
        raise ProjectionError("向量记录超过当前页可容纳的单元数")
    grouped = defaultdict(dict)
    without_vector = []
    for hit in hits["hits"]:
        row = hit["_source"]
        meta = row["metadata"]
        key = row.get("chunk_id") or meta.get("doc_id")
        if key not in keys or meta.get("doc_id", key) != key:
            raise ProjectionError("索引记录的切片标识冲突")
        claim = keys[key]
        if row.get("content_revision", 0) != claim.revision:
            raise ProjectionError(f"来源索引修订未对齐 chunk_id={key}")
        kind = row.get("unit_kind")
        if kind:
            row.setdefault("unit_index", 0)
        slot = f"{kind}:{row['unit_index']}" if kind else PLAIN_SLOT
        if slot in grouped[key]:
            raise ProjectionError(f"索引单元重复 chunk_id={key} slot={slot}")
        vector = _read_vector(hit)
        # 存量 QA 的文本单元可能只供全文检索。仅保留已证实原本无向量的零修订。
        if (kind == "text" and claim.data.chunk_type == "qa"
                and not claim.revision and vector is None):
            without_vector.append(hit["_id"])
        elif (kind == "chunk_record") != (vector is None):
            raise ProjectionError(f"索引单元向量缺失或位置错误 chunk_id={key} slot={slot}")
        if vector is not None:
            row["vector"] = vector
        grouped[key][slot] = row
    if without_vector:
        response = client.count(index=index, query={"bool": {
            "filter": [{"ids": {"values": without_vector}}],
            "must_not": [{"exists": {"field": "vector"}}],
        }})
        require_complete(response, "knn_check_missing")
        if response["count"] != len(without_vector):
            raise ProjectionError("QA 检索单元缺失或向量状态已变化")
    return grouped


def validate_units(claim: Claim, chunk, records: dict[str, dict]) -> None:
    if claim.deleted or claim.data.reference_only:
        if records:
            raise ProjectionError("已撤下分块仍有搜索记录")
        return
    key = claim.data.chunk_id
    # 旧版一块共用一条向量，拆成若干图文向量会改变原始召回语义。
    if PLAIN_SLOT in records:
        expected = {PLAIN_SLOT: chunk.page_content}
    else:
        units = build_retrieval_units(chunk)
        expected = {f"{u.kind}:{u.unit_index}": u.content for u in units}
        for unit in units:
            source = records.get(f"{unit.kind}:{unit.unit_index}", {})
            if (
                source.get("asset_file_id") != unit.asset_file_id
                or source.get("return_chunk_id", unit.return_chunk_id) != unit.return_chunk_id
            ):
                raise ProjectionError(f"检索单元关联不匹配 chunk_id={key}")
    if expected.keys() != records.keys():
        raise ProjectionError(f"检索单元集合不匹配 chunk_id={key}")
    for slot, content in expected.items():
        row = records[slot]
        meta = row["metadata"]
        if (
            row.get("page_content") != content
            or meta.get("status", 0) != claim.data.status
            or meta.get("is_enabled", True) != claim.data.is_enabled
        ):
            raise ProjectionError(f"正文或启停状态不匹配 chunk_id={key} slot={slot}")


def copied_operations(claims, profiles, grouped):
    operations = {}
    vector = None
    for claim in claims:
        key = claim.data.chunk_id
        profile = profiles[key]
        rows = grouped.get(key, {})
        actions = [{"_source": source} for source in rows.values()]
        slots = {PLAIN_SLOT} if claim.data.reference_only and not claim.deleted else set(rows)
        operations[key], sample = _operations(claim, slots, profile, profile.index, actions)
        if vector is None:
            vector = sample
    return operations, vector


def compare_units(original: dict[str, dict], copied: dict[str, dict]) -> None:
    if original.keys() != copied.keys():
        raise ProjectionError("目标检索单元集合不符")
    # 物理 ID 可变。旧数据缺省为 revision=0，迁移写入时补显式修订。
    exclude = {"unit_id", "vector", "projection_deleted", "content_revision"}
    for slot, source in original.items():
        dest = copied[slot]
        if {k: v for k, v in source.items() if k not in exclude} != {
            k: v for k, v in dest.items() if k not in exclude
        }:
            raise ProjectionError("目标分块内容或元数据不符")
        a, b = source.get("vector", []), dest.get("vector", [])
        if len(a) != len(b) or any(
            not math.isclose(x, y, rel_tol=1e-5, abs_tol=1e-7) for x, y in zip(a, b, strict=True)
        ):
            raise ProjectionError("目标向量与原向量不一致")


def check_search(client, source: str, index: str, *, indexed: bool, expected: int) -> None:
    """除逐单元核对外，再查多余记录、实际映射及目标索引查询能力。"""
    field = index_field(client, index)
    if field.get("dims") != DIMENSIONS or supports_hnsw(field) != indexed:
        raise ProjectionError("目标向量映射与迁移方向不符")
    for name in (source, index):
        counted = client.count(index=name, query=_live_filter())
        require_complete(counted, "knn_verify_count")
        if counted["count"] != expected:
            raise ProjectionError(f"索引有效记录总数不符 index={name}")
    sample = search_with_vectors(
        client, index=index,
        size=1,
        source=False,
        query={"bool": {"filter": [_live_filter(), {"exists": {"field": "vector"}}]}},
        allow_partial_search_results=False,
    )
    require_complete(sample, "knn_sample")
    if not sample["hits"]["hits"]:
        raise ProjectionError("目标索引无可用向量")
    hit = sample["hits"]["hits"][0]
    vector = _read_vector(hit)
    if vector is None:
        raise ProjectionError("目标索引缺少样本向量")
    filters = [{"ids": {"values": [hit["_id"]]}}]
    if indexed:
        body = build_vector_knn_query(vector, filters, k=1, num_candidates=100)
    else:
        body = {"query": build_vector_script_query(vector, filters)}
    result = client.search(
        index=index, size=1, source=False, allow_partial_search_results=False, **body
    )
    require_complete(result, "knn_verify_search")
    if [item["_id"] for item in result["hits"]["hits"]] != [hit["_id"]]:
        raise ProjectionError("样本向量未命中目标索引")
