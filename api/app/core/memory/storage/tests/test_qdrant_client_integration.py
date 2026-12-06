"""Qdrant provider against a real Qdrant server (>= 1.20).

Run with::

    docker run -d --name memorybear-qdrant -p 6333:6333 -p 6334:6334 qdrant/qdrant:v1.20.3
    RUN_QDRANT_INTEGRATION_TESTS=1 QDRANT_URL=http://127.0.0.1:6333 QDRANT_GRPC_PORT=6334 pytest <this file>
"""

import asyncio
import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from qdrant_client import models

from app.core.config import settings
from app.core.memory.storage.enums import MemoryNodeType
from app.core.memory.storage.models import (
    FilterCondition,
    FilterOperator,
    NodeFilter,
    NodeProjection,
    NodeSort,
)
from app.core.memory.storage.provider.qdrant.client import QdrantClient
from app.core.memory.storage.provider.qdrant.schema import (
    FULLTEXT_FIELD,
    TENANT_FIELD,
    ensure_collections,
    get_collection_name,
)

RUN_QDRANT_INTEGRATION_TESTS = os.getenv("RUN_QDRANT_INTEGRATION_TESTS") == "1"

pytestmark = pytest.mark.skipif(
    not RUN_QDRANT_INTEGRATION_TESTS,
    reason="set RUN_QDRANT_INTEGRATION_TESTS=1 (and QDRANT_URL) to run real Qdrant tests",
)

LABEL = MemoryNodeType.STATEMENT
DIMENSION = 1024


def unit_vector(axis: int) -> list[float]:
    vector = [0.0] * DIMENSION
    vector[axis] = 1.0
    return vector


@pytest.fixture
async def qdrant(monkeypatch: pytest.MonkeyPatch):
    # A unique prefix isolates each run from real data and from other runs.
    monkeypatch.setattr(settings, "QDRANT_COLLECTION_PREFIX", f"it_{uuid4().hex[:8]}_")
    monkeypatch.setattr(settings, "QDRANT_EMBEDDING_DIMENSIONS", str(DIMENSION))
    client = QdrantClient()
    client.client = await client.connect()
    try:
        await ensure_collections(client.client, client.dimensions, (LABEL,))
        yield client
    finally:
        await client.client.delete_collection(get_collection_name(LABEL))
        await client.close()


@pytest.mark.parametrize("prefer_grpc", [False, True], ids=["http", "grpc"])
async def test_concurrent_creation_from_absent_collection(
    monkeypatch: pytest.MonkeyPatch,
    prefer_grpc: bool,
) -> None:
    monkeypatch.setattr(settings, "QDRANT_COLLECTION_PREFIX", f"it_{uuid4().hex[:8]}_")
    monkeypatch.setattr(settings, "QDRANT_EMBEDDING_DIMENSIONS", str(DIMENSION))
    monkeypatch.setattr(settings, "QDRANT_PREFER_GRPC", prefer_grpc)
    workers = [QdrantClient(), QdrantClient()]
    for worker in workers:
        worker.client = await worker.connect()
    name = get_collection_name(LABEL)
    try:
        assert await workers[0].health() is True
        assert not await workers[0].client.collection_exists(name)
        # Two workers race to create the same collection.
        await asyncio.gather(
            *(ensure_collections(worker.client, worker.dimensions, (LABEL,)) for worker in workers)
        )
        # A worker whose existence check is stale gets the transport's
        # "already exists" error from the server, which must be tolerated.
        monkeypatch.setattr(workers[1].client, "collection_exists", AsyncMock(return_value=False))
        await ensure_collections(workers[1].client, workers[1].dimensions, (LABEL,))

        info = await workers[0].client.get_collection(name)
        assert set(info.config.params.vectors) == {"statement_embedding"}
        schema = info.payload_schema
        assert schema[TENANT_FIELD].params.is_tenant is True
        assert schema["created_at"].data_type == models.PayloadSchemaType.DATETIME
        assert schema["access_count"].data_type == models.PayloadSchemaType.INTEGER
        assert schema[FULLTEXT_FIELD].data_type == models.PayloadSchemaType.TEXT
        assert schema[FULLTEXT_FIELD].params.tokenizer == models.TokenizerType.WORD
        assert schema[FULLTEXT_FIELD].params.scoring
    finally:
        await workers[0].client.delete_collection(name)
        for worker in workers:
            await worker.close()


