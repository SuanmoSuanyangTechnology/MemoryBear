"""Qdrant collection layout derived from the Elasticsearch index definitions.

The Elasticsearch definitions stay the single source of truth for which fields
are full-text, which carry embeddings and which scalar fields are filterable,
so both projections expose the same query surface.
"""

import asyncio
import logging
import uuid
from collections.abc import Mapping

import grpc
from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from app.core.config import settings
from app.core.memory.storage.enums import MemoryNodeLabel
from app.core.memory.storage.provider.elasticsearch.index.definitions import (
    EMBEDDING_DIMENSIONS,
    EMBEDDING_FIELDS,
    FULLTEXT_FIELDS,
    INDEX_DEFINITIONS,
    get_embedding_field_name,
    get_index_definition,
)

logger = logging.getLogger(__name__)

#: Internal payload key holding the label's full-text fields joined into one
#: analyzed document (CJK runs rewritten as bigrams, see
#: ``serialization.analyze_fulltext``). It carries a BM25-scored text index
#: (Qdrant >= 1.20), so the server tracks real document lengths and IDF.
FULLTEXT_FIELD = "_fulltext"
#: HNSW links are not built for this index: text has many unique tokens per
#: point, which makes graph construction expensive, and text queries do not
#: need them.
FULLTEXT_INDEX = models.TextIndexParams(
    type=models.TextIndexType.TEXT,
    tokenizer=models.TokenizerType.WORD,
    lowercase=True,
    scoring=models.TextScoringParams(type=models.TextScoringType.BM25),
    enable_hnsw=False,
)

#: Fixed namespace so a node id always maps to the same Qdrant point id.
POINT_ID_NAMESPACE = uuid.UUID("0b8c7d5e-3f41-4c55-9a8e-6f0d2b1c9e47")
#: Field holding the tenant key; indexed with ``is_tenant`` so Qdrant
#: co-locates each user's points on disk.
TENANT_FIELD = "end_user_id"

_PAYLOAD_SCHEMAS: dict[str, models.PayloadSchemaType] = {
    "keyword": models.PayloadSchemaType.KEYWORD,
    "long": models.PayloadSchemaType.INTEGER,
    "integer": models.PayloadSchemaType.INTEGER,
    "float": models.PayloadSchemaType.FLOAT,
    "date": models.PayloadSchemaType.DATETIME,
    "boolean": models.PayloadSchemaType.BOOL,
}


def get_collection_name(label: MemoryNodeLabel) -> str:
    """Return the collection used by CRUD operations for a node type."""
    return f"{settings.QDRANT_COLLECTION_PREFIX}{get_index_definition(label).name}"


def to_point_id(node_id: str) -> str:
    """Map an arbitrary node id to a deterministic UUID point id."""
    return str(uuid.uuid5(POINT_ID_NAMESPACE, str(node_id)))


def get_vector_names(
        label: MemoryNodeLabel,
        dimensions: tuple[int, ...],
) -> dict[str, int]:
    """Return the dense vector names (and sizes) configured for a label."""
    if label not in EMBEDDING_FIELDS:
        return {}
    return {
        get_embedding_field_name(label, dimension): dimension
        for dimension in dimensions
    }


def get_all_embedding_field_names(label: MemoryNodeLabel) -> set[str]:
    """Every payload key that may carry an embedding for this label."""
    if label not in EMBEDDING_FIELDS:
        return set()
    return {
        get_embedding_field_name(label, dimension)
        for dimension in EMBEDDING_DIMENSIONS
    }


def get_payload_index_schemas(
        label: MemoryNodeLabel,
) -> dict[str, models.PayloadSchemaType | models.PayloadSchemaParams]:
    """Payload indexes for the label's mapped scalar fields and full text."""
    properties = get_index_definition(label).mappings.get("properties", {})
    schemas: dict[str, models.PayloadSchemaType | models.PayloadSchemaParams] = {}
    for field, mapping in properties.items():
        if not isinstance(mapping, Mapping):
            continue
        schema = _PAYLOAD_SCHEMAS.get(mapping.get("type"))
        if schema is not None:
            schemas[field] = schema
    schemas.setdefault("id", models.PayloadSchemaType.KEYWORD)
    schemas[TENANT_FIELD] = models.KeywordIndexParams(
        type=models.KeywordIndexType.KEYWORD,
        is_tenant=True,
    )
    if label in FULLTEXT_FIELDS:
        schemas[FULLTEXT_FIELD] = FULLTEXT_INDEX
    return schemas


def get_field_types(label: MemoryNodeLabel) -> dict[str, str]:
    """Mapped Elasticsearch field types, used to compile type-aware filters."""
    properties = get_index_definition(label).mappings.get("properties", {})
    types = {
        field: mapping["type"]
        for field, mapping in properties.items()
        if isinstance(mapping, Mapping) and isinstance(mapping.get("type"), str)
    }
    types.setdefault("id", "keyword")
    return types


SCHEMA_ATTEMPTS = 5
SCHEMA_RETRY_DELAY = 0.5
_TRANSIENT_GRPC_CODES = frozenset({
    grpc.StatusCode.INTERNAL,
    grpc.StatusCode.UNAVAILABLE,
    grpc.StatusCode.DEADLINE_EXCEEDED,
    grpc.StatusCode.NOT_FOUND,
})


