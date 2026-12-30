"""API Key Service"""
import math
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.aioRedis import aio_redis
from app.core.api_key_utils import generate_api_key
from app.core.app_access import ensure_app_access
from app.core.error_codes import BizCode
from app.core.exceptions import (
    BusinessException,
)
from app.core.logging_config import get_business_logger
from app.core.utils.datetime_utils import as_utc_aware, utcnow_naive
from app.invalidation_notify import api_key_hash, notify_api_key_created_sync, notify_api_key_sync
from app.models.api_key_model import ApiKey, ApiKeyType
from app.models.app_model import App
from app.repositories.api_key_repository import ApiKeyRepository, ApiKeyLogRepository
from app.schemas import api_key_schema
from app.schemas.response_schema import PageData, PageMeta

logger = get_business_logger()

# Fields the gateway snapshot is built from (identity build_api_key_snapshot).
# Updates touching only name/description/quota_limit cannot change auth behavior.
_SNAPSHOT_FIELDS = frozenset(
    {"scopes", "rate_limit", "daily_request_limit", "is_active", "expires_at"})


class ApiKeyService:
    """API Key 业务逻辑服务"""

    @staticmethod
    def create_api_key(
            db: Session,
            *,
            workspace_id: uuid.UUID,
            user_id: uuid.UUID,
            data: api_key_schema.ApiKeyCreate
    ) -> ApiKey:
        """
        创建 API Key
        Returns:
            ApiKey: API Key 对象
        """
        try:
            existing = db.scalar(
                select(ApiKey).where(
                    ApiKey.workspace_id == workspace_id,
                    ApiKey.resource_id == data.resource_id,
                    ApiKey.name == data.name,
                    ApiKey.is_active
                )
            )
            if existing:
                raise BusinessException(f"API Key 名称 {data.name} 已存在", BizCode.API_KEY_DUPLICATE_NAME)

            # 若 rate_limit 超过租户套餐的 api_ops_rate_limit，直接报错
            from app.models.workspace_model import Workspace
            from app.core.quota_manager import get_api_ops_rate_limit

            workspace = db.query(Workspace).filter(Workspace.id == workspace_id).first()
            if workspace:
                tenant_api_ops_limit = get_api_ops_rate_limit(db, workspace.tenant_id)
                if tenant_api_ops_limit and data.rate_limit > tenant_api_ops_limit:
                    raise BusinessException(
                        f"API Key QPS 不能超过套餐上限 {tenant_api_ops_limit}",
                        BizCode.BAD_REQUEST
                    )

            if data.type == ApiKeyType.SERVICE.value:
                if "app" in data.scopes:
                    raise BusinessException("SERVICE 类型 API Key 的权限范围不能包含 app", BizCode.BAD_REQUEST)
                if not data.resource_id:
                    raise BusinessException("SERVICE 类型 API Key 必须指定 resource_id（指向 workspace）", BizCode.BAD_REQUEST)
            else:
                if "app" not in data.scopes:
                    raise BusinessException(f"{data.type} 类型 API Key 的权限范围必须包含 app", BizCode.BAD_REQUEST)
                if not data.resource_id:
                    raise BusinessException(f"{data.type} 类型 API Key 必须指定 resource_id（指向应用）", BizCode.BAD_REQUEST)

                from app.models.app_model import AppType

                type_app_type_map = {
                    ApiKeyType.AGENT.value: AppType.AGENT.value,
                    ApiKeyType.CLUSTER.value: AppType.MULTI_AGENT.value,
                    ApiKeyType.WORKFLOW.value: AppType.WORKFLOW.value,
                    ApiKeyType.PURE_WORKFLOW.value: AppType.PURE_WORKFLOW.value,
                }
                expected_app_type = type_app_type_map.get(data.type)

                app = db.get(App, data.resource_id)
                if not app:
                    raise BusinessException("关联的应用不存在", BizCode.BAD_REQUEST)
                ensure_app_access(
                    db,
                    SimpleNamespace(
                        tenant_id=workspace.tenant_id if workspace else None,
                        current_workspace_id=workspace_id,
                    ),
                    app.id,
                    write=False,
                )
                if expected_app_type and app.type != expected_app_type:
                    raise BusinessException(
                        f"API Key 类型 {data.type} 与应用类型 {app.type} 不匹配，期望应用类型为 {expected_app_type}",
                        BizCode.BAD_REQUEST
                    )
                if not app.current_release_id:
                    raise BusinessException("该应用未发布", BizCode.APP_NOT_PUBLISHED)

            # 生成 API Key
            api_key = generate_api_key(data.type)

            # 创建数据
            api_key_data = {
                "id": uuid.uuid4(),
                "name": data.name,
                "description": data.description,
                "api_key": api_key,
                "type": data.type,
                "scopes": data.scopes,
                "workspace_id": workspace_id,
                "resource_id": data.resource_id,
                "rate_limit": data.rate_limit,
                "daily_request_limit": data.daily_request_limit,
                "quota_limit": data.quota_limit,
                "expires_at": data.expires_at,
                "created_by": user_id,
            }

            api_key_obj = ApiKeyRepository.create(db, api_key_data)
            db.commit()

            logger.info("API Key 创建成功", extra={
                "api_key_id": str(api_key_obj.id),
                "workspace_id": str(workspace_id),
                "api_key_name": data.name,
                "type": data.type
            })

            # 决策 #11 修订：创建带明文通知（identity 删旧 + 直连 DB 组装快照写回，
            # 新 key 首次访问即可用；仅 hash 的吊销消息会漏建快照）
            notify_api_key_created_sync(api_key)

            return api_key_obj

        except Exception as e:
            db.rollback()
            logger.error(f"API Key 创建失败: {e}", extra={
                "workspace_id": str(workspace_id),
                "api_key_name": getattr(data, 'name', 'unknown'),
                "error": str(e)
            })
            raise

    @staticmethod
    def get_api_key(
            db: Session,
            api_key_id: uuid.UUID,
            workspace_id: uuid.UUID
    ) -> ApiKey:
        """获取 API Key"""
        api_key = ApiKeyRepository.get_by_id(db, api_key_id)
        if not api_key:
            raise BusinessException(f"API Key {api_key_id} 不存在", BizCode.API_KEY_NOT_FOUND)

        if api_key.workspace_id != workspace_id:
            raise BusinessException("无权访问此 API Key", BizCode.FORBIDDEN)

        return api_key

    @staticmethod
    async def get_api_key_async(
            db: AsyncSession,
            api_key_id: uuid.UUID,
            workspace_id: uuid.UUID
    ) -> ApiKey:
        """Async version of get_api_key."""
        api_key = await ApiKeyRepository.get_by_id_async(db, api_key_id)
        if not api_key:
            raise BusinessException(f"API Key {api_key_id} 不存在", BizCode.API_KEY_NOT_FOUND)

        if api_key.workspace_id != workspace_id:
            raise BusinessException("无权访问此 API Key", BizCode.FORBIDDEN)

        return api_key

    @staticmethod
    def list_api_keys(
            db: Session,
            workspace_id: uuid.UUID,
            query: api_key_schema.ApiKeyQuery
    ) -> PageData:
        """列出 API Keys"""
        items, total = ApiKeyRepository.list_by_workspace(db, workspace_id, query)
        pages = math.ceil(total / query.pagesize) if total > 0 else 0

        return PageData(
            page=PageMeta(
                page=query.page,
                pagesize=query.pagesize,
                total=total,
                hasnext=query.page < pages
            ),
            items=[api_key_schema.ApiKey.model_validate(item) for item in items]
        )

    @staticmethod
    def update_api_key(
            db: Session,
            api_key_id: uuid.UUID,
            workspace_id: uuid.UUID,
            data: api_key_schema.ApiKeyUpdate
    ) -> ApiKey:
        """更新 API Key配置"""
        api_key = ApiKeyService.get_api_key(db, api_key_id, workspace_id)

        # 检查名称重复
        if data.name and data.name != api_key.name:
            existing = db.scalar(
                select(ApiKey).where(
                    ApiKey.workspace_id == workspace_id,
                    ApiKey.resource_id == api_key.resource_id,
                    ApiKey.name == data.name,
                    ApiKey.is_active,
                    ApiKey.id != api_key_id
                )
            )
            if existing:
                raise BusinessException(f"API Key 名称 {data.name} 已存在", BizCode.API_KEY_DUPLICATE_NAME)

        # 若 rate_limit 超过租户套餐的 api_ops_rate_limit，直接报错
        if data.rate_limit is not None:
            from app.models.workspace_model import Workspace
            from app.core.quota_manager import get_api_ops_rate_limit

            workspace = db.query(Workspace).filter(Workspace.id == workspace_id).first()
            if workspace:
                tenant_api_ops_limit = get_api_ops_rate_limit(db, workspace.tenant_id)
                if tenant_api_ops_limit and data.rate_limit > tenant_api_ops_limit:
                    raise BusinessException(
                        f"API Key QPS 不能超过套餐上限 {tenant_api_ops_limit}",
                        BizCode.BAD_REQUEST
                    )

        update_data = data.model_dump(exclude_unset=True)
        plain = api_key.api_key  # 明文不随更新变化；commit/refresh 前捕获
        ApiKeyRepository.update(db, api_key_id, update_data)
        db.commit()
        db.refresh(api_key)

        logger.info("API Key 更新成功", extra={"api_key_id": str(api_key_id)})
        # 快照字段变更必须重建：带明文通知 → identity 删旧 + 直连 DB 组装写回。
        # 停用/过期时 build 返回 None → 保持删除（网关 401）；重新启用走同一路径重建。
        if _SNAPSHOT_FIELDS & update_data.keys():
            notify_api_key_created_sync(plain)
        return api_key

    @staticmethod
    def delete_api_key(
            db: Session,
            api_key_id: uuid.UUID,
            workspace_id: uuid.UUID
    ) -> bool:
        """删除 API Key"""
        api_key = ApiKeyService.get_api_key(db, api_key_id, workspace_id)
        old_plain = api_key.api_key  # commit 前捕获明文（expire_on_commit 会触发 reload）

        ApiKeyRepository.delete(db, api_key_id)
        db.commit()

        logger.info("API Key 删除成功", extra={"api_key_id": str(api_key_id)})
        # 决策 #11 修订：API key 吊销发通知（hash 与 auth_sdk 一致），identity 删除 api_key:{hash} 快照
        notify_api_key_sync(api_key_hash(old_plain))
        return True

    @staticmethod
    def regenerate_api_key(
            db: Session,
            api_key_id: uuid.UUID,
            workspace_id: uuid.UUID
    ) -> ApiKey:
        """重新生成 API Key"""
        api_key = ApiKeyService.get_api_key(db, api_key_id, workspace_id)

        # 检查 API Key 是否激活
        if not api_key.is_active:
            raise BusinessException("无法重新生成已停用的 API Key", BizCode.API_KEY_INACTIVE)

        # 生成新的 API Key
        new_api_key = generate_api_key(api_key.type)

        # 决策 #11 修订：API key 吊销发通知（hash 与 auth_sdk 一致），identity 删除 api_key:{hash} 快照
        notify_api_key_sync(api_key_hash(api_key.api_key))

        # 更新
        ApiKeyRepository.update(db, api_key_id, {
            "api_key": new_api_key
        })
        db.commit()
        db.refresh(api_key)

        # 决策 #11 修订：重建同样带明文通知（旧 key 吊销消息仅 hash → 只删旧快照，
        # 新 key 的快照须由带明文消息重建，否则首次访问 401）
        notify_api_key_created_sync(new_api_key)

        logger.info("API Key 重新生成成功", extra={"api_key_id": str(api_key_id)})
        return api_key

    @staticmethod
    def get_stats(
            db: Session,
            api_key_id: uuid.UUID,
            workspace_id: uuid.UUID
    ) -> api_key_schema.ApiKeyStats:
        """获取使用统计"""
        api_key = ApiKeyService.get_api_key(db, api_key_id, workspace_id)

        stats_data = ApiKeyRepository.get_stats(db, api_key_id)
        return api_key_schema.ApiKeyStats(**stats_data)

    @staticmethod
    def get_logs(
            db: Session,
            api_key_id: uuid.UUID,
            workspace_id: uuid.UUID,
            filters: dict,
            page: int,
            pagesize: int
    ) -> PageData:
        """获取 API Key 使用日志"""
        # 验证 API Key 权限
        api_key = ApiKeyService.get_api_key(db, api_key_id, workspace_id)

        items, total = ApiKeyLogRepository.list_by_api_key(
            db, api_key_id, filters, page, pagesize
        )

        # 计算分页信息
        pages = math.ceil(total / pagesize) if total > 0 else 0

        return PageData(
            page=PageMeta(
                page=page,
                pagesize=pagesize,
                total=total,
                hasnext=page < pages
            ),
            items=[api_key_schema.ApiKeyLog.model_validate(item) for item in items]
        )


