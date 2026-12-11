import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import List, NamedTuple, Optional, Set, TypedDict

import sqlalchemy as sa
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from task_bridge.metadata_migration import metadata_read_expression

from app.core.logging_config import get_db_logger
from app.core.utils.datetime_utils import utcnow_naive
from app.models import User
from app.models.end_user_info_model import EndUserInfo
from app.models.end_user_model import EndUser, EndUserMerge
from app.models.workspace_model import Workspace
from app.utils.redis_cache import redis_cache

# 获取数据库专用日志器
db_logger = get_db_logger()
_GRACE_PERIOD_UPDATE_BATCH_SIZE = 1000


class UserTagRefreshCandidate(NamedTuple):
    """扫描阶段使用的轻量候选记录，避免批量加载完整 metadata。"""

    end_user_id: uuid.UUID
    workspace_id: uuid.UUID
    metadata_updated_at: datetime | None


class MemoryCacheRefreshFields(NamedTuple):
    """洞察/摘要 scan 使用的原始字段。"""

    end_user_id: uuid.UUID
    workspace_id: uuid.UUID
    write_time: datetime | None
    metadata_updated_at: datetime | None
    memory_insight_updated_at: datetime | None
    user_summary_updated_at: datetime | None


class ReflectionScanCandidate(NamedTuple):
    """高频反思 scan 的轻量候选：只含派发与周期判断所需字段。"""

    end_user_id: uuid.UUID
    reflection_time: datetime | None


class MemoryInsightSourceRow(TypedDict):
    meta_data: object
    metadata_row_exists: bool
    metadata_updated_at: datetime | None
    write_time: datetime | None
    memory_insight_updated_at: datetime | None


def is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
        return True
    except (ValueError, TypeError):
        return False


