"""PostgreSQL repository for field backfill: scope, scans and profile writes."""

# 数据仓储：统一负责回填所需 PostgreSQL 查询、用户分页、模型配置、归属校验、事务锁及画像读写。

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from src.application.ports.field_backfill import BackfillClaim, BackfillTask, Baseline, UserPage
from src.infrastructure.field_backfill.backfill_state import PAGE_SIZE, BackfillState
from src.infrastructure.field_backfill.profile import apply_backfill, read_backfill_baseline
from src.infrastructure.persistence.postgres.conditions import (
    active_user_in_workspace,
    active_users_in_workspace,
)
from src.infrastructure.persistence.postgres.scene_summary_config import (
    validate_and_resolve_model_id,
)
from src.infrastructure.postgres import PostgresManager
from src.models import (
    App,
    Conversation,
    EndUser,
    EndUserInfo,
    Workspace,
    WorkspaceDefaultModelPreset,
)


def _in_task_apps(app_ids: Sequence[str]) -> sa.ColumnElement[bool]:
    # Keep one bound parameter even for a scene shared by many apps.
    ids = sa.bindparam("app_ids", [UUID(app) for app in app_ids], type_=sa.ARRAY(App.id.type))
    return App.id == sa.any_(ids)


@contextmanager
def backfill_session(
    postgres: PostgresManager, state: BackfillState
) -> Iterator[BackfillRepository]:
    with postgres.session() as session:
        repo = BackfillRepository(session, state)
        repo.limit_queries()
        yield repo