def _is_already_exists(exc: Exception) -> bool:
    """Whether a create call lost a race against another worker."""
    if isinstance(exc, UnexpectedResponse):
        return exc.status_code == 409
    if isinstance(exc, grpc.RpcError) and hasattr(exc, "code"):
        return exc.code() == grpc.StatusCode.ALREADY_EXISTS
    return False


def _is_transient(exc: Exception) -> bool:
    """Server-side or transport errors worth retrying during schema setup."""
    if isinstance(exc, ResponseHandlingException):
        return True
    if isinstance(exc, UnexpectedResponse):
        return exc.status_code is not None and exc.status_code >= 500
    if isinstance(exc, grpc.RpcError) and hasattr(exc, "code"):
        return exc.code() in _TRANSIENT_GRPC_CODES
    return False


async def ensure_collection(
        client: AsyncQdrantClient,
        label: MemoryNodeLabel,
        dimensions: tuple[int, ...],
) -> None:
    """Create the collection when missing and reconcile its schema.

    Runs on every start: an existing collection is checked for the configured
    named vectors, and any missing or outdated payload index is (re)created,
    so a start interrupted between collection and index creation heals on the
    next one. On a new collection the indexes are created before any point is
    written, so the HNSW graph is built filter-aware from the start.
    """
    name = get_collection_name(label)
    vector_names = get_vector_names(label, dimensions)
    if not await client.collection_exists(name):
        try:
            await client.create_collection(
                collection_name=name,
                vectors_config={
                    vector_name: models.VectorParams(
                        size=size,
                        distance=models.Distance.COSINE,
                    )
                    for vector_name, size in vector_names.items()
                },
            )
        except Exception as exc:
            if not _is_already_exists(exc):
                raise
            logger.info("Qdrant collection %s already created by another worker", name)

    # A collection created a moment ago by another worker may still be
    # loading, and concurrent index creation can fail transiently: retry the
    # idempotent verify-and-reconcile step a few times.
    for attempt in range(1, SCHEMA_ATTEMPTS + 1):
        try:
            info = await client.get_collection(name)
            _verify_vectors(name, vector_names, info)
            await _reconcile_payload_indexes(client, name, label, info.payload_schema or {})
            return
        except Exception as exc:
            if attempt == SCHEMA_ATTEMPTS or not _is_transient(exc):
                raise
            logger.info("Qdrant collection %s not ready (attempt %d), retrying", name, attempt)
            await asyncio.sleep(SCHEMA_RETRY_DELAY * attempt)


def _index_matches(
        existing: models.PayloadIndexInfo,
        expected: models.PayloadSchemaType | models.PayloadSchemaParams,
) -> bool:
    expected_type = (
        expected
        if isinstance(expected, models.PayloadSchemaType)
        else models.PayloadSchemaType(expected.type.value)
    )
    if existing.data_type != expected_type:
        return False
    if isinstance(expected, models.KeywordIndexParams) and expected.is_tenant:
        return bool(existing.params and getattr(existing.params, "is_tenant", False))
    if isinstance(expected, models.TextIndexParams):
        params = existing.params
        return bool(
            params
            and getattr(params, "scoring", None)
            and getattr(params, "tokenizer", None) == expected.tokenizer
        )
    return True


async def _reconcile_payload_indexes(
        client: AsyncQdrantClient,
        name: str,
        label: MemoryNodeLabel,
        existing: Mapping[str, models.PayloadIndexInfo],
) -> None:
    for field, schema in get_payload_index_schemas(label).items():
        current = existing.get(field)
        if current is not None and _index_matches(current, schema):
            continue
        if current is not None:
            logger.info("Rebuilding outdated Qdrant payload index %s.%s", name, field)
            await client.delete_payload_index(
                collection_name=name,
                field_name=field,
                wait=True,
            )
        await client.create_payload_index(
            collection_name=name,
            field_name=field,
            field_schema=schema,
            wait=True,
        )


def _verify_vectors(
        name: str,
        vector_names: dict[str, int],
        info: models.CollectionInfo,
) -> None:
    vectors = info.config.params.vectors
    existing = vectors if isinstance(vectors, Mapping) else {}
    missing = sorted(set(vector_names).difference(existing))
    if missing:
        raise RuntimeError(
            f"Qdrant collection {name} lacks named vectors {missing}; "
            "named vectors are fixed at creation, so recreate the collection "
            "after changing QDRANT_EMBEDDING_DIMENSIONS"
        )
    mismatched = sorted(
        vector_name
        for vector_name, size in vector_names.items()
        if existing[vector_name].size != size
        or existing[vector_name].distance != models.Distance.COSINE
    )
    if mismatched:
        raise RuntimeError(
            f"Qdrant collection {name} has named vectors {mismatched} with an "
            "unexpected size or distance; recreate the collection"
        )


async def ensure_collections(
        client: AsyncQdrantClient,
        dimensions: tuple[int, ...],
        labels: tuple[MemoryNodeLabel, ...] | None = None,
) -> None:
    for label in labels if labels is not None else tuple(INDEX_DEFINITIONS):
        await ensure_collection(client, label, dimensions)