class EndUserRepository:
    def __init__(self, db: Session | AsyncSession):
        self.db = db

    @staticmethod
    def _temporary_expires_at_expr():
        """临时身份过期时间表达式：write_time + retention_days 天。

        write_time 或 retention_days 任一为 NULL 时结果为 NULL。
        """
        return EndUser.write_time + Workspace.retention_days * sa.text("INTERVAL '1 day'")

    @staticmethod
    def _expired_temporary_filter():
        """Build the filter for temporary identities eligible for deletion."""
        expires_at = EndUserRepository._temporary_expires_at_expr()
        return (
            EndUser.is_active == sa.true(),
            EndUser.identity_status == "temporary",
            EndUser.write_time.is_not(None),
            Workspace.retention_days.is_not(None),
            expires_at < func.now(),
            or_(
                EndUser.grace_period_until.is_(None),
                EndUser.grace_period_until < func.now(),
            ),
        )

    def mark_grace_period_for_expired_users(
            self,
            workspace_id: uuid.UUID,
            retention_days: int,
            grace_period_until: datetime,
            reference_time: datetime,
    ) -> int:
        """Mark currently expired temporary identities with a grace deadline.

        Args:
            workspace_id: Workspace whose temporary identities are evaluated.
            retention_days: New retention duration in whole days.
            grace_period_until: Naive UTC deadline assigned to affected identities.
            reference_time: Naive UTC timestamp used for a consistent expiry cutoff.
        """
        cutoff_time = reference_time - timedelta(days=retention_days)
        affected_count = 0
        last_write_time: datetime | None = None
        last_end_user_id: uuid.UUID | None = None

        while True:
            candidates_query = self.db.query(EndUser.id, EndUser.write_time).filter(
                EndUser.workspace_id == workspace_id,
                EndUser.is_active == sa.true(),
                EndUser.identity_status == "temporary",
                EndUser.write_time.is_not(None),
                EndUser.write_time < cutoff_time,
            )
            if last_write_time is not None and last_end_user_id is not None:
                candidates_query = candidates_query.filter(
                    sa.tuple_(EndUser.write_time, EndUser.id)
                    > sa.tuple_(last_write_time, last_end_user_id)
                )

            candidates = (
                candidates_query
                .order_by(EndUser.write_time.asc(), EndUser.id.asc())
                .limit(_GRACE_PERIOD_UPDATE_BATCH_SIZE)
                .all()
            )
            if not candidates:
                break

            candidate_ids = [candidate.id for candidate in candidates]
            result = self.db.execute(
                update(EndUser)
                .where(
                    EndUser.id.in_(candidate_ids),
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active == sa.true(),
                    EndUser.identity_status == "temporary",
                    EndUser.write_time.is_not(None),
                    EndUser.write_time < cutoff_time,
                )
                .values(grace_period_until=grace_period_until)
            )
            affected_count += max(result.rowcount or 0, 0)
            last_write_time = candidates[-1].write_time
            last_end_user_id = candidates[-1].id

            if len(candidates) < _GRACE_PERIOD_UPDATE_BATCH_SIZE:
                break

        return affected_count

    def get_expired_temporary_end_user_ids(self) -> List[uuid.UUID]:
        """按空间有效期和最后写入时间稳定查询全部过期临时身份 ID。"""
        retention_workspaces = (
            self.db.query(Workspace.id, Workspace.retention_days)
            .filter(Workspace.retention_days.is_not(None))
            .all()
        )
        if not retention_workspaces:
            return []

        scan_time = utcnow_naive()
        candidates: list[tuple[uuid.UUID, datetime]] = []
        for workspace_id, retention_days in retention_workspaces:
            cutoff_time = scan_time - timedelta(days=retention_days)
            rows = (
                self.db.query(EndUser.id, EndUser.write_time)
                .filter(
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active == sa.true(),
                    EndUser.identity_status == "temporary",
                    EndUser.write_time.is_not(None),
                    EndUser.write_time < cutoff_time,
                    or_(
                        EndUser.grace_period_until.is_(None),
                        EndUser.grace_period_until < scan_time,
                    ),
                )
                .order_by(EndUser.write_time.asc(), EndUser.id.asc())
                .all()
            )
            candidates.extend((row.id, row.write_time) for row in rows)

        candidates.sort(key=lambda candidate: (candidate[1], candidate[0].int))
        return [end_user_id for end_user_id, _ in candidates]

    def is_expired_temporary_end_user(self, end_user_id: uuid.UUID) -> bool:
        """删除前重新确认身份仍为临时、活跃且已超过当前空间保留期。"""
        return (
            self.db.query(EndUser.id)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .filter(
                EndUser.id == end_user_id,
                *self._expired_temporary_filter(),
            )
            .first()
            is not None
        )

    @contextmanager
    def _acquire_eu_lock(self, workspace_id, other_id):
        """获取 EndUser 创建/查找的排他锁，防止并发重复创建。

        使用 pg_advisory_xact_lock，锁在事务提交/回滚时自动释放，
        无需显式 unlock。
        """
        self.db.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"{workspace_id}|{other_id}"},
        )
        yield

    def get_end_users_by_app_id(self, app_id: uuid.UUID) -> List[EndUser]:
        """根据应用ID查询宿主"""
        try:
            end_users = (
                self.db.query(EndUser)
                .filter(EndUser.app_id == app_id, EndUser.is_active == True)
                .all()
            )
            db_logger.info(f"成功查询应用 {app_id} 下的 {len(end_users)} 个宿主")
            return end_users
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"查询应用 {app_id} 下宿主时出错: {str(e)}")
            raise

    def get_end_users_by_workspace(self, workspace_id: uuid.UUID) -> List[EndUser]:
        """获取指定 workspace 下的所有 end_user"""
        try:
            end_users = (
                self.db.query(EndUser)
                .filter(EndUser.workspace_id == workspace_id, EndUser.is_active == True)
                .all()
            )
            db_logger.info(f"成功查询工作空间 {workspace_id} 下的 {len(end_users)} 个终端用户")
            return end_users
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"查询工作空间 {workspace_id} 下终端用户时出错: {str(e)}")
            raise

    def get_active_end_users_by_workspace(
        self, workspace_id: uuid.UUID, active_since: datetime
    ) -> List[EndUser]:
        """获取指定 workspace 下最近活跃的 end_user（write_time > active_since）。

        活跃性过滤下沉到 SQL 层，避免应用层逐个用户再查一次 write_time（消除 N+1）。
        """
        try:
            end_users = (
                self.db.query(EndUser)
                .filter(
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active == True,
                    EndUser.write_time > active_since,
                )
                .all()
            )
            db_logger.info(f"成功查询工作空间 {workspace_id} 下的 {len(end_users)} 个活跃终端用户")
            return end_users
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"查询工作空间 {workspace_id} 下活跃终端用户时出错: {str(e)}")
            raise

    async def get_end_users_by_workspace_async(
        self, workspace_id: uuid.UUID
    ) -> List[EndUser]:
        """获取指定 workspace 下的所有活跃 end_user（异步版本）
        返回结果按 created_at 从新到旧排序（NULL 值排在最后）
        """
        from sqlalchemy import desc, nullslast
        try:
            result = await self.db.execute(
                select(EndUser)
                .filter(EndUser.workspace_id == workspace_id, EndUser.is_active == True)
                .order_by(
                    nullslast(desc(EndUser.created_at)),
                    desc(EndUser.id),
                )
            )
            end_users = list(result.scalars().all())
            db_logger.info(f"成功查询工作空间 {workspace_id} 下的 {len(end_users)} 个终端用户")
            return end_users
        except Exception as e:
            await self.db.rollback()
            db_logger.error(f"查询工作空间 {workspace_id} 下终端用户时出错: {str(e)}")
            raise

    async def get_active_end_user_ids_page_async(
        self,
        workspace_id: uuid.UUID,
        after_id: uuid.UUID | None = None,
        limit: int = 200,
    ) -> List[uuid.UUID]:
        """按 ID 游标分页查询 workspace 下的活跃终端用户 ID。"""
        try:
            result = await self.db.execute(
                self._build_active_end_user_ids_page_query(workspace_id, after_id, limit)
            )
            return list(result.scalars().all())
        except Exception as e:
            await self.db.rollback()
            db_logger.error(
                "分页查询工作空间 %s 下活跃终端用户 ID 时出错: %s",
                workspace_id,
                str(e),
            )
            raise

    def get_active_end_user_ids_page(
        self,
        workspace_id: uuid.UUID,
        after_id: uuid.UUID | None = None,
        limit: int = 200,
    ) -> List[uuid.UUID]:
        """Read active user IDs using a synchronous worker session."""
        try:
            result = self.db.execute(
                self._build_active_end_user_ids_page_query(workspace_id, after_id, limit)
            )
            return list(result.scalars().all())
        except Exception:
            self.db.rollback()
            db_logger.exception("Failed to page active users: workspace_id=%s", workspace_id)
            raise

    def get_recently_active_end_user_ids_page(
        self,
        workspace_id: uuid.UUID,
        active_since: datetime,
        after_id: uuid.UUID | None = None,
        limit: int = 500,
    ) -> List[uuid.UUID]:
        """按 ID 游标分页查询 workspace 下「有记忆且最近活跃」的用户 ID。

        扫描任务的统一取数入口：``is_active`` + ``write_time > active_since`` +
        ``memory_count > 0`` 全部下沉 SQL，调用方不再把空间内用户整行载入内存，
        也不会为每个用户单独回查 write_time（消除 N+1 与逐行 INFO 日志）。
        """
        try:
            result = self.db.execute(
                self._build_recently_active_scan_query(
                    (EndUser.id,), workspace_id, active_since, after_id, limit
                )
            )
            return list(result.scalars().all())
        except Exception:
            self.db.rollback()
            db_logger.exception(
                "分页查询工作空间 %s 下最近活跃终端用户 ID 时出错", workspace_id
            )
            raise

    def get_recently_active_reflection_candidates_page(
        self,
        workspace_id: uuid.UUID,
        active_since: datetime,
        after_id: uuid.UUID | None = None,
        limit: int = 500,
    ) -> List[ReflectionScanCandidate]:
        """分页查询反思扫描候选（ID + reflection_time），过滤口径同 ID 分页查询。"""
        try:
            rows = self.db.execute(
                self._build_recently_active_scan_query(
                    (EndUser.id, EndUser.reflection_time),
                    workspace_id,
                    active_since,
                    after_id,
                    limit,
                )
            ).all()
            return [ReflectionScanCandidate(row[0], row[1]) for row in rows]
        except Exception:
            self.db.rollback()
            db_logger.exception(
                "分页查询工作空间 %s 下反思扫描候选时出错", workspace_id
            )
            raise

    def count_inactive_end_users_by_workspace(
        self,
        workspace_id: uuid.UUID,
        active_since: datetime,
    ) -> int:
        """统计 workspace 下「有记忆但最近不活跃」而被跳过的有效用户数。

        与 :meth:`get_recently_active_end_user_ids_page` 的过滤口径互补：
        ``write_time`` 为空或早于 ``active_since`` 都算不活跃；``memory_count = 0``
        属于前置过滤，不计入本指标。
        """
        try:
            result = self.db.execute(
                select(func.count(EndUser.id)).where(
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active.is_(True),
                    EndUser.memory_count > 0,
                    or_(
                        EndUser.write_time.is_(None),
                        EndUser.write_time <= active_since,
                    ),
                )
            )
            return int(result.scalar_one())
        except Exception:
            self.db.rollback()
            db_logger.exception(
                "统计工作空间 %s 下不活跃终端用户数时出错", workspace_id
            )
            raise

    @staticmethod
    def _build_recently_active_scan_query(columns, workspace_id, active_since, after_id, limit):
        """扫描任务统一的候选集查询：有记忆 + 最近活跃 + 主键游标分页。"""
        stmt = select(*columns).where(
            EndUser.workspace_id == workspace_id,
            EndUser.is_active.is_(True),
            EndUser.write_time > active_since,
            EndUser.memory_count > 0,
        )
        if after_id is not None:
            stmt = stmt.where(EndUser.id > after_id)
        return stmt.order_by(EndUser.id.asc()).limit(limit)

    @staticmethod
    def _build_active_end_user_ids_page_query(workspace_id, after_id, limit):
        stmt = select(EndUser.id).where(
            EndUser.workspace_id == workspace_id,
            EndUser.is_active.is_(True),
        )
        if after_id is not None:
            stmt = stmt.where(EndUser.id > after_id)
        return stmt.order_by(EndUser.id.asc()).limit(limit)

    @redis_cache(prefix="hot_tags", id_arg="workspace_id", skip_args=["self"])
    async def get_hot_memory_tags_by_workspace_async(
        self,
        workspace_id: uuid.UUID,
        limit: int,
        max_tag_length: int,
    ) -> List[tuple]:
        """聚合指定 workspace 下活跃终端用户名片 Tag 的 Top-N 热门标签。

        聚合整体下沉到 PostgreSQL：JSONB 数组在库内展开、按展示规则规范化（空白
        折叠 / 去空 / 长度上限）后按大小写折叠键合并。返回行数由 ``limit`` 决定，
        不再随空间内用户数增长，也不再需要把全量用户的 memory_tags 搬进应用层。

        规范化规则的真源在 ``core.memory.analytics.user_card_tags``：写侧
        ``validate_user_card_tags`` 已保证落库数据满足同一套约束，这里是为历史脏
        数据在库内再兜一层。与原 Python 实现存在三处已知差异：

        1. 代表文本取同一折叠键下码点序最小值，原实现取扫描序首个——原仓储查询
           没有 ORDER BY，扫描序本身不确定，故这里反而更稳定；
        2. 大小写合并用 ``lower()``，Python 侧是 ``casefold()``，仅 ß / İ 等极少数
           码位的结果不同；
        3. 不再复校每用户 ≤5 条上限（写侧已限制），仅超出上限的历史行会多计。

        Args:
            workspace_id: 目标工作空间
            limit: 返回的标签数量上限
            max_tag_length: Tag 字符长度上限。由调用方传入，因为本仓储不能反向
                导入 ``core.memory.analytics.user_card_tags``（该模块已导入本仓储，
                反向导入会成环）

        Returns:
            List[tuple[str, int]]: [(代表文本, 采用该 Tag 的用户数)]，已按
            frequency 降序、代表文本升序排列
        """
        # 展开每个活跃用户的 memory_tags；非数组的脏值退化为空数组，避免展开报错
        expanded_tag = (
            func.jsonb_array_elements_text(
                sa.case(
                    (
                        func.jsonb_typeof(EndUser.memory_tags) == "array",
                        EndUser.memory_tags,
                    ),
                    else_=func.jsonb_build_array(),
                )
            )
            .table_valued(sa.column("value", sa.Text))
            .lateral()
        )
        tag = func.btrim(
            func.regexp_replace(expanded_tag.c.value, "[[:space:]]+", " ", "g")
        )

        # 同一用户同名（折叠大小写后）只计一次，与 normalize_stored_user_card_tags
        # 的 seen 去重对齐
        per_user_tags = (
            select(
                EndUser.id.label("end_user_id"),
                tag.label("tag"),
                func.lower(tag).label("tag_key"),
            )
            .select_from(EndUser)
            .join(expanded_tag, sa.true())
            .where(
                EndUser.workspace_id == workspace_id,
                EndUser.is_active.is_(True),
                tag != "",
                func.char_length(tag) <= max_tag_length,
            )
            .distinct()
            .cte("per_user_tags")
        )

        # 代表文本与并列排序都锁到 COLLATE "C"（等价码点序），使结果不随库的
        # collation 漂移，也对齐原 Python 的字符串比较
        hot_tag_name = func.min(sa.collate(per_user_tags.c.tag, "C"))
        user_count = func.count(sa.distinct(per_user_tags.c.end_user_id))
        statement = (
            select(
                hot_tag_name.label("name"),
                user_count.label("frequency"),
            )
            .group_by(per_user_tags.c.tag_key)
            .order_by(user_count.desc(), hot_tag_name.asc())
            .limit(limit)
        )

        try:
            result = await self.db.execute(statement)
            return [(name, int(frequency)) for name, frequency in result.all()]
        except Exception as e:
            await self.db.rollback()
            db_logger.error(
                f"聚合工作空间 {workspace_id} 下热门记忆标签时出错: {str(e)}"
            )
            raise

    def get_end_users_count_by_workspace(self, workspace_id: uuid.UUID) -> int:
        """获取指定 workspace 下的所有 end_user数量"""
        try:
            end_users_count = (
                self.db.query(EndUser)
                .filter(EndUser.workspace_id == workspace_id, EndUser.is_active == True)
                .count()
            )
            db_logger.info(f"成功查询工作空间 {workspace_id} 下的 {end_users_count} 个终端用户")
            return end_users_count
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"查询工作空间 {workspace_id} 下终端用户时出错: {str(e)}")
            raise

    def get_memory_count_stats_by_workspace_ids(
        self, workspace_ids: List[uuid.UUID]
    ) -> dict:
        """批量统计多个 workspace 下活跃宿主的 memory_count 之和与宿主数。

        与记忆总量接口同源（读 end_users.memory_count），避免逐空间扫描 Neo4j。

        Returns:
            dict: {workspace_id: (memory_total, host_count)}
                  未出现的 workspace 表示没有活跃宿主，由调用方按 (0, 0) 处理
        """
        if not workspace_ids:
            return {}
        try:
            result = self.db.execute(
                select(
                    EndUser.workspace_id,
                    func.coalesce(func.sum(EndUser.memory_count), 0),
                    func.count(EndUser.id),
                )
                .where(
                    EndUser.workspace_id.in_(workspace_ids),
                    EndUser.is_active.is_(True),
                )
                .group_by(EndUser.workspace_id)
            )
            # coalesce/count 已保证非空，直接取整；wid/total/hosts 与 select 列一一对应
            stats = {wid: (int(total), int(hosts)) for wid, total, hosts in result.all()}
            db_logger.info(f"成功统计 {len(stats)} 个工作空间的记忆总量")
            return stats
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"批量统计工作空间记忆总量时出错: {str(e)}")
            raise

    def get_temporary_end_users_count_by_workspace(
            self,
            workspace_id: uuid.UUID,
    ) -> int:
        """获取指定 workspace 下至少有一条记忆的有效临时 EndUser 数量。"""
        try:
            end_users_count = (
                self.db.query(EndUser)
                .filter(
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active.is_(True),
                    EndUser.identity_status == "temporary",
                    EndUser.memory_count >= 1,
                )
                .count()
            )
            db_logger.info(
                f"成功查询工作空间 {workspace_id} 下的 "
                f"{end_users_count} 个至少有一条记忆的有效临时终端用户"
            )
            return end_users_count
        except Exception as e:
            self.db.rollback()
            db_logger.error(
                f"查询工作空间 {workspace_id} 下有记忆的有效临时终端用户时出错: {str(e)}"
            )
            raise

    def get_end_user_by_id(self, end_user_id: uuid.UUID) -> Optional[EndUser]:
        """根据 end_user_id 查询宿主。若已被合并则自动路由到目标。"""
        try:
            end_user = (
                self.db.query(EndUser)
                .filter(EndUser.id == end_user_id, EndUser.is_active == True)
                .first()
            )
            if end_user:
                db_logger.info(f"成功查询到宿主 {end_user_id}")
                return end_user

            resolved = self.resolve_merge_by_origin_id(end_user_id)
            if resolved:
                db_logger.info(f"宿主 {end_user_id} 已合并，路由到 {resolved.id}")
                return resolved

            db_logger.info(f"未找到宿主 {end_user_id}")
            return None
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"查询宿主 {end_user_id} 时出错: {str(e)}")
            raise

    def resolve_merge_by_origin_id(
        self, origin_id: uuid.UUID
    ) -> Optional["EndUser"]:
        """同步版：检查合并映射并返回目标 EndUser。"""

        merge_record = (
            self.db.query(EndUserMerge)
            .filter(EndUserMerge.origin_id == origin_id)
            .order_by(EndUserMerge.id.desc())
            .first()
        )
        if not merge_record:
            return None

        target_user = (
            self.db.query(EndUser)
            .filter(
                EndUser.id == merge_record.target_id,
                EndUser.is_active == True,
            )
            .first()
        )
        if target_user:
            db_logger.info(
                f"合并路由(sync): origin_id={origin_id} → target={merge_record.target_id}"
            )
        return target_user

    def get_active_end_user_in_workspace(
        self,
        end_user_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> Optional[EndUser]:
        """查询当前工作空间内的有效终端用户。"""
        try:
            return (
                self.db.query(EndUser)
                .filter(
                    EndUser.id == end_user_id,
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active.is_(True),
                )
                .first()
            )
        except Exception as e:
            self.db.rollback()
            db_logger.error(
                f"查询工作空间 {workspace_id} 下的终端用户 "
                f"{end_user_id} 时出错: {str(e)}"
            )
            raise

    async def get_active_end_user_in_workspace_async(
        self,
        end_user_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> Optional[EndUser]:
        """异步查询当前工作空间内的有效终端用户。"""
        try:
            result = await self.db.execute(
                select(EndUser)
                .where(
                    EndUser.id == end_user_id,
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active.is_(True),
                )
                .limit(1)
            )
            return result.scalars().first()
        except Exception as e:
            await self.db.rollback()
            db_logger.error(
                f"异步查询工作空间 {workspace_id} 下的终端用户 "
                f"{end_user_id} 时出错: {str(e)}"
            )
            raise

    async def get_memory_counts_by_ids_async(
        self,
        workspace_id: uuid.UUID,
        end_user_ids: List[uuid.UUID],
    ) -> List[tuple]:
        """批量查询终端用户的记忆量（读 end_users.memory_count 字段）。

        仅返回「属于目标 workspace 且 is_active=True」的用户；不属于空间或已删除的
        id 不在结果中（由调用方决定是否报错，默认静默丢弃）。

        Returns:
            List[tuple]: 每项为 (id, other_name, memory_count)
        """
        if not end_user_ids:
            return []
        try:
            result = await self.db.execute(
                select(EndUser.id, EndUser.other_name, EndUser.memory_count)
                .where(
                    EndUser.id.in_(end_user_ids),
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active.is_(True),
                )
            )
            return list(result.all())
        except Exception as e:
            await self.db.rollback()
            db_logger.error(
                f"批量查询工作空间 {workspace_id} 下终端用户记忆量时出错: {str(e)}"
            )
            raise

    async def get_memory_counts_by_workspace_async(
        self,
        workspace_id: uuid.UUID,
    ) -> List[tuple]:
        """查询指定 workspace 下所有活跃终端用户的记忆量（读 end_users.memory_count 字段）。

        仅查询接口真正需要的 3 列，避免拉取整行宽表字段。

        Returns:
            List[tuple]: 每项为 (id, other_name, memory_count)
        """
        try:
            result = await self.db.execute(
                select(EndUser.id, EndUser.other_name, EndUser.memory_count)
                .where(
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active.is_(True),
                )
            )
            return list(result.all())
        except Exception as e:
            await self.db.rollback()
            db_logger.error(
                f"查询工作空间 {workspace_id} 下终端用户记忆量时出错: {str(e)}"
            )
            raise

    async def get_memory_count_total_by_workspace_async(
        self,
        workspace_id: uuid.UUID,
    ) -> tuple:
        """聚合指定 workspace 下所有活跃终端用户的记忆总量与宿主数（读 end_users.memory_count）。

        与 get_memory_counts_by_workspace_async 同源，但不返回明细行：SUM/COUNT 全部
        在数据库端算完，只回传一行。调用方只要总量时应当用本方法，避免为求和而拉取
        全部宿主明细再在应用层丢弃。

        Returns:
            tuple: (total_memory_count, host_count)
                   聚合查询无 GROUP BY 恒返回一行，无活跃宿主时为 (0, 0)
        """
        try:
            result = await self.db.execute(
                select(
                    func.coalesce(func.sum(EndUser.memory_count), 0),
                    func.count(EndUser.id),
                )
                .where(
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active.is_(True),
                )
            )
            return result.one()
        except Exception as e:
            await self.db.rollback()
            db_logger.error(
                f"聚合工作空间 {workspace_id} 下终端用户记忆总量时出错: {str(e)}"
            )
            raise

    async def get_end_user_by_id_async(self, end_user_id: uuid.UUID) -> Optional[EndUser]:
        try:
            result = await self.db.execute(
                select(EndUser).filter(EndUser.id == end_user_id, EndUser.is_active == True)
            )
            end_user = result.scalars().first()
            if end_user:
                db_logger.info(f"成功查询到宿主 {end_user_id}")
                return end_user

            resolved = await self.resolve_merge_by_origin_id_async(end_user_id)
            if resolved:
                db_logger.info(f"宿主 {end_user_id} 已合并，路由到 {resolved.id}")
                return resolved

            db_logger.info(f"未找到宿主 {end_user_id}")
            return None
        except Exception as e:
            await self.db.rollback()
            db_logger.error(f"查询宿主 {end_user_id} 时出错: {str(e)}")
            raise

    async def end_user_exists_async(self, end_user_id: uuid.UUID) -> bool:
        """判断宿主是否存在（含「已合并 → 路由到目标」语义）。

        与 :meth:`get_end_user_by_id_async` 的存在性判定完全一致（未命中时同样回落到
        :meth:`resolve_merge_by_origin_id_async`），但首次命中只取主键列。调用方若仅需
        真值判断，用本方法可避免把 ``EndUser`` 上的大文本列（``memory_insight`` /
        ``user_summary`` / ``growth_trajectory`` 等洞察报告）整行载入后丢弃。
        """
        try:
            result = await self.db.execute(
                select(EndUser.id)
                .filter(EndUser.id == end_user_id, EndUser.is_active == True)
                .limit(1)
            )
            if result.scalars().first() is not None:
                return True

            resolved = await self.resolve_merge_by_origin_id_async(end_user_id)
            if resolved is not None:
                db_logger.info(f"宿主 {end_user_id} 已合并，路由到 {resolved.id}")
                return True

            db_logger.info(f"未找到宿主 {end_user_id}")
            return False
        except Exception as e:
            await self.db.rollback()
            db_logger.error(f"查询宿主 {end_user_id} 时出错: {str(e)}")
            raise

    def get_end_user_by_other_id(self, workspace_id: uuid.UUID, other_id: str) -> Optional["EndUser"]:
        """按 workspace_id + other_id 查找终端用户，不存在返回 None。
        若用户已被合并（is_active=False），自动路由到合并目标。"""
        end_user = (
            self.db.query(EndUser)
            .filter(
                EndUser.workspace_id == workspace_id,
                EndUser.other_id == other_id,
                EndUser.is_active == True,
            ).order_by(EndUser.created_at.asc())
            .first()
        )
        if end_user:
            return end_user

        # 未找到活跃用户 → 检查是否已被合并
        return self.resolve_merge_by_other_id(workspace_id, other_id)

    def resolve_merge_by_other_id(
        self, workspace_id: uuid.UUID, other_id: str
    ) -> Optional["EndUser"]:
        """同步版：检查合并映射并返回目标 EndUser。"""

        merge_record = (
            self.db.query(EndUserMerge)
            .filter(
                EndUserMerge.workspace_id == workspace_id,
                EndUserMerge.origin_other_id == other_id,
            )
            .order_by(EndUserMerge.id.desc())
            .first()
        )
        if not merge_record:
            return None

        target_user = (
            self.db.query(EndUser)
            .filter(
                EndUser.id == merge_record.target_id,
                EndUser.workspace_id == workspace_id,
                EndUser.is_active == True,
            )
            .first()
        )
        if target_user:
            db_logger.info(
                f"合并路由(sync): other_id={other_id} → target={merge_record.target_id}"
            )
        return target_user

    # ── EndUserMerge 写入操作 ──────────────────────────────────────

    async def flatten_merge_chain_async(
        self, source_ids: set[uuid.UUID], target_id: uuid.UUID, workspace_id: uuid.UUID,
    ) -> None:
        """将历史上指向 source 的合并记录摊平到 target。

        当用户 B 之前被合并到 A，现在 A 又要合并到 C 时，
        需要把 B→A 的记录更新为 B→C。
        """
        for src_id in source_ids:
            await self.db.execute(
                update(EndUserMerge)
                .where(
                    EndUserMerge.target_id == src_id,
                    EndUserMerge.workspace_id == workspace_id,
                )
                .values(target_id=target_id)
            )

    def create_merge_record(
        self,
        origin_id: uuid.UUID,
        origin_other_id: str,
        target_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> EndUserMerge:
        """创建一条 EndUserMerge 记录。"""
        record = EndUserMerge(
            workspace_id=workspace_id,
            origin_id=origin_id,
            origin_other_id=origin_other_id,
            target_id=target_id,
        )
        self.db.add(record)
        return record

    async def migrate_reference_end_user_id_async(
        self, src_id: uuid.UUID, target_id: uuid.UUID,
    ) -> dict:
        """将 PG 引用表中 source 的 end_user_id 迁移到 target。

        小批量（1000 行/批）UPDATE，避免大事务锁表阻塞。

        覆盖 conversations、memory_messages、memory_short_term、
        memory_long_term、memory_forget_log、memory_perceptual、
        memory_reflection_log、forgetting_cycle_history、
        memory_display_record、memory_engine_display_event、
        dialogue_emotion_raw。

        跳过 implicit_emotions_storage（UNIQUE 约束，需特殊处理）和
        memory_config（end_user_id 为配置自身标识，非用户引用）。

        Returns:
            {table_name: rows_updated}
        """
        BATCH = 200
        src_str = str(src_id)
        tgt_str = str(target_id)
        stats: dict[str, int] = {}

        # ── 所有表定义：(model, col_name, src_value, tgt_value) ──
        from app.models.conversation_model import Conversation
        from app.models.dialogue_emotion_raw_model import DialogueEmotionRaw
        from app.models.forgetting_cycle_history_model import ForgettingCycleHistory
        from app.models.memory_display_record_model import MemoryDisplayRecord
        from app.models.memory_engine_display_event_model import (
            MemoryEngineDisplayEvent,
        )
        from app.models.memory_forget_model import ForgetAuditModel
        from app.models.memory_message_model import MemoryMessage
        from app.models.memory_perceptual_model import MemoryPerceptualModel
        from app.models.memory_short_model import LongTermMemory, ShortTermMemory
        from app.models.reflection_log_model import MemoryReflectionLog

        all_tables: list[tuple[type, str, object, object]] = [
            # String 类型
            (Conversation, "user_id", src_str, tgt_str),
            (MemoryMessage, "end_user_id", src_str, tgt_str),
            (ShortTermMemory, "end_user_id", src_str, tgt_str),
            (LongTermMemory, "end_user_id", src_str, tgt_str),
            (ForgettingCycleHistory, "end_user_id", src_str, tgt_str),
            (MemoryDisplayRecord, "end_user_id", src_str, tgt_str),
            (MemoryEngineDisplayEvent, "end_user_id", src_str, tgt_str),
            # UUID 类型（FK 到 end_users.id）
            (ForgetAuditModel, "end_user_id", src_id, target_id),
            (MemoryPerceptualModel, "end_user_id", src_id, target_id),
            (MemoryReflectionLog, "end_user_id", src_id, target_id),
            (DialogueEmotionRaw, "end_user_id", src_id, target_id),
        ]

        for model, col_name, src_val, tgt_val in all_tables:
            col = getattr(model, col_name)
            total = 0
            while True:
                # 先 SELECT 一批主键，再 UPDATE，避免大范围锁表
                pk_result = await self.db.execute(
                    select(model.id).where(col == src_val).limit(BATCH)
                )
                ids = list(pk_result.scalars().all())
                if not ids:
                    break
                upd_result = await self.db.execute(
                    update(model)
                    .where(model.id.in_(ids))
                    .values(**{col_name: tgt_val})
                )
                total += upd_result.rowcount or 0
            if total:
                stats[model.__tablename__] = total

        return stats

    def get_or_create_end_user(
            self,
            app_id: uuid.UUID,
            workspace_id: uuid.UUID,
            other_id: str,
            original_user_id: Optional[str] = None,
            other_name: Optional[str] = None
    ) -> EndUser:
        """获取或创建终端用户。"""
        end_user, _ = self.get_or_create_end_user_with_status(
            app_id=app_id,
            workspace_id=workspace_id,
            other_id=other_id,
            original_user_id=original_user_id,
            other_name=other_name,
        )
        return end_user

    def get_or_create_end_user_with_status(
            self,
            app_id: uuid.UUID,
            workspace_id: uuid.UUID,
            other_id: str,
            original_user_id: Optional[str] = None,
            other_name: Optional[str] = None
    ) -> tuple[EndUser, bool]:
        """获取或创建终端用户，并返回本次调用是否真正创建了用户。

        创建状态在 advisory lock 内确定，避免调用方根据锁外预查结果误判。
        """
        try:
            with self._acquire_eu_lock(workspace_id, other_id):
                # 尝试查找现有用户
                end_user = (
                    self.db.query(EndUser)
                    .filter(
                        EndUser.workspace_id == workspace_id,
                        EndUser.other_id == other_id,
                        EndUser.is_active == True,
                    )
                    .order_by(EndUser.created_at.asc())
                    .first()
                )

                if end_user:
                    db_logger.debug(f"找到现有终端用户: 应用ID {workspace_id}、第三方ID {other_id}")
                    end_user.app_id = app_id
                    self.db.commit()
                    self.db.refresh(end_user)
                    return end_user, False

                # 未找到活跃用户 → 检查是否已被合并
                merged_target = self.resolve_merge_by_other_id(workspace_id, other_id)
                if merged_target:
                    db_logger.info(
                        f"other_id={other_id} 已合并，路由到 target={merged_target.id}"
                    )
                    merged_target.app_id = app_id
                    self.db.commit()
                    self.db.refresh(merged_target)
                    return merged_target, False

                # 创建新用户
                end_user = EndUser(
                    app_id=app_id,
                    workspace_id=workspace_id,
                    other_id=other_id
                )
                self.db.add(end_user)
                self.db.flush()  # 刷新以获取 end_user.id，但不提交事务

                # 创建对应的 EndUserInfo 记录
                end_user_info = EndUserInfo(
                    end_user_id=end_user.id,
                    other_name=other_name or "",  # 如果没有提供 other_name，使用空字符串
                    aliases=[],
                    meta_data={}
                )
                self.db.add(end_user_info)

                # 一起提交
                self.db.commit()
            self.db.refresh(end_user)

            db_logger.info(f"创建新终端用户及其信息: (other_id: {other_id}) for workspace {workspace_id}")
            return end_user, True

        except Exception as e:
            self.db.rollback()
            db_logger.error(f"获取或创建终端用户时出错: {str(e)}")
            raise

    async def get_end_user_by_other_id_async(self, workspace_id: uuid.UUID, other_id: str) -> Optional["EndUser"]:
        result = await self.db.execute(
            select(EndUser)
            .filter(
                EndUser.workspace_id == workspace_id,
                EndUser.other_id == other_id,
                EndUser.is_active == True,
            )
            .order_by(EndUser.created_at.asc())
        )
        end_user = result.scalars().first()
        if end_user:
            return end_user

        # 未找到活跃用户 → 检查是否已被合并到其它用户
        return await self.resolve_merge_by_other_id_async(workspace_id, other_id)

    async def acquire_identity_lock_async(
        self, workspace_id: uuid.UUID, identity_features: str
    ) -> None:
        """按 (workspace_id, identity_features) 获取事务级排他锁，串行化身份确认。

        不加锁时，两个携带相同标识的并发请求会各自查到「无匹配」，
        双双置 identity_status=confirmed，产生两条同标识活跃记录，
        使跨渠道归并永久失效（后续匹配只会命中其中一条）。

        使用 pg_advisory_xact_lock，锁在事务提交/回滚时自动释放，无需显式 unlock。
        """
        await self.db.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"eu_identity:{workspace_id}|{identity_features}"},
        )

    async def find_active_by_identity_features(
        self,
        workspace_id: uuid.UUID,
        identity_features: str,
        *,
        for_update: bool = True,
    ) -> Optional["EndUser"]:
        """按 workspace_id + identity_features 查询相同标识的活跃记录（用于跨渠道归并）。

        FOR UPDATE 是 advisory 锁之外的第二道保险：advisory 锁是事务级的，
        而 merge_end_users 内部会提交多次，第一次提交就会把 advisory 锁释放掉，
        此时 source 行尚未软删、仍带着标识。窗口期内并发的同标识请求会命中
        这条正在被归并的记录（created_at ASC 优先取更早的 source），把自己
        并到一个即将软删的主体上。行锁让这类请求阻塞到归并事务结束为止。

        出错时只记日志并向上抛，不在此处 rollback：rollback 会连带释放调用方刚
        获取的 advisory 锁并回滚其 pending 状态，事务边界应由调用方决定。
        """
        try:
            stmt = (
                select(EndUser)
                .where(
                    EndUser.workspace_id == workspace_id,
                    EndUser.identity_features == identity_features,
                    EndUser.is_active.is_(True),
                )
                .order_by(EndUser.created_at.asc())
                .limit(1)
            )
            if for_update:
                stmt = stmt.with_for_update()
            result = await self.db.execute(stmt)
            return result.scalars().first()
        except Exception as e:
            db_logger.error(f"按身份标识查询终端用户时出错: {str(e)}")
            raise

    async def resolve_merge_by_other_id_async(
        self, workspace_id: uuid.UUID, other_id: str
    ) -> Optional["EndUser"]:
        """如果 other_id 对应的用户已被合并，返回合并目标用户。

        查询 end_user_merge 表，若存在 origin_other_id 记录，
        则返回对应的 target EndUser（活跃且属于同一 workspace）。
        """

        merge_result = await self.db.execute(
            select(EndUserMerge.target_id)
            .filter(
                EndUserMerge.workspace_id == workspace_id,
                EndUserMerge.origin_other_id == other_id,
            )
            .order_by(EndUserMerge.id.desc())
            .limit(1)
        )
        target_id = merge_result.scalars().first()
        if not target_id:
            return None

        target_result = await self.db.execute(
            select(EndUser)
            .filter(
                EndUser.id == target_id,
                EndUser.workspace_id == workspace_id,
                EndUser.is_active == True,
            )
            .limit(1)
        )
        target_user = target_result.scalars().first()
        if target_user:
            db_logger.info(
                f"合并路由: other_id={other_id} → target={target_id}"
            )
        return target_user

    async def get_merge_target_id_async(
        self,
        origin_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> uuid.UUID | None:
        """Return the latest durable merge target for an origin in a workspace."""
        result = await self.db.execute(
            select(EndUserMerge.target_id)
            .where(
                EndUserMerge.origin_id == origin_id,
                EndUserMerge.workspace_id == workspace_id,
            )
            .order_by(EndUserMerge.id.desc())
            .limit(1)
        )
        return result.scalars().first()

    async def resolve_merge_by_origin_id_async(
        self, origin_id: uuid.UUID
    ) -> Optional["EndUser"]:
        """如果 origin_id 对应的用户已被合并（is_active=False），返回合并目标用户。"""

        merge_result = await self.db.execute(
            select(EndUserMerge.target_id)
            .filter(EndUserMerge.origin_id == origin_id)
            .order_by(EndUserMerge.id.desc())
            .limit(1)
        )
        target_id = merge_result.scalars().first()
        if not target_id:
            return None

        target_result = await self.db.execute(
            select(EndUser)
            .filter(
                EndUser.id == target_id,
                EndUser.is_active == True,
            )
            .limit(1)
        )
        target_user = target_result.scalars().first()
        if target_user:
            db_logger.info(
                f"合并路由: origin_id={origin_id} → target={target_id}"
            )
        return target_user

    async def get_or_create_end_user_async(
            self,
            app_id: uuid.UUID,
            workspace_id: uuid.UUID,
            other_id: str,
            original_user_id: Optional[str] = None,
            other_name: Optional[str] = None
    ) -> EndUser:
        try:
            end_user = await self.get_end_user_by_other_id_async(workspace_id, other_id)
            if end_user:
                db_logger.debug(f"找到现有终端用户: 应用ID {workspace_id}、第三方ID {other_id}")
                end_user.app_id = app_id
                await self.db.commit()
                await self.db.refresh(end_user)
                return end_user

            end_user = EndUser(
                app_id=app_id,
                workspace_id=workspace_id,
                other_id=other_id
            )
            self.db.add(end_user)
            await self.db.flush()

            end_user_info = EndUserInfo(
                end_user_id=end_user.id,
                other_name=other_name or "",
                aliases=[],
                meta_data={}
            )
            self.db.add(end_user_info)

            await self.db.commit()
            await self.db.refresh(end_user)

            db_logger.info(f"创建新终端用户及其信息: (other_id: {other_id}) for workspace {workspace_id}")
            return end_user
        except Exception as e:
            await self.db.rollback()
            db_logger.error(f"获取或创建终端用户时出错: {str(e)}")
            raise

    def get_or_create_end_user_mcp(
            self,
            workspace_id: uuid.UUID,
            user_id: str
    ):
        try:
            with self._acquire_eu_lock(workspace_id, user_id):
                if is_uuid(user_id):
                    user_stmt = select(User.id).where(
                        User.is_active == True,
                        User.id == user_id
                    )
                    if self.db.scalar(user_stmt):
                        raise Exception("不可对草稿运行用户创建mcp user")

                    end_user_stmt = select(EndUser).where(
                        EndUser.is_active == True,
                        EndUser.workspace_id == workspace_id,
                        or_(
                            EndUser.id == user_id,
                            EndUser.other_id == user_id,
                        )
                    ).order_by(EndUser.created_at.asc()).limit(1)
                else:
                    end_user_stmt = select(EndUser).where(
                        EndUser.is_active == True,
                        EndUser.workspace_id == workspace_id,
                        EndUser.other_id == user_id,
                    ).order_by(EndUser.created_at.asc()).limit(1)

                existing: EndUser | None = self.db.scalar(end_user_stmt)
                if existing:
                    return existing.id, existing.other_id

                # 未找到活跃用户 → 检查是否已被合并（MCP 场景）
                from app.models.end_user_model import EndUserMerge
                merge_record = (
                    self.db.query(EndUserMerge)
                    .filter(
                        EndUserMerge.workspace_id == workspace_id,
                        or_(
                            EndUserMerge.origin_id == user_id,
                            EndUserMerge.origin_other_id == user_id,
                        )
                        if is_uuid(user_id)
                        else EndUserMerge.origin_other_id == user_id,
                    )
                    .order_by(EndUserMerge.id.desc())
                    .first()
                )
                if merge_record:
                    target_user = (
                        self.db.query(EndUser)
                        .filter(
                            EndUser.id == merge_record.target_id,
                            EndUser.workspace_id == workspace_id,
                            EndUser.is_active == True,
                        )
                        .first()
                    )
                    if target_user:
                        db_logger.info(
                            f"MCP 合并路由: user_id={user_id} → target={target_user.id}"
                        )
                        return target_user.id, target_user.other_id

                end_user = EndUser(
                    workspace_id=workspace_id,
                    other_id=user_id
                )
                self.db.add(end_user)
                self.db.flush()  # flush to get end_user.id before creating EndUserInfo

                # Create corresponding EndUserInfo record
                end_user_info = EndUserInfo(
                    end_user_id=end_user.id,
                    other_name="",
                    aliases=[],
                    meta_data={}
                )
                self.db.add(end_user_info)

                self.db.commit()
                self.db.refresh(end_user)
                return end_user.id, end_user.other_id

        except Exception as e:
            self.db.rollback()
            db_logger.error(f"获取或创建终端用户出错: {str(e)}")
            raise

    # NOTE: 当前代码库中无调用方（已全部切换到 get_or_create_end_user_with_config_async），
    # 暂不修改。其「现有用户 / 合并目标」分支未处理 other_name 与 EndUserInfo 同步，
    # 与异步版行为不一致；若重新启用，需参照 _sync_end_user_info_async 补齐逻辑。
    def get_or_create_end_user_with_config(
            self,
            app_id: Optional[uuid.UUID],
            workspace_id: uuid.UUID,
            other_id: str,
            memory_config_id: Optional[uuid.UUID] = None,
            other_name: Optional[str] = None
    ) -> EndUser:
        """获取或创建终端用户，并在单次事务中关联记忆配置。
        
        与 get_or_create_end_user 类似，但额外支持在创建/获取时
        一并设置 memory_config_id，避免多次提交。
        
        Args:
            app_id: 应用ID（可为 None）
            workspace_id: 工作空间ID
            other_id: 第三方ID
            memory_config_id: 记忆配置ID（可选，仅在用户尚无配置时设置）
            other_name: 用户名称（用于创建 EndUserInfo）
            
        Returns:
            EndUser: 终端用户对象（已关联记忆配置）
        """
        try:
            end_user = (
                self.db.query(EndUser)
                .filter(
                    EndUser.workspace_id == workspace_id,
                    EndUser.other_id == other_id,
                    EndUser.is_active == True,
                )
                .order_by(EndUser.created_at.asc())
                .first()
            )

            if end_user:
                db_logger.debug(f"找到现有终端用户: workspace_id={workspace_id}, other_id={other_id}")
                if app_id is not None:
                    end_user.app_id = app_id
                if memory_config_id and not end_user.memory_config_id:
                    end_user.memory_config_id = memory_config_id
                self.db.commit()
                self.db.refresh(end_user)
                return end_user

            # 未找到活跃用户 → 检查是否已被合并到其它用户
            merged_target = self.resolve_merge_by_other_id(workspace_id, other_id)
            if merged_target:
                db_logger.info(
                    f"other_id={other_id} 已合并，路由到 target={merged_target.id}"
                )
                if app_id is not None:
                    merged_target.app_id = app_id
                if memory_config_id and not merged_target.memory_config_id:
                    merged_target.memory_config_id = memory_config_id
                self.db.commit()
                self.db.refresh(merged_target)
                return merged_target

            # 创建新用户（is_active 默认为 True）
            end_user = EndUser(
                app_id=app_id,
                workspace_id=workspace_id,
                other_id=other_id,
                memory_config_id=memory_config_id,
            )
            self.db.add(end_user)
            self.db.flush()

            end_user_info = EndUserInfo(
                end_user_id=end_user.id,
                other_name=other_name or "",
                aliases=[],
                meta_data={}
            )
            self.db.add(end_user_info)

            self.db.commit()
            self.db.refresh(end_user)

            db_logger.info(
                f"创建新终端用户及其信息: (other_id: {other_id}) for workspace {workspace_id}, "
                f"memory_config_id={memory_config_id}"
            )
            return end_user

        except Exception as e:
            self.db.rollback()
            db_logger.error(f"获取或创建终端用户(含配置)时出错: {str(e)}")
            raise

    async def _sync_end_user_info_async(self, end_user: EndUser, other_name: Optional[str]) -> None:
        """同步 end_user.other_name 与 EndUserInfo 记录（不提交事务）。

        - other_name 非空：更新 end_user.other_name，并更新/创建 EndUserInfo
        - other_name 为空：不覆盖已有名称；EndUserInfo 缺失时兜底创建，
          与新建用户分支「始终创建 EndUserInfo」的行为保持一致

        Args:
            end_user: 已存在的终端用户（或合并目标）
            other_name: 调用方传入的用户名称，可为空
        """
        normalized_name = other_name.strip() if other_name else ""
        if normalized_name:
            end_user.other_name = normalized_name

        # 单条 INSERT ... ON CONFLICT 替代「先 SELECT 再 INSERT/UPDATE」：
        # 省掉一次往返，并依赖 end_user_info.end_user_id 唯一索引保证并发下不产生重复记录。
        # 记录缺失时兜底创建；名称为空时沿用 end_user 上的已有名称。
        now = utcnow_naive()
        stmt = pg_insert(EndUserInfo).values(
            end_user_id=end_user.id,
            other_name=normalized_name or end_user.other_name or "",
            aliases=[],
            meta_data={},
            created_at=now,
            updated_at=now,
        )
        if normalized_name:
            # on_conflict_do_update 不会触发 Column.onupdate，需显式刷新 updated_at；
            # 名称未变化时跳过更新，避免无意义写入和 updated_at 抖动（该字段参与乐观并发校验）
            stmt = stmt.on_conflict_do_update(
                index_elements=[EndUserInfo.end_user_id],
                set_={"other_name": normalized_name, "updated_at": now},
                where=EndUserInfo.other_name.is_distinct_from(normalized_name),
            )
        else:
            stmt = stmt.on_conflict_do_nothing(index_elements=[EndUserInfo.end_user_id])
        await self.db.execute(stmt)

    async def get_or_create_end_user_with_config_async(
            self,
            app_id: Optional[uuid.UUID],
            workspace_id: uuid.UUID,
            other_id: str,
            memory_config_id: Optional[uuid.UUID] = None,
            other_name: Optional[str] = None
    ) -> EndUser:
        """异步版：获取或创建终端用户，并关联记忆配置。"""
        from sqlalchemy import select

        try:
            stmt = (
                select(EndUser)
                .where(
                    EndUser.workspace_id == workspace_id,
                    EndUser.other_id == other_id,
                    EndUser.is_active == True,
                )
                .order_by(EndUser.created_at.asc())
                .limit(1)
            )
            result = await self.db.execute(stmt)
            end_user = result.scalars().first()

            if end_user:
                db_logger.debug(f"找到现有终端用户(async): workspace_id={workspace_id}, other_id={other_id}")
                if app_id is not None:
                    end_user.app_id = app_id
                if memory_config_id and not end_user.memory_config_id:
                    end_user.memory_config_id = memory_config_id
                await self._sync_end_user_info_async(end_user, other_name)
                await self.db.commit()
                await self.db.refresh(end_user)
                return end_user

            # 未找到活跃用户 → 检查是否已被合并到其它用户
            merged_target = await self.resolve_merge_by_other_id_async(
                workspace_id, other_id
            )
            if merged_target:
                db_logger.info(
                    f"other_id={other_id} 已合并，路由到 target={merged_target.id}"
                )
                if app_id is not None:
                    merged_target.app_id = app_id
                if memory_config_id and not merged_target.memory_config_id:
                    merged_target.memory_config_id = memory_config_id
                await self._sync_end_user_info_async(merged_target, other_name)
                await self.db.commit()
                await self.db.refresh(merged_target)
                return merged_target

            # 创建新用户，end_user和end_user_info同时创建
            normalized_name = other_name.strip() if other_name and other_name.strip() else ""
            end_user = EndUser(
                app_id=app_id,
                workspace_id=workspace_id,
                other_id=other_id,
                other_name=normalized_name,
                memory_config_id=memory_config_id,
            )
            self.db.add(end_user)
            await self.db.flush()

            end_user_info = EndUserInfo(
                end_user_id=end_user.id,
                other_name=normalized_name,
                aliases=[],
                meta_data={}
            )
            self.db.add(end_user_info)

            await self.db.commit()
            await self.db.refresh(end_user)

            db_logger.info(
                f"创建新终端用户及其信息(async): (other_id: {other_id}) for workspace {workspace_id}, "
                f"memory_config_id={memory_config_id}"
            )
            return end_user

        except Exception as e:
            await self.db.rollback()
            db_logger.error(f"获取或创建终端用户(含配置/async)时出错: {str(e)}")
            raise

    def get_by_id(self, end_user_id: uuid.UUID) -> Optional[EndUser]:
        """根据ID获取终端用户（用于缓存操作）。若已合并则自动路由到目标。

        Args:
            end_user_id: 终端用户ID

        Returns:
            Optional[EndUser]: 终端用户对象，如果不存在则返回None
        """
        try:
            end_user = (
                self.db.query(EndUser)
                .filter(EndUser.id == end_user_id, EndUser.is_active == True)
                .first()
            )
            if end_user:
                db_logger.debug(f"成功查询到终端用户 {end_user_id}")
                return end_user

            resolved = self.resolve_merge_by_origin_id(end_user_id)
            if resolved:
                db_logger.debug(f"终端用户 {end_user_id} 已合并，路由到 {resolved.id}")
                return resolved

            db_logger.debug(f"未找到终端用户 {end_user_id}")
            return None
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"查询终端用户 {end_user_id} 时出错: {str(e)}")
            raise

    async def get_by_id_async(self, end_user_id: uuid.UUID) -> Optional[EndUser]:
        """根据ID获取终端用户（异步版本，供 AsyncSession 调用方使用）。若已合并则自动路由。"""
        try:
            result = await self.db.execute(
                select(EndUser).where(
                    EndUser.id == end_user_id,
                    EndUser.is_active == True,
                )
            )
            end_user = result.scalars().first()
            if end_user:
                db_logger.debug(f"成功查询到终端用户 {end_user_id}(异步)")
                return end_user

            resolved = await self.resolve_merge_by_origin_id_async(end_user_id)
            if resolved:
                db_logger.debug(f"终端用户 {end_user_id} 已合并，路由到 {resolved.id}(异步)")
                return resolved

            db_logger.debug(f"未找到终端用户 {end_user_id}(异步)")
            return None
        except Exception as e:
            await self.db.rollback()
            db_logger.error(f"查询终端用户 {end_user_id} 时出错(异步): {str(e)}")
            raise

    def filter_existing_ids(self, end_user_ids: List[uuid.UUID]) -> Set[str]:
        """批量校验 end_user_id 是否存在，返回实际存在且活跃的 ID 集合。

        Args:
            end_user_ids: 待校验的终端用户 ID 列表

        Returns:
            set[str]: 存在且 is_active=True 的 end_user_id 字符串集合
        """
        if not end_user_ids:
            return set()
        try:
            rows = (
                self.db.query(EndUser.id)
                .filter(EndUser.id.in_(end_user_ids), EndUser.is_active == True)
                .all()
            )
            return {str(uid) for (uid,) in rows}
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"批量校验终端用户ID时出错: {str(e)}")
            raise

    async def filter_existing_ids_any_status_async(
            self,
            end_user_ids: set[uuid.UUID],
            workspace_id: uuid.UUID,
    ) -> Set[uuid.UUID]:
        """Return existing end-user IDs in one workspace regardless of status."""
        if not end_user_ids:
            return set()
        try:
            result = await self.db.execute(
                select(EndUser.id).where(
                    EndUser.id.in_(end_user_ids),
                    EndUser.workspace_id == workspace_id,
                )
            )
            return set(result.scalars().all())
        except Exception as e:
            await self.db.rollback()
            db_logger.error(
                "批量校验终端用户（含 inactive）异常%s",
                str(e),
            )
            raise

    async def filter_existing_ids_async(
            self,
            end_user_ids: set[uuid.UUID],
            workspace_id: uuid.UUID | None = None
    ) -> Set[uuid.UUID]:
        if not end_user_ids:
            return set()

        try:
            stmt = select(EndUser.id).where(
                EndUser.id.in_(end_user_ids), EndUser.is_active == True,
            )
            if workspace_id:
                stmt = stmt.where(EndUser.workspace_id == workspace_id)
            result = await self.db.execute(stmt)
            end_user_ids = result.scalars().all()
            return set(end_user_ids)
        except Exception as e:
            await self.db.rollback()
            db_logger.error("批量校验终端用户异常%s", str(e))
            raise

    async def get_memory_insight_by_end_user_id_async(
            self,
            end_user_id: uuid.UUID,
            workspace_id: uuid.UUID,
    ) -> Optional[dict]:
        """按 Workspace scope 获取用户缓存的记忆洞察。"""
        result = await self.db.execute(
            select(
                EndUser.memory_insight,
                EndUser.behavior_pattern,
                EndUser.key_findings,
                EndUser.growth_trajectory,
                EndUser.memory_insight_updated_at,
            )
            .select_from(EndUser)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .where(
                EndUser.id == end_user_id,
                EndUser.workspace_id == workspace_id,
                EndUser.is_active.is_(True),
                Workspace.is_active.is_(True),
            )
            .limit(1)
        )
        return result.mappings().one_or_none()

    async def get_user_summary_by_end_user_id_async(self, end_user_id: uuid.UUID) -> Optional[dict]:
        """获取用户缓存的用户摘要"""
        from sqlalchemy import select
        result = await self.db.execute(
            select(
                EndUser.user_summary,
                EndUser.personality_traits,
                EndUser.core_values,
                EndUser.one_sentence_summary,
                EndUser.user_summary_updated_at,
                EndUser.memory_tags,
            ).where(EndUser.id == end_user_id).limit(1)
        )
        return result.mappings().one_or_none()

    def get_user_tag_refresh_candidates(
            self,
            after_id: uuid.UUID | None,
            limit: int,
    ) -> List[UserTagRefreshCandidate]:
        """按主键游标分页获取需要刷新名片 Tag 的有效用户。

        Tag 缓存字段不完整，或 metadata 的更新时间晚于 Tag 更新时间时，用户会进入候选集。
        仅取 ``memory_count > 0`` 的用户
        查询只返回派发任务所需的轻量字段，避免扫描阶段占用过多数据库连接和内存。
        """
        query = (
            self.db.query(
                EndUser.id,
                EndUser.workspace_id,
                EndUserInfo.updated_at,
            )
            .join(EndUserInfo, EndUserInfo.end_user_id == EndUser.id)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .filter(
                EndUser.is_active.is_(True),
                EndUser.memory_count > 0,
                Workspace.is_active.is_(True),
                or_(
                    EndUser.memory_tags.is_(None),
                    EndUser.memory_tags_source_fingerprint.is_(None),
                    EndUser.memory_tags_updated_at.is_(None),
                    EndUserInfo.updated_at > EndUser.memory_tags_updated_at,
                ),
            )
        )
        if after_id is not None:
            # 使用主键游标继续下一页，避免数据量增大时 OFFSET 扫描逐页变慢。
            query = query.filter(EndUser.id > after_id)

        rows = query.order_by(EndUser.id.asc()).limit(limit).all()
        return [
            UserTagRefreshCandidate(
                end_user_id=row[0],
                workspace_id=row[1],
                metadata_updated_at=row[2],
            )
            for row in rows
        ]

    def get_scoped_user_tag_source(
            self,
            workspace_id: uuid.UUID,
            end_user_id: uuid.UUID,
    ) -> Optional[dict]:
        """读取有效 Workspace 下单个有效用户的 Tag 源数据和当前缓存状态。"""
        result = self.db.execute(
            select(
                metadata_read_expression(EndUserInfo.meta_data, EndUserInfo.meta_data_new),
                EndUserInfo.meta_data_new.is_(None).label("legacy_metadata"),
                EndUserInfo.updated_at.label("metadata_updated_at"),
                EndUser.memory_tags.label("memory_tags"),
                EndUser.memory_tags_source_fingerprint.label("memory_tags_source_fingerprint"),
            )
            .select_from(EndUser)
            .join(EndUserInfo, EndUserInfo.end_user_id == EndUser.id)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .where(
                EndUser.id == end_user_id,
                EndUser.workspace_id == workspace_id,
                EndUser.is_active.is_(True),
                Workspace.is_active.is_(True),
            )
            .limit(1)
        )
        row = result.mappings().one_or_none()
        if row is None:
            return None
        return {
            "meta_data": row["meta_data"],
            "legacy_metadata": row["legacy_metadata"],
            "metadata_updated_at": row["metadata_updated_at"],
            "memory_tags": row["memory_tags"],
            "memory_tags_source_fingerprint": row["memory_tags_source_fingerprint"],
        }

    def update_user_tags_if_source_unchanged(
            self,
            workspace_id: uuid.UUID,
            end_user_id: uuid.UUID,
            expected_metadata_updated_at: datetime | None,
            tags: List[str],
            source_fingerprint: str,
            refreshed_at: datetime,
    ) -> bool:
        """仅在 metadata 仍是读取时的版本时更新 Tag 缓存及源指纹。

        LLM 生成期间 metadata 可能被其他任务修改。把版本条件放进 UPDATE，可避免较旧的
        LLM 结果覆盖新数据；返回 False 表示版本已变化或用户、Workspace 已失效。
        """
        timestamp_matches = (
            EndUserInfo.updated_at.is_(None)
            if expected_metadata_updated_at is None
            else EndUserInfo.updated_at == expected_metadata_updated_at
        )
        source_unchanged = sa.exists().where(
            EndUserInfo.end_user_id == end_user_id,
            timestamp_matches,
        )
        workspace_active = sa.exists().where(
            Workspace.id == workspace_id,
            Workspace.is_active.is_(True),
        )

        try:
            result = self.db.execute(
                sa.update(EndUser)
                .where(
                    EndUser.id == end_user_id,
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active.is_(True),
                    source_unchanged,
                    workspace_active,
                )
                .values(
                    memory_tags=list(tags),
                    memory_tags_updated_at=refreshed_at,
                    memory_tags_source_fingerprint=source_fingerprint,
                )
                .execution_options(synchronize_session=False)
            )
            self.db.commit()
            return bool(result.rowcount)
        except Exception:
            self.db.rollback()
            raise

    async def get_scoped_memory_insight_source_async(
            self,
            workspace_id: uuid.UUID,
            end_user_id: uuid.UUID,
    ) -> MemoryInsightSourceRow | None:
        """异步读取 Neo4j Workspace 下的洞察源数据和并发版本。"""
        result = await self.db.execute(
            select(
                EndUserInfo.id.label("metadata_id"),
                metadata_read_expression(EndUserInfo.meta_data, EndUserInfo.meta_data_new),
                EndUserInfo.updated_at.label("metadata_updated_at"),
                EndUser.write_time.label("write_time"),
                EndUser.memory_insight_updated_at.label("memory_insight_updated_at"),
            )
            .select_from(EndUser)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .outerjoin(EndUserInfo, EndUserInfo.end_user_id == EndUser.id)
            .where(
                EndUser.id == end_user_id,
                EndUser.workspace_id == workspace_id,
                EndUser.is_active.is_(True),
                Workspace.is_active.is_(True),
                sa.or_(Workspace.storage_type.is_(None), Workspace.storage_type == "neo4j"),  # NULL 视为 neo4j
            )
            .limit(1)
        )
        row = result.mappings().one_or_none()
        if row is None:
            return None
        return {
            "meta_data": row["meta_data"],
            "metadata_row_exists": row["metadata_id"] is not None,
            "metadata_updated_at": row["metadata_updated_at"],
            "write_time": row["write_time"],
            "memory_insight_updated_at": row["memory_insight_updated_at"],
        }

    def get_scoped_memory_insight_source(
            self,
            workspace_id: uuid.UUID,
            end_user_id: uuid.UUID,
    ) -> MemoryInsightSourceRow | None:
        """同步读取 Neo4j Workspace 下的洞察源数据和并发版本。"""
        result = self.db.execute(
            select(
                EndUserInfo.id.label("metadata_id"),
                metadata_read_expression(EndUserInfo.meta_data, EndUserInfo.meta_data_new),
                EndUserInfo.updated_at.label("metadata_updated_at"),
                EndUser.write_time.label("write_time"),
                EndUser.memory_insight_updated_at.label("memory_insight_updated_at"),
            )
            .select_from(EndUser)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .outerjoin(EndUserInfo, EndUserInfo.end_user_id == EndUser.id)
            .where(
                EndUser.id == end_user_id,
                EndUser.workspace_id == workspace_id,
                EndUser.is_active.is_(True),
                Workspace.is_active.is_(True),
                sa.or_(Workspace.storage_type.is_(None), Workspace.storage_type == "neo4j"),  # NULL 视为 neo4j
            )
            .limit(1)
        )
        row = result.mappings().one_or_none()
        if row is None:
            return None
        return {
            "meta_data": row["meta_data"],
            "metadata_row_exists": row["metadata_id"] is not None,
            "metadata_updated_at": row["metadata_updated_at"],
            "write_time": row["write_time"],
            "memory_insight_updated_at": row["memory_insight_updated_at"],
        }

    def update_grounded_memory_insight_if_source_unchanged(
            self,
            workspace_id: uuid.UUID,
            end_user_id: uuid.UUID,
            expected_write_time: datetime | None,
            expected_metadata_row_exists: bool,
            expected_metadata_updated_at: datetime | None,
            memory_insight: str,
            key_findings: str,
            refreshed_at: datetime,
    ) -> bool:
        """仅在洞察源版本未变化时写回当前缓存。"""
        workspace_active = sa.exists().where(
            Workspace.id == workspace_id,
            Workspace.is_active.is_(True),
            sa.or_(Workspace.storage_type.is_(None), Workspace.storage_type == "neo4j"),  # NULL 视为 neo4j
        )
        metadata_exists = sa.exists().where(EndUserInfo.end_user_id == end_user_id)
        if expected_metadata_row_exists:
            metadata_unchanged = sa.exists().where(
                EndUserInfo.end_user_id == end_user_id,
                EndUserInfo.updated_at.is_not_distinct_from(expected_metadata_updated_at),
            )
        else:
            metadata_unchanged = ~metadata_exists

        try:
            result = self.db.execute(
                sa.update(EndUser)
                .where(
                    EndUser.id == end_user_id,
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active.is_(True),
                    EndUser.write_time.is_not_distinct_from(expected_write_time),
                    workspace_active,
                    metadata_unchanged,
                )
                .values(
                    memory_insight=memory_insight,
                    memory_insight_updated_at=refreshed_at,
                    key_findings=key_findings,
                    behavior_pattern="",
                    growth_trajectory="",
                )
                .execution_options(synchronize_session=False)
            )
            self.db.commit()
            return bool(result.rowcount)
        except Exception:
            self.db.rollback()
            raise

    async def update_grounded_memory_insight_if_source_unchanged_async(
            self,
            workspace_id: uuid.UUID,
            end_user_id: uuid.UUID,
            expected_write_time: datetime | None,
            expected_metadata_row_exists: bool,
            expected_metadata_updated_at: datetime | None,
            memory_insight: str,
            key_findings: str,
            refreshed_at: datetime,
    ) -> bool:
        """源数据未变化时异步写回当前洞察缓存。"""
        workspace_active = sa.exists().where(
            Workspace.id == workspace_id,
            Workspace.is_active.is_(True),
            sa.or_(Workspace.storage_type.is_(None), Workspace.storage_type == "neo4j"),  # NULL 视为 neo4j
        )
        metadata_exists = sa.exists().where(EndUserInfo.end_user_id == end_user_id)
        if expected_metadata_row_exists:
            metadata_unchanged = sa.exists().where(
                EndUserInfo.end_user_id == end_user_id,
                EndUserInfo.updated_at.is_not_distinct_from(expected_metadata_updated_at),
            )
        else:
            metadata_unchanged = ~metadata_exists

        try:
            result = await self.db.execute(
                sa.update(EndUser)
                .where(
                    EndUser.id == end_user_id,
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active.is_(True),
                    EndUser.write_time.is_not_distinct_from(expected_write_time),
                    workspace_active,
                    metadata_unchanged,
                )
                .values(
                    memory_insight=memory_insight,
                    memory_insight_updated_at=refreshed_at,
                    key_findings=key_findings,
                    behavior_pattern="",
                    growth_trajectory="",
                )
                .execution_options(synchronize_session=False)
            )
            await self.db.commit()
            return bool(result.rowcount)
        except Exception:
            await self.db.rollback()
            raise

    def _build_neo4j_memory_cache_refresh_query(self, workspace_id: uuid.UUID):
        """缓存刷新候选集的统一查询：仅 ``memory_count > 0`` 的 neo4j 空间有效用户。

        0 记忆宿主没有可洞察/可摘要的内容，直接前置过滤掉。
        """
        return (
            self.db.query(
                EndUser.id,
                EndUser.workspace_id,
                EndUser.write_time,
                EndUserInfo.updated_at,
                EndUser.memory_insight_updated_at,
                EndUser.user_summary_updated_at,
            )
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .outerjoin(EndUserInfo, EndUserInfo.end_user_id == EndUser.id)
            .filter(
                EndUser.workspace_id == workspace_id,
                EndUser.is_active.is_(True),
                EndUser.memory_count > 0,
                Workspace.is_active.is_(True),
                sa.or_(Workspace.storage_type.is_(None), Workspace.storage_type == "neo4j"),  # NULL 视为 neo4j
            )
        )

    def get_neo4j_memory_cache_refresh_fields(
            self,
            workspace_id: uuid.UUID,
    ) -> List[MemoryCacheRefreshFields]:
        """返回指定 Neo4j Workspace 下的缓存刷新原始字段（整表版本）。"""
        rows = self._build_neo4j_memory_cache_refresh_query(workspace_id).all()
        return [MemoryCacheRefreshFields(*row) for row in rows]

    def get_neo4j_memory_cache_refresh_fields_page(
            self,
            workspace_id: uuid.UUID,
            after_id: uuid.UUID | None = None,
            limit: int = 500,
    ) -> List[MemoryCacheRefreshFields]:
        """按主键游标分页返回缓存刷新原始字段，过滤口径与整表版本一致。

        扫描任务每页只取 ``limit`` 行，大空间下不再一次载入全部候选用户。
        """
        query = self._build_neo4j_memory_cache_refresh_query(workspace_id)
        if after_id is not None:
            query = query.filter(EndUser.id > after_id)
        rows = query.order_by(EndUser.id.asc()).limit(limit).all()
        return [MemoryCacheRefreshFields(*row) for row in rows]

    async def get_forgetting_threshold_async(self, end_user_id: uuid.UUID) -> Optional[float]:
        """获取用户的遗忘阈值配置。

        路径: EndUser → workspace → workspace.memory_config → MemoryConfig.forgetting_threshold
        """
        from sqlalchemy import select

        from app.models.memory_config_model import MemoryConfig
        from app.models.workspace_model import Workspace

        stmt = (
            select(MemoryConfig.forgetting_threshold)
            .select_from(EndUser)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .join(MemoryConfig, MemoryConfig.config_id == Workspace.memory_config)
            .where(
                EndUser.id == end_user_id,
                Workspace.is_active.is_(True),
            )
            .limit(1)
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    def update_memory_insight(
            self,
            end_user_id: uuid.UUID,
            memory_insight: str,
            behavior_pattern: str,
            key_findings: str,
            growth_trajectory: str
    ) -> bool:
        """更新记忆洞察缓存（四个维度）
        
        Args:
            end_user_id: 终端用户ID
            memory_insight: 总体概述
            behavior_pattern: 行为模式
            key_findings: 关键发现
            growth_trajectory: 成长轨迹
            
        Returns:
            bool: 更新成功返回True，否则返回False
        """
        try:
            updated_count = (
                self.db.query(EndUser)
                .filter(EndUser.id == end_user_id, EndUser.is_active == True)
                .update(
                    {
                        EndUser.memory_insight: memory_insight,  # 总体概述存储在 memory_insight
                        EndUser.behavior_pattern: behavior_pattern,
                        EndUser.key_findings: key_findings,
                        EndUser.growth_trajectory: growth_trajectory,
                        EndUser.memory_insight_updated_at: utcnow_naive()
                    },
                    synchronize_session=False
                )
            )

            self.db.commit()

            if updated_count > 0:
                db_logger.info(f"成功更新终端用户 {end_user_id} 的记忆洞察缓存（四维度）")
                return True
            else:
                db_logger.warning(f"未找到终端用户 {end_user_id}，无法更新记忆洞察缓存")
                return False

        except Exception as e:
            self.db.rollback()
            db_logger.error(f"更新终端用户 {end_user_id} 的记忆洞察缓存时出错: {str(e)}")
            raise

    async def update_memory_insight_async(
            self,
            end_user_id: uuid.UUID,
            memory_insight: str,
            behavior_pattern: str,
            key_findings: str,
            growth_trajectory: str,
    ) -> bool:
        """更新记忆洞察缓存（四个维度，异步版本）。"""
        try:
            result = await self.db.execute(
                update(EndUser)
                .where(EndUser.id == end_user_id, EndUser.is_active == True)
                .values(
                    memory_insight=memory_insight,
                    behavior_pattern=behavior_pattern,
                    key_findings=key_findings,
                    growth_trajectory=growth_trajectory,
                    memory_insight_updated_at=utcnow_naive(),
                )
                .execution_options(synchronize_session=False)
            )
            await self.db.commit()

            if result.rowcount > 0:
                db_logger.info(f"成功更新终端用户 {end_user_id} 的记忆洞察缓存(异步)")
                return True
            db_logger.warning(f"未找到终端用户 {end_user_id}，无法更新记忆洞察缓存(异步)")
            return False
        except Exception as e:
            await self.db.rollback()
            db_logger.error(f"更新终端用户 {end_user_id} 的记忆洞察缓存时出错(异步): {str(e)}")
            raise

    def update_user_summary(
            self,
            end_user_id: uuid.UUID,
            user_summary: str,
            personality: str,
            core_values: str,
            one_sentence: str
    ) -> bool:
        """更新用户摘要缓存（四个部分）
        
        Args:
            end_user_id: 终端用户ID
            user_summary: 基本介绍
            personality: 性格特点
            core_values: 核心价值观
            one_sentence: 一句话总结
            
        Returns:
            bool: 更新成功返回True，否则返回False
        """
        try:
            updated_count = (
                self.db.query(EndUser)
                .filter(EndUser.id == end_user_id, EndUser.is_active == True)
                .update(
                    {
                        EndUser.user_summary: user_summary,  # 基本介绍存储在 user_summary
                        EndUser.personality_traits: personality,
                        EndUser.core_values: core_values,
                        EndUser.one_sentence_summary: one_sentence,
                        EndUser.user_summary_updated_at: utcnow_naive()
                    },
                    synchronize_session=False
                )
            )

            self.db.commit()

            if updated_count > 0:
                db_logger.info(f"成功更新终端用户 {end_user_id} 的用户摘要缓存（四部分）")
                return True
            else:
                db_logger.warning(f"未找到终端用户 {end_user_id}，无法更新用户摘要缓存")
                return False

        except Exception as e:
            self.db.rollback()
            db_logger.error(f"更新终端用户 {end_user_id} 的用户摘要缓存时出错: {str(e)}")
            raise

    async def update_user_summary_async(
            self,
            end_user_id: uuid.UUID,
            user_summary: str,
            personality: str,
            core_values: str,
            one_sentence: str,
    ) -> bool:
        """更新用户摘要缓存（四个部分，异步版本）。"""
        try:
            result = await self.db.execute(
                update(EndUser)
                .where(EndUser.id == end_user_id, EndUser.is_active == True)
                .values(
                    user_summary=user_summary,
                    personality_traits=personality,
                    core_values=core_values,
                    one_sentence_summary=one_sentence,
                    user_summary_updated_at=utcnow_naive(),
                )
                .execution_options(synchronize_session=False)
            )
            await self.db.commit()

            if result.rowcount > 0:
                db_logger.info(f"成功更新终端用户 {end_user_id} 的用户摘要缓存(异步)")
                return True
            db_logger.warning(f"未找到终端用户 {end_user_id}，无法更新用户摘要缓存(异步)")
            return False
        except Exception as e:
            await self.db.rollback()
            db_logger.error(f"更新终端用户 {end_user_id} 的用户摘要缓存时出错(异步): {str(e)}")
            raise

    def update_rag_summary_tags(
            self,
            end_user_id: uuid.UUID,
            user_summary: str,
            rag_tags: str,
            rag_personas: str,
    ) -> bool:
        """更新RAG模式下的用户摘要、标签和人物形象缓存
        
        Args:
            end_user_id: 终端用户ID
            user_summary: 用户摘要文本
            rag_tags: 标签列表（JSON字符串）
            rag_personas: 人物形象列表（JSON字符串）
            
        Returns:
            bool: 更新成功返回True，否则返回False
        """
        try:
            updated_count = (
                self.db.query(EndUser)
                .filter(EndUser.id == end_user_id, EndUser.is_active == True)
                .update(
                    {
                        EndUser.user_summary: user_summary,
                        EndUser.rag_tags: rag_tags,
                        EndUser.rag_personas: rag_personas,
                        EndUser.rag_summary_updated_at: utcnow_naive(),
                    },
                    synchronize_session=False
                )
            )
            self.db.commit()
            if updated_count > 0:
                db_logger.info(f"成功更新终端用户 {end_user_id} 的RAG摘要/标签/人物形象缓存")
                return True
            else:
                db_logger.warning(f"未找到终端用户 {end_user_id}，无法更新RAG摘要缓存")
                return False
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"更新终端用户 {end_user_id} 的RAG摘要缓存时出错: {str(e)}")
            raise

    def update_rag_insight(
            self,
            end_user_id: uuid.UUID,
            memory_insight: str,
    ) -> bool:
        """更新RAG模式下的记忆洞察缓存
        
        Args:
            end_user_id: 终端用户ID
            memory_insight: 洞察文本
            
        Returns:
            bool: 更新成功返回True，否则返回False
        """
        try:
            updated_count = (
                self.db.query(EndUser)
                .filter(EndUser.id == end_user_id, EndUser.is_active == True)
                .update(
                    {
                        EndUser.memory_insight: memory_insight,
                        EndUser.memory_insight_updated_at: utcnow_naive(),
                    },
                    synchronize_session=False
                )
            )
            self.db.commit()
            if updated_count > 0:
                db_logger.info(f"成功更新终端用户 {end_user_id} 的RAG洞察缓存")
                return True
            else:
                db_logger.warning(f"未找到终端用户 {end_user_id}，无法更新RAG洞察缓存")
                return False
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"更新终端用户 {end_user_id} 的RAG洞察缓存时出错: {str(e)}")
            raise

    def get_all_by_workspace(self, workspace_id: uuid.UUID) -> List[EndUser]:
        """获取工作空间的所有终端用户
        
        Args:
            workspace_id: 工作空间ID
            
        Returns:
            List[EndUser]: 终端用户列表
        """
        try:
            end_users = (
                self.db.query(EndUser)
                .filter(EndUser.workspace_id == workspace_id, EndUser.is_active == True)
                .all()
            )
            db_logger.debug(f"成功查询工作空间 {workspace_id} 下的 {len(end_users)} 个终端用户")
            return end_users
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"查询工作空间 {workspace_id} 下的终端用户时出错: {str(e)}")
            raise

    async def get_all_by_workspace_async(self, workspace_id: uuid.UUID) -> List[EndUser]:
        """获取工作空间下的所有终端用户（异步版本）。"""
        try:
            result = await self.db.execute(
                select(EndUser).where(
                    EndUser.workspace_id == workspace_id,
                    EndUser.is_active == True,
                )
            )
            end_users = result.scalars().all()
            db_logger.debug(
                f"成功查询工作空间 {workspace_id} 下的 {len(end_users)} 个终端用户(异步)"
            )
            return list(end_users)
        except Exception as e:
            await self.db.rollback()
            db_logger.error(f"查询工作空间 {workspace_id} 下终端用户时出错(异步): {str(e)}")
            raise

    def get_cache_refresh_fields_by_workspace(
            self, workspace_id: uuid.UUID
    ) -> List[tuple]:
        """获取工作空间下所有活跃终端用户的「缓存刷新判定」所需字段（列裁剪）。

        仅取 id / write_time / memory_insight_updated_at / user_summary_updated_at 四列，
        返回普通元组而非 ORM 对象：
          - 不受 session 关闭后 detach/expire 影响（调用方可在会话外安全遍历）
          - 不加载整行，万级用户时显著降低内存

        Returns:
            List[tuple]: 每个元素为
                (id, write_time, memory_insight_updated_at, user_summary_updated_at)
        """
        try:
            rows = (
                self.db.query(
                    EndUser.id,
                    EndUser.write_time,
                    EndUser.memory_insight_updated_at,
                    EndUser.user_summary_updated_at,
                )
                .filter(EndUser.workspace_id == workspace_id, EndUser.is_active == True)
                .all()
            )
            db_logger.debug(
                f"成功查询工作空间 {workspace_id} 下 {len(rows)} 个终端用户的缓存刷新字段"
            )
            return rows
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"查询工作空间 {workspace_id} 缓存刷新字段时出错: {str(e)}")
            raise

    def get_filtered_by_workspace(
            self,
            workspace_id: uuid.UUID,
            end_user_id: Optional[uuid.UUID] = None,
            other_id: Optional[str] = None,
            other_name: Optional[str] = None,
            limit: Optional[int] = None,
            offset: int = 0,
    ) -> tuple[List[EndUser], int]:
        """获取工作空间下按条件过滤的终端用户（分页）

        所有过滤条件均为可选，多个条件之间为 AND 关系。

        Args:
            workspace_id: 工作空间ID（必填）
            end_user_id: 终端用户ID（可选）
            other_id: 第三方ID（可选）
            other_name: 用户名称（可选，模糊匹配）
            limit: 每页条数（None 表示不分页）
            offset: 偏移量

        Returns:
            tuple[List[EndUser], int]: (匹配的终端用户列表, 总数量)
        """
        try:
            base_query = self.db.query(EndUser).filter(
                EndUser.workspace_id == workspace_id,
                EndUser.is_active == True,
            )

            if end_user_id is not None:
                base_query = base_query.filter(EndUser.id == end_user_id)
            if other_id is not None:
                base_query = base_query.filter(EndUser.other_id == other_id)
            if other_name is not None:
                base_query = base_query.filter(EndUser.other_name.ilike(f"%{other_name}%"))

            total = base_query.count()

            if limit is not None:
                end_users = base_query.order_by(EndUser.created_at.desc()).offset(offset).limit(limit).all()
            else:
                end_users = base_query.all()

            db_logger.info(
                f"成功按条件查询工作空间 {workspace_id} 下的 {len(end_users)} 个终端用户（共 {total} 个）"
            )
            return end_users, total
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"按条件查询工作空间 {workspace_id} 下的终端用户时出错: {str(e)}")
            raise

    def get_all_active_workspaces(self) -> List[uuid.UUID]:
        """获取所有活动工作空间的ID
        
        Returns:
            List[uuid.UUID]: 活动工作空间ID列表
        """
        try:
            workspace_ids = (
                self.db.query(Workspace.id)
                .filter(Workspace.is_active)
                .all()
            )
            # 提取ID（查询返回的是元组列表）
            workspace_id_list = [workspace_id[0] for workspace_id in workspace_ids]
            db_logger.info(f"成功查询到 {len(workspace_id_list)} 个活动工作空间")
            return workspace_id_list
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"查询活动工作空间时出错: {str(e)}")
            raise

    def update_memory_config_id(self, end_user_id: uuid.UUID, memory_config_id: uuid.UUID) -> bool:
        """更新终端用户的 memory_config_id（懒更新）。
        
        Args:
            end_user_id: 终端用户ID
            memory_config_id: 记忆配置ID
            
        Returns:
            bool: 更新成功返回True，否则返回False
        """
        try:
            updated_count = (
                self.db.query(EndUser)
                .filter(EndUser.id == end_user_id, EndUser.is_active == True)
                .update(
                    {EndUser.memory_config_id: memory_config_id},
                    synchronize_session=False
                )
            )
            self.db.commit()

            if updated_count > 0:
                db_logger.debug(f"成功更新终端用户 {end_user_id} 的 memory_config_id: {memory_config_id}")
                return True
            else:
                db_logger.warning(f"未找到终端用户 {end_user_id}，无法更新 memory_config_id")
                return False
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"更新终端用户 {end_user_id} 的 memory_config_id 时出错: {str(e)}")
            raise

    def get_memory_config_id(self, end_user_id: uuid.UUID) -> Optional[uuid.UUID]:
        """获取终端用户的 memory_config_id。
        
        Args:
            end_user_id: 终端用户ID
            
        Returns:
            Optional[uuid.UUID]: memory_config_id 或 None
        """
        try:
            end_user = (
                self.db.query(EndUser)
                .filter(EndUser.id == end_user_id, EndUser.is_active == True)
                .first()
            )
            if end_user and end_user.memory_config_id:
                db_logger.debug(f"获取终端用户 {end_user_id} 的 memory_config_id: {end_user.memory_config_id}")
                return end_user.memory_config_id
            return None
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"获取终端用户 {end_user_id} 的 memory_config_id 时出错: {str(e)}")
            raise

    # def batch_update_memory_config_id(
    #     self,
    #     app_id: uuid.UUID,
    #     memory_config_id: uuid.UUID
    # ) -> int:
    #     """批量更新应用下所有终端用户的 memory_config_id
    #
    #     Args:
    #         app_id: 应用ID
    #         memory_config_id: 新的记忆配置ID
    #
    #     Returns:
    #         int: 更新的行数
    #     """
    #     try:
    #         from sqlalchemy import update
    #
    #         stmt = (
    #             update(EndUser)
    #             .where(EndUser.app_id == app_id)
    #             .values(memory_config_id=memory_config_id)
    #         )
    #
    #         result = self.db.execute(stmt)
    #         self.db.commit()
    #
    #         updated_count = result.rowcount
    #
    #         db_logger.info(
    #             f"批量更新终端用户记忆配置: app_id={app_id}, "
    #             f"memory_config_id={memory_config_id}, updated_count={updated_count}"
    #         )
    #
    #         return updated_count
    #
    #     except Exception as e:
    #         self.db.rollback()
    #         db_logger.error(
    #             f"批量更新终端用户记忆配置时出错: app_id={app_id}, "
    #             f"memory_config_id={memory_config_id}, error={str(e)}"
    #         )
    #         raise

    def batch_update_memory_config_id_by_workspace(
            self,
            workspace_id: uuid.UUID,
            memory_config_id: uuid.UUID
    ) -> int:
        """批量更新工作空间下所有终端用户的 memory_config_id"""
        try:
            stmt = (
                update(EndUser)
                .where(EndUser.workspace_id == workspace_id, EndUser.is_active == True)
                .values(memory_config_id=memory_config_id)
            )

            result = self.db.execute(stmt)
            self.db.commit()

            updated_count = result.rowcount

            db_logger.info(
                f"批量更新终端用户记忆配置: workspace_id={workspace_id}, "
                f"memory_config_id={memory_config_id}, updated_count={updated_count}"
            )

            return updated_count
        except Exception as e:
            self.db.rollback()
            db_logger.error(
                f"批量更新终端用户记忆配置时出错: workspace_id={workspace_id}, "
                f"memory_config_id={memory_config_id}, error={str(e)}"
            )
            raise

    def batch_update_memory_config_id_by_app(
            self,
            app_id: uuid.UUID,
            memory_config_id: uuid.UUID
    ) -> int:
        """批量更新应用下所有终端用户的 memory_config_id
        
        Args:
            app_id: 应用ID
            memory_config_id: 新的记忆配置ID
            
        Returns:
            int: 更新的终端用户数量
            
        Raises:
            Exception: 数据库操作失败时抛出
        """
        try:
            stmt = (
                update(EndUser)
                .where(EndUser.app_id == app_id, EndUser.is_active == True)
                .values(memory_config_id=memory_config_id)
            )

            result = self.db.execute(stmt)
            self.db.commit()

            updated_count = result.rowcount

            db_logger.info(
                f"批量更新终端用户记忆配置: app_id={app_id}, "
                f"memory_config_id={memory_config_id}, updated_count={updated_count}"
            )

            return updated_count
        except Exception as e:
            self.db.rollback()
            db_logger.error(
                f"批量更新终端用户记忆配置时出错: app_id={app_id}, "
                f"memory_config_id={memory_config_id}, error={str(e)}"
            )
            raise

    def count_by_memory_config_id(
            self,
            memory_config_id: uuid.UUID
    ) -> int:
        """统计使用指定记忆配置的终端用户数量
        
        Args:
            memory_config_id: 记忆配置ID
            
        Returns:
            int: 使用该配置的终端用户数量
        """
        try:
            from sqlalchemy import func, select

            stmt = (
                select(func.count(EndUser.id))
                .where(EndUser.memory_config_id == memory_config_id, EndUser.is_active == True)
            )

            count = self.db.execute(stmt).scalar() or 0

            db_logger.debug(f"统计记忆配置使用数: memory_config_id={memory_config_id}, count={count}")

            return count

        except Exception as e:
            self.db.rollback()
            db_logger.error(f"统计记忆配置使用数时出错: memory_config_id={memory_config_id}, error={str(e)}")
            raise

    def clear_memory_config_id(
            self,
            memory_config_id: uuid.UUID
    ) -> int:
        """清除所有使用指定记忆配置的终端用户的 memory_config_id
        
        将 memory_config_id 设置为 NULL
        
        Args:
            memory_config_id: 要清除的记忆配置ID
            
        Returns:
            int: 清除的行数
        """
        try:
            stmt = (
                update(EndUser)
                .where(EndUser.memory_config_id == memory_config_id, EndUser.is_active == True)
                .values(memory_config_id=None)
            )

            result = self.db.execute(stmt)
            self.db.commit()

            cleared_count = result.rowcount

            db_logger.warning(
                f"清除终端用户记忆配置引用: memory_config_id={memory_config_id}, "
                f"cleared_count={cleared_count}"
            )

            return cleared_count

        except Exception as e:
            self.db.rollback()
            db_logger.error(
                f"清除终端用户记忆配置引用时出错: memory_config_id={memory_config_id}, "
                f"error={str(e)}"
            )
            raise

    def soft_delete_by_end_user_id(self, end_user_id: uuid.UUID) -> bool:
        """软删除指定 EndUser（按 end_user_id）。

        设置 is_active=False，数据保留，查询时通过 is_active=True 过滤。
        同时操作 EndUserInfo（通过 ORM cascade 或显式标记）。

        Args:
            end_user_id: 终端用户 ID

        Returns:
            bool: 是否成功删除（更新了至少一行）
        """
        try:
            updated = (
                self.db.query(EndUser)
                .filter(
                    EndUser.id == end_user_id,
                    EndUser.is_active == True,
                )
                .update(
                    {"is_active": False},
                    synchronize_session=False,
                )
            )
            self.db.commit()
            if updated:
                db_logger.info(f"软删除终端用户: end_user_id={end_user_id}")
            else:
                db_logger.warning(f"未找到活跃终端用户，无法软删除: end_user_id={end_user_id}")
            return updated > 0
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"软删除终端用户失败: end_user_id={end_user_id}, error={str(e)}")
            raise

    async def soft_delete_many_pending_async(self, end_user_ids: set[uuid.UUID]) -> int:
        """批量软删 EndUser，但**不提交** —— 提交权交给调用方。

        与 soft_delete_by_end_user_id_async 的区别：后者内部自带 commit，会让软删
        单独成为一个事务。归并流程要求「软删 source + 写 end_user_merge 映射」原子
        生效，二者缺一都会留下坏状态：
        - 只软删不写映射 → 老 end_user_id 既查不到活跃行也查不到映射，
          get_end_user_by_id_async 返回 None，接口报「终端用户不存在」；
        - 只写映射不软删 → 老 ID 仍被当成独立活跃主体，新数据继续写到 source，
          而引用表迁移与 Neo4j reassign 都是一次性的，这批数据永远迁不过去。

        Args:
            end_user_ids: 待软删的 end_user id 集合，空集合直接返回 0

        Returns:
            int: 实际被软删的行数（已是 is_active=False 的行不计入）
        """
        if not end_user_ids:
            return 0
        result = await self.db.execute(
            update(EndUser)
            .where(EndUser.id.in_(end_user_ids), EndUser.is_active == True)
            .values(is_active=False)
        )
        affected = result.rowcount or 0
        db_logger.info(
            f"批量软删终端用户(pending, 未提交): ids={end_user_ids}, affected={affected}"
        )
        return affected

    async def soft_delete_by_end_user_id_async(self, end_user_id: uuid.UUID) -> bool:
        """软删除指定 EndUser（异步版本）"""
        try:
            result = await self.db.execute(
                update(EndUser)
                .where(EndUser.id == end_user_id, EndUser.is_active == True)
                .values(is_active=False)
            )
            await self.db.commit()
            if result.rowcount:
                db_logger.info(f"软删除终端用户(异步): end_user_id={end_user_id}")
            else:
                db_logger.warning(f"未找到活跃终端用户(异步)，无法软删除: end_user_id={end_user_id}")
            return result.rowcount > 0
        except Exception as e:
            await self.db.rollback()
            db_logger.error(f"软删除终端用户失败(异步): end_user_id={end_user_id}, error={str(e)}")
            raise

    def soft_delete_by_user_id(self, user_id: uuid.UUID) -> int:
        """软删除指定 User（通过 other_id 关联）的所有 EndUser。

        设置 is_active=False，数据保留，查询时通过 is_active=True 过滤。

        Args:
            user_id: users 表中的用户 ID

        Returns:
            int: 软删除的记录数
        """
        try:
            user_id_str = str(user_id)
            updated = (
                self.db.query(EndUser)
                .filter(
                    EndUser.other_id == user_id_str,
                    EndUser.is_active == True,
                )
                .update(
                    {"is_active": False},
                    synchronize_session=False,
                )
            )
            self.db.commit()
            db_logger.info(f"软删除终端用户: user_id={user_id_str}, count={updated}")
            return updated
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"软删除终端用户失败: user_id={user_id}, error={str(e)}")
            raise

    def get_all_active(self) -> List[EndUser]:
        """获取所有活跃的 EndUser 记录"""
        try:
            end_users = (
                self.db.query(EndUser)
                .filter(EndUser.is_active == True)
                .all()
            )
            db_logger.info(f"查询所有活跃终端用户: {len(end_users)} 个")
            return end_users
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"查询所有活跃终端用户时出错: {str(e)}")
            raise

    async def get_all_active_async(self) -> List[EndUser]:
        """获取所有活跃的 EndUser 记录（异步版本）。"""
        try:
            result = await self.db.execute(
                select(EndUser).where(EndUser.is_active == True)
            )
            end_users = list(result.scalars().all())
            db_logger.info(f"查询所有活跃终端用户(异步): {len(end_users)} 个")
            return end_users
        except Exception as e:
            await self.db.rollback()
            db_logger.error(f"查询所有活跃终端用户时出错(异步): {str(e)}")
            raise

    async def get_ids_by_app_workspace_async(self, workspace_id: uuid.UUID) -> List[str]:
        """通过 App 关联查询指定 workspace 下的所有活跃 end_user ID（异步版本）"""
        from app.models.app_model import App
        try:
            result = await self.db.execute(
                select(EndUser.id)
                .join(App, EndUser.app_id == App.id)
                .where(
                    App.workspace_id == workspace_id,
                    EndUser.is_active.is_(True),
                )
            )
            return [str(eid) for (eid,) in result.all()]
        except Exception as e:
            await self.db.rollback()
            db_logger.error(f"查询 workspace {workspace_id} 下的终端用户ID时出错: {str(e)}")
            raise

    def get_ids_by_app_workspace(self, workspace_id: uuid.UUID) -> List[str]:
        """通过 App 关联查询指定 workspace 下的所有活跃 end_user ID"""
        from app.models.app_model import App
        try:
            rows = (
                self.db.query(EndUser.id)
                .join(App, EndUser.app_id == App.id)
                .filter(
                    App.workspace_id == workspace_id,
                    EndUser.is_active == True,
                )
                .all()
            )
            return [str(eid) for (eid,) in rows]
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"查询 workspace {workspace_id} 下的终端用户ID时出错: {str(e)}")
            raise

    def get_config_batch_by_ids(self, end_user_ids: List[uuid.UUID]):
        """批量查询 end_user 配置信息（连 App 表获取 workspace_id），返回原始 SQLAlchemy 行"""
        from app.models.app_model import App
        try:
            return (
                self.db.query(
                    EndUser.id.label("end_user_id"),
                    EndUser.memory_config_id.label("memory_config_id"),
                    EndUser.workspace_id.label("end_user_workspace_id"),
                    App.workspace_id.label("app_workspace_id"),
                )
                .outerjoin(App, App.id == EndUser.app_id)
                .filter(EndUser.id.in_(end_user_ids), EndUser.is_active == True)
                .all()
            )
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"批量查询配置信息时出错: {str(e)}")
            raise

    def get_paginated_with_memory(
            self,
            workspace_id: uuid.UUID,
            page: int,
            pagesize: int,
            keyword: Optional[str] = None,
            label: Optional[str] = None,
    ) -> tuple[list, int]:
        """Dashboard 专用：分页查询有记忆的宿主（memory_count > 0）

        长时/短时记忆以 identity_status 为准：
        - confirmed：长时记忆
        - temporary：短时记忆（返回 write_time + retention_days 计算的过期时间，
          write_time 或 retention_days 任一为 NULL 时过期时间为 NULL）

        返回结果按 created_at 从新到旧排序（NULL 值排在最后），
        只加载接口所需列以避免加载大 Text 字段。

        Args:
            workspace_id: 工作空间ID
            page: 页码（从1开始）
            pagesize: 每页数量
            keyword: 搜索关键词（可选，同时模糊匹配 other_name 和 id）
            label: 标签过滤（可选，"long" 表示长时记忆(confirmed)，"short" 表示短时记忆(temporary)）

        Returns:
            tuple[list, int]: (items列表[{"end_user": ORM, "expire_time": datetime|None}], 总数)
        """
        from sqlalchemy import String, cast, desc
        from sqlalchemy.orm import load_only
        from sqlalchemy.sql.expression import nullslast

        expires_at = self._temporary_expires_at_expr()

        columns = load_only(
            EndUser.id,
            EndUser.other_name,
            EndUser.memory_tags,
            EndUser.memory_count,
            EndUser.app_id,
            EndUser.memory_config_id,
            EndUser.created_at,
            EndUser.workspace_id,
            EndUser.identity_features,
            EndUser.identity_status,
            EndUser.write_time,
        )
        query = (
            self.db.query(
                EndUser,
                expires_at.label("expire_time"),
            )
            .options(columns)
            .outerjoin(Workspace, Workspace.id == EndUser.workspace_id)
            .filter(
                EndUser.workspace_id == workspace_id,
                EndUser.memory_count > 0,
                EndUser.is_active == True,
            )
        )

        if label == "long":
            query = query.filter(EndUser.identity_status == "confirmed")
        elif label == "short":
            query = query.filter(EndUser.identity_status == "temporary")

        if keyword:
            keyword = keyword.strip()
        if keyword:
            pattern = f"%{keyword}%"
            query = query.filter(
                or_(
                    EndUser.other_name.ilike(pattern),
                    cast(EndUser.id, String).ilike(pattern),
                )
            )

        total = query.count()
        if total == 0:
            return [], 0

        rows = (
            query.order_by(nullslast(desc(EndUser.created_at)), desc(EndUser.id))
            .offset((page - 1) * pagesize)
            .limit(pagesize)
            .all()
        )

        items = [
            {
                "end_user": end_user_orm,
                "expire_time": expire_time,
            }
            for end_user_orm, expire_time in rows
        ]
        return items, total

    # IN 列表直接展开为 PG 绑定参数（协议上限约 65535，留余量取 3 万）：
    # 接近上限时与其抛出隐晦的数据库异常，不如显式报错留一条可观测信号
    _RAG_HOSTS_BIND_PARAM_LIMIT = 30_000

    def get_paginated_with_memory_rag(
            self,
            workspace_id: uuid.UUID,
            page: int,
            pagesize: int,
            *,
            memory_counts: dict[str, int],
            keyword: Optional[str] = None,
            label: Optional[str] = None,
    ) -> tuple[list, int]:
        """Dashboard RAG 模式：分页查询有记忆的宿主

        RAG 记忆数量由调用方从独立索引按宿主聚合后传入（消息条数）：
        - 只保留 memory_count > 0 的宿主
        - memory_count 为空或无命中时视为 0，不参与列表

        长时/短时记忆以 identity_status 为准：
        - confirmed：长时记忆
        - temporary：短时记忆（返回 write_time + retention_days 计算的过期时间，
          write_time 或 retention_days 任一为 NULL 时过期时间为 NULL）

        Args:
            workspace_id: 工作空间ID
            page: 页码（从1开始）
            pagesize: 每页数量
            memory_counts: 宿主 ID → 消息条数（独立索引聚合结果）
            keyword: 搜索关键词（可选，同时模糊匹配 other_name 和 id）
            label: 标签过滤（可选，"long" 表示长时记忆(confirmed)，"short" 表示短时记忆(temporary)）

        Returns:
            tuple[list, int]: (items列表[{"end_user": ORM, "memory_count": int, "expire_time": datetime|None}], 总数)
        """
        from sqlalchemy import String, cast, desc
        from sqlalchemy.orm import load_only
        from sqlalchemy.sql.expression import nullslast

        memory_counts_normalized: dict[str, int] = {}
        for user_id, count in (memory_counts or {}).items():
            try:
                if int(count or 0) <= 0:
                    continue
                # 统一用 uuid 的规范小写带连字符形式作键，保证与 EndUser.id 的
                # str() 结果一致；非规范键（大写/无连字符）会被归一化而不是查不到。
                # 归一化后可能多个原始 key 指向同一宿主（如大写与无连字符形式
                # 同时存在），必须累加而不是覆盖，否则该宿主计数丢失
                normalized_key = str(uuid.UUID(str(user_id)))
                memory_counts_normalized[normalized_key] = (
                    memory_counts_normalized.get(normalized_key, 0) + int(count)
                )
            except (ValueError, AttributeError, TypeError):
                db_logger.warning(
                    "get_paginated_with_memory_rag: invalid end_user_id key "
                    "skipped: %r",
                    user_id,
                )
                continue
        memory_ids = [
            uuid.UUID(user_id) for user_id in memory_counts_normalized
        ]
        if not memory_ids:
            # 契约：走到这里仅表示「该 workspace 没有消息数 > 0 的宿主」。
            # ES 聚合失败由调用方（get_workspace_end_users_paginated_rag）
            # 直接上抛，不会以空 dict 形式到达本层，两种情况不混淆
            return [], 0

        # memory_ids 规模 = 该 workspace 有记忆宿主数（dashboard 场景通常为
        # 百级）。超量时显式报错而非抛出隐晦的数据库异常
        if len(memory_ids) > self._RAG_HOSTS_BIND_PARAM_LIMIT:
            db_logger.error(
                "get_paginated_with_memory_rag: end_user IN list too large: "
                "workspace=%s hosts=%d limit=%d",
                workspace_id,
                len(memory_ids),
                self._RAG_HOSTS_BIND_PARAM_LIMIT,
            )
            raise ValueError(
                f"workspace {workspace_id} has {len(memory_ids)} hosts with "
                "memory, exceeding the IN-list bind-param guard "
                f"({self._RAG_HOSTS_BIND_PARAM_LIMIT}); chunked or temp-table "
                "query required at this scale"
            )
        expires_at = self._temporary_expires_at_expr()

        columns = load_only(
            EndUser.id,
            EndUser.other_name,
            EndUser.memory_tags,
            EndUser.memory_count,
            EndUser.app_id,
            EndUser.memory_config_id,
            EndUser.created_at,
            EndUser.workspace_id,
            EndUser.identity_features,
            EndUser.identity_status,
            EndUser.write_time,
        )

        base_query = (
            self.db.query(
                EndUser,
                expires_at.label("expire_time"),
            )
            .options(columns)
            .outerjoin(Workspace, Workspace.id == EndUser.workspace_id)
            .filter(
                EndUser.workspace_id == workspace_id,
                EndUser.id.in_(memory_ids),
                EndUser.is_active == True,
            )
        )

        if label == "long":
            base_query = base_query.filter(EndUser.identity_status == "confirmed")
        elif label == "short":
            base_query = base_query.filter(EndUser.identity_status == "temporary")

        if keyword:
            keyword = keyword.strip()
        if keyword:
            pattern = f"%{keyword}%"
            base_query = base_query.filter(
                or_(
                    EndUser.other_name.ilike(pattern),
                    cast(EndUser.id, String).ilike(pattern),
                )
            )

        total = base_query.count()
        if total == 0:
            return [], 0

        rows = (
            base_query.order_by(nullslast(desc(EndUser.created_at)), desc(EndUser.id))
            .offset((page - 1) * pagesize)
            .limit(pagesize)
            .all()
        )

        items = []
        for end_user_orm, expire_time in rows:
            items.append({
                "end_user": end_user_orm,
                "memory_count": int(
                    memory_counts_normalized.get(str(end_user_orm.id), 0) or 0
                ),
                "expire_time": expire_time,
            })
        return items, total

    def update_memory_count(self, end_user_id: uuid.UUID, node_count: int) -> bool:
        """更新终端用户的记忆节点计数（仅活跃用户）"""
        try:
            updated = (
                self.db.query(EndUser)
                .filter(EndUser.id == end_user_id, EndUser.is_active == True)
                .update({"memory_count": node_count}, synchronize_session=False)
            )
            self.db.commit()
            return updated > 0
        except Exception as e:
            self.db.rollback()
            db_logger.error(f"更新记忆计数失败: end_user_id={end_user_id}, error={str(e)}")
            raise

    async def update_memory_count_async(self, end_user_id: uuid.UUID, node_count: int) -> bool:
        """更新终端用户的记忆节点计数（异步版本）"""
        try:
            result = await self.db.execute(
                update(EndUser)
                .where(EndUser.id == end_user_id, EndUser.is_active == True)
                .values(memory_count=node_count)
            )
            await self.db.commit()
            return result.rowcount > 0
        except Exception as e:
            await self.db.rollback()
            db_logger.error(f"更新记忆计数失败(异步): end_user_id={end_user_id}, error={str(e)}")
            raise

    async def finalize_memory_delete_async(self, end_user_id: uuid.UUID) -> bool:
        """Idempotently mark an existing graph-deleted user inactive and empty."""
        try:
            result = await self.db.execute(
                update(EndUser)
                .where(EndUser.id == end_user_id)
                .values(memory_count=0, is_active=False)
            )
            await self.db.commit()
            if result.rowcount:
                db_logger.info(
                    "完成终端用户记忆删除 PG 收尾: end_user_id=%s",
                    end_user_id,
                )
            return bool(result.rowcount)
        except Exception as e:
            await self.db.rollback()
            db_logger.error(
                "终端用户记忆删除 PG 收尾失败: end_user_id=%s, error=%s",
                end_user_id,
                str(e),
            )
            raise