async def test_restart_repairs_missing_payload_indexes(qdrant: QdrantClient) -> None:
    name = get_collection_name(LABEL)
    # Simulate a start that died after creating the collection but before
    # its indexes, and an index created without BM25 scoring.
    await qdrant.client.delete_payload_index(name, FULLTEXT_FIELD, wait=True)
    await qdrant.client.delete_payload_index(name, TENANT_FIELD, wait=True)
    await qdrant.client.create_payload_index(
        name,
        FULLTEXT_FIELD,
        models.TextIndexParams(type=models.TextIndexType.TEXT, tokenizer=models.TokenizerType.WORD),
        wait=True,
    )

    await ensure_collections(qdrant.client, qdrant.dimensions, (LABEL,))

    schema = (await qdrant.client.get_collection(name)).payload_schema
    assert schema[TENANT_FIELD].params.is_tenant is True
    assert schema[FULLTEXT_FIELD].params.scoring


async def test_crud_fulltext_and_embedding_against_real_qdrant(qdrant: QdrantClient) -> None:
    user = f"user-{uuid4()}"
    nodes = (
        {"id": "df1e7ddf705c4ba1ae81f3b6ed069b80", "end_user_id": user, "access_count": 3,
         "statement": "表达对小米SU7这台车有喜好的说话者", "created_at": "2026-05-29T18:07:04Z",
         "statement_embedding": unit_vector(0)},
        {"id": "stmt-2", "end_user_id": user, "access_count": 1,
         "statement": "The speaker plans to buy a car next year", "created_at": "2026-08-04T08:16:58Z",
         "statement_embedding": unit_vector(1)},
        {"id": "stmt-3", "end_user_id": f"other-{uuid4()}", "access_count": 9,
         "statement": "小米SU7 小米SU7", "statement_embedding": unit_vector(0)},
    )
    for node in nodes:
        await qdrant.save_node(LABEL, dict(node))
    tenant = NodeFilter.eq("end_user_id", user)
    projection = NodeProjection(fields=("id", "score"))

    listed = await qdrant.get_node(LABEL, tenant, NodeProjection(fields=("id",)), NodeSort.desc("access_count"))
    assert [item.data["id"] for item in listed.items] == ["df1e7ddf705c4ba1ae81f3b6ed069b80", "stmt-2"]

    since = NodeFilter.all_of(
        FilterCondition(field="end_user_id", value=user),
        FilterCondition(field="created_at", operator=FilterOperator.GTE, value="2026-06-01T00:00:00Z"),
    )
    assert [item.data["id"] for item in (await qdrant.get_node(LABEL, since)).items] == ["stmt-2"]

    # Filters follow the mapped field type on the indexed server too: the same
    # instant with another offset, and an integer against a stored float.
    await qdrant.update_node(LABEL, {"importance_score": 1.0}, NodeFilter.eq("id", "stmt-2"))
    typed = NodeFilter.any_of(
        FilterCondition(field="created_at", value="2026-05-30T02:07:04+08:00"),
        FilterCondition(field="importance_score", value=1),
    )
    found = await qdrant.get_node(LABEL, NodeFilter.all_of(tenant, typed), NodeProjection(fields=("id",)))
    assert sorted(item.data["id"] for item in found.items) == ["df1e7ddf705c4ba1ae81f3b6ed069b80", "stmt-2"]

    # CJK text is indexed as bigrams and ranked by the server-side BM25 index.
    chinese = await qdrant.search_by_fulltext(LABEL, tenant, "小米", limit=5, projection=projection)
    assert [item.data["id"] for item in chinese.items] == ["df1e7ddf705c4ba1ae81f3b6ed069b80"]
    assert chinese.items[0].data["score"] > 0
    english = await qdrant.search_by_fulltext(LABEL, tenant, "buy a car", limit=5, projection=projection)
    assert [item.data["id"] for item in english.items] == ["stmt-2"]

    nearest = await qdrant.search_by_embedding(LABEL, tenant, unit_vector(0), limit=5, projection=projection)
    assert [item.data["id"] for item in nearest.items] == ["df1e7ddf705c4ba1ae81f3b6ed069b80", "stmt-2"]
    assert nearest.items[0].data["score"] == pytest.approx(1.0)

    updated = await qdrant.update_node(LABEL, {"statement": "喜欢喝咖啡"}, NodeFilter.eq("id", "stmt-2"))
    assert updated.affected_count == 1
    coffee = await qdrant.search_by_fulltext(LABEL, tenant, "咖啡", limit=5, projection=projection)
    assert [item.data["id"] for item in coffee.items] == ["stmt-2"]

    drafted = await qdrant.delete_node(LABEL, tenant, draft=True)
    assert drafted.affected_count == 2
    active = NodeFilter.all_of(
        FilterCondition(field="end_user_id", value=user),
        FilterCondition(field="delete_at", operator=FilterOperator.EXISTS, value=False),
    )
    assert (await qdrant.get_node(LABEL, active)).total == 0

    deleted = await qdrant.delete_node(LABEL, tenant)
    assert deleted.affected_count == 2
    assert (await qdrant.get_node(LABEL, tenant)).total == 0


