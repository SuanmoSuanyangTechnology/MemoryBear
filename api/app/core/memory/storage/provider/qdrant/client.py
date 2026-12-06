import math
import re
from collections.abc import AsyncIterator, Sequence
from numbers import Real
from typing import Any, Self

from qdrant_client import AsyncQdrantClient, models

from app.core.memory.storage.enums import BackendType, MemoryNodeLabel
from app.core.memory.storage.exceptions import UnsupportedQueryError
from app.core.memory.storage.models import (
    FilterCondition,
    FilterOperator,
    NodeFilter,
    NodeProjection,
    NodeSort,
    ProjectionField,
    StorageReadResult,
    StorageWriteResult,
)
from app.core.memory.storage.provider.base import BaseClient
from app.core.memory.storage.provider.elasticsearch.index.definitions import (
    EMBEDDING_FIELDS,
    FULLTEXT_FIELDS,
    get_embedding_field_name,
)
from app.core.memory.storage.provider.qdrant.compiler.filter_compiler import (
    compile_qdrant_filter,
)
from app.core.memory.storage.provider.qdrant.compiler.projection_compiler import (
    compile_qdrant_projection,
    project_payload,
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
    ensure_collections,
    get_collection_name,
    get_field_types,
    get_vector_names,
    to_point_id,
)
from app.core.memory.storage.provider.qdrant.serialization import (
    analyze_fulltext,
    build_fulltext_text,
    normalize_document,
    set_fulltext,
    split_vectors,
    touches_fulltext,
)
from app.core.utils.datetime_utils import to_iso_z, utcnow

SCROLL_BATCH_SIZE = 1_000
MAX_SEARCH_LIMIT = 10_000
VIRTUAL_SCORE_FIELD = "score"
# BM25 scoring on text indexes ships in Qdrant 1.20. Older servers accept the
# index but silently drop ``scoring``, so full-text search would lose ranking.
MIN_SERVER_VERSION = (1, 20)


async def check_server_version(client: AsyncQdrantClient) -> None:
    """Fail fast on servers that cannot rank full-text matches with BM25."""
    version = (await client.info()).version
    parts = re.match(r"(\d+)\.(\d+)", version)
    if parts is None or (int(parts[1]), int(parts[2])) < MIN_SERVER_VERSION:
        required = ".".join(map(str, MIN_SERVER_VERSION))
        raise RuntimeError(
            f"Qdrant server {required}+ is required for BM25 full-text search, got {version}"
        )


def _validate_search_limit(limit: int) -> None:
    if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= MAX_SEARCH_LIMIT
    ):
        raise ValueError(
            f"search limit must be an integer between 1 and {MAX_SEARCH_LIMIT}"
        )


def _normalize_query_vector(embed: list[Any]) -> list[float]:
    if not isinstance(embed, list) or not embed:
        raise ValueError("embedding query vector must be a non-empty list")

    vector: list[float] = []
    for value in embed:
        if (
                not isinstance(value, Real)
                or isinstance(value, bool)
                or not math.isfinite(float(value))
        ):
            raise ValueError("embedding query vector must contain finite numbers")
        vector.append(float(value))
    return vector


def _projection_requests_score(projection: NodeProjection | None) -> bool:
    if projection is None:
        return False
    return any(
        item == VIRTUAL_SCORE_FIELD
        if isinstance(item, str)
        else (
                isinstance(item, ProjectionField)
                and item.field == VIRTUAL_SCORE_FIELD
        )
        for item in projection.fields
    )


def _pin(
        base_filter: models.Filter,
        point_ids: Sequence[models.ExtendedPointId],
) -> models.Filter:
    """Restrict a mutation to scrolled points that still match the filter."""
    return models.Filter(
        must=[base_filter, models.HasIdCondition(has_id=list(point_ids))]
    )


def _fulltext_operations(
        label: MemoryNodeLabel,
        base_filter: models.Filter,
        records: Sequence[models.Record],
        payload: dict[str, Any],
) -> list[models.UpdateOperation]:
    """Write ``payload`` and the rebuilt ``_fulltext`` of each point together."""
    operations: list[models.UpdateOperation] = []
    for record in records:
        pinned = _pin(base_filter, [record.id])
        text = build_fulltext_text(label, {**(record.payload or {}), **payload})
        if text:
            operations.append(
                models.SetPayloadOperation(
                    set_payload=models.SetPayload(
                        payload={**payload, FULLTEXT_FIELD: text},
                        filter=pinned,
                    )
                )
            )
            continue
        # Delete first: the payload write may change a field the filter uses.
        operations.append(
            models.DeletePayloadOperation(
                delete_payload=models.DeletePayload(
                    keys=[FULLTEXT_FIELD],
                    filter=pinned,
                )
            )
        )
        if payload:
            operations.append(
                models.SetPayloadOperation(
                    set_payload=models.SetPayload(payload=payload, filter=pinned)
                )
            )
    return operations


