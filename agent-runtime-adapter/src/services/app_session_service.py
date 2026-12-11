"""App-bound and builder-bound runtime sessions.

An app chat call resolves one binding row per
``(tenant, workspace, app, release|draft, conversation)`` and reuses the same
engine session across turns. The first turn pulls the runtime bundle from the
application service and creates the control-plane session with the application
system prompt, the resource-bridge MCP server and the skill snapshot.

Builder sessions are workbench conversations whose token carries the
``builder`` claim; the resource bridge then exposes the management tool group
used to create, configure, test and submit applications for review.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

import httpx
from sqlalchemy.exc import IntegrityError

from ..config import AgentRuntimeSettings
from ..db import DatabaseManager
from ..errors import BizCode, BusinessException
from ..models.runtime_session import RuntimeSession
from ..repositories.runtime_session_repository import RuntimeSessionRepository
from .app_service_client import AppServiceClient
from .event_mapper import now_ms
from .facade_service import ModelServiceClient
from .model_catalog import ensure_model_visible
from .session_runtime import SessionRuntimeConfig
from .session_service import Principal, SessionService, to_dto

logger = logging.getLogger(__name__)

BRIDGE_SERVER_NAME = "memorybear"

_DRAFT_RELEASE_KEY = "draft"

BUILDER_SYSTEM_PROMPT = """你是 MemoryBear 的应用创建助手（dsh builder）。
你的目标是通过对话帮助用户创建、配置、测试并把一个 MemoryBear
dsh_agent 应用提交到人工审核。

必须遵守的工作流程：
1. 先与用户澄清需求：应用解决什么问题、需要哪些工具、技能、知识库、
   记忆，使用哪个模型。
2. 调用 mb_builder_get_app 查看草稿状态；没有草稿时调用
   mb_builder_create_app 创建（应用类型固定为 dsh_agent）。
3. 用 mb_builder_update_config 逐项写入配置：system_prompt、tool_ids、
   skill_ids、kb_ids、memory_enabled、model_config_id。只写用户确认过的内容。
4. 用 mb_builder_test_run 做试运行，根据输出调整提示词与资源配置；
   可以多轮试运行。
5. 配置稳定后调用 mb_builder_evaluate 打分。得分未达标时继续修改后重新评估。
6. 评估通过后调用 mb_builder_submit_review 提交人工审核，并明确告知用户
   需要到控制台完成审核与发布。
7. 你不能自行审批或发布应用；不要虚构工具、技能、知识库或应用 ID。

