"""Typed views of the existing field backfill Redis records."""

# Worker 读取 Enterprise 已登记的 Redis 轮次及用户领取记录，
# 保持跨服务记录格式和状态语义一致。

# 状态记录：定义回填轮次与用户领取项的数据结构，负责从 Redis 记录转换为类型化对象。

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from uuid import UUID, uuid4

type Record = dict[str, Any]
type Operation = Literal["add", "update", "remove"]
type UserPage = dict[str, dict[str, str]]


@dataclass(frozen=True, slots=True, kw_only=True)
class BackfillTask:
    """Configuration and current scan position, without mutable per-user lease data."""

    tenant_id: UUID
    workspace_id: UUID
    scene_type_id: UUID
    scene_name: str
    field_key: str
    field_label: str
    operation: Operation
    target_version: str | None
    target_rule: Record | None
    app_ids: tuple[str, ...]
    submitted_at: datetime
    memory_cutoff: datetime
    task_id: str = field(default_factory=lambda: uuid4().hex)
    status: str = "preparing"
    cursor: str = ""
    scan_done: bool = False
    users: frozenset[str] = frozenset()


    @classmethod
    def from_record(cls, record: Record) -> BackfillTask:
        operation = record.get("operation")
        if operation is None:
            # A queued page can only identify the operation if all its items agree.
            (operation,) = {item["operation"] for item in record["page"].values()}
        return cls(
            task_id=record["task_id"],
            tenant_id=UUID(record["tenant_id"]),
            workspace_id=UUID(record["workspace_id"]),
            scene_type_id=UUID(record["scene_type_id"]),
            scene_name=record.get("scene_name", ""),
            field_key=record["field_key"],
            field_label=record.get("field_label", ""),
            operation=operation,
            target_version=record.get("target_version"),
            target_rule=json.loads(record["target_rule_json"]),
            app_ids=tuple(record.get("app_ids", ())),
            submitted_at=datetime.fromisoformat(record["submitted_at"]),
            memory_cutoff=datetime.fromisoformat(record["memory_cutoff"]),
            status=record["status"],
            cursor=record["cursor"],
            scan_done=record["scan_done"],
            users=frozenset(record["page"]),
        )


@dataclass(frozen=True, slots=True)
class BackfillClaim:
    end_user_id: UUID
    operation: Operation
    attempts: int
    facts: list[str] | None
    baseline: dict[str, list[str]] | None

    @classmethod
    def from_json(cls, user: str, payload: str) -> BackfillClaim:
        item = json.loads(payload)
        return cls(
            end_user_id=UUID(user),
            operation=item["operation"],
            attempts=item["attempts"],
            facts=json.loads(item["facts_json"]) if "facts_json" in item else None,
            baseline=json.loads(item.get("baseline_json", "null")),
        )