# 日调用量必须“读-判断-递增”原子完成：达到上限时不再 INCR，
# 否则被拒请求也会消耗日配额，计数会逐渐偏离实际放行数。
_DAILY_LIMIT_SCRIPT = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local limit = tonumber(ARGV[1])
if current >= limit then
    return {current, 0}
end
local updated = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], ARGV[2], 'NX')
return {updated, 1}
"""


class RateLimiterService:
    def __init__(self):
        self.redis = aio_redis

    @staticmethod
    def _queue_qps_increment(pipe, api_key_id: uuid.UUID) -> None:
        """把一次 QPS 计数排入调用方的 pipeline（INCR + 1 秒窗口）。

        这里只负责计数，不做放行判断：调用方 ``execute()`` 后拿到当前值，
        再与最终有效限额比较。排进已有 pipeline 是为了让套餐限额缓存的
        GET 与 QPS 计数共用一次 Redis 往返。
        """
        key = f"rate_limit:qps:{api_key_id}"
        pipe.incr(key)
        pipe.expire(key, 1, nx=True)  # 1 秒过期

    async def check_daily_requests(
            self,
            api_key_id: uuid.UUID,
            limit: int
    ) -> Tuple[bool, dict]:
        """检查日调用量限制。

        通过 Lua 脚本原子地“读-判断-递增”：达到上限时不再 INCR，
        被拒请求不会消耗日配额，并发下也不会出现多次超限。
        """
        now = utcnow_naive()
        today = now.strftime("%Y%m%d")
        key = f"rate_limit:daily:{api_key_id}:{today}"

        tomorrow_0 = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        expire_seconds = int((tomorrow_0 - now).total_seconds())
        reset_time = int(as_utc_aware(tomorrow_0).timestamp())

        result = await self.redis.eval(
            _DAILY_LIMIT_SCRIPT,
            1,
            key,
            limit,
            expire_seconds,
        )
        current = int(result[0])
        incremented = int(result[1]) == 1

        if not incremented:
            return False, {
                "limit": limit,
                "remaining": 0,
                "reset": reset_time,
            }

        return True, {
            "limit": limit,
            "remaining": max(0, limit - current),
            "reset": reset_time,
        }

    async def check_all_limits(
            self,
            api_key: ApiKey,
            db: Optional[Session | AsyncSession] = None,
    ) -> Tuple[bool, str, dict]:
        """
        检查所有限制，按以下顺序：
        1. API Key QPS：取 api_key.rate_limit 与套餐 api_ops_rate_limit 的最小值作为限额
        2. API Key 日调用量

        ``db`` 支持 ``Session`` 和 ``AsyncSession``，自动按类型选择同步/异步查询。

        rate_limit_disabled=True 的 Key 跳过全部限流检查（如预置的 MemorySkills 空间 Key）。
        """
        # 配额查询可能因 premium 表不存在而 rollback 当前 AsyncSession，导致传入的
        # ORM 实例属性全部过期。必须在任何 await/数据库操作前快照后续所需标量，
        # 避免 rollback 后访问 api_key.* 触发 MissingGreenlet。
        rate_limit_disabled = api_key.rate_limit_disabled
        api_key_id = api_key.id
        workspace_id = api_key.workspace_id
        api_key_rate_limit = api_key.rate_limit
        daily_request_limit = api_key.daily_request_limit

        if rate_limit_disabled:
            return True, "", {}

        # 1. 第一段 pipeline：套餐限额缓存 + QPS 计数。
        #    旧实现是 1 次 GET + 1 次 QPS pipeline；现在合并为 1 次往返。
        tenant_cache_key = f"tenant_api_ops_limit:{workspace_id}"

        async with self.redis.pipeline() as pipe:
            if db is not None:
                pipe.get(tenant_cache_key)
            self._queue_qps_increment(pipe, api_key_id)
            results = await pipe.execute()

        index = 0
        tenant_limit = None
        tenant_cache_miss = False
        if db is not None:
            cached = results[index]
            index += 1
            if cached is None:
                tenant_cache_miss = True
            else:
                try:
                    tenant_limit = int(cached) if cached != "0" else None
                except (ValueError, TypeError):
                    tenant_limit = None
                    tenant_cache_miss = True

        qps_current = int(results[index])

        if db is not None and tenant_cache_miss:
            try:
                tenant_limit = await self._resolve_tenant_rate_limit(db, workspace_id)
                await self.redis.set(
                    tenant_cache_key,
                    str(tenant_limit) if tenant_limit else "0",
                    ex=60,
                )
            except Exception as e:
                logger.warning(f"获取套餐限额失败，使用 api_key 自身限额: {e}")

        # 2. 取套餐限额与 api_key 自身限额的最小值
        effective_limit = api_key_rate_limit
        if tenant_limit:
            effective_limit = min(api_key_rate_limit, tenant_limit)

        # 3. 用最终有效限额做 QPS 检查；被拒时直接返回，不累计日调用量。
        qps_ok = qps_current <= effective_limit
        qps_info = {
            "limit": effective_limit,
            "current": qps_current,
            "remaining": max(0, effective_limit - qps_current),
            "reset": int(time.time()) + 1,
        }
        if not qps_ok:
            # 判断是套餐限额触发还是 api_key 自身限额触发
            if tenant_limit and effective_limit == tenant_limit and api_key_rate_limit > tenant_limit:
                error_msg = "Tenant limit exceeded"
            else:
                error_msg = "QPS limit exceeded"
            return False, error_msg, {
                "X-RateLimit-Limit-QPS": str(qps_info["limit"]),
                "X-RateLimit-Remaining-QPS": str(qps_info["remaining"]),
                "X-RateLimit-Reset": str(qps_info["reset"])
            }

        # 4. 仅 QPS 放行后才检查并尝试累计日调用量。
        #    Lua 脚本原子完成“读-判断-递增”：达到上限时不再 INCR，
        #    被拒请求不会消耗日配额。
        now = utcnow_naive()
        today = now.strftime("%Y%m%d")
        tomorrow_0 = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        daily_expire_seconds = int((tomorrow_0 - now).total_seconds())
        daily_reset_time = int(as_utc_aware(tomorrow_0).timestamp())
        daily_key = f"rate_limit:daily:{api_key_id}:{today}"

        daily_result = await self.redis.eval(
            _DAILY_LIMIT_SCRIPT,
            1,
            daily_key,
            daily_request_limit,
            daily_expire_seconds,
        )
        daily_current = int(daily_result[0])
        daily_ok = int(daily_result[1]) == 1
        daily_info = {
            "limit": daily_request_limit,
            "remaining": max(0, daily_request_limit - daily_current),
            "reset": daily_reset_time,
        }
        if not daily_ok:
            return False, "Daily request limit exceeded", {
                "X-RateLimit-Limit-Day": str(daily_info["limit"]),
                "X-RateLimit-Remaining-Day": str(daily_info["remaining"]),
                "X-RateLimit-Reset": str(daily_info["reset"])
            }

        return True, "", {
            "X-RateLimit-Limit-QPS": str(qps_info["limit"]),
            "X-RateLimit-Remaining-QPS": str(qps_info["remaining"]),
            "X-RateLimit-Limit-Day": str(daily_info["limit"]),
            "X-RateLimit-Remaining-Day": str(daily_info["remaining"]),
            "X-RateLimit-Reset": str(daily_info["reset"]),
        }

    @staticmethod
    async def _resolve_tenant_rate_limit(
        db: Session | AsyncSession,
        workspace_id: uuid.UUID,
    ) -> int | None:
        """Load and return the tenant's API-ops QPS limit (cache miss path)."""

        from app.core.quota_manager import (
            get_api_ops_rate_limit,
            get_api_ops_rate_limit_async,
        )
        from app.models.workspace_model import Workspace

        stmt = select(Workspace).where(Workspace.id == workspace_id)
        if isinstance(db, AsyncSession):
            result = await db.execute(stmt)
        else:
            result = db.execute(stmt)
        workspace = result.scalars().first()
        if not workspace:
            return None
        if isinstance(db, AsyncSession):
            return await get_api_ops_rate_limit_async(db, workspace.tenant_id)
        return get_api_ops_rate_limit(db, workspace.tenant_id)


