"""Permanent-memory slot allocation for the normal graph write.

Ported from the API's ``assign_permanent_memory_slots`` /
``allocate_permanent_slots`` and ``get_end_user_memory_limit``. A candidate is
kept only while the user is under 10% of their memory quota; on any failure the
pipeline degrades every candidate to normal memory.
"""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Callable, Sequence
from numbers import Number
from typing import Any

import httpx
import sqlalchemy as sa
from sqlalchemy.orm import Session

from src.config import JobsSettings
from src.infrastructure.memory_enterprise import MemoryEnterpriseManager
from src.models import EndUser, Workspace

logger = logging.getLogger(__name__)

PERMANENT_MEMORY_RATIO = 0.10


class PermanentMemoryError(Exception):
    pass


class PermanentMemoryNotFound(PermanentMemoryError):
    pass


class PermanentMemoryUnavailable(PermanentMemoryError):
    pass


def calculate_permanent_memory_limit(total_memory_limit: int) -> int:
    return int(total_memory_limit * PERMANENT_MEMORY_RATIO)


def allocate_permanent_slots(
    statement_nodes: Sequence[Any],
    *,
    used: int,
    limit: int,
) -> int:
    remaining = max(limit - used, 0)
    assigned = 0
    for node in statement_nodes:
        if not bool(getattr(node, "is_permanent", False)):
            continue
        if remaining > 0:
            node.is_permanent = True
            remaining -= 1
            assigned += 1
        else:
            node.is_permanent = False
    return assigned


class PermanentMemoryAllocator:
    def __init__(
        self,
        *,
        session_factory: Callable[[], Session],
        counter: Any,
        settings: JobsSettings,
        enterprise: MemoryEnterpriseManager,
    ) -> None:
        self._session_factory = session_factory
        self._counter = counter
        self._settings = settings
        self._enterprise = enterprise

    def count_used(self, end_user_id: str) -> int:
        return int(self._counter.count(end_user_id))

    def total_memory_limit(self, end_user_id: str) -> int:
        """The end user's total memory-node quota (shared with forget gating)."""

        return self._total_memory_limit_sync(end_user_id)

    def assign(
        self, end_user_id: str, statement_nodes: Sequence[Any], *, used: int
    ) -> int:
        total_memory_limit = self._total_memory_limit_sync(end_user_id)
        limit = calculate_permanent_memory_limit(total_memory_limit)
        return allocate_permanent_slots(statement_nodes, used=used, limit=limit)

    def _total_memory_limit_sync(self, end_user_id: str) -> int:
        try:
            parsed_id = uuid.UUID(end_user_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise PermanentMemoryNotFound("end user not found") from exc
        with self._session_factory() as session:
            tenant_id = session.execute(
                sa.select(Workspace.tenant_id)
                .join(EndUser, EndUser.workspace_id == Workspace.id)
                .where(EndUser.id == parsed_id, EndUser.is_active.is_(True))
            ).scalar()
            if tenant_id is None:
                raise PermanentMemoryNotFound("end user not found")
            limit = self._get_end_user_memory_limit(tenant_id)
        if (
            isinstance(limit, bool)
            or not isinstance(limit, Number)
            or limit <= 0
        ):
            raise PermanentMemoryUnavailable("end-user memory quota unavailable")
        normalized = int(limit)
        if normalized <= 0:
            raise PermanentMemoryUnavailable("end-user memory quota unavailable")
        return normalized

    def _get_end_user_memory_limit(self, tenant_id: Any) -> Any:
        free_limit = self._settings.quota_end_user_memory_limit
        if not self._enterprise.enabled:
            return free_limit
        try:
            data = self._enterprise.memory_limits(tenant_id)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            raise PermanentMemoryUnavailable(
                "memory-enterprise quota unavailable"
            ) from None
        plan_quota = data.get("plan_quota")
        if (
            data.get("has_subscription") is True
            and isinstance(plan_quota, dict)
            and plan_quota
        ):
            base = dict(plan_quota)
        else:
            base = {"end_user_memory_limit": free_limit}
        value = _as_number(base.get("end_user_memory_limit"))
        overlay = data.get("resource_pack_quota")
        if isinstance(overlay, dict):
            grant = _as_number(overlay.get("end_user_memory_limit"))
            if grant is not None:
                value = (value if value is not None else 0.0) + grant
        return value


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


__all__ = [
    "PermanentMemoryAllocator",
    "PermanentMemoryError",
    "PermanentMemoryNotFound",
    "PermanentMemoryUnavailable",
    "allocate_permanent_slots",
    "calculate_permanent_memory_limit",
]