class QdrantClient(BaseClient):
    """Memory node projection stored in Qdrant, one collection per label.

    Node ids are mapped to deterministic UUID point ids; the original id stays
    in the payload under ``id`` so filters keep working unchanged.
    """

    name = BackendType.QDRANT

    def __init__(self, dimensions: tuple[int, ...] | None = None) -> None:
        self.client: AsyncQdrantClient | None = None
        self.dimensions = (
            dimensions
            if dimensions is not None
            else get_qdrant_embedding_dimensions()
        )

    @classmethod
    async def create(cls) -> Self:
        self = cls()
        self.client = await self.connect()
        try:
            await check_server_version(self.client)
            await ensure_collections(self.client, self.dimensions)
        except Exception:
            await self.close()
            raise
        return self

    def _require_client(self) -> AsyncQdrantClient:
        if self.client is None:
            raise RuntimeError("Qdrant client is not connected")
        return self.client

    async def health(self) -> bool:
        client = self._require_client()
        try:
            await client.get_collections()
        except Exception:
            return False
        return True

    async def connect(self) -> AsyncQdrantClient:
        return AsyncQdrantClient(**build_qdrant_client_config())

    async def close(self) -> None:
        if self.client is not None:
            await self.client.close()
            self.client = None

    def _split(
            self,
            label: MemoryNodeLabel,
            document: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, list[float]], set[str]]:
        payload, vectors, cleared = split_vectors(
            label,
            document,
            get_vector_names(label, self.dimensions),
        )
        payload.pop(FULLTEXT_FIELD, None)
        return payload, vectors, cleared

    @staticmethod
    def _filter(label: MemoryNodeLabel, node_filter: NodeFilter) -> models.Filter:
        return compile_qdrant_filter(node_filter, get_field_types(label), label)

    async def _scroll_pages(
            self,
            label: MemoryNodeLabel,
            query_filter: models.Filter,
            with_payload: bool | list[str],
    ) -> AsyncIterator[list[models.Record]]:
        client = self._require_client()
        offset: models.ExtendedPointId | None = None
        while True:
            records, offset = await client.scroll(
                collection_name=get_collection_name(label),
                scroll_filter=query_filter,
                limit=SCROLL_BATCH_SIZE,
                offset=offset,
                with_payload=with_payload,
                with_vectors=False,
            )
            if records:
                yield records
            if offset is None:
                break

    async def _scroll(
            self,
            label: MemoryNodeLabel,
            query_filter: models.Filter,
            with_payload: bool | list[str],
    ) -> AsyncIterator[models.Record]:
        async for page in self._scroll_pages(label, query_filter, with_payload):
            for record in page:
                yield record

    async def save_node(
            self,
            label: MemoryNodeLabel,
            data: dict,
    ) -> StorageWriteResult:
        document = normalize_document(label, data)
        node_id = self.verify_input(label, document)
        # A full upsert replaces the point, so cleared vectors simply vanish.
        payload, vectors, _ = self._split(label, document)
        # ``id`` is keyword-indexed, so store it as a string like Elasticsearch.
        payload["id"] = str(node_id)
        set_fulltext(label, payload)
        await self._require_client().upsert(
            collection_name=get_collection_name(label),
            points=[
                models.PointStruct(
                    id=to_point_id(node_id),
                    vector=vectors,
                    payload=payload,
                )
            ],
            wait=True,
        )
        return StorageWriteResult(
            backend=self.name,
            affected_count=1,
            ids=[str(node_id)],
            data=[document],
        )

    async def update_node(
            self,
            label: MemoryNodeLabel,
            data: dict,
            node_filter: NodeFilter,
    ) -> StorageWriteResult:
        """Merge ``data`` into every matching point, page by page.

        Each page is written in one ``batch_update_points`` request. Every
        mutation keeps the original filter next to the page's point ids, so a
        point that stopped matching after the scroll is left untouched. Vector
        operations go first, before the payload write can change a filtered
        field. When a full-text field changes, the payload and the rebuilt
        ``_fulltext`` of a point are written together in one operation.
        """
        self.verify_label(label)
        properties = normalize_document(label, data)
        payload, dense, cleared = self._split(label, properties)
        reindex_text = touches_fulltext(label, payload)
        base_filter = self._filter(label, node_filter)
        client = self._require_client()
        collection = get_collection_name(label)
        affected = 0
        async for page in self._scroll_pages(label, base_filter, with_payload=reindex_text):
            point_ids = [record.id for record in page]
            pinned = _pin(base_filter, point_ids)
            operations: list[models.UpdateOperation] = []
            if dense:
                operations.append(
                    models.UpdateVectorsOperation(
                        update_vectors=models.UpdateVectors(
                            points=[
                                models.PointVectors(id=point_id, vector=dense)
                                for point_id in point_ids
                            ],
                            update_filter=pinned,
                        )
                    )
                )
            if cleared:
                operations.append(
                    models.DeleteVectorsOperation(
                        delete_vectors=models.DeleteVectors(
                            filter=pinned,
                            vector=sorted(cleared),
                        )
                    )
                )
            if reindex_text:
                operations.extend(
                    _fulltext_operations(label, base_filter, page, payload)
                )
            elif payload:
                operations.append(
                    models.SetPayloadOperation(
                        set_payload=models.SetPayload(payload=payload, filter=pinned)
                    )
                )
            if operations:
                await client.batch_update_points(
                    collection_name=collection,
                    update_operations=operations,
                    wait=True,
                )
            affected += len(point_ids)
        return StorageWriteResult(backend=self.name, affected_count=affected)

    async def delete_node(
            self,
            label: MemoryNodeLabel,
            node_filter: NodeFilter,
            draft: bool = False,
    ) -> StorageWriteResult:
        self.verify_label(label)
        if draft:
            node_filter = NodeFilter.all_of(
                node_filter,
                FilterCondition(
                    field="delete_at",
                    operator=FilterOperator.EXISTS,
                    value=False,
                ),
            )
        base_filter = self._filter(label, node_filter)
        client = self._require_client()
        collection = get_collection_name(label)
        affected = 0
        async for page in self._scroll_pages(label, base_filter, with_payload=False):
            # Keep the original filter on the mutation: a point that was
            # soft-deleted or changed after the scroll is not touched again.
            pinned = _pin(base_filter, [record.id for record in page])
            if draft:
                await client.set_payload(
                    collection_name=collection,
                    payload={"delete_at": to_iso_z(utcnow())},
                    points=models.FilterSelector(filter=pinned),
                    wait=True,
                )
            else:
                await client.delete(
                    collection_name=collection,
                    points_selector=models.FilterSelector(filter=pinned),
                    wait=True,
                )
            affected += len(page)
        return StorageWriteResult(backend=self.name, affected_count=affected)

    async def get_node(
            self,
            label: MemoryNodeLabel,
            node_filter: NodeFilter,
            projection: NodeProjection | None = None,
            node_sort: NodeSort | None = None,
    ) -> StorageReadResult:
        self.verify_label(label)
        with_payload = compile_qdrant_projection(projection, node_sort=node_sort)
        payloads = [
            record.payload or {}
            async for record in self._scroll(
                label,
                self._filter(label, node_filter),
                with_payload=with_payload,
            )
        ]
        nodes = [
            project_payload(payload, projection)
            for payload in sort_qdrant_payloads(payloads, node_sort)
        ]
        return StorageReadResult.from_items(nodes, label=label, backend=self.name)

    async def _query(
            self,
            label: MemoryNodeLabel,
            node_filter: NodeFilter,
            query: Any,
            using: str,
            limit: int,
            projection: NodeProjection | None,
    ) -> StorageReadResult:
        response = await self._require_client().query_points(
            collection_name=get_collection_name(label),
            query=query,
            using=using,
            query_filter=self._filter(label, node_filter),
            limit=limit,
            with_payload=compile_qdrant_projection(
                projection,
                virtual_fields={VIRTUAL_SCORE_FIELD},
            ),
            with_vectors=False,
        )
        include_score = _projection_requests_score(projection)
        items = [
            project_payload(
                point.payload,
                projection,
                {VIRTUAL_SCORE_FIELD: float(point.score)} if include_score else None,
            )
            for point in response.points
        ]
        return StorageReadResult.from_items(items, label=label, backend=self.name)

    async def search_by_embedding(
            self,
            label: MemoryNodeLabel,
            node_filter: NodeFilter,
            embed: list,
            limit: int,
            projection: NodeProjection | None = None,
    ) -> StorageReadResult:
        self.verify_label(label)
        if label not in EMBEDDING_FIELDS:
            raise UnsupportedQueryError(self.name, label, "embedding")
        _validate_search_limit(limit)
        query_vector = _normalize_query_vector(embed)
        vector_norm = math.hypot(*query_vector)
        if not math.isfinite(vector_norm):
            raise ValueError("embedding query vector norm must be finite")
        if vector_norm == 0:
            return StorageReadResult(backend=self.name)
        vector_name = get_embedding_field_name(label, len(query_vector))
        if vector_name not in get_vector_names(label, self.dimensions):
            raise ValueError(
                f"embedding dimension {len(query_vector)} is not configured in "
                "QDRANT_EMBEDDING_DIMENSIONS"
            )
        # Cosine distance already yields cosine similarity in [-1, 1], the same
        # scale the Elasticsearch client restores from its knn score.
        return await self._query(
            label,
            node_filter,
            query_vector,
            vector_name,
            limit,
            projection,
        )

    async def search_by_fulltext(
            self,
            label: MemoryNodeLabel,
            node_filter: NodeFilter,
            text: str,
            limit: int,
            projection: NodeProjection | None = None,
    ) -> StorageReadResult:
        self.verify_label(label)
        if label not in FULLTEXT_FIELDS:
            raise UnsupportedQueryError(self.name, label, "fulltext")
        _validate_search_limit(limit)
        if not isinstance(text, str):
            raise ValueError("fulltext query must be a string")
        normalized_text = analyze_fulltext(text.strip())
        if not normalized_text:
            return StorageReadResult(backend=self.name)
        # BM25 ranking over the scored text index (Qdrant >= 1.20); a plain
        # MatchText filter would only match, never rank.
        return await self._query(
            label,
            node_filter,
            models.TextQuery(text=normalized_text),
            FULLTEXT_FIELD,
            limit,
            projection,
        )
