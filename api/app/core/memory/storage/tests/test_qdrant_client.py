"""Qdrant provider: compiler contracts, local-mode behavior and factory gating."""

import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import grpc
import httpx
import pytest
from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from app.core.config import settings
from app.core.memory.storage.enums import (
    BackendType,
    MemoryNodeType,
    StorageBackendType,
)
from app.core.memory.storage.exceptions import UnsupportedQueryError
from app.core.memory.storage.models import (
    CoalesceProjectionField,
    FilterCondition,
    FilterOperator,
    NodeFilter,
    NodeProjection,
    NodeSort,
    ProjectionField,
    SortDirection,
    SortField,
    StorageReadResult,
)
from app.core.memory.storage.outbox.clients import ProjectionClients, project_event
from app.core.memory.storage.outbox.types import ClaimedEvent
from app.core.memory.storage.provider.elasticsearch.index.definitions import (
    EMBEDDING_FIELDS,
    FULLTEXT_FIELDS,
    INDEX_DEFINITIONS,
)
from app.core.memory.storage.provider.factory import BackendFactory
from app.core.memory.storage.provider.qdrant.client import QdrantClient, check_server_version
from app.core.memory.storage.provider.qdrant.compiler.filter_compiler import (
    compile_qdrant_filter,
)
from app.core.memory.storage.provider.qdrant.compiler.projection_compiler import (
    compile_qdrant_projection,
)
from app.core.memory.storage.provider.qdrant.compiler.sort_compiler import (
    sort_qdrant_payloads,
)
from app.core.memory.storage.provider.qdrant.config import (
    build_qdrant_client_config,
    get_qdrant_embedding_dimensions,
)
from app.core.memory.storage.provider.qdrant.schema import (
    FULLTEXT_FIELD,
    FULLTEXT_INDEX,
    TENANT_FIELD,
    ensure_collections,
    get_collection_name,
    get_payload_index_schemas,
    to_point_id,
)
from app.core.memory.storage.provider.qdrant.serialization import analyze_fulltext
from app.core.memory.storage.tests.elasticsearch_test_definitions import (
    TEST_INDEX_DEFINITION,
    TEST_INDEX_LABEL,
)

DIMENSION = 1024
API_ROOT = Path(__file__).resolve().parents[5]

pytestmark = pytest.mark.filterwarnings(
    "ignore:Payload indexes have no effect in the local Qdrant:UserWarning"
)


def unit_vector(axis: int) -> list[float]:
    vector = [0.0] * DIMENSION
    vector[axis] = 1.0
    return vector


