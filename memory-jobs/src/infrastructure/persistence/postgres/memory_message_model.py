"""Reference definition of the API-owned ``memory_messages`` table.

A2 slice 1 takes over the first step of the write pipeline: persisting the
incoming batch and allocating its ``message_seq``. The producer of the table
stays the API (its migration chain creates it), so this module is a Core
``Table`` on a private ``MetaData`` — no declarative ``Base``, no DDL, no
``create_all``. Column names, types and nullability mirror
``api/app/models/memory_message_model.py`` so a statement written here compiles
to the SQL the API already runs.

Indexes and CHECK constraints stay in the migrations; restating them here would
only invite drift.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

#: Physical table name; the API model owns it and migrations create it.
MEMORY_MESSAGES_TABLE_NAME = "memory_messages"

#: The columns this slice writes. Nullable diagnostic/scene columns exist in the
#: table but are not part of the ingest write, so they are not declared here.
MEMORY_MESSAGES = sa.Table(
    MEMORY_MESSAGES_TABLE_NAME,
    sa.MetaData(),
    sa.Column("id", sa.UUID, primary_key=True),
    sa.Column("conversation_id", sa.UUID),
    sa.Column("original_message_id", sa.UUID),
    sa.Column("end_user_id", sa.String, nullable=False),
    sa.Column("source", sa.String(32), nullable=False),
    sa.Column("role", sa.String(20), nullable=False),
    sa.Column("content", sa.Text, nullable=False),
    sa.Column("message_seq", sa.Integer, nullable=False),
    sa.Column("should_memorize", sa.Boolean, nullable=False),
    sa.Column("files", postgresql.JSON),
    sa.Column("dialog_at", sa.String(64)),
    sa.Column("scene_boundary", sa.String(32)),
    sa.Column("scene_summary_claimed_at", sa.DateTime),
    # S4c-13p: pruning write-back targets (API model types).
    sa.Column("pruned_content", sa.Text),
    sa.Column("topic_entity_hint", sa.String(512)),
    sa.Column("created_at", sa.DateTime, nullable=False),
)

#: The advisory-lock text the API uses to serialise seq allocation per grouping.
#: ``pg_advisory_xact_lock`` releases on commit/rollback, so the lock lives
#: exactly as long as the insert transaction.
ADVISORY_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"


__all__ = [
    "ADVISORY_LOCK_SQL",
    "MEMORY_MESSAGES",
    "MEMORY_MESSAGES_TABLE_NAME",
]
