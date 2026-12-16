"""Attach the vectors retrieval needs to one graph-write unit.

Ported from the API's ``EmbeddingStep``: the dialogue, its chunks, every
statement and every entity name get a document vector before the transaction
commits, because the read paths search those properties and a node written
without one is invisible to them.

API parity on the two behaviours that matter:

* a failing provider is a degraded write, not a failed one — the graph is still
  committed, and the reason rides back in ``degraded_error`` so the caller can
  raise it as an alert;
* the whole step is all-or-nothing. The API gathers all four embed calls under
  one ``try``, so a single failure leaves *every* vector empty for that unit
  rather than a mixture of fresh and missing ones.

Deliberate difference: entries whose text is empty are skipped instead of being
sent to the provider. The API sends them too, but an empty string yields a
meaningless vector and the node's property stays null either way.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

#: API parity: documents per provider call (``EmbeddingStep.batch_size``).
DEFAULT_BATCH_SIZE = 20


@dataclass(frozen=True, slots=True)
class GraphEmbeddingStep:
    """Fill ``*_embedding`` on the command's nodes, in place."""

    embed: Callable[[list[str]], list[list[float]]]
    batch_size: int = DEFAULT_BATCH_SIZE

    def apply(self, command: Any) -> str | None:
        """Attach every vector; return a degradation reason, or ``None``."""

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
        """Embed the non-empty texts of ``nodes`` and set ``vector_attribute``."""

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


__all__ = ["DEFAULT_BATCH_SIZE", "GraphEmbeddingStep"]
