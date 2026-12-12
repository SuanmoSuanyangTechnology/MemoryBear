from collections.abc import Collection
from typing import Any

from app.core.memory.storage.models import NodeProjection, NodeSort
from app.core.memory.storage.provider.elasticsearch.compiler.projection_compiler import (
    apply_elasticsearch_projection,
    compile_elasticsearch_projection,
)
from app.core.memory.storage.provider.qdrant.schema import FULLTEXT_FIELD

# Qdrant payloads are plain JSON documents, so projection is applied with the
# same rules as Elasticsearch ``_source`` documents.
apply_qdrant_projection = apply_elasticsearch_projection


def compile_qdrant_projection(
        projection: NodeProjection | None,
        virtual_fields: Collection[str] | None = None,
        node_sort: NodeSort | None = None,
) -> list[str] | bool:
    """Return the ``with_payload`` selector for a projection.

    Sort fields are always fetched because sorting happens after retrieval.
    """
    fields = compile_elasticsearch_projection(projection, virtual_fields)
    if fields is None:
        return True
    if node_sort is not None:
        fields = list(
            dict.fromkeys([*fields, *(item.field for item in node_sort.fields)])
        )
    return fields or False


def project_payload(
        payload: dict[str, Any] | None,
        projection: NodeProjection | None,
        virtual_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = payload or {}
    if projection is None and FULLTEXT_FIELD in payload:
        # The joined full-text field is an internal index artifact.
        payload = {key: value for key, value in payload.items() if key != FULLTEXT_FIELD}
    return apply_qdrant_projection(payload, projection, virtual_fields)