# def get_end_users_by_app_id(db: Session, app_id: uuid.UUID) -> List[EndUser]:
#     """根据应用ID查询宿主（返回 EndUser ORM 列表）"""
#     repo = EndUserRepository(db)
#     end_users = repo.get_end_users_by_app_id(app_id)
#     return end_users

def get_end_users_by_workspace(db: Session, workspace_id: uuid.UUID) -> List[EndUser]:
    """根据工作空间ID查询终端用户（返回 EndUser ORM 列表）"""
    repo = EndUserRepository(db)
    end_users = repo.get_end_users_by_workspace(workspace_id)
    return end_users


def get_active_end_users_by_workspace(
    db: Session, workspace_id: uuid.UUID, active_since: datetime
) -> List[EndUser]:
    """根据工作空间ID查询最近活跃的终端用户（write_time > active_since）。"""
    repo = EndUserRepository(db)
    end_users = repo.get_active_end_users_by_workspace(workspace_id, active_since)
    return end_users


def get_recently_active_end_user_ids_page(
    db: Session,
    workspace_id: uuid.UUID,
    active_since: datetime,
    after_id: uuid.UUID | None = None,
    limit: int = 500,
) -> List[uuid.UUID]:
    """按主键游标分页查询有记忆且最近活跃的终端用户 ID（只为扫描派发取 ID）。"""
    repo = EndUserRepository(db)
    return repo.get_recently_active_end_user_ids_page(
        workspace_id, active_since, after_id=after_id, limit=limit
    )


