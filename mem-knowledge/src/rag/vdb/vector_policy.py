"""向量字段的写入能力由集群版本决定，检索能力以当前物理索引为准。"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

Version = tuple[int, int]


def es_version(info: Mapping[str, Any]) -> Version:
    major, minor, *_ = info["version"]["number"].split(".")
    return int(major), int(minor)


def dense_vector_mapping(version: Version, dims: int) -> dict[str, Any]:
    storage_limit = 4096 if version >= (8, 11) else 2048
    if not 1 <= dims <= storage_limit:
        raise ValueError(f"ES {version} 无法存储 {dims} 维向量，上限 {storage_limit}")
    # 旧版只使用正式支持的索引维度，避免依赖预览功能。
    limit = storage_limit if version >= (8, 10) else 1024
    indexed = version >= (8, 0) and dims <= limit
    mapping = {"type": "dense_vector", "dims": dims, "index": indexed}
    if indexed:
        mapping["similarity"] = "cosine"
    return mapping


def vector_field(result: Mapping[str, Any], index: str) -> dict[str, Any]:
    fields = result[index]["mappings"]
    return fields.get("vector", {}).get("mapping", {}).get("vector", {})


def supports_hnsw(field: Mapping[str, Any]) -> bool:
    options = field.get("index_options") or {}
    return (
        field.get("type") == "dense_vector"
        and field.get("index") is True
        and field.get("element_type", "float") == "float"
        and field.get("similarity", "cosine") == "cosine"
        and options.get("type", "hnsw") in {"hnsw", "int8_hnsw", "int4_hnsw", "bbq_hnsw"}
    )


@dataclass(frozen=True)
class VectorMode:
    reason: str
    candidates: int | None = None

    @property
    def knn(self) -> bool:
        return self.reason == "hnsw"

    def candidate_count(self, k: int) -> int:
        requested = self.candidates if self.candidates is not None else max(100, k * 10)
        return min(10_000, max(k, requested))


class VectorSearchPolicy:
    """每个运行实例按物理索引名缓存映射，切换索引后自然重新取值。"""

    def __init__(self, mode: str, candidates: int | None):
        self.mode = mode
        self.candidates = candidates
        self._version: Version | None = None
        self._fields: dict[str, tuple[float, dict[str, Any]]] = {}

    async def resolve(self, client: Any, index: str, dims: int) -> VectorMode:
        if self.mode != "knn":
            return VectorMode("configured_script")
        if self._version is None:
            self._version = es_version(await client.info())
        if self._version < (8, 4):
            return VectorMode("es_version")
        cached = self._fields.get(index)
        if cached and cached[0] > time.monotonic():
            field = cached[1]
        else:
            result = await client.indices.get_field_mapping(
                index=index, fields="vector", include_defaults=True
            )
            field = vector_field(result, index)
            if len(self._fields) >= 512:
                self._fields.pop(next(iter(self._fields)))
            self._fields[index] = (time.monotonic() + 60, field)
        if field.get("dims") is not None and dims != field["dims"]:
            raise ValueError(
                f"查询向量与索引维度不一致 index={index} query={dims} field={field['dims']}"
            )
        if not supports_hnsw(field):
            return VectorMode("mapping")
        return VectorMode("hnsw", self.candidates)
