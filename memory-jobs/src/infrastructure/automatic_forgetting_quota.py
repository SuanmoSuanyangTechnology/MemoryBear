"""Resolve the same free-plan and enterprise quota layers as the API."""

from math import isfinite
from uuid import UUID

from src.application.ports.automatic_forgetting import AutomaticForgettingQuota
from src.infrastructure.memory_enterprise import MemoryEnterpriseManager

_LIMIT = "end_user_memory_limit"


class TenantAutomaticForgettingQuota(AutomaticForgettingQuota):
    def __init__(self, enterprise: MemoryEnterpriseManager, free_limit: float) -> None:
        self._enterprise = enterprise
        self._free_limit = free_limit

    def memory_limit(self, tenant_id: UUID) -> float:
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