def get_recently_active_reflection_candidates_page(
    db: Session,
    workspace_id: uuid.UUID,
    active_since: datetime,
    after_id: uuid.UUID | None = None,
    limit: int = 500,
) -> List[ReflectionScanCandidate]:
    """按主键游标分页查询反思扫描候选（ID + reflection_time）。"""
    repo = EndUserRepository(db)
    return repo.get_recently_active_reflection_candidates_page(
        workspace_id, active_since, after_id=after_id, limit=limit
    )


def count_inactive_end_users_by_workspace(
    db: Session, workspace_id: uuid.UUID, active_since: datetime
) -> int:
    """统计工作空间下因不活跃（write_time 为空或早于 active_since）被跳过的用户数。"""
    repo = EndUserRepository(db)
    return repo.count_inactive_end_users_by_workspace(workspace_id, active_since)


def get_end_users_count_by_workspace(db: Session, workspace_id: uuid.UUID) -> int:
    repo = EndUserRepository(db)
    end_users_count = repo.get_end_users_count_by_workspace(workspace_id)
    return end_users_count


def get_end_user_by_id(db: Session, end_user_id: uuid.UUID) -> Optional[EndUser]:
    """根据 end_user_id 查询对应宿主"""
    repo = EndUserRepository(db)
    end_user = repo.get_end_user_by_id(end_user_id)
    return end_user


