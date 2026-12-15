"""Elasticsearch retrieval query helpers copied from the legacy API."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Any

from ..models.chunk import DocumentChunk
from ..vdb.field import Field
from ..vdb.vector_policy import VectorMode


def normalize_vector(vector: Any) -> list[float]:
    if hasattr(vector, "tolist"):
        return vector.tolist()
    return list(vector)


def build_chunk_record_filter() -> dict[str, Any]:
    """Select authoritative unit records and documents from legacy chunk indexes."""

    return {
        "bool": {
            "should": [
                {"term": {Field.UNIT_KIND.value: "chunk_record"}},
                {"bool": {"must_not": [{"exists": {"field": Field.UNIT_KIND.value}}]}},
            ],
            "minimum_should_match": 1,
        }
    }


def build_filter_clauses(
    file_names_filter: Sequence[str] | None,
    document_ids_include: Sequence[str] | None,
    *,
    require_vector: bool,
) -> list[dict[str, Any]]:
    filters: list[dict[str, Any]] = [
        {"term": {"metadata.status": 1}},
        {"bool": {"must_not": [
            {"term": {"projection_deleted": True}},
            {"term": {"metadata.is_enabled": False}},
            {"terms": {"chunk_type": ["parent", "source"]}},
            {"terms": {"metadata.chunk_type": ["parent", "source"]}},
        ]}},
    ]
    if require_vector:
        filters.append({"exists": {"field": Field.VECTOR.value}})
    if file_names_filter:
        filters.append({"terms": {"metadata.file_name": list(file_names_filter)}})
    if document_ids_include is not None:
        allowed = [
            {"terms": {Field.DOCUMENT_ID.value: list(ids)}}
            for ids in batched(document_ids_include, 10_000)
        ]
        filters.append(
            {"bool": {"should": allowed, "minimum_should_match": 1}} if allowed
            else {"match_none": {}}
        )
    return filters


def build_full_text_query(
    query: str,
    file_names_filter: Sequence[str] | None,
    document_ids_include: Sequence[str] | None,
) -> dict[str, Any]:
    return {
        "bool": {
            "must": {
                "multi_match": {
                    "query": query,
                    "fields": [Field.CONTENT_KEY.value, Field.VISION_TEXT.value],
                    "analyzer": "ik_max_word",
                }
            },
            "filter": build_filter_clauses(
                file_names_filter,
                document_ids_include,
                require_vector=False,
            ),
        }
    }


def build_vector_script_query(
    query_vector: Sequence[float],
    filters: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "bool": {
            "must": {
                "script_score": {
                    "query": {"match_all": {}},
                    "script": {
                        "source": (
                            f"cosineSimilarity(params.query_vector, '{Field.VECTOR.value}') + 1.0"
                        ),
                        "params": {"query_vector": list(query_vector)},
                    },
                }
            },
            "filter": list(filters),
        }
    }


def build_unit_filter_clauses(
    file_names_filter: Sequence[str] | None,
    document_ids_include: Sequence[str] | None,
    *,
    unit_kinds: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Filter clauses for unit-granularity recall on a multimodal index.

    Always excludes ``chunk_record`` docs (authoritative records, no vector) and
    optionally restricts to specific unit kinds (e.g. text-only for full text).
    """

    filters = build_filter_clauses(
        file_names_filter,
        document_ids_include,
        require_vector=True,
    )
    if unit_kinds:
        kinds = {"terms": {Field.UNIT_KIND.value: list(unit_kinds)}}
        if "text" in unit_kinds:
            # 旧版每块一条，文档本身就是可检索原文。
            filters.append({"bool": {"should": [
                kinds, {"bool": {"must_not": [{"exists": {"field": Field.UNIT_KIND.value}}]}},
            ], "minimum_should_match": 1}})
        else:
            filters.append(kinds)
    else:
        filters.append(
            {"bool": {"must_not": [{"term": {Field.UNIT_KIND.value: "chunk_record"}}]}}
        )
    return filters


def build_vector_knn_query(
    query_vector: Sequence[float],
    filters: Sequence[dict[str, Any]],
    *,
    k: int,
    num_candidates: int,
) -> dict[str, Any]:
    """ES 顶层 kNN 查询，过滤条件参与选取候选。"""

    return {
        "knn": {
            "field": Field.VECTOR.value,
            "query_vector": list(query_vector),
            "k": k,
            "num_candidates": num_candidates,
            "filter": list(filters),
        }
    }


@dataclass(frozen=True)
class VectorQuery:
    vector: Sequence[float]
    filters: Sequence[dict[str, Any]]
    mode: VectorMode

    def request(self, limit: int) -> dict[str, Any]:
        if self.mode.knn:
            return build_vector_knn_query(
                self.vector, self.filters, k=limit, num_candidates=self.mode.candidate_count(limit)
            )
        return {"query": build_vector_script_query(self.vector, self.filters)}

    @property
    def divisor(self) -> float:
        # cosine kNN 的 ES 分数已经是 (1 + cosine) / 2。
        return 1.0 if self.mode.knn else 2.0


