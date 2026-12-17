"""Resolve the same free-plan and enterprise quota layers as the API."""

import json
import logging
from math import isfinite
from uuid import UUID

from redis.exceptions import RedisError

from src.application.ports.automatic_forgetting import AutomaticForgettingQuota
from src.infrastructure.memory_enterprise import MemoryEnterpriseManager
from src.infrastructure.redis import RedisManager

logger = logging.getLogger(__name__)
_LIMIT = "end_user_memory_limit"
# API redis_cache embeds tenant_id separately and skips db: xxh64(b"{}").
_API_CACHE_KEY = "cache:quota:{tenant_id}:get_end_user_memory_limit:2e1472b57af294d1"
_CACHE_TTL_SECONDS = 300


class TenantAutomaticForgettingQuota(AutomaticForgettingQuota):
    def __init__(
        self, enterprise: MemoryEnterpriseManager, free_limit: float, redis: RedisManager
    ) -> None:
        self._enterprise = enterprise
        self._free_limit = free_limit
        self._redis = redis

    def memory_limit(self, tenant_id: UUID) -> float | None:
        key = _API_CACHE_KEY.format(tenant_id=tenant_id)
        try:
            cached = self._redis.client().get(key)
            if cached is not None:
                value = json.loads(cached)
                if type(value) in (int, float) and isfinite(value):
                    return value
        except (RedisError, ValueError, OverflowError):
            logger.warning(
                "Cannot read cached forgetting quota tenant=%s", tenant_id, exc_info=True
            )

        limit = self._load_limit(tenant_id)
        if limit is not None:
            try:
                self._redis.client().set(key, json.dumps(limit), ex=_CACHE_TTL_SECONDS)
            except RedisError:
                logger.warning("Cannot cache forgetting quota tenant=%s", tenant_id, exc_info=True)
        return limit

    def _load_limit(self, tenant_id: UUID) -> float | None:
        if not self._enterprise.enabled:
            return self._free_limit
        limits = self._enterprise.memory_limits(tenant_id, require_code=True)
        subscribed = limits.get("has_subscription")
        plan = limits.get("plan_quota")
        if subscribed is False:
            if plan != {}:
                raise ValueError("Unexpected plan quota for a tenant without a subscription")
            base = self._free_limit
        elif subscribed is True:
            base = plan.get(_LIMIT) if isinstance(plan, dict) else None
            if type(base) not in (int, float) or not isfinite(base):
                raise ValueError("Missing or invalid plan quota for automatic forgetting")
        else:
            raise ValueError("Missing or invalid subscription status for automatic forgetting")

        # An empty resource pack grants zero. Missing data cannot confirm the total.
        overlay = limits.get("resource_pack_quota")
        extra = overlay.get(_LIMIT, 0) if isinstance(overlay, dict) else None
        if type(extra) not in (int, float) or not isfinite(extra):
            raise ValueError("Missing or invalid resource pack quota for automatic forgetting")
        value = float(base) + float(extra)
        if not isfinite(value):
            raise ValueError("Invalid automatic forgetting quota")
        return value