async def test_vector_updates_survive_a_filtered_field_change(qdrant: QdrantClient) -> None:
    old, new = f"user-{uuid4()}", f"user-{uuid4()}"
    await qdrant.save_node(LABEL, {"id": 7, "end_user_id": old, "statement_embedding": unit_vector(0)})
    await qdrant.save_node(LABEL, {"id": 8, "end_user_id": old, "statement_embedding": unit_vector(0)})

    await qdrant.update_node(
        LABEL, {"end_user_id": new, "statement_embedding": unit_vector(1)}, NodeFilter.eq("id", "7"),
    )
    await qdrant.update_node(LABEL, {"end_user_id": new, "statement_embedding": None}, NodeFilter.eq("id", 8))

    moved = await qdrant.search_by_embedding(
        LABEL, NodeFilter.eq("end_user_id", new), unit_vector(1), limit=5, projection=NodeProjection(fields=("id",)),
    )
    assert [item.data["id"] for item in moved.items] == ["7"]


async def test_create_provisions_one_collection_per_label(monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = f"it_{uuid4().hex[:8]}_"
    monkeypatch.setattr(settings, "QDRANT_COLLECTION_PREFIX", prefix)
    monkeypatch.setattr(settings, "QDRANT_EMBEDDING_DIMENSIONS", f"{DIMENSION},1536")
    client = await QdrantClient.create()

    async def created() -> set[str]:
        return {
            collection.name
            for collection in (await client.client.get_collections()).collections
            if collection.name.startswith(prefix)
        }

    try:
        assert await created() == {get_collection_name(label) for label in MemoryNodeType}
        entity = await client.client.get_collection(get_collection_name(MemoryNodeType.EXTRACTED_ENTITY))
        assert set(entity.config.params.vectors) == {"name_embedding", "name_embedding_1536"}
        conversation = await client.client.get_collection(get_collection_name(MemoryNodeType.CONVERSATION))
        assert conversation.config.params.vectors == {}
        assert FULLTEXT_FIELD not in conversation.payload_schema
    finally:
        for name in await created():
            await client.client.delete_collection(name)
        await client.close()