def build_unit_vector_script_query(
    query_vector: Sequence[float],
    filters: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """使用脚本对指定图文单元精确打分。"""

    return build_vector_script_query(query_vector, filters)


def raise_on_shard_failures(result: Mapping[str, Any], context: str) -> None:
    failed = int((result.get("_shards") or {}).get("failed") or 0)
    if failed:
        raise ValueError(f"Elasticsearch shard failures during {context}: failed={failed}")


def _hit_to_chunk(
    hit: Mapping[str, Any],
    score: float,
) -> DocumentChunk:
    source = hit.get("_source") or {}
    metadata = dict(source.get(Field.METADATA_KEY.value) or {})
    metadata["_index_revision"] = source.get("content_revision", 0)
    chunk_type = source.get(Field.CHUNK_TYPE.value) or metadata.get("chunk_type")
    if chunk_type:
        metadata["chunk_type"] = chunk_type
    for name in ("parent_id", "source_chunk_id"):
        if source.get(name):
            metadata[name] = source[name]
    page_content = source.get(Field.CONTENT_KEY.value) or ""
    if chunk_type == "qa":
        question = source.get(Field.QUESTION.value, "")
        answer = source.get(Field.ANSWER.value, "")
        page_content = f"question: {question}\nanswer: {answer}"
        metadata.update(chunk_type="qa", question=question, answer=answer)
    # Carry unit identity through metadata so the service layer can fold units
    # back to chunks. Underscore-prefixed keys are internal and never emitted.
    for src_key, meta_key in (
        (Field.UNIT_ID.value, "_unit_id"),
        (Field.UNIT_KIND.value, "_unit_kind"),
        (Field.CHUNK_ID.value, "_chunk_id"),
        (Field.RETURN_CHUNK_ID.value, "_return_chunk_id"),
        (Field.ASSET_FILE_ID.value, "_asset_file_id"),
    ):
        value = source.get(src_key)
        if value is not None:
            metadata[meta_key] = value
    metadata["score"] = score
    return DocumentChunk(page_content=page_content, metadata=metadata)


def vector_hits_to_chunks(
    result: Mapping[str, Any],
    score_threshold: float | None,
    *,
    divisor: float = 2.0,
) -> list[DocumentChunk]:
    raise_on_shard_failures(result, "vector search")
    chunks = []
    for hit in (result.get("hits") or {}).get("hits", []):
        score = float(hit.get("_score") or 0) / divisor
        if score_threshold is None or score > score_threshold:
            chunks.append(_hit_to_chunk(hit, score))
    return chunks


def full_text_hits_to_chunks(
    result: Mapping[str, Any],
    score_threshold: float | None,
) -> list[DocumentChunk]:
    raise_on_shard_failures(result, "full text search")
    hits = result.get("hits") or {}
    max_score = float(hits.get("max_score") or 1)
    chunks = []
    for hit in hits.get("hits", []):
        score = float(hit.get("_score") or 0) / max_score
        if score_threshold is None or score > score_threshold:
            chunks.append(_hit_to_chunk(hit, score))
    return chunks


def build_parent_lookup_query(parent_ids: Sequence[str]) -> dict[str, Any]:
    return {"bool": {"must": [{"terms": {Field.DOC_ID.value: list(parent_ids)}}]}}


def merge_parent_chunks(
    chunks: list[DocumentChunk],
    parent_hits: Sequence[Mapping[str, Any]],
) -> list[DocumentChunk]:
    parent_map: dict[str, DocumentChunk] = {}
    for hit in parent_hits:
        source = hit.get("_source") or {}
        metadata = dict(source.get(Field.METADATA_KEY.value) or {})
        parent_map[str(metadata.get("doc_id") or "")] = DocumentChunk(
            page_content=source.get(Field.CONTENT_KEY.value) or "",
            metadata=metadata,
        )
    resolved: list[DocumentChunk] = []
    seen_parents: set[str] = set()
    for chunk in chunks:
        metadata = chunk.metadata or {}
        if metadata.get("chunk_type") != "child" or not metadata.get("parent_id"):
            resolved.append(chunk)
            continue
        parent_id = str(metadata["parent_id"])
        if parent_id in seen_parents:
            continue
        seen_parents.add(parent_id)
        parent = parent_map.get(parent_id)
        if parent is None:
            resolved.append(chunk)
            continue
        parent.metadata.update(score=metadata.get("score", 0), chunk_type="parent")
        resolved.append(parent)
    return resolved


__all__ = [
    "VectorQuery",
    "build_chunk_record_filter",
    "build_filter_clauses",
    "build_full_text_query",
    "build_parent_lookup_query",
    "build_unit_filter_clauses",
    "build_vector_knn_query",
    "build_vector_script_query",
    "full_text_hits_to_chunks",
    "merge_parent_chunks",
    "normalize_vector",
    "vector_hits_to_chunks",
]
