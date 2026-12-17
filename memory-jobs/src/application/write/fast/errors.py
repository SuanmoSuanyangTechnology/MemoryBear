"""Deterministic failures of one fast-write unit.

A rejection means the payload cannot produce a valid Dialogue node, so the task
must fail instead of writing a half-shaped row. Transient failures (Neo4j,
embedding, emotion) are handled by the executor and never raised from here.
"""

from __future__ import annotations


class FastWriteRejected(ValueError):
    """The fast-write payload is missing required fields or is invalid."""


__all__ = ["FastWriteRejected"]