async def get_end_user_by_id_async(db: AsyncSession, end_user_id: uuid.UUID) -> Optional[EndUser]:
    repo = EndUserRepository(db)
    end_user = await repo.get_end_user_by_id_async(end_user_id)
    return end_user


@redis_cache(ttl=600, prefix='tenant', skip_args=["db"], return_type=uuid.UUID)
def get_tenant_id_by_end_user_id(db: Session, end_user_id: uuid.UUID) -> Optional[uuid.UUID]:
    stmt = (
        select(Workspace.tenant_id)
        .join(EndUser, EndUser.workspace_id == Workspace.id)
        .filter(EndUser.id == end_user_id, EndUser.is_active == True)
    )
    result = db.execute(stmt)
    return result.scalar()


@redis_cache(ttl=600, prefix='tenant', skip_args=["db"], return_type=uuid.UUID)
async def get_tenant_id_by_end_user_id_async(db: AsyncSession, end_user_id: uuid.UUID) -> Optional[uuid.UUID]:
    stmt = (
        select(Workspace.tenant_id)
        .join(EndUser, EndUser.workspace_id == Workspace.id)
        .filter(EndUser.id == end_user_id, EndUser.is_active == True)
    )
    result = await db.execute(stmt)
    return result.scalar()


# 新增的缓存操作函数（保持与类方法一致的接口）
def get_by_id(db: Session, end_user_id: uuid.UUID) -> Optional[EndUser]:
    """根据ID获取终端用户（用于缓存操作）"""
    repo = EndUserRepository(db)
    return repo.get_by_id(end_user_id)


