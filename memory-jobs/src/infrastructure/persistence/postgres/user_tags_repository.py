"""Read Tag candidates and write the host cache with optimistic concurrency."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import exists, or_, select, update
from sqlalchemy.orm import Session, sessionmaker
from task_bridge.metadata_migration import metadata_read_expression

from src.application.ports.user_tags import TagSource, UserTagsRepository
from src.domain.shared.clock import utc_now_naive
from src.domain.shared.ids import TenantId
from src.models import EndUser, EndUserInfo, Workspace


class PostgresUserTagsRepository(UserTagsRepository):
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def page(self, after_id: UUID | None, limit: int) -> list[tuple[UUID, UUID]]:
        query = (
            select(EndUser.id, EndUser.workspace_id)
            .join(EndUserInfo, EndUserInfo.end_user_id == EndUser.id)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .where(
                EndUser.is_active.is_(True),
                Workspace.is_active.is_(True),
                EndUser.memory_count > 0,
                or_(
                    EndUser.memory_tags.is_(None),
                    EndUser.memory_tags_source_fingerprint.is_(None),
                    EndUser.memory_tags_updated_at.is_(None),
                    EndUserInfo.updated_at > EndUser.memory_tags_updated_at,
                ),
            )
            .order_by(EndUser.id)
            .limit(limit)
        )
        if after_id is not None:
            query = query.where(EndUser.id > after_id)
        with self._sessions() as session:
            return [(user_id, wid) for user_id, wid in session.execute(query)]

    def source(self, workspace_id: UUID, user_id: UUID) -> TagSource | None:
        query = (
            select(
                Workspace.tenant_id,
                metadata_read_expression(EndUserInfo.meta_data, EndUserInfo.meta_data_new),
                EndUserInfo.meta_data_new.is_(None),
                EndUserInfo.updated_at,
                EndUser.memory_tags,
                EndUser.memory_tags_source_fingerprint,
            )
            .select_from(EndUser)
            .join(EndUserInfo, EndUserInfo.end_user_id == EndUser.id)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .where(
                EndUser.id == user_id,
                EndUser.workspace_id == workspace_id,
                EndUser.is_active.is_(True),
                Workspace.is_active.is_(True),
                Workspace.tenant_id.is_not(None),
            )
        )
        with self._sessions() as session:
            source = session.execute(query).one_or_none()
            if source is None:
                return None
            tenant, metadata, legacy_metadata, updated_at, tags, fingerprint = source
            return TagSource(
                TenantId(tenant), metadata, updated_at, tags, fingerprint, legacy_metadata
            )

    def update(
        self,
        workspace_id: UUID,
        user_id: UUID,
        expected_version: datetime | None,
        tags: list[str],
        fingerprint: str,
    ) -> bool:
        statement = (
            update(EndUser)
            .where(
                EndUser.id == user_id,
                EndUser.workspace_id == workspace_id,
                EndUser.is_active.is_(True),
                exists().where(Workspace.id == workspace_id, Workspace.is_active.is_(True)),
                exists().where(
                    EndUserInfo.end_user_id == user_id,
                    EndUserInfo.updated_at.is_not_distinct_from(expected_version),
                ),
            )
            .values(
                memory_tags=tags,
                memory_tags_source_fingerprint=fingerprint,
                memory_tags_updated_at=utc_now_naive(),
            )
        )
        with self._sessions.begin() as session:
            return bool(session.execute(statement).rowcount)
