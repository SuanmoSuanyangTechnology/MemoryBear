"""Backward-compatible re-export of the storage-outbox reference mapping.

The mapping now lives in :mod:`src.models.outbox_model`; this module only keeps
the old import path working.
"""

from __future__ import annotations

from src.models.outbox_model import OutboxEvent

__all__ = ["OutboxEvent"]
