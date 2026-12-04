from typing import Any

from app.core.memory.storage.models import NodeSort, SortDirection


def sort_qdrant_payloads(
        payloads: list[dict[str, Any]],
        node_sort: NodeSort | None,
) -> list[dict[str, Any]]:
    """Sort retrieved payloads by every sort field, missing values last.

    Qdrant's ``order_by`` accepts a single numeric/datetime key, while
    :class:`NodeSort` may hold several fields of any type. ``get_node`` reads
    the whole match set anyway, so an exact multi-key in-memory sort is used.
    Missing values sort last in both directions, as in Elasticsearch.
    """
    if node_sort is None:
        return payloads

    result = list(payloads)
    # Stable sorts applied from the least to the most significant key.
    for sort_field in reversed(node_sort.fields):
        reverse = sort_field.direction == SortDirection.DESC
        present = [item for item in result if item.get(sort_field.field) is not None]
        missing = [item for item in result if item.get(sort_field.field) is None]
        present.sort(key=lambda item: item[sort_field.field], reverse=reverse)
        result = present + missing
    return result
