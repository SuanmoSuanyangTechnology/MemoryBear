"""Embedding phases for one graph-write unit (API parity).

The API runs ``EmbeddingStep.run`` three times:

1. chunk + dialog texts together (all-or-nothing for that phase);
2. statement texts;
3. entity names keyed by ``f"{entity_idx}_{name}"``.

Each phase is independently best-effort: a failing phase drops only its own
vectors and records the first degradation, while later phases still run.
Phases can be driven one at a time by the pipeline so phase 1 overlaps
statement extraction, phase 2 overlaps triplet extraction, and phase 3 runs
after triplets finish, matching the API orchestrator.

The standalone ``GraphEmbeddingStep`` is kept for command-level callers/tests.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from src.application.write.graph.dialogue import DialogData

logger = logging.getLogger(__name__)

#: API parity: documents per provider call (``EmbeddingStep.batch_size``).
DEFAULT_BATCH_SIZE = 20


@dataclass(frozen=True, slots=True)
class GraphEmbeddingStep:
    """Fill ``*_embedding`` on the command's nodes, in place."""

    embed: Callable[[list[str]], list[list[float]]]
    batch_size: int = DEFAULT_BATCH_SIZE

    def apply(self, command: Any) -> str | None:
        targets = (
            ("dialog_embedding", [node for node in command.dialogue_nodes], "content"),
            ("chunk_embedding", [node for node in command.chunk_nodes], "content"),
            ("statement_embedding", [node for node in command.statement_nodes], "statement"),
            ("name_embedding", [node for node in command.entity_nodes], "name"),
        )
        try:
            for attribute, nodes, text_attribute in targets:
                self._attach(nodes, text_attribute, attribute)
        except Exception as exc:  # noqa: BLE001 - degrade, never fail the write
            logger.warning(
                "graph embedding failed (write continues without vectors): %s", exc
            )
            return f"embedding_generation_failed: {type(exc).__name__}"
        return None

    def _attach(
        self, nodes: Sequence[Any], text_attribute: str, vector_attribute: str
    ) -> None:
        pending = [
            (index, node)
            for index, node in enumerate(nodes)
            if str(getattr(node, text_attribute, "") or "").strip()
        ]
        if not pending:
            return
        vectors = self._embed_many(
            [str(getattr(node, text_attribute)) for _, node in pending]
        )
        if len(vectors) != len(pending):
            raise ValueError(
                f"provider returned {len(vectors)} vectors for {len(pending)} texts"
            )
        for (_, node), vector in zip(pending, vectors, strict=True):
            setattr(node, vector_attribute, vector)

    def _embed_many(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = texts[start : start + self.batch_size]
            vectors.extend(self.embed(batch))
        return vectors


def _degraded(exc: BaseException) -> str:
    return f"embedding_generation_failed: {type(exc).__name__}"


def _batch_embed(
    texts: list[str],
    embed: Callable[[list[str]], list[list[float]]],
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> list[list[float]]:
    if not texts:
        return []
    batches = [
        texts[start : start + batch_size]
        for start in range(0, len(texts), batch_size)
    ]
    if len(batches) == 1:
        return embed(batches[0])

    # API parity: ``EmbeddingStep._batch_embed`` gathers every batch at once.
    executor = ThreadPoolExecutor(
        max_workers=len(batches), thread_name_prefix="graph-embed"
    )
    futures = [executor.submit(embed, batch) for batch in batches]
    try:
        batch_results = [future.result() for future in futures]
    except BaseException:
        for future in futures:
            future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)
    vectors: list[list[float]] = []
    for result in batch_results:
        vectors.extend(result)
    return vectors


def _embed_dict(
    texts: dict[str, str],
    embed: Callable[[list[str]], list[list[float]]],
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, list[float]]:
    if not texts:
        return {}
    ids = list(texts.keys())
    values = list(texts.values())
    embeddings = _batch_embed(values, embed, batch_size)
    return dict(zip(ids, embeddings, strict=False))


def embed_dialog_chunks(
    *,
    dialog: DialogData,
    embed_documents: Callable[[list[str]], list[list[float]]] | None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> tuple[dict[str, list[float]], list[list[float]], str | None]:
    """Phase 1: chunk + dialog embeddings (all-or-nothing), API parity.

    Chunk and dialog vectors are requested concurrently, like the API's single
    ``EmbeddingStep.run`` gathering all four embed calls.
    """

    if embed_documents is None:
        return {}, [], None
    chunk_texts = {chunk.id: chunk.content for chunk in dialog.chunks}
    dialog_texts = [dialog.content] if dialog.content else []
    if not chunk_texts and not dialog_texts:
        return {}, [], None
    try:
        if chunk_texts and dialog_texts:
            executor = ThreadPoolExecutor(
                max_workers=2, thread_name_prefix="graph-embed-dialog"
            )
            chunk_future = executor.submit(
                _embed_dict, chunk_texts, embed_documents, batch_size
            )
            dialog_future = executor.submit(
                _batch_embed, dialog_texts, embed_documents, batch_size
            )
            try:
                chunk_emb = chunk_future.result()
                dialog_emb = dialog_future.result()
            except BaseException:
                chunk_future.cancel()
                dialog_future.cancel()
                executor.shutdown(wait=False, cancel_futures=True)
                raise
            else:
                executor.shutdown(wait=True)
        elif chunk_texts:
            chunk_emb = _embed_dict(chunk_texts, embed_documents, batch_size)
            dialog_emb = []
        else:
            chunk_emb = {}
            dialog_emb = _batch_embed(dialog_texts, embed_documents, batch_size)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "EmbeddingStep phase1 (chunk/dialog) failed, dropping vectors: %s", exc
        )
        return {}, [], _degraded(exc)
    return chunk_emb, dialog_emb, None


def embed_statements(
    *,
    dialog: DialogData,
    embed_documents: Callable[[list[str]], list[list[float]]] | None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> tuple[dict[str, list[float]], str | None]:
    """Phase 2: statement embeddings, all-or-nothing."""

    if embed_documents is None:
        return {}, None
    stmt_texts: dict[str, str] = {}
    for chunk in dialog.chunks:
        for stmt in chunk.statements:
            stmt_texts[stmt.id] = stmt.statement
    try:
        return _embed_dict(stmt_texts, embed_documents, batch_size), None
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "EmbeddingStep phase2 (statements) failed, dropping vectors: %s", exc
        )
        return {}, _degraded(exc)


def embed_entities(
    *,
    dialog: DialogData,
    embed_documents: Callable[[list[str]], list[list[float]]] | None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> tuple[dict[str, list[float]], str | None]:
    """Phase 3: entity name embeddings keyed by ``f"{entity_idx}_{name}"``."""

    if embed_documents is None:
        return {}, None
    entity_names: dict[str, str] = {}
    seen: set[str] = set()
    for chunk in dialog.chunks:
        for stmt in chunk.statements:
            info = stmt.triplet_extraction_info
            if not info:
                continue
            for entity in info.entities:
                key = f"{entity.entity_idx}_{entity.name}"
                if key not in seen:
                    seen.add(key)
                    entity_names[key] = entity.name
    try:
        return _embed_dict(entity_names, embed_documents, batch_size), None
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "EmbeddingStep phase3 (entities) failed, dropping vectors: %s", exc
        )
        return {}, _degraded(exc)


def apply_embedding_results(
    dialog: DialogData,
    *,
    chunk_embeddings: dict[str, list[float]] | None = None,
    dialog_embeddings: list[list[float]] | None = None,
    statement_embeddings: dict[str, list[float]] | None = None,
    entity_embeddings: dict[str, list[float]] | None = None,
) -> None:
    """Assign phase outputs back onto the dialog (API ``_assign_results``)."""

    chunk_emb = chunk_embeddings or {}
    stmt_emb = statement_embeddings or {}
    entity_emb = entity_embeddings or {}
    if dialog_embeddings:
        dialog.dialog_embedding = dialog_embeddings[0]
    for chunk in dialog.chunks:
        if chunk.id in chunk_emb:
            chunk.chunk_embedding = chunk_emb[chunk.id]
        for stmt in chunk.statements:
            if stmt.id in stmt_emb:
                stmt.statement_embedding = stmt_emb[stmt.id]
            info = stmt.triplet_extraction_info
            if info:
                for entity in info.entities:
                    embedded = entity_emb.get(f"{entity.entity_idx}_{entity.name}")
                    if embedded is not None:
                        entity.name_embedding = embedded


def run_embedding_phases(
    *,
    dialog: DialogData,
    embed_documents: Callable[[list[str]], list[list[float]]] | None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> str | None:
    """Run the API's three embedding phases, assigning vectors in place.

    Returns the first degradation reason (``"embedding_generation_failed: <Type>"``)
    or ``None``.
    """

    if embed_documents is None:
        return None
    chunk_emb, dialog_emb, error1 = embed_dialog_chunks(
        dialog=dialog, embed_documents=embed_documents, batch_size=batch_size
    )
    stmt_emb, error2 = embed_statements(
        dialog=dialog, embed_documents=embed_documents, batch_size=batch_size
    )
    entity_emb, error3 = embed_entities(
        dialog=dialog, embed_documents=embed_documents, batch_size=batch_size
    )
    apply_embedding_results(
        dialog,
        chunk_embeddings=chunk_emb,
        dialog_embeddings=dialog_emb,
        statement_embeddings=stmt_emb,
        entity_embeddings=entity_emb,
    )
    return error1 or error2 or error3


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "GraphEmbeddingStep",
    "apply_embedding_results",
    "embed_dialog_chunks",
    "embed_entities",
    "embed_statements",
    "run_embedding_phases",
]