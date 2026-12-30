"""Dashboard read-only PostgreSQL queries; workspace filters are mandatory."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import String, cast, func, or_, select

from src.infrastructure.cypher.graph import DASHBOARD_ACTIVE_COUNTS_QUERY
from src.infrastructure.postgres import PostgresManager
from src.models.references import EndUser, MemoryConfigRow, MemoryIncrement, Workspace
from src.models.references.dashboard_model import (
    DashboardApiKey,
    DashboardApiKeyLog,
    DashboardApp,
    DashboardAppShare,
    DashboardKnowledge,
)
from src.repositories.end_user import active_users_in_workspace, scoped_end_user_select


class DashboardRepository:
    def __init__(self, postgres: PostgresManager) -> None:
        self.postgres = postgres

    def _end_user_filters(
        self,
        workspace_id: UUID,
        keyword: str | None,
        label: str | None,
        rag_counts: dict[str, int] | None,
        include_privacy_mode: bool = True,
    ):
        filters = list(active_users_in_workspace(workspace_id))
        if not include_privacy_mode:
            filters.append(EndUser.is_privacy_mode.is_(False))
        if rag_counts is None:
            filters.append(EndUser.memory_count > 0)
        else:
            memory_ids = [UUID(uid) for uid, count in rag_counts.items() if count > 0]
            if len(memory_ids) > 30000:
                raise ValueError("workspace has more than 30000 RAG hosts")
            filters.append(EndUser.id.in_(memory_ids))
        if label in ("long", "short"):
            filters.append(
                EndUser.identity_status == ("confirmed" if label == "long" else "temporary")
            )
        if keyword and keyword.strip():
            pattern = f"%{keyword.strip()}%"
            filters.append(
                or_(EndUser.other_name.ilike(pattern), cast(EndUser.id, String).ilike(pattern))
            )
        return filters

    async def candidate_ids(self, **criteria) -> list[UUID]:
        stmt = (
            select(EndUser.id)
            .where(*self._end_user_filters(**criteria))
            .order_by(EndUser.created_at.desc().nullslast(), EndUser.id.desc())
        )
        async with self.postgres.session() as session:
            return list((await session.scalars(stmt)).all())

    async def end_users(
        self,
        workspace_id: UUID,
        page: int,
        pagesize: int,
        keyword: str | None,
        label: str | None,
        rag_counts: dict[str, int] | None,
        include_privacy_mode: bool = True,
        *,
        sort: str = "default",
        descending: bool = False,
        page_ids: list[UUID] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        filters = self._end_user_filters(
            workspace_id, keyword, label, rag_counts, include_privacy_mode
        )
        base = (
            select(
                EndUser.id,
                EndUser.other_name,
                EndUser.other_id,
                EndUser.memory_count,
                EndUser.memory_tags,
                EndUser.write_time,
                EndUser.identity_features,
                EndUser.identity_status,
                EndUser.is_privacy_mode,
                Workspace.retention_days,
            )
            .outerjoin(Workspace, Workspace.id == EndUser.workspace_id)
            .where(*filters)
        )
        async with self.postgres.session() as session:
            if page_ids is not None:
                result = await session.execute(base.where(EndUser.id.in_(page_ids)))
                by_id = {row["id"]: dict(row) for row in result.mappings()}
                return [by_id[uid] for uid in page_ids if uid in by_id], len(by_id)

            ordering = [EndUser.created_at.desc().nullslast(), EndUser.id.desc()]
            if sort == "name":
                name = func.coalesce(
                    func.nullif(EndUser.other_name, ""), cast(EndUser.id, String)
                ).collate("zh-Hans-CN-x-icu")
                ordering.insert(0, name.desc() if descending else name.asc())
            elif sort == "total":
                count = EndUser.memory_count
                ordering.insert(0, count.desc() if descending else count.asc())
            total = int(
                (await session.scalar(select(func.count()).select_from(base.subquery()))) or 0
            )
            rows = (
                (
                    await session.execute(
                        base.order_by(*ordering)
                        .offset((page - 1) * pagesize)
                        .limit(pagesize)
                    )
                )
                .mappings()
                .all()
            )
        return [dict(row) for row in rows], total

    async def memory_counts(
        self, workspace_id: UUID, ids: list[UUID] | None = None
    ) -> list[dict[str, Any]]:
        stmt = select(EndUser.id, EndUser.other_name, EndUser.memory_count).where(
            *active_users_in_workspace(workspace_id)
        )
        if ids is not None:
            stmt = stmt.where(EndUser.id.in_(ids))
        async with self.postgres.session() as session:
            rows = (await session.execute(stmt.order_by(EndUser.id.asc()))).mappings().all()
        return [
            {
                "end_user_id": str(row["id"]),
                "other_name": row["other_name"] or None,
                "memory_count": int(row["memory_count"] or 0),
            }
            for row in rows
        ]

    async def increments(
        self, workspace_id: UUID, start: datetime, end: datetime
    ) -> list[dict[str, Any]]:
        day = func.date(MemoryIncrement.created_at)
        rank = (
            func.row_number()
            .over(
                partition_by=day,
                order_by=(MemoryIncrement.created_at.desc(), MemoryIncrement.id.desc()),
            )
            .label("rank")
        )
        ranked = (
            select(day.label("date"), MemoryIncrement.total_num, rank)
            .where(
                MemoryIncrement.workspace_id == workspace_id,
                MemoryIncrement.created_at >= start,
                MemoryIncrement.created_at <= end,
            )
            .subquery()
        )
        async with self.postgres.session() as session:
            rows = (
                (
                    await session.execute(
                        select(ranked.c.date, ranked.c.total_num)
                        .where(ranked.c.rank == 1)
                        .order_by(ranked.c.date.asc())
                    )
                )
                .mappings()
                .all()
            )
        return [dict(row) for row in rows]

    async def workspace_config(self, workspace_id: UUID) -> dict[str, str | None]:
        async with self.postgres.session() as session:
            row = (
                await session.execute(
                    select(Workspace.memory_config, MemoryConfigRow.config_name)
                    .outerjoin(
                        MemoryConfigRow, MemoryConfigRow.config_id == Workspace.memory_config
                    )
                    .where(Workspace.id == workspace_id)
                )
            ).first()
        return {
            "memory_config_id": str(row.memory_config) if row and row.memory_config else None,
            "memory_config_name": row.config_name if row else None,
        }

    async def chunk_summary(self, workspace_id: UUID, user_id: UUID) -> dict[str, Any] | None:
        stmt = scoped_end_user_select(
            EndUser.user_summary,
            EndUser.rag_tags,
            EndUser.rag_personas,
            end_user_id=user_id,
            workspace_id=workspace_id,
        )
        async with self.postgres.session() as session:
            row = (await session.execute(stmt)).mappings().first()
        return dict(row) if row else None

    async def chunk_insight(self, workspace_id: UUID, user_id: UUID) -> dict[str, Any] | None:
        stmt = scoped_end_user_select(
            EndUser.memory_insight,
            EndUser.behavior_pattern,
            EndUser.key_findings,
            EndUser.growth_trajectory,
            end_user_id=user_id,
            workspace_id=workspace_id,
        )
        async with self.postgres.session() as session:
            row = (await session.execute(stmt)).mappings().first()
        return dict(row) if row else None

    async def active_counts(self, neo4j, ids: list[str]) -> dict[str, int]:
        rows = await neo4j.read_query(
            DASHBOARD_ACTIVE_COUNTS_QUERY,
            ids=ids,
        )
        return {row["uid"]: int(row["count"]) for row in rows}

    async def common_counters(self, workspace_id: UUID, today: datetime, now: datetime):
        """One snapshot for app/knowledge/API totals and their yesterday baselines.

        ``today`` is the UTC day boundary used for ``< today`` cutoffs;
        ``now`` is the snapshot instant for ``api_until_now``. Callers that cache
        this snapshot must treat ``now`` as approximate (up to the cache TTL).

        Counter definitions (kept identical to the legacy implementation):
        - ``total_app`` = active own apps + distinct active apps shared into this
          workspace from another workspace (same-workspace source apps are
          excluded so they are not counted twice; dangling shares are ignored).
        - ``app_change_today`` / ``app_yesterday`` count active share rows
          (own app count + share count), so they intentionally differ from
          ``total_app`` when a share points at an inactive app.
        - ``total_api_call`` counts logs joined to this workspace's API keys
          (only depends on the existing api_key_id foreign key).

        ``apps`` is read twice: once in ``own_apps`` and once joined in
        ``shares`` for the shared distinct count; every other table is scanned
        once, with filtered aggregates replacing the per-counter scalar
        subqueries.
        """

        own_apps = (
            select(
                func.count().label("total"),
                func.count()
                .filter(DashboardApp.created_at < today)
                .label("yesterday"),
            )
            .where(
                DashboardApp.workspace_id == workspace_id,
                DashboardApp.is_active.is_(True),
            )
            .subquery()
        )
        shares = (
            select(
                func.count().label("total"),
                func.count()
                .filter(DashboardAppShare.created_at < today)
                .label("yesterday"),
                func.count(func.distinct(DashboardApp.id))
                .filter(
                    DashboardApp.is_active.is_(True),
                    DashboardApp.workspace_id != workspace_id,
                )
                .label("shared_total"),
            )
            .select_from(DashboardAppShare)
            .outerjoin(DashboardApp, DashboardApp.id == DashboardAppShare.source_app_id)
            .where(
                DashboardAppShare.target_workspace_id == workspace_id,
                DashboardAppShare.is_active.is_(True),
            )
            .subquery()
        )
        knowledge = (
            select(
                func.count().label("total"),
                func.count()
                .filter(DashboardKnowledge.created_at < today)
                .label("yesterday"),
            )
            .where(
                DashboardKnowledge.workspace_id == workspace_id,
                DashboardKnowledge.status == 1,
                DashboardKnowledge.parent_id == DashboardKnowledge.workspace_id,
            )
            .subquery()
        )
        api = (
            select(
                func.count().label("total"),
                func.count().filter(DashboardApiKeyLog.created_at < now).label("until_now"),
                func.count().filter(DashboardApiKeyLog.created_at < today).label("yesterday"),
            )
            .select_from(DashboardApiKeyLog)
            .join(DashboardApiKey, DashboardApiKey.id == DashboardApiKeyLog.api_key_id)
            .where(DashboardApiKey.workspace_id == workspace_id)
            .subquery()
        )
        stmt = select(
            (own_apps.c.total + shares.c.shared_total).label("total_app"),
            knowledge.c.total.label("total_knowledge"),
            api.c.total.label("total_api_call"),
            (own_apps.c.total + shares.c.total).label("app_change_today"),
            (own_apps.c.yesterday + shares.c.yesterday).label("app_yesterday"),
            knowledge.c.yesterday.label("knowledge_yesterday"),
            api.c.until_now.label("api_until_now"),
            api.c.yesterday.label("api_yesterday"),
        )
        async with self.postgres.session() as session:
            row = (await session.execute(stmt)).mappings().one()
        return {key: int(value or 0) for key, value in row.items()}

    async def total_only(self, workspace_id: UUID, user_id: UUID | None) -> int:
        stmt = select(func.coalesce(func.sum(EndUser.memory_count), 0)).where(
            *active_users_in_workspace(workspace_id)
        )
        if user_id is not None:
            stmt = stmt.where(EndUser.id == user_id)
        async with self.postgres.session() as session:
            return int((await session.scalar(stmt)) or 0)

    async def last_memory_total(self, workspace_id: UUID, before: datetime) -> int | None:
        stmt = (
            select(MemoryIncrement.total_num)
            .where(
                MemoryIncrement.workspace_id == workspace_id, MemoryIncrement.created_at < before
            )
            .order_by(MemoryIncrement.created_at.desc(), MemoryIncrement.id.desc())
            .limit(1)
        )
        async with self.postgres.session() as session:
            value = await session.scalar(stmt)
        return int(value) if value is not None else None
