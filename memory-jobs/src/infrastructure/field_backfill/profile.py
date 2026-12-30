"""Update the API-owned profile through its existing metadata columns."""

# 画像写回：组织旧新画像列选择、读取基线、合并目标字段和记录写回痕迹，通过仓储读写数据库。

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import Row
from task_bridge.metadata_migration import metadata_write_column

from src.application.ports.field_backfill import BackfillTask, Baseline
from src.domain.profile.field_backfill import field_fact, merge_field, profile_marker
from src.infrastructure.field_backfill.backfill_state import BackfillState
from src.infrastructure.field_backfill.profile_markers import ProfileMarkers

if TYPE_CHECKING:
    from src.infrastructure.persistence.postgres.field_backfill_profile_repository import (
        BackfillRepository,
    )


def _profile(row: Row) -> tuple[str, dict, dict]:
    column = metadata_write_column(row.meta_data, row.meta_data_new)
    value = getattr(row, column)
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise TypeError("Invalid stored profile")
    domains = value.get("domain_specific_info")
    if domains is None:
        domains = {}
    if not isinstance(domains, dict):
        raise TypeError("Invalid stored profile domains")
    return column, value, domains


def read_backfill_baseline(
    repository: BackfillRepository, task: BackfillTask, user: UUID
) -> dict[str, list[str]]:
    row = repository.get_profile(task.tenant_id, task.workspace_id, user)
    if row is None:
        return {}
    _, _, domains = _profile(row)
    # A name may have belonged to another scene before a rename. Only
    # migrated UUID keys prove ownership, even if the name is unique today.
    key = str(task.scene_type_id)
    values = domains.get(key)
    if not isinstance(values, list):
        return {}
    return {key: [value for value in values if field_fact(value, task.field_key)]}


def apply_backfill(
    repository: BackfillRepository,
    task: BackfillTask,
    user: UUID,
    operation: str,
    facts: list[str],
    baseline: Baseline,
    *,
    state: BackfillState,
) -> None:
    if facts:
        repository.ensure_profile(task.tenant_id, task.workspace_id, user)
    row = repository.get_profile(task.tenant_id, task.workspace_id, user, for_update=True)
    if row is None:
        return
    column, document, _ = _profile(row)
    markers = ProfileMarkers(state, task.tenant_id, task.workspace_id)
    marker = markers.get(user)
    merged = merge_field(
        document,
        key=str(task.scene_type_id),
        field_key=task.field_key,
        operation=operation,
        facts=facts,
        baseline=baseline,
        marker=marker,
        updated_at=row.updated_at,
        memory_cutoff=task.memory_cutoff,
    )
    if merged == document:
        return
    updated = repository.update_locked_profile(user, column, merged)
    markers.save(user, lambda: profile_marker(marker, document, row.updated_at, merged, updated))