class ApiKeyAuthService:
    @staticmethod
    def validate_api_key(
            db: Session,
            api_key: str
    ) -> Optional[ApiKey]:
        """
        验证API Key 有效性

        检查：
        1. API Key 是否存在
        2. is_active 是否为true
        3. expires_at 是否未过期
        4. quota 是否未超限
        """
        api_key_obj = ApiKeyRepository.get_by_api_key(db, api_key)

        if not api_key_obj:
            return None

        if not api_key_obj.is_active:
            return None

        if api_key_obj.expires_at and utcnow_naive() > api_key_obj.expires_at:
            return None

        if api_key_obj.quota_limit and api_key_obj.quota_used >= api_key_obj.quota_limit:
            return None

        from app.core.alert_metric_bridge import report_api_key_expiry

        report_api_key_expiry(api_key_obj)
        return api_key_obj

    @staticmethod
    async def validate_api_key_async(
            db: AsyncSession,
            api_key: str
    ) -> Optional[ApiKey]:
        """Async version of validate_api_key."""
        api_key_obj = await ApiKeyRepository.get_by_api_key_async(db, api_key)

        if not api_key_obj:
            return None

        if not api_key_obj.is_active:
            return None

        if api_key_obj.expires_at and utcnow_naive() > api_key_obj.expires_at:
            return None

        if api_key_obj.quota_limit and api_key_obj.quota_used >= api_key_obj.quota_limit:
            return None

        from app.core.alert_metric_bridge import report_api_key_expiry_async

        await report_api_key_expiry_async(api_key_obj)
        return api_key_obj

    @staticmethod
    def check_app_published(db: Session, api_key_obj: ApiKey) -> None:
        """
        检查应用是否已发布，未发布则抛出异常
        SERVICE 类型的 api_key 不绑定应用（resource_id 指向 workspace），跳过校验
        """
        if not api_key_obj.resource_id:
            return
        if api_key_obj.type == ApiKeyType.SERVICE.value:
            return
        app = db.get(App, api_key_obj.resource_id)
        if not app or not app.current_release_id:
            raise BusinessException("应用未发布，不可用", BizCode.APP_NOT_PUBLISHED)

    @staticmethod
    async def check_app_published_async(db: AsyncSession, api_key_obj: ApiKey) -> None:
        """Async version of check_app_published."""
        if not api_key_obj.resource_id:
            return
        if api_key_obj.type == ApiKeyType.SERVICE.value:
            return
        app = await db.get(App, api_key_obj.resource_id)
        if not app or not app.current_release_id:
            raise BusinessException("应用未发布，不可用", BizCode.APP_NOT_PUBLISHED)

    @staticmethod
    def check_scope(api_key: ApiKey, required_scope: str) -> bool:
        """检查权限范围"""
        return required_scope in api_key.scopes

    @staticmethod
    def check_resource(
            api_key: ApiKey,
            resource_id: uuid.UUID
    ) -> bool:
        """检查资源绑定"""
        return api_key.resource_id == resource_id