def update_memory_insight(
        db: Session,
        end_user_id: uuid.UUID,
        memory_insight: str,
        behavior_pattern: str,
        key_findings: str,
        growth_trajectory: str
) -> bool:
    """更新记忆洞察缓存（四个维度）"""
    repo = EndUserRepository(db)
    return repo.update_memory_insight(end_user_id, memory_insight, behavior_pattern, key_findings, growth_trajectory)


def update_user_summary(
        db: Session,
        end_user_id: uuid.UUID,
        user_summary: str,
        personality: str,
        core_values: str,
        one_sentence: str
) -> bool:
    """更新用户摘要缓存（四个部分）"""
    repo = EndUserRepository(db)
    return repo.update_user_summary(end_user_id, user_summary, personality, core_values, one_sentence)


def get_all_by_workspace(db: Session, workspace_id: uuid.UUID) -> List[EndUser]:
    """获取工作空间的所有终端用户"""
    repo = EndUserRepository(db)
    return repo.get_all_by_workspace(workspace_id)


def get_all_active_workspaces(db: Session) -> List[uuid.UUID]:
    """获取所有活动工作空间的ID"""
    repo = EndUserRepository(db)
    return repo.get_all_active_workspaces()


def update_memory_config_id(db: Session, end_user_id: uuid.UUID, memory_config_id: uuid.UUID) -> bool:
    """更新终端用户的 memory_config_id（懒更新）。
    
    Args:
        db: 数据库会话
        end_user_id: 终端用户ID
        memory_config_id: 记忆配置ID
        
    Returns:
        bool: 更新成功返回True，否则返回False
    """
    repo = EndUserRepository(db)
    return repo.update_memory_config_id(end_user_id, memory_config_id)
