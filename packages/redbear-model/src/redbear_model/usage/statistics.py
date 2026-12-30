"""旧事件按创建时间计次，平台请求只按整次调用的结束时间计次。"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Select, case, func, select


def channel_load_query(row: Any, tenant_id: UUID, since: datetime) -> Select:
    """渠道负载包含最终失败，不包含重试明细和未完成请求。"""
    return (
        select(row.channel_id, func.count())
        .where(
            row.tenant_id == tenant_id,
            row.channel_id.is_not(None),
            (row.invocation_id.is_(None) & (row.created_at >= since))
            # 平台语音单独结算，不参与推理渠道的负载选路。
            | (
                row.call_status.is_not(None)
                & (row.call_completed_at >= since)
                & (row.capability != "tts")
            ),
        )
        .group_by(row.channel_id)
    )


def app_token_metrics(row: Any) -> tuple[ColumnElement[datetime], ColumnElement[int]]:
    """失败的平台调用不计 Token，缺量仅在展示时按项补零。"""
    completed = case(
        (row.invocation_id.is_(None), row.created_at),
        (row.call_status.in_(("ok", "fallback_succeeded")), row.call_completed_at),
    )
    tokens = func.sum(
        func.coalesce(row.input_tokens, 0) + func.coalesce(row.output_tokens, 0)
    )
    return completed, tokens
