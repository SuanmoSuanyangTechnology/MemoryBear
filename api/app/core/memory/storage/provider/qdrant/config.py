from typing import Any

from app.core.config import settings
from app.core.memory.storage.provider.elasticsearch.index.definitions import (
    EMBEDDING_DIMENSIONS,
)


def get_qdrant_embedding_dimensions() -> tuple[int, ...]:
    """Parse ``QDRANT_EMBEDDING_DIMENSIONS`` into a validated tuple."""
    dimensions: list[int] = []
    for raw in settings.QDRANT_EMBEDDING_DIMENSIONS.split(","):
        raw = raw.strip()
        if not raw:
            continue
        try:
            dimension = int(raw)
        except ValueError:
            raise ValueError(
                f"QDRANT_EMBEDDING_DIMENSIONS contains a non-integer value {raw!r}"
            ) from None
        if dimension not in EMBEDDING_DIMENSIONS:
            raise ValueError(
                f"unsupported Qdrant embedding dimension {dimension}; "
                f"expected one of {EMBEDDING_DIMENSIONS}"
            )
        dimensions.append(dimension)
    if not dimensions:
        raise ValueError("QDRANT_EMBEDDING_DIMENSIONS must list at least one dimension")
    return tuple(dict.fromkeys(dimensions))


def build_qdrant_client_config() -> dict[str, Any]:
    url = settings.QDRANT_URL or "http://127.0.0.1:6333"
    config: dict[str, Any] = {
        "url": url,
        "timeout": settings.QDRANT_TIMEOUT,
        "grpc_port": settings.QDRANT_GRPC_PORT,
        "prefer_grpc": settings.QDRANT_PREFER_GRPC,
    }
    if settings.QDRANT_API_KEY:
        config["api_key"] = settings.QDRANT_API_KEY
    return config
