"""Reference definition of the API-owned storage-outbox table.

The API owns the table and its migrations. This service consumes the rows and,
for the migrated write paths, produces them through ``PostgresOutboxWriter``;
the reference mapping here is only a query/write surface, never DDL.

The table is a reference mapping in :mod:`src.models.outbox_model` (no DDL, no
``create_all``). Column names, types, nullability and defaults mirror
``api/app/models/outbox_model.py`` so that a statement written here compiles to
the SQL the API already runs.

Schema knowledge this adapter has to agree on but must not own:

* ``uq_memory_outbox_processing_node`` is a *partial* unique index on
  ``(label, node_id) WHERE status = 'processing'``. It is what turns two
  concurrent claims of the same node into ``IntegrityError``; the repository
  keys its per-row skip on that index name (see
  :data:`PROCESSING_NODE_UNIQUE_INDEX`) instead of re-checking the conflict in
  application code.
* The CHECK constraints are restated in the reference model for metadata parity
  with the API. The host's migrations enforce them; this service does not
  generate DDL, so restating them cannot drift the real schema.
* ``created_at``/``updated_at`` have Python-side ``utcnow_naive`` defaults in
  the reference model, matching the API model; ``PostgresOutboxWriter`` also
  supplies both explicitly when it inserts a row.
"""

from __future__ import annotations

from src.models.outbox_model import OutboxEvent

#: Physical table name; the API model owns it and migrations create it.
OUTBOX_TABLE_NAME = "memory_storage_outbox_events"

#: Name of the partial unique index on ``(label, node_id)`` where the row is
#: ``processing``. A claim that loses this race rolls back its savepoint and
#: skips the row; any other integrity failure must still surface.
PROCESSING_NODE_UNIQUE_INDEX = "uq_memory_outbox_processing_node"

#: Row states; values fixed by ``ck_memory_outbox_status``.
PENDING = "pending"
PROCESSING = "processing"
PROCESSED = "processed"
FAILED = "failed"

#: Operations; values fixed by ``ck_memory_outbox_operation``.
UPSERT = "upsert"
DELETE = "delete"
DRAFT_DELETE = "draft_delete"

#: The value sets the API's CHECK constraints accept (migrations own them).
STATUSES = frozenset({PENDING, PROCESSING, PROCESSED, FAILED})
OPERATIONS = frozenset({UPSERT, DELETE, DRAFT_DELETE})

#: The outbox rows, as the API producer writes them. The ORM class owns the
#: mapping; the repository keeps Core-style statements over its table.
OUTBOX_EVENTS = OutboxEvent.__table__

__all__ = [
    "DELETE",
    "DRAFT_DELETE",
    "FAILED",
    "OPERATIONS",
    "OUTBOX_EVENTS",
    "OUTBOX_TABLE_NAME",
    "PENDING",
    "PROCESSED",
    "PROCESSING",
    "PROCESSING_NODE_UNIQUE_INDEX",
    "STATUSES",
    "UPSERT",
]
