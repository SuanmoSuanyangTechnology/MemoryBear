"""The tenant write QPS the API's scheduler applied (write-path parity).

The API's scheduler resolved ``pre_user_memory_write_qps_limit`` from the
tenant's plan (``quota_manager``) and applied it to
``app.core.memory.agent.write_message`` only; fast and RAG units ran
unthrottled. The fallback write sweep now publishes that same task through the
dispatch admission, so it must carry the same limit.

Resolution mirrors the API:

* the enterprise service owns subscriptions and resource packs; a tenant with
  an active subscription gets its plan snapshot, otherwise the community free
  plan applies;
* resource-pack grants are added on top of the base;
* no tenant, no memory-enterprise in the deployment, or a failed lookup all
  degrade to the API's fallback: ``0`` (unlimited) for a failed lookup, and the
  free-plan value when the service is simply not part of the deployment.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from src.config import JobsSettings
from src.infrastructure.memory_enterprise import MemoryEnterpriseManager

logger = logging.getLogger(__name__)

#: The tenant quota key the API's scheduler reads for the write QPS.
WRITE_QPS_LIMIT_KEY = "pre_user_memory_write_qps_limit"


def _merge_overlay(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Add every numeric resource-pack grant onto the base quota (API rule)."""

    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        merged[key] = (merged.get(key) or 0) + value
    return merged


class WriteQpsResolver:
    """Resolve one tenant's write QPS; ``0`` means unlimited."""

    def __init__(
        self, *, settings: JobsSettings, enterprise: MemoryEnterpriseManager
    ) -> None:
        self._settings = settings
        self._enterprise = enterprise

    @property
    def free_plan_qps(self) -> float:
        return float(self._settings.quota_pre_user_memory_write_qps_limit)

    def write_qps(self, tenant_id: str | None) -> float:
        if not tenant_id:
            return 0.0
        if not self._enterprise.enabled:
            # No enterprise service means no subscriptions exist either; the
            # community free plan is authoritative, exactly like the API.
            return self.free_plan_qps
        try:
            tenant = UUID(str(tenant_id))
        except (TypeError, ValueError):
            logger.warning("write qps: invalid tenant_id=%r", tenant_id)
            return 0.0
        try:
            data = self._enterprise.memory_limits(tenant)
        except Exception:  # noqa: BLE001 - the API's resolver fell back to 0
            logger.warning(
                "write qps: memory-enterprise quota unavailable; admitting unthrottled "
                "tenant=%s",
                tenant_id,
                exc_info=True,
            )
            return 0.0

        base: dict[str, Any] = (
            dict(data.get("plan_quota") or {})
            if data.get("has_subscription")
            else {WRITE_QPS_LIMIT_KEY: self.free_plan_qps}
        )
        overlay = data.get("resource_pack_quota")
        merged = _merge_overlay(
            base, overlay if isinstance(overlay, dict) else {}
        )
        value: Any = merged.get(WRITE_QPS_LIMIT_KEY)
        try:
            return max(0.0, float(value)) if value is not None else 0.0
        except (TypeError, ValueError):
            return 0.0


__all__ = ["WRITE_QPS_LIMIT_KEY", "WriteQpsResolver"]