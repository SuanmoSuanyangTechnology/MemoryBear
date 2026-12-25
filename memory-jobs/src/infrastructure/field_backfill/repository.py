"""Synchronous scope checks and bounded scans in the memory-jobs worker."""

from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import select, text
from task_bridge.field_backfill.backfill_state import PAGE_SIZE, BackfillState

from src.infrastructure.field_backfill.profile import apply_backfill, read_backfill_baseline
from src.infrastructure.persistence.postgres.scene_summary_config import (
    validate_and_resolve_model_id,
)
from src.models import Workspace, WorkspaceDefaultModelPreset

WORKSPACE_SOURCE = """
    SELECT w.id, w.tenant_id, w.storage_type
    FROM workspaces w
    WHERE w.id = :workspace AND w.is_active IS TRUE
    FOR SHARE OF w
"""

LOCK_WORKSPACE = """
    SELECT pg_advisory_xact_lock(
        hashtextextended('ontology-profile:' || CAST(:workspace AS uuid)::text, 0)
    )
"""

LOCK_WORKSPACE_SHARED = LOCK_WORKSPACE.replace(
    "pg_advisory_xact_lock(",
    "pg_advisory_xact_lock_shared(",
)


@contextmanager
def backfill_session(postgres, state):
    with postgres.session() as session:
        repo = BackfillRepository(session, state)
        repo.limit_queries()
        yield repo


class BackfillRepository:
    def __init__(self, session, state):
        self.session = session
        self.state = state

    def limit_queries(self):
        # 同步线程不能依赖 asyncio 的超时取消，PG 锁等待也必须受限。
        self.session.execute(text("SET LOCAL statement_timeout = '10s'"))
        self.session.execute(text("SET LOCAL lock_timeout = '5s'"))

    def lock_workspace(self, workspace_id, *, exclusive=True):
        self.session.execute(
            text(LOCK_WORKSPACE if exclusive else LOCK_WORKSPACE_SHARED),
            {"workspace": workspace_id},
        )

    def source(self, tenant_id, workspace_id):
        source = (
            self.session.execute(
                text(WORKSPACE_SOURCE),
                {"workspace": workspace_id},
            )
        ).one_or_none()
        if source is None or source.tenant_id != tenant_id:
            return None
        return source

    def baseline(self, task, user):
        return read_backfill_baseline(self.session, task, user)

    def write(self, task, item, facts, baseline):
        apply_backfill(
            self.session, task, item.end_user_id, item.operation, facts, baseline, state=self.state
        )

    def user_is_active(self, task, user_id):
        return self.session.scalar(
            text("""
            SELECT id FROM end_users
            WHERE id = :user AND workspace_id = :workspace AND is_active IS TRUE
            FOR SHARE
        """),
            {"user": user_id, "workspace": task.workspace_id},
        )

    def lock_apps(self, task, user=None):
        # 绑定写入会先对 apps 取排他行锁。扫描时保护本轮应用，写回时保护
        # 该用户有会话的应用。持锁期间只调用只读校验，不执行图检索或模型推理。
        self.session.execute(
            text("""
            SELECT a.id FROM apps a
            WHERE a.workspace_id = :workspace AND (
                (CAST(:user AS uuid) IS NULL AND a.id = ANY(CAST(:apps AS uuid[])))
                OR EXISTS (
                    SELECT 1 FROM conversations c
                    WHERE c.workspace_id = a.workspace_id AND c.app_id = a.id
                    AND c.user_id = CAST(:user AS uuid)::text
                )
            )
            ORDER BY a.id FOR SHARE OF a
            """),
            {
                "workspace": task.workspace_id,
                "apps": [UUID(app) for app in task.app_ids],
                "user": user,
            },
        )

    def page(self, run):
        workspace_id = UUID(run["workspace_id"])
        cutoff = BackfillState.summary(run).submitted_at
        rows = self.session.execute(
            text("""
            WITH candidates AS (
                SELECT id FROM end_users
                WHERE workspace_id = :workspace AND is_active IS TRUE
                  AND (CAST(:cursor AS uuid) IS NULL OR id > CAST(:cursor AS uuid))
                ORDER BY id LIMIT :limit
            )
            SELECT c.id, EXISTS (
                SELECT 1 FROM conversations history
                JOIN apps a ON a.id = history.app_id AND a.workspace_id = history.workspace_id
                           AND a.is_active IS TRUE
                WHERE history.user_id = c.id::text AND history.workspace_id = :workspace
                  AND a.id = ANY(CAST(:apps AS uuid[]))
                  AND (history.created_at IS NULL
                       OR history.created_at <= CAST(:cutoff AS timestamptz) AT TIME ZONE 'UTC')
            ) AS related
            FROM candidates c ORDER BY c.id
        """),
            {
                "workspace": workspace_id,
                "apps": [UUID(app) for app in run["app_ids"]],
                "cursor": UUID(run["cursor"]) if run["cursor"] else None,
                "cutoff": cutoff,
                "limit": PAGE_SIZE,
            },
        )
        candidates = list(rows)
        return (
            {
                str(user): {"user": str(user), "operation": run["operation"]}
                for user, related in candidates
                if related
            },
            str(candidates[-1][0]) if candidates else run["cursor"],
            len(candidates) < PAGE_SIZE,
        )

    def resolve_models(self, task):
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
