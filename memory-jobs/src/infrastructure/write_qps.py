"""The tenant write QPS the API's scheduler applied (write-path parity).

The API's scheduler resolved ``pre_user_memory_write_qps_limit`` from the
tenant's plan (``quota_manager``) and applied it to the graph write
(``app.core.memory.agent.write_message``) only; fast and RAG units ran
unthrottled. The fallback write sweep now publishes the graph write
(``memory_jobs.write.graph``) through the dispatch admission, so it must carry
the same limit.

Resolution mirrors the API's ``quota_manager``:

* the enterprise service owns subscriptions and resource packs; a tenant with
  an active subscription and a usable plan snapshot gets that snapshot, and
  anything else (no subscription, or an empty/missing snapshot) uses the
  community free plan, exactly like ``_get_quota_breakdown``;
* resource-pack grants are added on top of the base;
* a failed lookup degrades to ``0`` (unlimited), which is what the API's own
  resolver did when its quota read raised. The service being absent from the
  deployment is different: it means no subscriptions exist, so the free plan
  applies.
"""

from __future__ import annotations

import logging
import math
from typing import Any
from uuid import UUID

import httpx

from src.application.ports.flush import WriteQps
from src.config import JobsSettings
from src.infrastructure.memory_enterprise import MemoryEnterpriseManager

logger = logging.getLogger(__name__)

#: The tenant quota key the API's scheduler reads for the write QPS.
WRITE_QPS_LIMIT_KEY = "pre_user_memory_write_qps_limit"


def _as_number(value: Any) -> float | None:
    """Read a quota value as a finite number; JSON may carry it as a string."""

    if isinstance(value, bool):
        return None
    number: float | None = None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    # ``nan``/``inf`` would survive into the admission Lua script and silently
    # disable or break the gate; treat them as "no value".
    return number if number is not None and math.isfinite(number) else None


def _merge_overlay(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Add every numeric resource-pack grant onto the base quota (API rule)."""

    merged = dict(base)
    for key, value in overlay.items():
        grant = _as_number(value)
        if grant is None:
            # A malformed grant is a contract drift, not "no grant": log it so
            # an unexpectedly low QPS is diagnosable.
            logger.warning(
                "write qps: ignoring non-numeric resource-pack grant key=%s value=%r",
                key,
                value,
            )
            continue
        current = _as_number(merged.get(key))
        # API ``_merge_quota_overlay`` treats a missing value as zero; a value
        # of an unexpected type is the same thing here, never a TypeError.
        merged[key] = (current if current is not None else 0.0) + grant
    return merged


class WriteQpsResolver(WriteQps):
    """Resolve one tenant's write QPS; ``0`` means unlimited."""

    def __init__(
        self, *, settings: JobsSettings, enterprise: MemoryEnterpriseManager
    ) -> None:
        self._settings = settings
        self._enterprise = enterprise
        if int(settings.quota_pre_user_memory_write_qps_limit) == 0:
            # ``0`` means unlimited in the admission gate, exactly like the
            # API's scheduler. An operator who configures 0 expecting "no
            # writes" would get the opposite; surface the interpretation once
            # per process instead of silently opening the gate.
            logger.warning(
                "write qps: the free-plan limit is 0, which the admission "
                "treats as unlimited (the API's scheduler does the same); "
                "set QUOTA_PRE_USER_MEMORY_WRITE_QPS_LIMIT above 0 to throttle "
                "tenants without a subscription"
            )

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
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            # Transport and payload failures fall back to the API's resolver
            # behaviour (unlimited); programming errors keep their traceback.
            logger.warning(
                "write qps: memory-enterprise quota unavailable; admitting unthrottled "
                "tenant=%s",
                tenant_id,
                exc_info=True,
            )
            return 0.0

        plan_quota = data.get("plan_quota")
        # The endpoint's contract is a JSON boolean. Anything else (a string
        # ``"false"``, a numeric flag) is treated as "no active subscription",
        # which falls back to the free plan rather than trusting a plan
        # snapshot the service did not assert.
        if (
            data.get("has_subscription") is True
            and isinstance(plan_quota, dict)
            and plan_quota
        ):
            base: dict[str, Any] = dict(plan_quota)
        else:
            # API parity: no subscription, or an active one without a usable
            # snapshot, falls back to the community free plan.
            base = {WRITE_QPS_LIMIT_KEY: self.free_plan_qps}
        overlay = data.get("resource_pack_quota")
        merged = _merge_overlay(
            base, overlay if isinstance(overlay, dict) else {}
        )
        value = _as_number(merged.get(WRITE_QPS_LIMIT_KEY))
        return max(0.0, value) if value is not None else 0.0


__all__ = ["WRITE_QPS_LIMIT_KEY", "WriteQpsResolver"]