@pytest.fixture
def registered_test_label(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register the test-only label with filterable scalar fields."""
    definition = replace(
        TEST_INDEX_DEFINITION,
        mappings={
            **TEST_INDEX_DEFINITION.mappings,
            "properties": {
                **TEST_INDEX_DEFINITION.mappings["properties"],
                "id": {"type": "keyword"},
                "end_user_id": {"type": "keyword"},
                "category": {"type": "keyword"},
                "rank": {"type": "long"},
                "weight": {"type": "float"},
                "created_at": {"type": "date"},
                "delete_at": {"type": "date"},
            },
        },
    )
    monkeypatch.setitem(INDEX_DEFINITIONS, TEST_INDEX_LABEL, definition)
    monkeypatch.setitem(EMBEDDING_FIELDS, TEST_INDEX_LABEL, "embedding")
    monkeypatch.setitem(FULLTEXT_FIELDS, TEST_INDEX_LABEL, ("content", "tags"))


@pytest.fixture
async def local_client(registered_test_label: None):
    client = QdrantClient(dimensions=(DIMENSION,))
    client.client = AsyncQdrantClient(location=":memory:")
    await ensure_collections(client.client, client.dimensions, (TEST_INDEX_LABEL,))
    yield client
    await client.close()


NODES = (
    {"id": "n1", "end_user_id": "u1", "category": "a", "rank": 3, "weight": 0.5,
     "content": "我喜欢小米SU7这台车", "tags": ["car"],
     "created_at": datetime(2026, 1, 1, tzinfo=UTC), "embedding": unit_vector(0)},
    {"id": "n2", "end_user_id": "u1", "category": "b", "rank": 1, "weight": 1.5,
     "content": "The user plans to buy a new electric car next year",
     "created_at": datetime(2026, 2, 1, tzinfo=UTC), "embedding": unit_vector(1)},
    {"id": "n3", "end_user_id": "u1", "category": None, "rank": 2,
     "content": "周末去公园散步", "created_at": datetime(2026, 3, 1, tzinfo=UTC)},
    {"id": "n4", "end_user_id": "u2", "category": "a", "rank": 9,
     "content": "小米SU7 car car car", "embedding": unit_vector(0)},
)


async def seed(client: QdrantClient) -> None:
    for node in NODES:
        await client.save_node(TEST_INDEX_LABEL, dict(node))


async def ids(client: QdrantClient, node_filter: NodeFilter, sort: NodeSort | None = None) -> list[str]:
    result = await client.get_node(
        TEST_INDEX_LABEL,
        node_filter,
        NodeProjection(fields=("id",)),
        sort,
    )
    return [item.data["id"] for item in result.items]


# --------------------------------------------------------------------------- compiler


def test_filter_compiler_maps_and_or_groups() -> None:
    compiled = compile_qdrant_filter(
        NodeFilter.all_of(
            FilterCondition(field="end_user_id", value="u1"),
            NodeFilter.any_of(
                FilterCondition(field="rank", operator=FilterOperator.GTE, value=2),
                FilterCondition(field="category", operator=FilterOperator.IN, value=("a", "b")),
            ),
        )
    )

    assert compiled == models.Filter(
        must=[
            models.FieldCondition(key="end_user_id", match=models.MatchValue(value="u1")),
            models.Filter(
                should=[
                    models.FieldCondition(key="rank", range=models.Range(gte=2)),
                    models.FieldCondition(key="category", match=models.MatchAny(any=["a", "b"])),
                ]
            ),
        ]
    )


def test_filter_compiler_null_and_negative_semantics_match_elasticsearch() -> None:
    is_empty = models.IsEmptyCondition(is_empty=models.PayloadField(key="delete_at"))

    assert compile_qdrant_filter(NodeFilter.eq("delete_at", None)).must == [is_empty]
    assert compile_qdrant_filter(
        NodeFilter.all_of(FilterCondition(field="delete_at", operator=FilterOperator.EXISTS, value=True))
    ).must == [models.Filter(must_not=[is_empty])]
    assert compile_qdrant_filter(
        NodeFilter.all_of(FilterCondition(field="delete_at", operator=FilterOperator.NE, value="x"))
    ).must == [
        models.Filter(must_not=[
            is_empty,
            models.FieldCondition(key="delete_at", match=models.MatchValue(value="x")),
        ])
    ]


def test_filter_compiler_uses_ranges_for_floats_and_datetimes() -> None:
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    compiled = compile_qdrant_filter(
        NodeFilter.all_of(
            FilterCondition(field="weight", value=0.5),
            FilterCondition(field="created_at", operator=FilterOperator.LT, value=moment),
            FilterCondition(field="created_at", operator=FilterOperator.GT, value="2025-01-01T00:00:00Z"),
        )
    )

    assert compiled.must == [
        models.FieldCondition(key="weight", range=models.Range(gte=0.5, lte=0.5)),
        models.FieldCondition(key="created_at", range=models.DatetimeRange(lt=moment)),
        models.FieldCondition(
            key="created_at",
            range=models.DatetimeRange(gt="2025-01-01T00:00:00Z"),
        ),
    ]


def test_filter_compiler_rejects_unsupported_values() -> None:
    with pytest.raises(ValueError, match="unsupported Qdrant match value"):
        compile_qdrant_filter(NodeFilter.eq("payload", {"nested": 1}))


@pytest.mark.parametrize("mapped", ["keyword", "text"])
def test_filter_compiler_rejects_ranges_on_string_fields(mapped: str) -> None:
    node_filter = NodeFilter.all_of(FilterCondition(field="name", operator=FilterOperator.GT, value="a"))

    with pytest.raises(UnsupportedQueryError, match=f"range on {mapped} field 'name'"):
        compile_qdrant_filter(node_filter, {"name": mapped}, MemoryNodeType.STATEMENT)


def test_filter_compiler_picks_range_type_from_mapping() -> None:
    types = {"rank": "long", "created_at": "date"}
    compiled = compile_qdrant_filter(
        NodeFilter.all_of(
            FilterCondition(field="rank", operator=FilterOperator.GTE, value=2),
            FilterCondition(field="created_at", operator=FilterOperator.LT, value="2026-01-01T00:00:00Z"),
        ),
        types,
    )

    assert compiled.must == [
        models.FieldCondition(key="rank", range=models.Range(gte=2)),
        models.FieldCondition(
            key="created_at",
            range=models.DatetimeRange(lt=datetime(2026, 1, 1, tzinfo=UTC)),
        ),
    ]
    with pytest.raises(ValueError, match="numeric field 'rank'"):
        compile_qdrant_filter(
            NodeFilter.all_of(FilterCondition(field="rank", operator=FilterOperator.LT, value="2026-01-01")),
            types,
        )


def test_filter_compiler_matches_numbers_on_keyword_fields_as_strings() -> None:
    types = {"id": "keyword"}
    compiled = compile_qdrant_filter(
        NodeFilter.all_of(
            FilterCondition(field="id", value=123),
            FilterCondition(field="id", operator=FilterOperator.IN, value=(1, "2")),
        ),
        types,
    )

    assert compiled.must == [
        models.FieldCondition(key="id", match=models.MatchValue(value="123")),
        models.FieldCondition(key="id", match=models.MatchAny(any=["1", "2"])),
    ]


def test_projection_compiler_fetches_sort_fields_and_skips_virtual_score() -> None:
    projection = NodeProjection(
        fields=(
            "id",
            "score",
            ProjectionField(field="name", alias="title"),
            CoalesceProjectionField(fields=("a", "b"), alias="ab"),
        )
    )

    assert compile_qdrant_projection(None) is True
    assert compile_qdrant_projection(projection, virtual_fields={"score"}) == [
        "id", "name", "a", "b",
    ]
    assert compile_qdrant_projection(
        NodeProjection(fields=("id",)),
        node_sort=NodeSort.desc("rank"),
    ) == ["id", "rank"]
    assert compile_qdrant_projection(
        NodeProjection(fields=("score",)),
        virtual_fields={"score"},
    ) is False


def test_sort_compiler_supports_multiple_keys_with_missing_last() -> None:
    payloads = [
        {"id": "1", "group": "b", "rank": 1},
        {"id": "2", "group": "a", "rank": 5},
        {"id": "3", "group": "a"},
        {"id": "4", "group": "a", "rank": 7},
        {"id": "5", "rank": 9},
    ]
    sort = NodeSort(
        fields=(
            SortField(field="group", direction=SortDirection.ASC),
            SortField(field="rank", direction=SortDirection.DESC),
        )
    )

    assert [item["id"] for item in sort_qdrant_payloads(payloads, sort)] == [
        "4", "2", "3", "1", "5",
    ]
    assert sort_qdrant_payloads(payloads, None) is payloads


# --------------------------------------------------------------------------- schema / config


def test_analyze_fulltext_rewrites_cjk_runs_as_bigrams() -> None:
    assert analyze_fulltext("我喜欢小米SU7这台车") == "我喜 喜欢 欢小 小米 SU7 这台 台车"
    assert analyze_fulltext("喝 coffee, 茶!") == "喝 coffee, 茶 !"
    assert analyze_fulltext("  plain   English text ") == "plain English text"
    assert analyze_fulltext("ひらがな한국어") == "ひら らが がな な한 한국 국어"


def test_point_ids_are_deterministic_uuids() -> None:
    point_id = to_point_id("df1e7ddf705c4ba1ae81f3b6ed069b80")

    assert UUID(point_id).version == 5
    assert point_id == to_point_id("df1e7ddf705c4ba1ae81f3b6ed069b80")
    assert point_id != to_point_id("other")


def test_collection_names_follow_index_definitions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "QDRANT_COLLECTION_PREFIX", "mb_")

    assert get_collection_name(MemoryNodeType.STATEMENT) == "mb_statement"
    assert get_collection_name(MemoryNodeType.RAG_MEMORY) == "mb_rag_memory"


def test_payload_indexes_cover_mapped_scalars_and_tenant() -> None:
    schemas = get_payload_index_schemas(MemoryNodeType.STATEMENT)

    assert schemas["id"] == models.PayloadSchemaType.KEYWORD
    assert schemas["created_at"] == models.PayloadSchemaType.DATETIME
    assert schemas["access_count"] == models.PayloadSchemaType.INTEGER
    assert schemas["importance_score"] == models.PayloadSchemaType.FLOAT
    assert schemas["is_permanent"] == models.PayloadSchemaType.BOOL
    assert schemas[TENANT_FIELD].is_tenant is True
    # Raw text fields are not indexed one by one: they are joined into the
    # BM25-scored full-text field.
    assert "statement" not in schemas
    assert "temporal_info" not in schemas
    assert schemas[FULLTEXT_FIELD] == FULLTEXT_INDEX
    assert FULLTEXT_INDEX.scoring.type == models.TextScoringType.BM25
    assert FULLTEXT_INDEX.tokenizer == models.TokenizerType.WORD
    assert FULLTEXT_FIELD not in get_payload_index_schemas(MemoryNodeType.ASSISTANT_ORIGINAL)


def test_embedding_dimensions_are_parsed_and_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "QDRANT_EMBEDDING_DIMENSIONS", " 1024, 1536,1024 ")
    assert get_qdrant_embedding_dimensions() == (1024, 1536)

    monkeypatch.setattr(settings, "QDRANT_EMBEDDING_DIMENSIONS", "1000")
    with pytest.raises(ValueError, match="unsupported Qdrant embedding dimension"):
        get_qdrant_embedding_dimensions()

    monkeypatch.setattr(settings, "QDRANT_EMBEDDING_DIMENSIONS", "")
    with pytest.raises(ValueError, match="at least one dimension"):
        get_qdrant_embedding_dimensions()


def test_client_config_reads_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "QDRANT_URL", "http://qdrant:6333")
    monkeypatch.setattr(settings, "QDRANT_API_KEY", "")
    monkeypatch.setattr(settings, "QDRANT_TIMEOUT", 7)
    monkeypatch.setattr(settings, "QDRANT_PREFER_GRPC", True)
    assert build_qdrant_client_config() == {
        "url": "http://qdrant:6333",
        "timeout": 7,
        "grpc_port": settings.QDRANT_GRPC_PORT,
        "prefer_grpc": True,
    }

    monkeypatch.setattr(settings, "QDRANT_API_KEY", "secret")
    assert build_qdrant_client_config()["api_key"] == "secret"


# --------------------------------------------------------------------------- local mode


async def test_local_crud_roundtrip_and_payload_layout(local_client: QdrantClient) -> None:
    await seed(local_client)

    record = (await local_client.client.retrieve(
        get_collection_name(TEST_INDEX_LABEL),
        [to_point_id("n1")],
        with_vectors=True,
    ))[0]
    assert record.payload["id"] == "n1"
    assert record.payload["created_at"] == "2026-01-01T00:00:00Z"
    assert record.payload[FULLTEXT_FIELD] == "我喜 喜欢 欢小 小米 SU7 这台 台车\ncar"
    assert "embedding" not in record.payload
    assert record.vector["embedding"][0] == pytest.approx(1.0)

    result = await local_client.get_node(TEST_INDEX_LABEL, NodeFilter.eq("id", "n2"))
    assert result.backend == BackendType.QDRANT
    assert result.total == 1
    assert result.items[0].data["rank"] == 1
    # The internal full-text field never leaks into read results.
    assert FULLTEXT_FIELD not in result.items[0].data


async def test_local_filters_match_elasticsearch_semantics(local_client: QdrantClient) -> None:
    await seed(local_client)
    sort = NodeSort.asc("id")

    assert await ids(local_client, NodeFilter.eq("end_user_id", "u1"), sort) == ["n1", "n2", "n3"]
    assert await ids(local_client, NodeFilter.eq("category", None), sort) == ["n3"]
    assert await ids(
        local_client,
        NodeFilter.all_of(FilterCondition(field="category", operator=FilterOperator.NE, value="a")),
        sort,
    ) == ["n2"]
    assert await ids(
        local_client,
        NodeFilter.all_of(FilterCondition(field="category", operator=FilterOperator.NOT_IN, value=("b",))),
        sort,
    ) == ["n1", "n4"]
    assert await ids(
        local_client,
        NodeFilter.all_of(FilterCondition(field="rank", operator=FilterOperator.IN, value=(1, 9))),
        sort,
    ) == ["n2", "n4"]
    assert await ids(
        local_client,
        NodeFilter.all_of(FilterCondition(field="weight", value=1.5)),
        sort,
    ) == ["n2"]
    assert await ids(
        local_client,
        NodeFilter.all_of(
            FilterCondition(
                field="created_at",
                operator=FilterOperator.GTE,
                value=datetime(2026, 2, 1, tzinfo=UTC),
            )
        ),
        sort,
    ) == ["n2", "n3"]
    assert await ids(
        local_client,
        NodeFilter.any_of(
            FilterCondition(field="end_user_id", value="u2"),
            FilterCondition(field="rank", operator=FilterOperator.LT, value=2),
        ),
        sort,
    ) == ["n2", "n4"]


async def test_local_get_node_sorts_and_projects(local_client: QdrantClient) -> None:
    await seed(local_client)

    result = await local_client.get_node(
        TEST_INDEX_LABEL,
        NodeFilter.eq("end_user_id", "u1"),
        NodeProjection(fields=(ProjectionField(field="id", alias="node_id"),)),
        NodeSort.desc("rank"),
    )

    assert [item.data for item in result.items] == [
        {"node_id": "n1"}, {"node_id": "n3"}, {"node_id": "n2"},
    ]


async def test_local_update_node_sets_payload_and_vectors(local_client: QdrantClient) -> None:
    await seed(local_client)

    result = await local_client.update_node(
        TEST_INDEX_LABEL,
        {"category": "z", "embedding": unit_vector(2)},
        NodeFilter.eq("end_user_id", "u1"),
    )

    assert result.affected_count == 3
    assert await ids(local_client, NodeFilter.eq("category", "z"), NodeSort.asc("id")) == ["n1", "n2", "n3"]
    found = await local_client.search_by_embedding(
        TEST_INDEX_LABEL,
        NodeFilter.eq("category", "z"),
        unit_vector(2),
        limit=3,
        projection=NodeProjection(fields=("id", "score")),
    )
    assert {item.data["id"] for item in found.items} == {"n1", "n2", "n3"}
    assert all(item.data["score"] == pytest.approx(1.0) for item in found.items)

    missing = await local_client.update_node(TEST_INDEX_LABEL, {"category": "y"}, NodeFilter.eq("id", "none"))
    assert missing.affected_count == 0


async def test_local_numeric_id_is_stored_and_matched_as_string(local_client: QdrantClient) -> None:
    await local_client.save_node(TEST_INDEX_LABEL, {"id": 123, "end_user_id": "u9"})

    record = (await local_client.client.retrieve(
        get_collection_name(TEST_INDEX_LABEL), [to_point_id(123)],
    ))[0]
    assert record.payload["id"] == "123"
    for value in (123, "123"):
        assert await ids(local_client, NodeFilter.eq("id", value)) == ["123"]
        assert await ids(
            local_client,
            NodeFilter.all_of(FilterCondition(field="id", operator=FilterOperator.IN, value=(value,))),
        ) == ["123"]


async def test_local_delete_node_draft_and_hard(local_client: QdrantClient) -> None:
    await seed(local_client)

    draft = await local_client.delete_node(TEST_INDEX_LABEL, NodeFilter.eq("end_user_id", "u1"), draft=True)
    assert draft.affected_count == 3
    # Already soft-deleted nodes are not stamped twice.
    again = await local_client.delete_node(TEST_INDEX_LABEL, NodeFilter.eq("end_user_id", "u1"), draft=True)
    assert again.affected_count == 0
    soft_deleted = await local_client.get_node(
        TEST_INDEX_LABEL,
        NodeFilter.all_of(FilterCondition(field="delete_at", operator=FilterOperator.EXISTS, value=True)),
    )
    assert soft_deleted.total == 3

    hard = await local_client.delete_node(TEST_INDEX_LABEL, NodeFilter.eq("id", "n1"))
    assert hard.affected_count == 1
    assert await ids(local_client, NodeFilter.eq("end_user_id", "u1"), NodeSort.asc("id")) == ["n2", "n3"]


async def test_local_search_by_embedding_scores_and_filters(local_client: QdrantClient) -> None:
    await seed(local_client)

    result = await local_client.search_by_embedding(
        TEST_INDEX_LABEL,
        NodeFilter.eq("end_user_id", "u1"),
        unit_vector(0),
        limit=5,
        projection=NodeProjection(fields=("id", "score")),
    )

    assert [item.data["id"] for item in result.items] == ["n1", "n2"]
    assert result.items[0].data["score"] == pytest.approx(1.0)
    assert result.items[1].data["score"] == pytest.approx(0.0)
    assert (await local_client.search_by_embedding(
        TEST_INDEX_LABEL, NodeFilter.eq("end_user_id", "u1"), [0.0] * DIMENSION, limit=5,
    )).total == 0


async def test_local_search_by_embedding_validates_input(local_client: QdrantClient) -> None:
    node_filter = NodeFilter.eq("end_user_id", "u1")

    with pytest.raises(ValueError, match="not configured"):
        await local_client.search_by_embedding(TEST_INDEX_LABEL, node_filter, [1.0] * 1536, limit=1)
    with pytest.raises(ValueError, match="unsupported embedding dimension"):
        await local_client.search_by_embedding(TEST_INDEX_LABEL, node_filter, [1.0, 0.0], limit=1)
    with pytest.raises(ValueError, match="search limit"):
        await local_client.search_by_embedding(TEST_INDEX_LABEL, node_filter, unit_vector(0), limit=0)
    with pytest.raises(UnsupportedQueryError):
        await local_client.search_by_embedding(MemoryNodeType.CONVERSATION, node_filter, unit_vector(0), limit=1)
    with pytest.raises(UnsupportedQueryError):
        await local_client.search_by_fulltext(MemoryNodeType.CONVERSATION, node_filter, "text", limit=1)


async def test_local_save_rejects_unconfigured_dimension(local_client: QdrantClient) -> None:
    with pytest.raises(ValueError, match="QDRANT_EMBEDDING_DIMENSIONS"):
        await local_client.save_node(
            TEST_INDEX_LABEL,
            {"id": "n9", "embedding": [1.0] * 1536},
        )


async def test_existing_collection_without_configured_vector_fails_fast(local_client: QdrantClient) -> None:
    with pytest.raises(RuntimeError, match="recreate the collection"):
        await ensure_collections(local_client.client, (DIMENSION, 1536), (TEST_INDEX_LABEL,))


# --------------------------------------------------------------------------- full-text


async def test_local_fulltext_ranks_with_bm25_and_respects_filter(local_client: QdrantClient) -> None:
    await seed(local_client)

    result = await local_client.search_by_fulltext(
        TEST_INDEX_LABEL,
        NodeFilter.eq("end_user_id", "u1"),
        "  小米 car  ",
        limit=10,
        projection=NodeProjection(fields=("id", "score")),
    )

    found = [item.data["id"] for item in result.items]
    # n4 matches best but belongs to another tenant.
    assert "n4" not in found
    assert set(found) == {"n1", "n2"}
    assert all(item.data["score"] > 0 for item in result.items)
    assert result.items[0].data["score"] >= result.items[-1].data["score"]

    empty = await local_client.search_by_fulltext(
        TEST_INDEX_LABEL, NodeFilter.eq("end_user_id", "u1"), "   ", limit=10,
    )
    assert empty.total == 0
    with pytest.raises(ValueError, match="string"):
        await local_client.search_by_fulltext(TEST_INDEX_LABEL, NodeFilter.eq("id", "n1"), 1, limit=1)


async def test_local_update_node_reindexes_fulltext(local_client: QdrantClient) -> None:
    await seed(local_client)
    node_filter = NodeFilter.eq("end_user_id", "u1")

    await local_client.update_node(TEST_INDEX_LABEL, {"content": "喜欢喝咖啡"}, NodeFilter.eq("id", "n3"))
    hits = await local_client.search_by_fulltext(
        TEST_INDEX_LABEL, node_filter, "咖啡", limit=5, projection=NodeProjection(fields=("id",)),
    )
    assert [item.data["id"] for item in hits.items] == ["n3"]
    assert (await local_client.search_by_fulltext(TEST_INDEX_LABEL, node_filter, "公园", limit=5)).total == 0

    # Clearing every full-text field drops the point from text search.
    await local_client.update_node(TEST_INDEX_LABEL, {"content": None}, NodeFilter.eq("id", "n3"))
    assert (await local_client.search_by_fulltext(TEST_INDEX_LABEL, node_filter, "咖啡", limit=5)).total == 0


async def test_save_node_joins_fulltext_fields_and_splits_vectors() -> None:
    client = QdrantClient(dimensions=(DIMENSION,))
    client.client = Mock(upsert=AsyncMock())

    await client.save_node(
        MemoryNodeType.EXTRACTED_ENTITY,
        {
            "id": "e1",
            "name": "小米SU7",
            "aliases": ["SU7", "Xiaomi car"],
            "description": "",
            "name_embedding": unit_vector(3),
            FULLTEXT_FIELD: "caller value is ignored",
        },
    )

    point = client.client.upsert.await_args.kwargs["points"][0]
    assert point.id == to_point_id("e1")
    assert point.payload["id"] == "e1"
    assert point.payload[FULLTEXT_FIELD] == "小米 SU7\nSU7\nXiaomi car"
    assert "name_embedding" not in point.payload
    assert point.vector == {"name_embedding": unit_vector(3)}


async def test_search_by_fulltext_sends_text_query() -> None:
    client = QdrantClient(dimensions=(DIMENSION,))
    client.client = Mock(
        query_points=AsyncMock(
            return_value=Mock(
                points=[Mock(score=2.5, payload={"id": "s1", "statement": "我喜欢小米SU7"})]
            )
        )
    )
    node_filter = NodeFilter.eq("end_user_id", "u1")

    result = await client.search_by_fulltext(
        MemoryNodeType.STATEMENT,
        node_filter,
        "小米",
        limit=10,
        projection=NodeProjection(fields=("id", "score")),
    )

    kwargs = client.client.query_points.await_args.kwargs
    assert kwargs["using"] == FULLTEXT_FIELD
    assert kwargs["query"] == models.TextQuery(text="小米")
    assert kwargs["query_filter"] == compile_qdrant_filter(node_filter)
    assert kwargs["with_payload"] == ["id"]
    assert kwargs["limit"] == 10
    assert [item.data for item in result.items] == [{"id": "s1", "score": 2.5}]


async def test_client_requires_connection() -> None:
    client = QdrantClient(dimensions=(DIMENSION,))
    with pytest.raises(RuntimeError, match="not connected"):
        await client.health()


# --------------------------------------------------------------------------- factory gating


class FakeClient:
    created: ClassVar[list[str]] = []

    def __init__(self, name: str) -> None:
        self.name = name

    async def close(self) -> None:
        return None


def fake_backend(name: str):
    class Fake(FakeClient):
        @classmethod
        async def create(cls):
            FakeClient.created.append(name)
            return cls(name)

    return Fake


@pytest.fixture
def fake_backends(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeClient.created = []
    monkeypatch.setattr(
        BackendFactory,
        "BACKENDS",
        {kind: fake_backend(kind.value) for kind in BackendType},
    )


async def test_factory_does_not_create_qdrant_unless_configured(
    monkeypatch: pytest.MonkeyPatch,
    fake_backends: None,
) -> None:
    monkeypatch.setattr(settings, "QDRANT_URL", "")
    monkeypatch.setattr(settings, "MEMORY_READ_BACKEND", "ELASTIC")

    factory = await BackendFactory.create()

    assert FakeClient.created == ["ELASTIC", "NEO4J"]
    with pytest.raises(RuntimeError, match="not initialized"):
        factory.get_client(BackendType.QDRANT)


async def test_factory_creates_qdrant_when_url_is_set(
    monkeypatch: pytest.MonkeyPatch,
    fake_backends: None,
) -> None:
    monkeypatch.setattr(settings, "QDRANT_URL", "http://qdrant:6333")
    monkeypatch.setattr(settings, "MEMORY_READ_BACKEND", "ELASTIC")

    factory = await BackendFactory.create()

    assert FakeClient.created == ["ELASTIC", "NEO4J", "QDRANT"]
    read = factory.get_read_client(MemoryNodeType.STATEMENT, StorageBackendType.VECTOR_MAIN_READ)
    assert read.name == "ELASTIC"


def failing_qdrant_backend():
    class Unavailable(FakeClient):
        @classmethod
        async def create(cls):
            raise ConnectionError("secret-host:6333 refused")

    return Unavailable


async def test_factory_starts_without_qdrant_mirror_when_it_is_down(
    monkeypatch: pytest.MonkeyPatch,
    fake_backends: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setitem(BackendFactory.BACKENDS, BackendType.QDRANT, failing_qdrant_backend())
    monkeypatch.setattr(settings, "QDRANT_URL", "http://qdrant:6333")
    monkeypatch.setattr(settings, "MEMORY_READ_BACKEND", "ELASTIC")

    factory = await BackendFactory.create()

    assert FakeClient.created == ["ELASTIC", "NEO4J"]
    assert factory.get_read_client(MemoryNodeType.STATEMENT, StorageBackendType.VECTOR_MAIN_READ).name == "ELASTIC"
    with pytest.raises(RuntimeError, match="not initialized"):
        factory.get_client(BackendType.QDRANT)
    assert "ConnectionError" in caplog.text
    assert "secret-host" not in caplog.text


async def test_factory_fails_fast_when_qdrant_serves_reads_and_is_down(
    monkeypatch: pytest.MonkeyPatch,
    fake_backends: None,
) -> None:
    monkeypatch.setitem(BackendFactory.BACKENDS, BackendType.QDRANT, failing_qdrant_backend())
    monkeypatch.setattr(settings, "QDRANT_URL", "http://qdrant:6333")
    monkeypatch.setattr(settings, "MEMORY_READ_BACKEND", "QDRANT")

    with pytest.raises(ConnectionError):
        await BackendFactory.create()


async def test_factory_routes_reads_to_qdrant_except_elastic_only_labels(
    monkeypatch: pytest.MonkeyPatch,
    fake_backends: None,
) -> None:
    monkeypatch.setattr(settings, "QDRANT_URL", "")
    monkeypatch.setattr(settings, "MEMORY_READ_BACKEND", "QDRANT")

    factory = await BackendFactory.create()

    assert FakeClient.created == ["ELASTIC", "NEO4J", "QDRANT"]
    for dim in (StorageBackendType.TEXT_MAIN_READ, StorageBackendType.VECTOR_MAIN_READ):
        assert factory.get_read_client(MemoryNodeType.STATEMENT, dim).name == "QDRANT"
    assert factory.get_read_client(
        MemoryNodeType.RAG_MEMORY,
        StorageBackendType.TEXT_MAIN_READ,
    ).name == "ELASTIC"
    assert factory.get_write_client(
        MemoryNodeType.STATEMENT,
        StorageBackendType.TEXT_MAIN_WRITE,
    ).name == "NEO4J"


# --------------------------------------------------------------------------- outbox projection


def claimed(operation: str) -> ClaimedEvent:
    return ClaimedEvent(uuid4(), 1, "Statement", "node-1", operation, 0, uuid4())


def outbox_clients(source: dict):
    neo = Mock(get_node=AsyncMock(return_value=StorageReadResult.from_items([source])))
    es = Mock(save_node=AsyncMock(), delete_node=AsyncMock())
    return neo, es


async def test_outbox_mirrors_to_qdrant_after_elasticsearch() -> None:
    source = {"id": "node-1", "statement": "current"}
    neo, es = outbox_clients(source)
    calls: list[str] = []
    es.save_node.side_effect = lambda *args: calls.append("es save")
    es.delete_node.side_effect = lambda *args, **kwargs: calls.append("es delete")
    qdrant = Mock(
        save_node=AsyncMock(side_effect=lambda *args: calls.append("qdrant save")),
        delete_node=AsyncMock(side_effect=lambda *args, **kwargs: calls.append("qdrant delete")),
    )
    get_qdrant = AsyncMock(return_value=qdrant)

    await project_event(claimed("upsert"), neo, es, check_claim=AsyncMock(), get_qdrant=get_qdrant)
    assert calls == ["es save", "qdrant save"]
    qdrant.save_node.assert_awaited_once_with(MemoryNodeType.STATEMENT, source)

    calls.clear()
    await project_event(claimed("delete"), neo, es, check_claim=AsyncMock(), get_qdrant=get_qdrant)
    assert calls == ["es delete", "qdrant delete"]
    qdrant.delete_node.assert_awaited_once_with(
        MemoryNodeType.STATEMENT,
        NodeFilter.eq("id", "node-1"),
        draft=False,
    )


@pytest.mark.parametrize("operation", ["upsert", "delete"])
async def test_outbox_qdrant_init_failure_does_not_fail_elasticsearch(
    operation: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    neo, es = outbox_clients({"id": "node-1"})
    get_qdrant = AsyncMock(side_effect=ConnectionError("secret-host:6333 refused"))

    await project_event(claimed(operation), neo, es, check_claim=AsyncMock(), get_qdrant=get_qdrant)

    assert es.save_node.await_count + es.delete_node.await_count == 1
    assert "Qdrant projection skipped" in caplog.text
    # Only the exception type is logged, never the SDK message.
    assert "secret-host" not in caplog.text


async def test_outbox_qdrant_write_failure_does_not_fail_elasticsearch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = {"id": "node-1", "statement": "current"}
    neo, es = outbox_clients(source)
    qdrant = Mock(save_node=AsyncMock(side_effect=TimeoutError("timed out")))

    await project_event(
        claimed("upsert"), neo, es, check_claim=AsyncMock(), get_qdrant=AsyncMock(return_value=qdrant),
    )

    es.save_node.assert_awaited_once_with(MemoryNodeType.STATEMENT, source)
    assert "TimeoutError" in caplog.text


async def test_projection_clients_skip_qdrant_for_the_batch_after_init_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "QDRANT_URL", "http://127.0.0.1:1")
    connect = AsyncMock(side_effect=ConnectionError("refused"))
    monkeypatch.setattr(QdrantClient, "connect", connect)

    async with ProjectionClients(request_timeout=5) as clients:
        assert await clients._qdrant_projection() is None
        assert await clients._qdrant_projection() is None
        assert clients.qdrant is None
    # Retried by the next batch, not on every event of this one.
    connect.assert_awaited_once()


async def test_outbox_without_qdrant_keeps_elastic_only_projection() -> None:
    source = {"id": "node-1", "statement": "current"}
    neo = Mock(get_node=AsyncMock(return_value=StorageReadResult.from_items([source])))
    es = Mock(save_node=AsyncMock(), delete_node=AsyncMock())

    await project_event(claimed("upsert"), neo, es, check_claim=AsyncMock())

    es.save_node.assert_awaited_once_with(MemoryNodeType.STATEMENT, source)


async def test_projection_clients_skip_qdrant_when_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "QDRANT_URL", "")
    monkeypatch.setattr(settings, "MEMORY_READ_BACKEND", "ELASTIC")

    async with ProjectionClients(request_timeout=5) as clients:
        assert await clients._qdrant_projection() is None
        assert clients.qdrant is None


# --------------------------------------------------------------------------- settings


def test_blank_qdrant_settings_fall_back_to_defaults() -> None:
    """env.example ships blank QDRANT_* values; importing settings must not fail."""
    env = {
        **os.environ,
        "QDRANT_URL": "",
        "QDRANT_API_KEY": "",
        "QDRANT_TIMEOUT": "",
        "QDRANT_GRPC_PORT": " ",
        "QDRANT_PREFER_GRPC": "",
        "QDRANT_COLLECTION_PREFIX": "",
        "QDRANT_EMBEDDING_DIMENSIONS": "",
    }
    script = (
        "from app.core.config import settings as s; "
        "print(repr((s.QDRANT_URL, s.QDRANT_TIMEOUT, s.QDRANT_GRPC_PORT, s.QDRANT_PREFER_GRPC, "
        "s.QDRANT_COLLECTION_PREFIX, s.QDRANT_EMBEDDING_DIMENSIONS)))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=API_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().splitlines()[-1] == repr(("", 30, 6334, False, "memory_", "1024"))


# --------------------------------------------------------------------------- schema reconcile


def collection_info(
        vectors: dict[str, models.VectorParams],
        payload_schema: dict[str, models.PayloadIndexInfo],
) -> Mock:
    info = Mock()
    info.config.params.vectors = vectors
    info.payload_schema = payload_schema
    return info


def schema_client(info: Mock) -> Mock:
    return Mock(
        collection_exists=AsyncMock(return_value=True),
        create_collection=AsyncMock(),
        get_collection=AsyncMock(return_value=info),
        create_payload_index=AsyncMock(),
        delete_payload_index=AsyncMock(),
    )


def index_info(schema: models.PayloadSchemaType | models.PayloadSchemaParams) -> models.PayloadIndexInfo:
    if isinstance(schema, models.PayloadSchemaType):
        return models.PayloadIndexInfo(data_type=schema, points=0)
    return models.PayloadIndexInfo(
        data_type=models.PayloadSchemaType(schema.type.value),
        params=schema,
        points=0,
    )


async def test_existing_collection_repairs_missing_and_outdated_payload_indexes() -> None:
    label = MemoryNodeType.STATEMENT
    expected = get_payload_index_schemas(label)
    existing = {field: index_info(schema) for field, schema in expected.items()}
    del existing[FULLTEXT_FIELD]
    existing[TENANT_FIELD] = index_info(models.PayloadSchemaType.KEYWORD)  # lost is_tenant
    client = schema_client(collection_info(
        {"statement_embedding": models.VectorParams(size=DIMENSION, distance=models.Distance.COSINE)},
        existing,
    ))

    await ensure_collections(client, (DIMENSION,), (label,))

    client.create_collection.assert_not_awaited()
    created = {call.kwargs["field_name"] for call in client.create_payload_index.await_args_list}
    assert created == {FULLTEXT_FIELD, TENANT_FIELD}
    deleted = {call.kwargs["field_name"] for call in client.delete_payload_index.await_args_list}
    assert deleted == {TENANT_FIELD}


async def test_existing_text_index_without_bm25_scoring_is_rebuilt() -> None:
    label = MemoryNodeType.STATEMENT
    existing = {field: index_info(schema) for field, schema in get_payload_index_schemas(label).items()}
    existing[FULLTEXT_FIELD] = index_info(FULLTEXT_INDEX.model_copy(update={"scoring": None}))
    client = schema_client(collection_info(
        {"statement_embedding": models.VectorParams(size=DIMENSION, distance=models.Distance.COSINE)},
        existing,
    ))

    await ensure_collections(client, (DIMENSION,), (label,))

    assert [call.kwargs["field_name"] for call in client.create_payload_index.await_args_list] == [FULLTEXT_FIELD]


@pytest.mark.parametrize(
    "params",
    [
        models.VectorParams(size=768, distance=models.Distance.COSINE),
        models.VectorParams(size=DIMENSION, distance=models.Distance.DOT),
    ],
)
async def test_existing_vector_with_wrong_size_or_distance_fails_fast(params: models.VectorParams) -> None:
    client = schema_client(collection_info({"statement_embedding": params}, {}))

    with pytest.raises(RuntimeError, match="unexpected size or distance"):
        await ensure_collections(client, (DIMENSION,), (MemoryNodeType.STATEMENT,))


class FakeRpcError(grpc.RpcError):
    def __init__(self, code: grpc.StatusCode) -> None:
        self._code = code

    def code(self) -> grpc.StatusCode:
        return self._code


@pytest.mark.parametrize(
    "error",
    [
        UnexpectedResponse(409, "Conflict", b"", httpx.Headers()),
        FakeRpcError(grpc.StatusCode.ALREADY_EXISTS),
    ],
    ids=["http-409", "grpc-already-exists"],
)
async def test_lost_creation_race_is_tolerated_on_both_transports(error: Exception) -> None:
    label = MemoryNodeType.CONVERSATION
    client = schema_client(collection_info({}, {}))
    client.collection_exists = AsyncMock(return_value=False)
    client.create_collection = AsyncMock(side_effect=error)

    await ensure_collections(client, (DIMENSION,), (label,))

    # The winner's schema is still verified and reconciled.
    client.get_collection.assert_awaited_once()
    assert client.create_payload_index.await_count == len(get_payload_index_schemas(label))


async def test_other_creation_errors_propagate() -> None:
    client = schema_client(collection_info({}, {}))
    client.collection_exists = AsyncMock(return_value=False)
    client.create_collection = AsyncMock(side_effect=FakeRpcError(grpc.StatusCode.UNAVAILABLE))

    with pytest.raises(FakeRpcError):
        await ensure_collections(client, (DIMENSION,), (MemoryNodeType.CONVERSATION,))


# --------------------------------------------------------------------------- type-aware filters


def test_filter_compiler_uses_mapped_field_types() -> None:
    types = {"weight": "float", "rank": "long", "created_at": "date", "category": "keyword"}
    compiled = compile_qdrant_filter(
        NodeFilter.all_of(
            FilterCondition(field="weight", value=1),
            FilterCondition(field="rank", value=1),
            FilterCondition(field="created_at", value="2026-01-01T08:00:00+08:00"),
            FilterCondition(field="weight", operator=FilterOperator.IN, value=(1, 2)),
            FilterCondition(field="rank", operator=FilterOperator.IN, value=(1, 2)),
        ),
        types,
    )
    instant = datetime(2026, 1, 1, tzinfo=UTC)

    assert compiled.must == [
        models.FieldCondition(key="weight", range=models.Range(gte=1, lte=1)),
        models.FieldCondition(key="rank", match=models.MatchValue(value=1)),
        models.FieldCondition(key="created_at", range=models.DatetimeRange(gte=instant, lte=instant)),
        models.Filter(should=[
            models.FieldCondition(key="weight", range=models.Range(gte=1, lte=1)),
            models.FieldCondition(key="weight", range=models.Range(gte=2, lte=2)),
        ]),
        models.FieldCondition(key="rank", match=models.MatchAny(any=[1, 2])),
    ]


async def test_local_filters_compare_by_mapped_type(local_client: QdrantClient) -> None:
    await seed(local_client)
    sort = NodeSort.asc("id")

    # Integer query against stored floats (weight is mapped as float).
    assert await ids(local_client, NodeFilter.eq("weight", 1.5), sort) == ["n2"]
    await local_client.update_node(TEST_INDEX_LABEL, {"weight": 1.0}, NodeFilter.eq("id", "n1"))
    assert await ids(local_client, NodeFilter.eq("weight", 1), sort) == ["n1"]
    assert await ids(
        local_client,
        NodeFilter.all_of(FilterCondition(field="weight", operator=FilterOperator.IN, value=(1, 7))),
        sort,
    ) == ["n1"]
    assert await ids(
        local_client,
        NodeFilter.all_of(FilterCondition(field="weight", operator=FilterOperator.NE, value=1)),
        sort,
    ) == ["n2"]

    # The same instant written with another UTC offset (created_at is a date).
    same_instant = "2026-01-01T08:00:00+08:00"
    assert await ids(local_client, NodeFilter.eq("created_at", same_instant), sort) == ["n1"]
    assert await ids(
        local_client,
        NodeFilter.all_of(FilterCondition(
            field="created_at",
            operator=FilterOperator.IN,
            value=(same_instant, datetime(2026, 2, 1)),
        )),
        sort,
    ) == ["n1", "n2"]
    assert await ids(
        local_client,
        NodeFilter.all_of(FilterCondition(field="created_at", operator=FilterOperator.NOT_IN, value=(same_instant,))),
        sort,
    ) == ["n2", "n3"]


# --------------------------------------------------------------------------- vector clears


async def test_local_update_node_clears_vector_explicitly(local_client: QdrantClient) -> None:
    await seed(local_client)
    tenant = NodeFilter.eq("end_user_id", "u1")

    await local_client.update_node(TEST_INDEX_LABEL, {"embedding": None}, NodeFilter.eq("id", "n1"))

    found = await local_client.search_by_embedding(
        TEST_INDEX_LABEL, tenant, unit_vector(0), limit=5, projection=NodeProjection(fields=("id",)),
    )
    assert [item.data["id"] for item in found.items] == ["n2"]
    # Omitting the field leaves the vector alone.
    await local_client.update_node(TEST_INDEX_LABEL, {"category": "x"}, NodeFilter.eq("id", "n2"))
    assert (await local_client.search_by_embedding(TEST_INDEX_LABEL, tenant, unit_vector(1), limit=5)).total == 1


async def test_local_update_to_other_dimension_drops_default_vector(
    registered_test_label: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(EMBEDDING_FIELDS, TEST_INDEX_LABEL, "embedding")
    client = QdrantClient(dimensions=(DIMENSION, 1536))
    client.client = AsyncQdrantClient(location=":memory:")
    await ensure_collections(client.client, client.dimensions, (TEST_INDEX_LABEL,))
    tenant = NodeFilter.eq("end_user_id", "u1")
    await client.save_node(TEST_INDEX_LABEL, {"id": "n1", "end_user_id": "u1", "embedding": unit_vector(0)})

    wide = [0.0] * 1536
    wide[0] = 1.0
    await client.update_node(TEST_INDEX_LABEL, {"embedding": wide}, NodeFilter.eq("id", "n1"))

    assert (await client.search_by_embedding(TEST_INDEX_LABEL, tenant, unit_vector(0), limit=5)).total == 0
    assert (await client.search_by_embedding(TEST_INDEX_LABEL, tenant, wide, limit=5)).total == 1
    await client.close()


# --------------------------------------------------------------------------- paging and pinned mutations


async def test_local_mutations_span_multiple_scroll_pages(
    local_client: QdrantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.core.memory.storage.provider.qdrant.client.SCROLL_BATCH_SIZE", 2)
    for index in range(5):
        await local_client.save_node(
            TEST_INDEX_LABEL,
            {"id": f"p{index}", "end_user_id": "pages", "content": f"page note {index}", "tags": ["old"]},
        )
    tenant = NodeFilter.eq("end_user_id", "pages")

    updated = await local_client.update_node(TEST_INDEX_LABEL, {"tags": ["fresh"]}, tenant)
    assert updated.affected_count == 5
    hits = await local_client.search_by_fulltext(TEST_INDEX_LABEL, tenant, "fresh", limit=10)
    assert hits.total == 5
    assert (await local_client.search_by_fulltext(TEST_INDEX_LABEL, tenant, "old", limit=10)).total == 0
    # The full-text field still carries the untouched content of each point.
    assert (await local_client.search_by_fulltext(TEST_INDEX_LABEL, tenant, "note", limit=10)).total == 5

    assert (await local_client.delete_node(TEST_INDEX_LABEL, tenant, draft=True)).affected_count == 5
    assert (await local_client.delete_node(TEST_INDEX_LABEL, tenant, draft=True)).affected_count == 0
    assert (await local_client.delete_node(TEST_INDEX_LABEL, tenant)).affected_count == 5
    assert (await local_client.get_node(TEST_INDEX_LABEL, tenant)).total == 0


async def test_local_mutations_keep_the_original_filter(local_client: QdrantClient) -> None:
    """A point that stops matching between scroll and write is not mutated."""
    await seed(local_client)
    stale = await local_client.client.retrieve(
        get_collection_name(TEST_INDEX_LABEL), [to_point_id("n4")], with_payload=True,
    )
    original_pages = local_client._scroll_pages

    async def pages_with_stale_point(label, query_filter, with_payload):
        async for page in original_pages(label, query_filter, with_payload):
            yield [*page, *stale]

    local_client._scroll_pages = pages_with_stale_point
    tenant = NodeFilter.eq("end_user_id", "u1")

    await local_client.update_node(TEST_INDEX_LABEL, {"category": "z", "content": "rewritten"}, tenant)
    await local_client.delete_node(TEST_INDEX_LABEL, tenant, draft=True)
    await local_client.delete_node(TEST_INDEX_LABEL, tenant)

    del local_client._scroll_pages
    survivor = (await local_client.get_node(TEST_INDEX_LABEL, NodeFilter.eq("id", "n4"))).items[0].data
    assert survivor["category"] == "a"
    assert survivor["content"] == "小米SU7 car car car"
    assert "delete_at" not in survivor


async def test_schema_setup_retries_transient_server_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.core.memory.storage.provider.qdrant.schema.SCHEMA_RETRY_DELAY", 0)
    info = collection_info({}, {})
    client = schema_client(info)
    client.get_collection = AsyncMock(side_effect=[
        UnexpectedResponse(500, "Internal Server Error", b"", httpx.Headers()),
        FakeRpcError(grpc.StatusCode.UNAVAILABLE),
        info,
    ])

    await ensure_collections(client, (DIMENSION,), (MemoryNodeType.CONVERSATION,))

    assert client.get_collection.await_count == 3

    client.get_collection = AsyncMock(
        side_effect=UnexpectedResponse(400, "Bad Request", b"", httpx.Headers()),
    )
    with pytest.raises(UnexpectedResponse):
        await ensure_collections(client, (DIMENSION,), (MemoryNodeType.CONVERSATION,))
    client.get_collection.assert_awaited_once()


@pytest.mark.parametrize("version", ["1.19.1", "0.11.0", "dev"])
async def test_server_version_older_than_1_20_fails_fast(version):
    client = Mock(info=AsyncMock(return_value=Mock(version=version)))

    with pytest.raises(RuntimeError, match="1.20"):
        await check_server_version(client)


@pytest.mark.parametrize("version", ["1.20.0", "1.20.3", "1.21.0-dev", "2.0.0"])
async def test_server_version_1_20_or_newer_is_accepted(version):
    client = Mock(info=AsyncMock(return_value=Mock(version=version)))

    await check_server_version(client)


async def test_local_update_moves_vector_with_a_filtered_field(local_client: QdrantClient) -> None:
    """Vector writes still apply when the payload write changes a filtered field."""
    await seed(local_client)
    moved = NodeFilter.eq("category", "z")

    await local_client.update_node(
        TEST_INDEX_LABEL, {"category": "z", "embedding": unit_vector(2)}, NodeFilter.eq("category", "a"),
    )

    found = await local_client.search_by_embedding(
        TEST_INDEX_LABEL, moved, unit_vector(2), limit=5, projection=NodeProjection(fields=("id", "score")),
    )
    assert {item.data["id"] for item in found.items} == {"n1", "n4"}
    assert all(item.data["score"] == pytest.approx(1.0) for item in found.items)


async def test_local_update_clears_vector_and_fulltext_with_a_filtered_field(local_client: QdrantClient) -> None:
    await seed(local_client)
    tenant = NodeFilter.eq("end_user_id", "u1")

    await local_client.update_node(
        TEST_INDEX_LABEL,
        {"category": "z", "embedding": None, "content": None, "tags": None},
        NodeFilter.all_of(FilterCondition(field="id", value="n1"), FilterCondition(field="category", value="a")),
    )

    found = await local_client.search_by_embedding(
        TEST_INDEX_LABEL, tenant, unit_vector(0), limit=5, projection=NodeProjection(fields=("id",)),
    )
    assert "n1" not in {item.data["id"] for item in found.items}
    assert (await local_client.search_by_fulltext(TEST_INDEX_LABEL, tenant, "car", limit=5)).total == 1
    assert await ids(local_client, NodeFilter.eq("category", "z")) == ["n1"]


async def test_local_update_vectors_skip_points_outside_the_scrolled_page(local_client: QdrantClient) -> None:
    await seed(local_client)
    original_pages = local_client._scroll_pages

    async def pages_without_n4(label, query_filter, with_payload):
        async for page in original_pages(label, query_filter, with_payload):
            yield [record for record in page if record.id != to_point_id("n4")]

    local_client._scroll_pages = pages_without_n4
    category_a = NodeFilter.eq("category", "a")
    await local_client.update_node(TEST_INDEX_LABEL, {"embedding": unit_vector(2)}, category_a)
    await local_client.update_node(TEST_INDEX_LABEL, {"embedding": None}, category_a)
    del local_client._scroll_pages

    found = await local_client.search_by_embedding(
        TEST_INDEX_LABEL, NodeFilter.eq("end_user_id", "u2"), unit_vector(0), limit=5,
        projection=NodeProjection(fields=("id", "score")),
    )
    assert [item.data["id"] for item in found.items] == ["n4"]
    assert found.items[0].data["score"] == pytest.approx(1.0)