回复使用简体中文，保持简洁，关键决策点等待用户确认。"""


class AppSessionService:
    def __init__(
        self,
        settings: AgentRuntimeSettings,
        database: DatabaseManager,
        apps: AppServiceClient,
        models: ModelServiceClient,
        sessions: SessionService,
    ) -> None:
        self._settings = settings
        self._database = database
        self._apps = apps
        self._models = models
        self._sessions = sessions

    # ------------------------------------------------------------- app chat

    async def open_app_chat(
        self,
        principal: Principal,
        app_id: str,
        *,
        message: str,
        conversation_id: str,
        release_id: str | None,
        draft: bool,
        end_user_id: str | None,
        title: str,
        attachments: list[dict[str, str]],
    ) -> tuple[RuntimeSession, httpx.Response]:
        release_key = _DRAFT_RELEASE_KEY if draft else (release_id or "")
        row = await self._ensure_binding(
            principal,
            app_id=app_id,
            release_key=release_key,
            external_key=conversation_id,
            end_user_id=end_user_id,
            title=title,
            target_type="app",
        )
        return await self._sessions.open_chat(
            principal, row.id, prompt=message, attachments=attachments
        )

    # --------------------------------------------------------- builder chat

    async def create_builder_session(
        self,
        principal: Principal,
        *,
        model_config_id: str,
        title: str,
    ) -> dict[str, Any]:
        await ensure_model_visible(self._models, principal, model_config_id)
        now = now_ms()
        row = RuntimeSession(
            id=str(uuid.uuid4()),
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            user_id=principal.user_id,
            title=title,
            target_type="builder",
            app_id=None,
            app_release_id="",
            external_key=str(uuid.uuid4()),
            end_user_id=None,
            model_config_id=model_config_id,
            runtime_session_status="idle",
            require_approval_tools="[]",
            created_at=now,
            updated_at=now,
        )
        async with self._database.async_session() as db:
            await RuntimeSessionRepository(db).add(row)
        logger.info(
            "builder session created id=%s model_config_id=%s %s",
            row.id,
            model_config_id,
            principal.log_context(),
        )
        return to_dto(row)

    # -------------------------------------------------- runtime provider API

    async def build(self, row: RuntimeSession) -> SessionRuntimeConfig:
        if row.target_type == "builder":
            return SessionRuntimeConfig(
                system_prompt=BUILDER_SYSTEM_PROMPT,
                model_config_id=row.model_config_id,
            )
        if not row.app_id:
            raise BusinessException(
                "session is not bound to an application",
                BizCode.RUNTIME_APP_CONFIG_INVALID,
            )
        principal = _principal_of(row)
        draft = row.app_release_id == _DRAFT_RELEASE_KEY
        bundle = await self._apps.get_runtime_bundle(
            principal,
            row.app_id,
            release_id=None if draft else row.app_release_id,
            draft=draft,
        )
        model_config_id = bundle.get("modelConfigId")
        if not isinstance(model_config_id, str) or not model_config_id:
            raise BusinessException(
                "application bundle has no model configured",
                BizCode.RUNTIME_APP_CONFIG_INVALID,
            )
        skills = bundle.get("skills")
        approval = bundle.get("requireApprovalTools")
        return SessionRuntimeConfig(
            system_prompt=str(bundle.get("systemPrompt") or ""),
            model_config_id=model_config_id,
            require_approval_tools=approval if isinstance(approval, list) else None,
            skills=skills if isinstance(skills, list) else [],
        )

    def mcp_servers(
        self, row: RuntimeSession, token: str
    ) -> list[dict[str, Any]]:
        return [
            {
                "name": BRIDGE_SERVER_NAME,
                "transport": "streamable-http",
                "url": self._settings.agent_runtime_mcp_bridge_base_url,
                "headers": {"Authorization": f"Bearer {token}"},
                "enabled": True,
            }
        ]

    # -------------------------------------------------------------- internal

    async def _ensure_binding(
        self,
        principal: Principal,
        *,
        app_id: str,
        release_key: str,
        external_key: str,
        end_user_id: str | None,
        title: str,
        target_type: str,
    ) -> RuntimeSession:
        async with self._database.async_session() as db:
            repository = RuntimeSessionRepository(db)
            row = await repository.get_app_binding(
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                app_id=app_id,
                app_release_id=release_key,
                external_key=external_key,
            )
            if row is not None:
                if row.user_id != principal.user_id or (
                    end_user_id and row.end_user_id != end_user_id
                ):
                    row.user_id = principal.user_id
                    if end_user_id:
                        row.end_user_id = end_user_id
                    row.updated_at = now_ms()
                    await repository.commit()
                return row
            now = now_ms()
            row = RuntimeSession(
                id=str(uuid.uuid4()),
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                user_id=principal.user_id,
                title=title,
                target_type=target_type,
                app_id=app_id,
                app_release_id=release_key,
                external_key=external_key,
                end_user_id=end_user_id,
                model_config_id="",
                runtime_session_status="idle",
                require_approval_tools="[]",
                created_at=now,
                updated_at=now,
            )
            try:
                await repository.add(row)
            except IntegrityError:
                # Concurrent first turn for the same binding key.
                await repository.commit()
                existing = await repository.get_app_binding(
                    tenant_id=principal.tenant_id,
                    workspace_id=principal.workspace_id,
                    app_id=app_id,
                    app_release_id=release_key,
                    external_key=external_key,
                )
                if existing is None:
                    raise
                return existing
        logger.info(
            "app binding created id=%s app_id=%s release=%s external_key=%s",
            row.id,
            app_id,
            release_key or "-",
            external_key,
        )
        return row


def _principal_of(row: RuntimeSession) -> Principal:
    return Principal(
        user_id=row.user_id,
        tenant_id=row.tenant_id,
        workspace_id=row.workspace_id,
    )


__all__ = [
    "BRIDGE_SERVER_NAME",
    "BUILDER_SYSTEM_PROMPT",
    "AppSessionService",
]
