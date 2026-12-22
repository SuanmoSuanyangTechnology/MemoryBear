"""Per-end-user vector rebuild engine (graph and RAG branches).

Ported from the API's ``reembedding_engine.rebuilder`` and
``rag.reembedding`` with the same paging, truncation, skipping and incomplete-
page semantics. Both branches are synchronous and write through the ports so
the application layer stays free of drivers.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from memory_storage_schema import MemoryNodeType, is_supported_embedding_dimension

from src.application.ports.reembed import (
    REEMBED_TARGETS,
    EndUserRebuildResult,
    JobSupersededError,
    ReembedNodeStore,
    ReembedRagStore,
    ReembedStateStore,
    ReembedTarget,
)
from src.application.ports.shared.embedding_model import EmbeddingModel
from src.domain.reembed.limits import (
    EMBEDDING_MAX_TEXT_CHARS,
    truncate_for_embedding,
)

logger = logging.getLogger(__name__)


def _graph_pending_pairs(
    nodes: list[dict], target: ReembedTarget
) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    skipped = 0
    truncated = 0
    blank_prefix = 0
    for node in nodes:
        node_id = node.get("id")
        text = node.get(target.text_field)
        if node_id is None or not isinstance(text, str):
            skipped += 1
            continue
        capped = truncate_for_embedding(text)
        if not capped.strip():
            if text.strip():
                blank_prefix += 1
            continue
        if len(text) > EMBEDDING_MAX_TEXT_CHARS:
            truncated += 1
        pairs.append((str(node_id), capped))
    if skipped:
        logger.warning(
            "memory re-embed skipped %d node(s) without embeddable text "
            "(label=%s)",
            skipped,
            target.label.value,
        )
    if truncated:
        logger.warning(
            "memory re-embed truncated %d text(s) to %d chars (label=%s)",
            truncated,
            EMBEDDING_MAX_TEXT_CHARS,
            target.label.value,
        )
    if blank_prefix:
        logger.warning(
            "memory re-embed skipped %d text(s) whose first %d chars are "
            "blank (label=%s)",
            blank_prefix,
            EMBEDDING_MAX_TEXT_CHARS,
            target.label.value,
        )
    return pairs


def _graph_embed_texts(
    embedder: EmbeddingModel, texts: list[str], batch_size: int
) -> list[list[float]]:
    vectors: list[list[float]] = []
    for start in range(0, len(texts), batch_size):
        batch = texts[start : start + batch_size]
        batch_vectors = embedder.embed_documents(batch)
        if len(batch_vectors) != len(batch):
            raise ValueError(
                "embedder returned "
                f"{len(batch_vectors)} vectors for {len(batch)} texts"
            )
        vectors.extend(batch_vectors)
    return vectors


def rebuild_end_user_vectors(
    *,
    storage: ReembedNodeStore,
    state: ReembedStateStore,
    embedder: EmbeddingModel,
    job_id: str,
    end_user_id: str,
    embedding_batch_size: int,
    should_continue: Callable[[], bool] | None = None,
    targets: tuple[ReembedTarget, ...] = REEMBED_TARGETS,
) -> EndUserRebuildResult:
    processed = 0
    failed = 0
    incomplete = False
    first_error: str | None = None

    for target in targets:
        label = target.label
        cursor = state.get_label_cursor(job_id, end_user_id, label.value)
        while True:
            if should_continue is not None and not should_continue():
                raise JobSupersededError(
                    f"job {job_id} no longer owns the rebuild"
                )
            try:
                nodes, next_cursor = storage.scan_nodes(
                    target,
                    end_user_id=end_user_id,
                    cursor=cursor,
                )
            except Exception as exc:  # noqa: BLE001 - page failure marks incomplete
                logger.error(
                    "memory re-embed scan failed: job=%s end_user=%s "
                    "label=%s cursor=%s error=%s",
                    job_id,
                    end_user_id,
                    label.value,
                    cursor,
                    exc,
                    exc_info=True,
                )
                incomplete = True
                first_error = first_error or f"scan {label.value}: {exc}"
                break

            if not nodes:
                break

            pairs = _graph_pending_pairs(nodes, target)
            if pairs:
                try:
                    vectors = _graph_embed_texts(
                        embedder,
                        [text for _, text in pairs],
                        embedding_batch_size,
                    )
                    processed += storage.update_node_embeddings(
                        label,
                        target.vector_field,
                        [
                            (node_id, vector)
                            for (node_id, _), vector in zip(
                                pairs, vectors, strict=True
                            )
                        ],
                    )
                except JobSupersededError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "memory re-embed page failed: job=%s end_user=%s "
                        "label=%s nodes=%s error=%s",
                        job_id,
                        end_user_id,
                        label.value,
                        len(pairs),
                        exc,
                        exc_info=True,
                    )
                    failed += len(pairs)
                    incomplete = True
                    first_error = first_error or f"write {label.value}: {exc}"
                    # Stop before the failed page: its cursor was not advanced.
                    break

            if next_cursor is None:
                break
            state.set_label_cursor(
                job_id, end_user_id, label.value, next_cursor
            )
            cursor = next_cursor

    if not incomplete:
        state.clear_label_cursors(job_id, end_user_id)
    return EndUserRebuildResult(
        processed_nodes=processed,
        failed_nodes=failed,
        incomplete=incomplete,
        error=first_error,
    )


# ─────────────────────────────────────────────────────────────── RAG branch

_RAG_TEXT_FIELD = "content"
_RAG_LABEL_KEY = MemoryNodeType.RAG_MEMORY.value


def _rag_pending_pairs(nodes: list[dict]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    skipped: list[str] = []
    truncated = 0
    blank_prefix = 0
    for node in nodes:
        node_id = node.get("id")
        text = node.get(_RAG_TEXT_FIELD)
        if node_id is None or not isinstance(text, str):
            skipped.append(str(node_id) if node_id is not None else "<no-id>")
            continue
        capped = truncate_for_embedding(text)
        if not capped.strip():
            skipped.append(str(node_id))
            if text.strip():
                blank_prefix += 1
            continue
        if len(text) > EMBEDDING_MAX_TEXT_CHARS:
            truncated += 1
        pairs.append((str(node_id), capped))
    if skipped:
        logger.warning(
            "rag re-embed skipped %d unusable node(s) (missing id/content), "
            "sample=%s",
            len(skipped),
            skipped[:5],
        )
    if truncated:
        logger.warning(
            "rag re-embed truncated %d text(s) to %d chars",
            truncated,
            EMBEDDING_MAX_TEXT_CHARS,
        )
    if blank_prefix:
        logger.warning(
            "rag re-embed skipped %d text(s) whose first %d chars are blank",
            blank_prefix,
            EMBEDDING_MAX_TEXT_CHARS,
        )
    return pairs


def _rag_embed_texts(
    embedder: EmbeddingModel, texts: list[str], batch_size: int
) -> tuple[list[list[float]], int]:
    vectors: list[list[float]] = []
    dimension = 0
    for start in range(0, len(texts), batch_size):
        batch = texts[start : start + batch_size]
        batch_vectors = embedder.embed_documents(batch)
        if len(batch_vectors) != len(batch):
            raise ValueError(
                f"embedder returned {len(batch_vectors)} vectors for {len(batch)} texts"
            )
        for vector in batch_vectors:
            if not vector:
                raise ValueError("embedder returned an empty vector")
            if dimension == 0:
                dimension = len(vector)
            elif len(vector) != dimension:
                raise ValueError(
                    "embedder returned inconsistent vector dimensions"
                )
        vectors.extend(batch_vectors)
    if texts and dimension == 0:
        raise ValueError("embedder returned zero-dimension vectors for all texts")
    return vectors, dimension


def rebuild_rag_end_user_vectors(
    *,
    rag_store: ReembedRagStore,
    state: ReembedStateStore,
    embedder: EmbeddingModel,
    job_id: str,
    end_user_id: str,
    embedding_batch_size: int,
    should_continue: Callable[[], bool] | None = None,
) -> EndUserRebuildResult:
    processed = 0
    failed = 0
    incomplete = False
    first_error: str | None = None

    cursor = state.get_label_cursor(job_id, end_user_id, _RAG_LABEL_KEY)
    while True:
        if should_continue is not None and not should_continue():
            raise JobSupersededError(f"job {job_id} no longer owns the rebuild")
        try:
            nodes, next_cursor = rag_store.scan_messages(
                end_user_id, cursor=cursor
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "rag re-embed scan failed: job=%s end_user=%s cursor=%s error=%s",
                job_id,
                end_user_id,
                cursor,
                exc,
                exc_info=True,
            )
            incomplete = True
            first_error = first_error or f"scan rag_memory: {exc}"
            break

        if not nodes:
            break

        pairs = _rag_pending_pairs(nodes)
        if pairs:
            try:
                vectors, dimension = _rag_embed_texts(
                    embedder,
                    [text for _, text in pairs],
                    embedding_batch_size,
                )
                if not is_supported_embedding_dimension(dimension):
                    raise ValueError(
                        "embedding dimension "
                        f"{dimension} is not supported by the "
                        f"{MemoryNodeType.RAG_MEMORY.value} index"
                    )
                success, failed_nodes = rag_store.update_embeddings(
                    [
                        (node_id, vector)
                        for (node_id, _), vector in zip(pairs, vectors, strict=True)
                    ],
                    dimension,
                )
                processed += success
                if failed_nodes:
                    failed += failed_nodes
                    # Partial bulk failure: mark incomplete and record the
                    # reason, but keep advancing the cursor so a permanently
                    # failing doc does not block later pages (API parity).
                    # A retry resumes after this page; on the last page no
                    # cursor is advanced, so that page is redone.
                    incomplete = True
                    first_error = first_error or (
                        f"write rag_memory: {failed_nodes} doc(s) failed"
                    )
                    logger.error(
                        "rag re-embed bulk partial failure, skip failed docs: "
                        "job=%s end_user=%s failed=%s",
                        job_id,
                        end_user_id,
                        failed_nodes,
                    )
            except JobSupersededError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "rag re-embed page failed: job=%s end_user=%s nodes=%s error=%s",
                    job_id,
                    end_user_id,
                    len(pairs),
                    exc,
                    exc_info=True,
                )
                failed += len(pairs)
                incomplete = True
                first_error = first_error or f"write rag_memory: {exc}"
                break

        if next_cursor is None:
            break
        state.set_label_cursor(
            job_id, end_user_id, _RAG_LABEL_KEY, next_cursor
        )
        cursor = next_cursor

    if not incomplete:
        state.clear_label_cursors(job_id, end_user_id)
    return EndUserRebuildResult(
        processed_nodes=processed,
        failed_nodes=failed,
        incomplete=incomplete,
        error=first_error,
    )


__all__ = [
    "rebuild_end_user_vectors",
    "rebuild_rag_end_user_vectors",
]
