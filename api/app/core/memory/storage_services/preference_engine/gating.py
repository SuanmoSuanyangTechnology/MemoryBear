# -*- coding: utf-8 -*-
"""偏好写入两级门控。

第一级：记忆配置开关 `preference_engine_enabled`。
第二级：应用当前生效本体的 `ontology.preference_domain`。

Agent / Workflow 通过会话查找应用绑定的本体。无绑定或绑定悬空时，使用系统默认本体的偏好域。
绑定本体的偏好域为空时跳过写入。缺少本体支持或探测失败时，Agent / Workflow 跳过本次偏好写入。
Service API / MCP 使用 coding。
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any, Optional, Tuple

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.memory.enums import MemoryMessageSource
from app.db import get_db_context

logger = logging.getLogger(__name__)

API_MCP_PREFERENCE_DOMAIN = "coding"
_APP_SCOPED_SOURCES = {MemoryMessageSource.AGENT, MemoryMessageSource.WORKFLOW}

_ONTOLOGY_SUPPORT_STATE: Optional[tuple[bool, float]] = None
_ONTOLOGY_SUPPORT_NEGATIVE_TTL_SECONDS = 60.0


def _ontology_support_status() -> Optional[bool]:
    """本体表探测：True=有表；False=探测成功但无表；None=探测失败/未知。

    仅看 DEPLOYMENT_MODE 默认值会把未显式配置环境变量的私有化部署误判为
    社区版，从而静默跳过本体反查；这里用表存在性探测兜底。
    状态用单个元组赋值，避免多线程读到不一致的 support/checked_at 组合。
    正结果永久缓存；负结果缓存 60s；探测失败返回 None 且不缓存。
    """
    global _ONTOLOGY_SUPPORT_STATE
    state = _ONTOLOGY_SUPPORT_STATE
    now = time.monotonic()
    if state is not None:
        supported, checked_at = state
        if supported:
            return True
        if now - checked_at < _ONTOLOGY_SUPPORT_NEGATIVE_TTL_SECONDS:
            return False
    if settings.DEPLOYMENT_MODE != "community":
        _ONTOLOGY_SUPPORT_STATE = (True, now)
        return True
    try:
        with get_db_context() as db:
            supported = bool(
                db.execute(
                    text(
                        """
                        SELECT to_regclass('public.ontology') IS NOT NULL
                           AND to_regclass('public.app_ontology_binding') IS NOT NULL
                           AND EXISTS (
                               SELECT 1 FROM information_schema.columns
                               WHERE table_name = 'conversations'
                                 AND column_name = 'app_id'
                           )
                        """
                    )
                ).scalar()
            )
    except SQLAlchemyError:
        # 探测失败不缓存，下一次请求重试；由调用方按“未知”跳过偏好任务
        logger.warning("[PreferenceGate] ontology table probe failed", exc_info=True)
        return None
    _ONTOLOGY_SUPPORT_STATE = (supported, now)
    return supported


def _log(
    memory_config: Any,
    conversation_id: str,
    source: str,
    domain: Optional[str],
    result: str,
    reason: str,
) -> None:
    logger.info(
        "[PreferenceGate] workspace_id=%s conversation_id=%s source=%s "
        "domain=%s result=%s reason=%s",
        getattr(memory_config, "workspace_id", None),
        conversation_id,
        source,
        domain,
        result,
        reason,
    )


_APP_PREFERENCE_DOMAIN = text(
    """
    SELECT CASE
               WHEN o.ontology_id IS NULL
                   THEN (SELECT d.preference_domain FROM ontology d
                         WHERE d.tenant_id IS NULL AND d.is_system_default IS TRUE
                         ORDER BY d.created_at ASC LIMIT 1)
               ELSE o.preference_domain
           END AS preference_domain,
           o.ontology_id IS NULL AS is_default_fallback
    FROM apps a
    LEFT JOIN app_ontology_binding b ON b.app_id = a.id AND b.is_deleted IS FALSE
    LEFT JOIN ontology o ON o.ontology_id = b.ontology_id
    WHERE a.id = COALESCE(
        CAST(:app_id AS uuid),
        (SELECT app_id FROM conversations WHERE id = CAST(:conversation_id AS uuid))
    )
      AND a.workspace_id = :workspace_id
      AND a.is_active IS TRUE
    """
)


def _lookup_app_preference_domain(
    *,
    workspace_id: uuid.UUID,
    app_id: uuid.UUID | None = None,
    conversation_id: uuid.UUID | None = None,
) -> Tuple[Optional[str], bool, Optional[bool]]:
    try:
        with get_db_context() as db:
            row = db.execute(
                _APP_PREFERENCE_DOMAIN,
                {
                    "workspace_id": workspace_id,
                    "app_id": app_id,
                    "conversation_id": conversation_id,
                },
            ).first()
    except SQLAlchemyError:
        logger.exception(
            "[PreferenceGate] app domain query failed app_id=%s conversation_id=%s",
            app_id,
            conversation_id,
        )
        return None, False, None
    if row is None:
        return None, False, False
    return row[0], row[1], True


def resolve_effective_preference_domain(
    *,
    memory_config: Any,
    conversation_id: str,
    source: str,
) -> Optional[str]:
    """返回本次写入应使用的偏好域；None 表示本次不跑偏好任务。"""
    if not getattr(memory_config, "preference_engine_enabled", False):
        _log(memory_config, conversation_id, source, None, "skipped", "engine_disabled")
        return None

    if not getattr(memory_config, "workspace_id", None):
        _log(memory_config, conversation_id, source, None, "skipped", "workspace_missing")
        return None

    if source in {MemoryMessageSource.SERVICE_API, MemoryMessageSource.MCP}:
        _log(
            memory_config, conversation_id, source,
            API_MCP_PREFERENCE_DOMAIN, "enabled", "source_default",
        )
        return API_MCP_PREFERENCE_DOMAIN

    if source not in _APP_SCOPED_SOURCES:
        _log(memory_config, conversation_id, source, None, "skipped", "unknown_source")
        return None

    ontology_support = _ontology_support_status()
    if ontology_support is None:
        # 探测失败时按“未知”处理：跳过偏好任务，避免用错误的本体写入
        _log(
            memory_config, conversation_id, source,
            None, "skipped", "ontology_probe_failed",
        )
        return None
    if ontology_support is False:
        _log(
            memory_config, conversation_id, source,
            None, "skipped", "ontology_unavailable",
        )
        return None

    if not conversation_id:
        _log(
            memory_config, conversation_id, source,
            None, "skipped", "conversation_missing",
        )
        return None

    try:
        conversation_uuid = uuid.UUID(conversation_id)
    except ValueError:
        _log(memory_config, conversation_id, source, None, "skipped", "invalid_conversation")
        return None
    domain, is_default_fallback, found = _lookup_app_preference_domain(
        workspace_id=memory_config.workspace_id, conversation_id=conversation_uuid
    )
    if found is None:
        _log(
            memory_config, conversation_id, source,
            None, "skipped", "conversation_lookup_error",
        )
        return None
    if not found:
        _log(
            memory_config, conversation_id, source,
            None, "skipped", "conversation_missing",
        )
        return None
    if domain is None:
        reason = (
            "default_ontology_missing"
            if is_default_fallback
            else "custom_ontology_not_configured"
        )
        _log(
            memory_config, conversation_id, source,
            None, "skipped", reason,
        )
        return None

    _log(
        memory_config,
        conversation_id,
        source,
        domain,
        "enabled",
        "default_ontology_fallback" if is_default_fallback else "bound_ontology",
    )
    return domain
