import re
from collections.abc import Mapping
from typing import Any

from app.core.memory.storage.enums import MemoryNodeLabel
from app.core.memory.storage.provider.elasticsearch.index.definitions import (
    FULLTEXT_FIELDS,
    get_index_definition,
)
from app.core.memory.storage.provider.elasticsearch.serialization import (
    normalize_elasticsearch_document,
    route_embedding_field,
)
from app.core.memory.storage.provider.qdrant.schema import (
    FULLTEXT_FIELD,
    get_all_embedding_field_names,
)


def normalize_document(
        label: MemoryNodeLabel,
        value: Mapping[str, Any],
) -> dict[str, Any]:
    """Normalize a node into JSON and route its embedding by dimension.

    Uses the same rules as the Elasticsearch projection so both backends hold
    identical payloads (ISO-8601 UTC dates, truncated oversized text).
    """
    properties = get_index_definition(label).mappings.get("properties", {})
    date_fields = {
        field
        for field, mapping in properties.items()
        if isinstance(mapping, Mapping) and mapping.get("type") == "date"
    }
    text_fields = {
        field
        for field, mapping in properties.items()
        if isinstance(mapping, Mapping) and mapping.get("type") == "text"
    }
    document = normalize_elasticsearch_document(
        value,
        date_fields=date_fields,
        text_fields=text_fields,
    )
    return route_embedding_field(document, label)


def split_vectors(
        label: MemoryNodeLabel,
        document: dict[str, Any],
        vector_names: Mapping[str, int],
) -> tuple[dict[str, Any], dict[str, list[float]], set[str]]:
    """Separate embedding fields from the payload.

    An embedding key that is present but null or empty is an explicit clear,
    distinct from an omitted key. This includes the default field that
    ``route_embedding_field`` nulls when a vector of another dimension is
    written, so a node never stays searchable under its previous embedding.

    :return: the payload without embedding keys, the dense vectors keyed by
        their named-vector name, and the configured vector names to clear.
    :raises ValueError: when an embedding dimension has no named vector.
    """
    embedding_keys = get_all_embedding_field_names(label)
    payload: dict[str, Any] = {}
    vectors: dict[str, list[float]] = {}
    cleared: set[str] = set()
    for key, value in document.items():
        if key not in embedding_keys:
            payload[key] = value
            continue
        if value is None or (isinstance(value, (list, tuple)) and not value):
            if key in vector_names:
                cleared.add(key)
            continue
        if key not in vector_names:
            raise ValueError(
                f"embedding field {key!r} ({len(value)} dims) has no Qdrant "
                "named vector; add the dimension to QDRANT_EMBEDDING_DIMENSIONS"
            )
        vectors[key] = [float(item) for item in value]
    return payload, vectors, cleared


# Han, Hiragana, Katakana and Hangul, the scripts Elasticsearch's cjk_bigram
# filter handles.
_CJK_RUN = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]+"
)


def analyze_fulltext(text: str) -> str:
    """Rewrite CJK runs as overlapping bigrams, like the ES ``cjk`` analyzer.

    Qdrant's word tokenizer keeps a CJK run as one token and the multilingual
    tokenizer segments it into dictionary words, so a query for a word inside a
    longer run (``咖啡`` in ``喜欢喝咖啡``) would miss. Indexing bigrams, and
    analyzing queries the same way, gives the recall of the Elasticsearch
    projection. Non-CJK text is left to the word tokenizer.
    """

    def bigrams(match: re.Match[str]) -> str:
        run = match.group(0)
        if len(run) == 1:
            return f" {run} "
        return " " + " ".join(run[i:i + 2] for i in range(len(run) - 1)) + " "

    return " ".join(_CJK_RUN.sub(bigrams, text).split())


def build_fulltext_text(
        label: MemoryNodeLabel,
        payload: Mapping[str, Any],
) -> str:
    """Join the label's full-text fields into one analyzed BM25 document."""
    parts: list[str] = []
    for field in FULLTEXT_FIELDS.get(label, ()):
        value = payload.get(field)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, (list, tuple)):
            parts.extend(item for item in value if isinstance(item, str))
    return "\n".join(
        analyze_fulltext(part) for part in parts if part.strip()
    )


def set_fulltext(label: MemoryNodeLabel, payload: dict[str, Any]) -> dict[str, Any]:
    """Store the joined full-text document under :data:`FULLTEXT_FIELD`."""
    payload.pop(FULLTEXT_FIELD, None)
    text = build_fulltext_text(label, payload)
    if text:
        payload[FULLTEXT_FIELD] = text
    return payload


def touches_fulltext(label: MemoryNodeLabel, properties: Mapping[str, Any]) -> bool:
    return any(field in properties for field in FULLTEXT_FIELDS.get(label, ()))