class BackfillRepository:
    def __init__(self, session: Session, state: BackfillState) -> None:
        self.session = session
        self.state = state

    def limit_queries(self) -> None:
        # Transaction-local limits must not carry over to the next pool checkout.
        self.session.execute(
            select(
                sa.func.set_config("statement_timeout", "10s", True),
                sa.func.set_config("lock_timeout", "5s", True),
            )
        )

    def lock_workspace(self, workspace_id: UUID, *, exclusive: bool = True) -> None:
        # The field editor and reconciliation take the same exclusive lock.
        key = sa.func.hashtextextended(f"ontology-profile:{workspace_id}", 0)
        lock = sa.func.pg_advisory_xact_lock if exclusive else sa.func.pg_advisory_xact_lock_shared
        self.session.execute(select(lock(key)))

    def source(self, tenant_id: UUID, workspace_id: UUID) -> sa.Row | None:
        statement = (
            select(Workspace.id, Workspace.tenant_id, Workspace.storage_type)
            .where(
                Workspace.id == workspace_id,
                Workspace.tenant_id == tenant_id,
                Workspace.is_active.is_(True),
            )
            .with_for_update(read=True, of=Workspace)
        )
        return self.session.execute(statement).one_or_none()

    def baseline(self, task: BackfillTask, user: UUID) -> Baseline:
        return read_backfill_baseline(self, task, user)

    def write(
        self, task: BackfillTask, item: BackfillClaim, facts: list[str], baseline: Baseline
    ) -> None:
        apply_backfill(
            self, task, item.end_user_id, item.operation, facts, baseline, state=self.state
        )

    def user_is_active(self, task: BackfillTask, user_id: UUID) -> UUID | None:
        statement = (
            select(EndUser.id)
            .where(EndUser.id == user_id, *active_users_in_workspace(task.workspace_id))
            .with_for_update(read=True)
        )
        return self.session.scalar(statement)

    def lock_apps(self, task: BackfillTask, user: UUID | None = None) -> None:
        # A user may now have conversations in apps outside the original scan.
        if user is None:
            scope = _in_task_apps(task.app_ids)
        else:
            scope = sa.exists().where(
                Conversation.workspace_id == App.workspace_id,
                Conversation.app_id == App.id,
                Conversation.user_id == str(user),
            )
        self.session.execute(
            select(App.id)
            .where(App.workspace_id == task.workspace_id, scope)
            .order_by(App.id)
            .with_for_update(read=True, of=App)
        )

    def page(self, task: BackfillTask) -> tuple[UserPage, str, bool]:
        # Page before testing history so a page with no matches still advances.
        users = select(EndUser.id).where(*active_users_in_workspace(task.workspace_id))
        if task.cursor:
            users = users.where(EndUser.id > UUID(task.cursor))
        candidates = users.order_by(EndUser.id).limit(PAGE_SIZE).cte("candidates")
        cutoff = sa.func.timezone("UTC", sa.cast(task.submitted_at, sa.DateTime(timezone=True)))
        related = (
            select(1)
            .select_from(Conversation)
            .join(App, App.id == Conversation.app_id)
            .where(
                Conversation.user_id == sa.cast(candidates.c.id, sa.Text),
                Conversation.workspace_id == task.workspace_id,
                App.workspace_id == Conversation.workspace_id,
                App.is_active.is_(True),
                _in_task_apps(task.app_ids),
                sa.or_(Conversation.created_at.is_(None), Conversation.created_at <= cutoff),
            )
            .exists()
        )
        statement = select(candidates.c.id, related.label("related")).order_by(candidates.c.id)
        rows = self.session.execute(statement).all()
        page = {
            str(row.id): {"user": str(row.id), "operation": task.operation}
            for row in rows
            if row.related
        }
        return page, str(rows[-1].id) if rows else task.cursor, len(rows) < PAGE_SIZE

    def resolve_models(self, task: BackfillTask) -> tuple[UUID, UUID]:
        session = self.session
        workspace = session.scalar(
            select(Workspace).where(
                Workspace.id == task.workspace_id,
                Workspace.tenant_id == task.tenant_id,
                Workspace.is_active.is_(True),
            )
        )
        if workspace is None:
            raise ValueError("Backfill workspace is unavailable")
        preset = None
        if workspace.is_default_config:
            preset = session.scalar(
                select(WorkspaceDefaultModelPreset).where(
                    WorkspaceDefaultModelPreset.singleton_key == "default",
                )
            )
        # 默认配置优先使用当前预设，沿用 memory-jobs 对租户、公开模型及启用状态的校验。
        return tuple(
            validate_and_resolve_model_id(
                getattr(preset, kind + "_model_config_id") if preset else getattr(workspace, kind),
                kind,
                session,
                tenant_id=task.tenant_id,
                required=True,
                config_id=workspace.memory_config,
                workspace_id=workspace.id,
            )[0]
            for kind in ("llm", "embedding")
        )

    @staticmethod
    def _profile_scope(
        tenant_id: UUID, workspace_id: UUID, user: UUID
    ) -> tuple[sa.ColumnElement[bool], ...]:
        return (
            *active_user_in_workspace(end_user_id=user, workspace_id=workspace_id),
            Workspace.tenant_id == tenant_id,
        )

    def get_profile(
        self, tenant_id: UUID, workspace_id: UUID, user: UUID, *, for_update: bool = False
    ) -> sa.Row | None:
        statement = (
            select(EndUserInfo.meta_data, EndUserInfo.meta_data_new, EndUserInfo.updated_at)
            .select_from(EndUser)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .join(EndUserInfo, EndUserInfo.end_user_id == EndUser.id)
            .where(*self._profile_scope(tenant_id, workspace_id, user))
        )
        if for_update:
            statement = statement.with_for_update(of=EndUserInfo)
        return self.session.execute(statement).one_or_none()

    def ensure_profile(self, tenant_id: UUID, workspace_id: UUID, user: UUID) -> None:
        source = (
            select(
                sa.func.gen_random_uuid(),
                EndUser.id,
                sa.func.coalesce(EndUser.other_name, ""),
                sa.func.now(),
                sa.func.now(),
            )
            .select_from(EndUser)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .where(*self._profile_scope(tenant_id, workspace_id, user))
        )
        self.session.execute(
            pg_insert(EndUserInfo)
            .from_select(
                [
                    EndUserInfo.id,
                    EndUserInfo.end_user_id,
                    EndUserInfo.other_name,
                    EndUserInfo.created_at,
                    EndUserInfo.updated_at,
                ],
                source,
            )
            .on_conflict_do_nothing(index_elements=[EndUserInfo.end_user_id])
        )

    def update_locked_profile(self, user: UUID, column_name: str, document: dict) -> datetime:
        """Update the profile row already locked by get_profile(for_update=True)."""
        column = {"meta_data": EndUserInfo.meta_data, "meta_data_new": EndUserInfo.meta_data_new}[
            column_name
        ]
        return self.session.scalar(
            sa.update(EndUserInfo)
            .where(EndUserInfo.end_user_id == user)
            .values(
                {
                    column: document,
                    EndUserInfo.updated_at: sa.func.timezone("UTC", sa.func.clock_timestamp()),
                }
            )
            .returning(EndUserInfo.updated_at)
        )
