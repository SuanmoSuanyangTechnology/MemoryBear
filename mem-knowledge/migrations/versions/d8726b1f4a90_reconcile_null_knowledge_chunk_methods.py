"""依据已有文档补齐知识库未定的分块模式。

This data-only revision follows the parser-configuration backfill. It reads saved
configuration rows, never legacy JSON or application models. Alembic owns the
transaction; failures must roll back both the repair and its revision registration.
"""

import json
import logging
from dataclasses import asdict, dataclass, field
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "d8726b1f4a90"
down_revision = "b5389f2ea741"
branch_labels = None
depends_on = None

BATCH_SIZE = 500
TABLE_NAMES = (
    "knowledges",
    "documents",
    "knowledge_parser_configs",
    "document_parser_configs",
)
logger = logging.getLogger("alembic.runtime.migration")


@dataclass
class ReconciliationReport:
    chunk_methods_backfilled: dict[str, int] = field(
        default_factory=lambda: {"custom": 0, "parent_child": 0}
    )
    mixed_chunk_methods: list[dict[str, Any]] = field(default_factory=list)
    folders_with_documents: list[dict[str, Any]] = field(default_factory=list)
    repairs: list[dict[str, str]] = field(default_factory=list)
    parent_child_qa_zeroed: int = 0


def backfill(connection: sa.Connection) -> ReconciliationReport:
    """Repair NULL presets and verify allowed changes without committing."""
    metadata = sa.MetaData()
    tables = {
        name: sa.Table(name, metadata, autoload_with=connection, resolve_fks=False)
        for name in TABLE_NAMES
    }
    knowledges, documents = tables["knowledges"], tables["documents"]
    configs = tables["knowledge_parser_configs"]
    document_configs = tables["document_parser_configs"]
    report = ReconciliationReport()
    last_id = None
    while True:
        query = (
            sa.select(knowledges.c.id, knowledges.c.type)
            .join(configs, configs.c.knowledge_id == knowledges.c.id)
            .where(configs.c.chunk_method.is_(None))
            .order_by(knowledges.c.id)
            .limit(BATCH_SIZE)
        )
        if last_id is not None:
            query = query.where(knowledges.c.id > last_id)
        owners = list(connection.execute(query).mappings())
        if not owners:
            break
        ids = [row["id"] for row in owners]
        categories = {
            row.kb_id: row
            for row in connection.execute(
                sa.select(
                    documents.c.kb_id,
                    sa.func.count(documents.c.id).label("document_count"),
                    sa.func.count(document_configs.c.document_id).label("configuration_count"),
                    sa.func.count()
                    .filter(document_configs.c.chunk_method == "parent_child")
                    .label("parent_child"),
                    sa.func.count()
                    .filter(document_configs.c.chunk_method.in_(("default", "custom")))
                    .label("ordinary"),
                )
                .select_from(
                    documents.outerjoin(
                        document_configs,
                        document_configs.c.document_id == documents.c.id,
                    )
                )
                .where(documents.c.kb_id.in_(ids))
                .group_by(documents.c.kb_id)
            )
        }
        saved = {
            row["knowledge_id"]: dict(row)
            for row in connection.execute(
                sa.select(configs).where(configs.c.knowledge_id.in_(ids))
            ).mappings()
        }
        expected = {}
        for owner in owners:
            owner_id = owner["id"]
            stats = categories.get(owner_id)
            if stats is None:
                continue
            if owner["type"] == "Folder":
                report.folders_with_documents.append(
                    {
                        "knowledge_id": str(owner_id),
                        "document_count": stats.document_count,
                    }
                )
                continue
            if owner["type"] not in {"General", "Web", "Third-party"}:
                raise RuntimeError(f"Unsupported knowledge type for NULL chunk repair: {owner_id}")
            if stats.configuration_count != stats.document_count:
                raise RuntimeError(f"Document configuration missing for knowledge: {owner_id}")
            if stats.parent_child + stats.ordinary != stats.document_count:
                raise RuntimeError(f"Invalid document chunk method for knowledge: {owner_id}")
            method = "parent_child" if stats.parent_child else "custom"
            current = saved[owner_id]
            updates = {"chunk_method": method}
            if current["auto_questions"] is None or (
                method == "parent_child" and current["auto_questions"] != 0
            ):
                updates["auto_questions"] = 0
                parent_qa = method == "parent_child" and current["auto_questions"] not in (None, 0)
                report.parent_child_qa_zeroed += int(parent_qa)
                report.repairs.append(
                    {
                        "knowledge_id": str(owner_id),
                        "field": "auto_questions",
                        "reason": "parent_child_qa_zeroed" if parent_qa else "required_default",
                    }
                )
            connection.execute(
                configs.update().where(configs.c.knowledge_id == owner_id).values(**updates)
            )
            expected[owner_id] = {**current, **updates}
            report.chunk_methods_backfilled[method] += 1
            report.repairs.append(
                {
                    "knowledge_id": str(owner_id),
                    "field": "chunk_method",
                    "reason": "parent_child_documents"
                    if stats.parent_child
                    else "ordinary_documents",
                }
            )
            if stats.parent_child and stats.ordinary:
                report.mixed_chunk_methods.append(
                    {
                        "knowledge_id": str(owner_id),
                        "parent_child_documents": stats.parent_child,
                        "ordinary_documents": stats.ordinary,
                    }
                )
        if expected:
            actual = {
                row["knowledge_id"]: dict(row)
                for row in connection.execute(
                    sa.select(configs).where(configs.c.knowledge_id.in_(list(expected)))
                ).mappings()
            }
            if actual != expected:
                raise RuntimeError("Stored configuration mismatch during NULL chunk repair")
        last_id = owners[-1]["id"]
    return report


def _lock_tables(connection: sa.Connection) -> None:
    if connection.dialect.name != "postgresql" or not connection.in_transaction():
        raise RuntimeError("NULL chunk repair requires an Alembic PostgreSQL transaction")
    if connection.exec_driver_sql("SELECT current_schema()").scalar_one() != "public":
        raise RuntimeError("NULL chunk repair requires the public schema")
    # Stop writers for deployment; these locks keep ownership and config pages stable.
    connection.exec_driver_sql(
        "LOCK TABLE knowledges, documents, knowledge_parser_configs, document_parser_configs "
        "IN SHARE ROW EXCLUSIVE MODE"
    )


def upgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("NULL chunk repair needs live data reads; use online upgrade, not --sql")
    connection = op.get_bind()
    try:
        _lock_tables(connection)
        report = backfill(connection)
    except sa.exc.SQLAlchemyError as exc:
        # Bound SQL parameters can contain saved credentials; do not expose them.
        raise RuntimeError(
            f"NULL chunk repair database operation failed ({type(exc).__name__}); "
            "transaction must roll back"
        ) from None
    logger.info(
        "NULL knowledge chunk methods validated; commit is pending: %s",
        json.dumps(asdict(report), ensure_ascii=False),
    )


def downgrade() -> None:
    raise RuntimeError(
        "NULL chunk repair preserves determined policies and cannot infer their previous state. "
        "Roll back the application, retaining these values and the Alembic revision."
    )
