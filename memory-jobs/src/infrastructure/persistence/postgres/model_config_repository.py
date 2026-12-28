"""SQLAlchemy implementation of the model-configuration repository.

Runtime always reads the workspace's frozen snapshot model id; the legacy
global preset is only a write-time template and is never re-resolved here.
One outer join brings back the model row's tenant/active/public flags.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from src.domain.model_config.model import ModelConfigRow
from src.domain.shared.ids import ModelConfigId
from src.infrastructure.persistence.postgres.mappers import to_model_config_row
from src.models import MemoryConfigRow, ModelConfig


def _uuid_literal(value: UUID | None) -> sa.ColumnElement[Any]:
    """A bound UUID (or ``NULL``) safe to compare/join against ``model_configs.id``."""

    return sa.cast(sa.literal(value), postgresql.UUID(as_uuid=True))


class SqlAlchemyModelConfigRepository:
    """Resolve a model slot inside the Unit of Work's current transaction."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def resolve_model(
        self,
        *,
        config_id: ModelConfigId,
        slot: str,
        is_default_config: bool,
        workspace_model_id: UUID | None,
    ) -> ModelConfigRow | None:
        """Fetch config existence, the effective model id and its ``model_configs`` row.

        ``workspace_model_id`` is the workspace row's own frozen snapshot column
        already parsed; the legacy global preset is never re-resolved here.
        """

        _ = slot, is_default_config
        # Runtime always reads the workspace's own frozen snapshot column.
        effective_model_id = _uuid_literal(workspace_model_id)

        config_exists = sa.exists(
            select(1)
            .select_from(MemoryConfigRow)
            .where(
                MemoryConfigRow.config_id == config_id.value,
                MemoryConfigRow.workspace_id.is_not(None),
            )
        )
        effective = select(effective_model_id.label("model_id")).subquery()
        statement = (
            select(
                effective.c.model_id,
                config_exists.label("config_exists"),
                ModelConfig.id.label("model_row_id"),
                ModelConfig.tenant_id,
                ModelConfig.is_active,
                ModelConfig.is_public,
            )
            .select_from(effective)
            .outerjoin(ModelConfig, ModelConfig.id == effective.c.model_id)
        )
        row = self._session.execute(statement).mappings().one_or_none()
        return to_model_config_row(row)
