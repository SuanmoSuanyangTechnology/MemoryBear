"""dsh_agent runtime plane and builder plane services.

Runtime plane (async): composes the runtime bundle the agent runtime adapter
mounts on the dsh control plane, and proxies the adapter's resource bridge
calls back onto MemoryBear tools / knowledge bases / memory. Every resource
call is checked against the release-or-draft snapshot the session is pinned to
(``X-App-Release-Key``), so a released session never reaches draft-only edits.

Builder plane (sync): the in-product creation assistant's management endpoints.
Drafts created here carry ``features.dsh_review_gate``; the gate only lets a
release through after a passing evaluation and a human approval over the exact
same draft configuration.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from typing import TYPE_CHECKING, Any

from error_core.messages import user_message
from observability_core.trace import get_trace_id
from redbear_model.contracts import ModelType
from redbear_model.runtime.remote import InvokeRequest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ..errors import BizCode, BusinessException
from ..i18n import get_current_locale
from ..integrations.agent_runtime import get_agent_runtime_client
from ..integrations.knowledge.context_factory import build_app_knowledge_context
from ..integrations.knowledge.contracts import KnowledgeRetrievalSource
from ..integrations.knowledge.runtime import get_knowledge_retriever
from ..integrations.model.contracts import ModelCallContext
from ..integrations.model.runtime import get_model_invoke_client
from ..memory.enums import SearchStrategy
from ..memory.memory_service import MemoryService
from ..models import (
    AgentConfig,
    App,
    AppDshReview,
    AppRelease,
    Skill,
    SkillFile,
    SkillPackage,
)
from ..models.app_model import AppType
from ..repositories.agent_config_reference_repository import (
    available_knowledge_ids,
    available_skill_ids,
)
from ..schemas import app_schema
from ..schemas.chunk_schema import RetrieveType
from ..schemas.knowledge_retrieval_schema import KnowledgeRetrievalRequest
from ..utils.app_config_utils import model_parameters_to_dict
from ..utils.datetime_utils import to_timestamp_ms, utcnow_naive
from .dsh_review_gate import (
    assert_dsh_approvable,
    draft_config_snapshot,
    get_agent_config,
)
from .memory_config_service import MemoryConfigService
from .tool_service import ToolService

if TYPE_CHECKING:
    from ..api.dependencies import Principal

logger = logging.getLogger(__name__)

DRAFT_RELEASE_KEY = "draft"
EVALUATION_PASS_SCORE = 80
_TEST_RUN_NAMESPACE = uuid.NAMESPACE_URL

_RUBRIC_MAX = {
    "system_prompt": 30,
    "model": 25,
    "tools": 10,
    "knowledge_memory": 10,
    "skills": 10,
    "test_run": 15,
}

_JUDGE_PROMPT = """你是 MemoryBear dsh_agent 应用的质量评审专家。
请根据以下应用配置给出 0-100 的整数质量分，并给出不超过 200 字的改进建议。
只关注配置的完整度与可运行性：系统提示词是否清晰可执行、模型是否明确、
工具/技能/知识库/记忆的绑定是否合理、是否做过试运行。

返回严格的 JSON：{"score": <整数>, "comments": "<建议>"}
"""


def _biz_error(code: BizCode, detail: str | None = None) -> BusinessException:
    message = user_message(code.value, get_current_locale()) or code.name
    return BusinessException(message, code, {"detail": detail} if detail else None)


def _forbidden(detail: str) -> BusinessException:
    return _biz_error(BizCode.RUNTIME_RESOURCE_FORBIDDEN, detail)


def _config_invalid(detail: str) -> BusinessException:
    return _biz_error(BizCode.RUNTIME_APP_CONFIG_INVALID, detail)


def _parse_uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _config_from_agent(agent_cfg: AgentConfig) -> dict[str, Any]:
    return {
        "system_prompt": agent_cfg.system_prompt,
        "model_parameters": model_parameters_to_dict(agent_cfg.model_parameters),
        "knowledge_retrieval": agent_cfg.knowledge_retrieval,
        "memory": agent_cfg.memory,
        "variables": agent_cfg.variables or [],
        "tools": agent_cfg.tools if isinstance(agent_cfg.tools, list) else [],
        "skills": agent_cfg.skills if isinstance(agent_cfg.skills, dict) else {},
        "features": agent_cfg.features if isinstance(agent_cfg.features, dict) else {},
    }


def _enabled_tool_ids(config: dict[str, Any]) -> list[str]:
    return sorted(
        {
            str(item.get("tool_id"))
            for item in (config.get("tools") or [])
            if isinstance(item, dict) and item.get("enabled") and item.get("tool_id")
        }
    )


def _skill_ids(config: dict[str, Any]) -> list[str]:
    skills = config.get("skills")
    ids = skills.get("skill_ids") if isinstance(skills, dict) else None
    return [str(item) for item in (ids or []) if item]


def _memory_enabled(config: dict[str, Any]) -> bool:
    memory = config.get("memory")
    return bool(memory.get("enabled")) if isinstance(memory, dict) else False


def _knowledge_bases(config: dict[str, Any]) -> list[dict[str, Any]]:
    retrieval = config.get("knowledge_retrieval")
    if not isinstance(retrieval, dict):
        return []
    return [
        entry
        for entry in (retrieval.get("knowledge_bases") or [])
        if isinstance(entry, dict) and entry.get("kb_id")
    ]


def _draft_config_dto(config: dict[str, Any]) -> dict[str, Any]:
    return {
        "system_prompt": config.get("system_prompt") or "",
        "model_config_id": (
            str(config.get("model_config_id"))
            if config.get("model_config_id")
            else ""
        ),
        "tool_ids": _enabled_tool_ids(config),
        "skill_ids": _skill_ids(config),
        "kb_ids": sorted(str(kb["kb_id"]) for kb in _knowledge_bases(config)),
        "memory_enabled": _memory_enabled(config),
    }


def _review_dto(row: AppDshReview | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": str(row.id),
        "kind": row.kind,
        "status": row.status,
        "score": row.score,
        "notes": row.notes or "",
        "created_at": to_timestamp_ms(row.created_at),
    }


class DshAgentRuntimeService:
    """Async runtime plane: bundle composition and resource proxying."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    # ---------------------------------------------------------------- bundle

    async def build_runtime_bundle(
        self,
        principal: Principal,
        app_id: str,
        *,
        release_id: str | None,
        draft: bool,
    ) -> dict[str, Any]:
        app = await self._load_app(principal, app_id)
        release_key = DRAFT_RELEASE_KEY if draft else release_id
        config, model_config_id, release, is_draft = await self._resolve_config(
            app, release_key
        )
        skills = await self._build_skills(principal, _skill_ids(config))
        tools = [
            {"id": tool_id}
            for tool_id in _enabled_tool_ids(config)
        ]
        features = config.get("features") if isinstance(config.get("features"), dict) else {}
        approval = features.get("require_approval_tools")
        return {
            "appId": str(app.id),
            "releaseId": str(release.id) if release is not None else "",
            "version": release.version if release is not None else 0,
            "systemPrompt": str(config.get("system_prompt") or ""),
            "modelConfigId": str(model_config_id) if model_config_id else "",
            "tools": tools,
            "knowledgeBases": [
                {
                    "kbId": str(kb["kb_id"]),
                    "topK": kb.get("top_k"),
                    "similarityThreshold": kb.get("similarity_threshold"),
                    "retrieveType": kb.get("retrieve_type"),
                }
                for kb in _knowledge_bases(config)
            ],
            "memory": {"enabled": _memory_enabled(config)},
            "skills": skills,
            "requireApprovalTools": approval if isinstance(approval, list) else None,
            "reviewGate": bool(features.get("dsh_review_gate")),
            "draft": is_draft,
        }

    # ------------------------------------------------------------- resources

    async def execute_tool(
        self,
        principal: Principal,
        app_id: str,
        *,
        release_key: str | None,
        tool_id: str,
        parameters: dict[str, Any],
        conversation_id: str | None,
    ) -> dict[str, Any]:
        app, config = await self._resolve_for_resource(principal, app_id, release_key)
        if tool_id not in _enabled_tool_ids(config):
            raise _forbidden(f"tool {tool_id} is not enabled on this application")
        result = await ToolService(self._db).execute_tool(
            tool_id,
            parameters,
            tenant_id=principal.tenant_id,
            user_id=principal.actor_id,
            workspace_id=principal.workspace_id or app.workspace_id,
            conversation_id=_parse_uuid(conversation_id),
        )
        return result.model_dump()

    async def search_knowledge(
        self,
        principal: Principal,
        app_id: str,
        *,
        release_key: str | None,
        query: str,
        top_k: int | None,
    ) -> dict[str, Any]:
        app, config = await self._resolve_for_resource(principal, app_id, release_key)
        kb_entries = _knowledge_bases(config)
        if not kb_entries:
            raise _forbidden("the application has no knowledge base bound")
        chunks = await self._retrieve_chunks(app, config, kb_entries, query, top_k)
        return {"chunks": chunks}

    async def recall_memory(
        self,
        principal: Principal,
        app_id: str,
        *,
        release_key: str | None,
        query: str,
        limit: int | None,
        conversation_id: str | None,
    ) -> dict[str, Any]:
        app, config = await self._resolve_for_resource(principal, app_id, release_key)
        if not _memory_enabled(config):
            raise _forbidden("memory is disabled on this application")
        end_user_id = str(principal.actor_id)
        storage_type, user_rag_memory_id = await self._memory_context(app)
        config_id = await MemoryConfigService().get_workspace_active_config_id_async(
            app.workspace_id, end_user_id
        )
        service = await MemoryService.create(
            config_id,
            end_user_id=end_user_id,
            workspace_id=str(app.workspace_id),
            storage_type=storage_type,
            user_rag_memory_id=user_rag_memory_id,
            conversation_id=conversation_id,
            language="zh",
            draft=release_key == DRAFT_RELEASE_KEY,
            app_id=str(app.id),
        )
        result = await service.read(
            query, SearchStrategy.QUICK, limit=limit or 5
        )
        return {
            "content": result.content,
            "memories": [item.model_dump() for item in result.memories],
        }

    async def ingest_memory(
        self,
        principal: Principal,
        app_id: str,
        *,
        release_key: str | None,
        messages: list[dict[str, str]],
        conversation_id: str | None,
    ) -> dict[str, Any]:
        app, config = await self._resolve_for_resource(principal, app_id, release_key)
        if not _memory_enabled(config):
            raise _forbidden("memory is disabled on this application")
        if not conversation_id:
            raise _config_invalid("conversation_id is required for memory ingest")
        forward = [
            item
            for item in messages
            if isinstance(item, dict)
            and str(item.get("role") or "").lower() in ("user", "assistant")
            and str(item.get("content") or "").strip()
        ]
        if not forward:
            return {"ingested": 0}
        end_user_id = str(principal.actor_id)
        storage_type, user_rag_memory_id = await self._memory_context(app)
        config_id = await MemoryConfigService().get_workspace_active_config_id_async(
            app.workspace_id, end_user_id
        )
        now = utcnow_naive()
        from types import SimpleNamespace

        batch = [
            SimpleNamespace(
                id=uuid.uuid4(),
                role=str(item.get("role")),
                content=str(item.get("content") or ""),
                meta_data=None,
                created_at=now,
                should_memorize=True,
            )
            for item in forward
        ]
        await MemoryService.ingest_agent_messages(
            conversation_id=conversation_id,
            messages=batch,
            app_id=str(app.id),
            config_id=str(config_id),
            workspace_id=str(app.workspace_id),
            end_user_id=end_user_id,
            language="zh",
            storage_type=storage_type,
            user_rag_memory_id=user_rag_memory_id,
        )
        return {"ingested": len(batch)}

    # ------------------------------------------------- builder runtime verbs

    async def test_run(
        self,
        principal: Principal,
        app_id: str,
        *,
        message: str,
    ) -> dict[str, Any]:
        app = await self._load_app(principal, app_id)
        agent_cfg = await self._load_agent_config(app.id)
        if agent_cfg is None:
            raise _config_invalid("application has no draft configuration")
        conversation_id = str(
            uuid.uuid5(_TEST_RUN_NAMESPACE, f"memorybear:dsh-test-run:{app.id}")
        )
        outcome = await get_agent_runtime_client().collect_app_chat(
            str(app.id),
            actor_id=principal.actor_id,
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id or app.workspace_id,
            payload={
                "message": message,
                "conversation_id": conversation_id,
                "draft": True,
                "title": f"dsh test run: {app.name}",
                "attachments": [],
            },
        )
        status = (
            "completed" if outcome.get("turn_status") == "completed" else "failed"
        )
        result = {
            "message": message,
            "final_answer": outcome.get("final_answer") or "",
            "content": outcome.get("content") or "",
            "tool_calls": outcome.get("tool_calls") or [],
            "usage": outcome.get("usage") or {},
            "turn_status": outcome.get("turn_status") or "",
            "error": outcome.get("error") or "",
        }
        row = await self._add_review(
            app,
            principal,
            kind="test_run",
            status=status,
            result=result,
            snapshot=draft_config_snapshot(agent_cfg),
        )
        return {
            "id": str(row.id),
            "status": row.status,
            "conversation_id": conversation_id,
            "final_answer": result["final_answer"],
            "tool_call_count": len(result["tool_calls"]),
            "usage": result["usage"],
            "error": result["error"],
            "created_at": to_timestamp_ms(row.created_at),
        }

    async def evaluate(
        self,
        principal: Principal,
        app_id: str,
    ) -> dict[str, Any]:
        app = await self._load_app(principal, app_id)
        agent_cfg = await self._load_agent_config(app.id)
        if agent_cfg is None:
            raise _config_invalid("application has no draft configuration")

        config = _config_from_agent(agent_cfg)
        model_config_id = agent_cfg.default_model_config_id
        dimensions, rule_score = await self._rule_score(
            app.id, config, model_config_id, principal
        )
        llm = await self._llm_judge(principal, app, config, dimensions)
        if llm.get("status") == "ok" and isinstance(llm.get("score"), int):
            total = round(rule_score * 0.6 + llm["score"] * 0.4)
        else:
            total = rule_score
        status = "passed" if total >= EVALUATION_PASS_SCORE else "failed"
        rubric = {
            "dimensions": dimensions,
            "rule_score": rule_score,
            "llm": llm,
            "threshold": EVALUATION_PASS_SCORE,
        }
        summary = "、".join(
            f"{item['label']}{item['score']}/{item['max']}"
            for item in dimensions
        )
        row = await self._add_review(
            app,
            principal,
            kind="evaluation",
            status=status,
            score=total,
            rubric=rubric,
            result={"summary": summary},
            snapshot=draft_config_snapshot(agent_cfg),
        )
        return {
            "id": str(row.id),
            "status": status,
            "score": total,
            "threshold": EVALUATION_PASS_SCORE,
            "rubric": rubric,
            "created_at": to_timestamp_ms(row.created_at),
        }

    # ------------------------------------------------------------- internal

    async def _load_app(self, principal: Principal, app_id: str) -> App:
        app_uuid = _parse_uuid(app_id)
        if app_uuid is None:
            raise BusinessException("应用不存在", BizCode.APP_NOT_FOUND)
        app = await self._db.get(App, app_uuid)
        if app is None or not app.is_active:
            raise BusinessException("应用不存在", BizCode.APP_NOT_FOUND)
        if app.type != AppType.DSH_AGENT:
            raise _config_invalid("application is not a dsh_agent")
        if principal.workspace_id and app.workspace_id != principal.workspace_id:
            raise _forbidden("application belongs to another workspace")
        return app

    async def _load_agent_config(self, app_id: uuid.UUID) -> AgentConfig | None:
        stmt = (
            select(AgentConfig)
            .where(AgentConfig.app_id == app_id, AgentConfig.is_active.is_(True))
            .order_by(AgentConfig.updated_at.desc())
        )
        return (await self._db.scalars(stmt)).first()

    async def _resolve_config(
        self,
        app: App,
        release_key: str | None,
    ) -> tuple[dict[str, Any], uuid.UUID | None, AppRelease | None, bool]:
        key = (release_key or "").strip()
        if key == DRAFT_RELEASE_KEY or (not key and app.current_release_id is None):
            agent_cfg = await self._load_agent_config(app.id)
            if agent_cfg is None:
                raise _config_invalid("application has no draft configuration")
            return (
                _config_from_agent(agent_cfg),
                agent_cfg.default_model_config_id,
                None,
                True,
            )
        release_uuid = app.current_release_id if not key else _parse_uuid(key)
        if release_uuid is None:
            raise _config_invalid("unknown release key")
        release = await self._db.get(AppRelease, release_uuid)
        if release is None or release.app_id != app.id or not release.is_active:
            raise _forbidden("release does not belong to this application")
        config = release.config if isinstance(release.config, dict) else {}
        return config, release.default_model_config_id, release, False

    async def _resolve_for_resource(
        self,
        principal: Principal,
        app_id: str,
        release_key: str | None,
    ) -> tuple[App, dict[str, Any]]:
        app = await self._load_app(principal, app_id)
        config, _model_id, _release, _is_draft = await self._resolve_config(
            app, release_key
        )
        return app, config

    async def _build_skills(
        self, principal: Principal, skill_ids: list[str]
    ) -> list[dict[str, Any]]:
        parsed = [value for value in (_parse_uuid(item) for item in skill_ids) if value]
        if not parsed:
            return []
        skills = list(
            (
                await self._db.scalars(
                    select(Skill).where(
                        Skill.id.in_(parsed),
                        Skill.tenant_id == principal.tenant_id,
                        Skill.is_active.is_(True),
                    )
                )
            ).all()
        )
        packages: dict[uuid.UUID, SkillPackage] = {}
        package_ids = [skill.package_id for skill in skills if skill.package_id]
        if package_ids:
            rows = await self._db.scalars(
                select(SkillPackage).where(
                    SkillPackage.id.in_(package_ids),
                    SkillPackage.is_active.is_(True),
                )
            )
            packages = {row.id: row for row in rows.all()}
        files: dict[uuid.UUID, list[SkillFile]] = {}
        if packages:
            file_rows = await self._db.scalars(
                select(SkillFile)
                .where(SkillFile.package_id.in_(list(packages)))
                .order_by(SkillFile.rel_path)
            )
            for item in file_rows.all():
                files.setdefault(item.package_id, []).append(item)

        result: list[dict[str, Any]] = []
        for skill in skills:
            package = packages.get(skill.package_id) if skill.package_id else None
            if skill.skill_format == "standard" and package is not None:
                package_files = files.get(package.id, [])
                skill_md = next(
                    (
                        item
                        for item in package_files
                        if item.rel_path.lower() == "skill.md"
                    ),
                    None,
                )
                extra = [
                    {
                        "relPath": item.rel_path,
                        "content": item.content,
                        "executable": item.rel_path.lower().startswith("scripts/"),
                    }
                    for item in package_files
                    if item is not skill_md
                    and not item.is_binary
                    and item.content is not None
                ]
                result.append(
                    {
                        "name": skill.call_name or package.name,
                        "description": package.description or skill.description or "",
                        "content": (
                            skill_md.content if skill_md is not None else (skill.prompt or "")
                        ),
                        "modelInvocable": True,
                        "userInvocable": True,
                        "enabled": True,
                        "source": "memorybear",
                        "bundlePath": package.name,
                        "files": extra,
                    }
                )
            else:
                result.append(
                    {
                        "name": skill.call_name or skill.name,
                        "description": skill.description or "",
                        "content": skill.prompt or "",
                        "modelInvocable": True,
                        "userInvocable": True,
                        "enabled": True,
                        "source": "memorybear",
                    }
                )
        return result

    async def _retrieve_chunks(
        self,
        app: App,
        config: dict[str, Any],
        kb_entries: list[dict[str, Any]],
        query: str,
        top_k: int | None,
    ) -> list[dict[str, Any]]:
        retrieval = config.get("knowledge_retrieval") or {}
        first = kb_entries[0]
        try:
            retrieve_type = RetrieveType(
                str(first.get("retrieve_type") or "hybrid").strip().lower()
            )
        except ValueError:
            retrieve_type = RetrieveType.HYBRID
        try:
            rerank_id = _parse_uuid(retrieval.get("reranker_id"))
        except AttributeError:
            rerank_id = None
        request = KnowledgeRetrievalRequest(
            query=query,
            source=KnowledgeRetrievalSource.AGENT,
            kb_ids=[uuid.UUID(str(kb["kb_id"])) for kb in kb_entries],
            knowledge_bases=kb_entries,
            top_k=min(max(int(top_k or first.get("top_k") or 3), 1), 50),
            similarity_threshold=float(first.get("similarity_threshold") or 0.7),
            vector_similarity_weight=(
                None
                if retrieve_type == RetrieveType.PARTICIPLE
                else float(first.get("vector_similarity_weight") or 0.5)
            ),
            retrieve_type=retrieve_type,
            rerank_id=rerank_id,
            rerank_mode=retrieval.get("rerank_mode"),
            rerank_weights=retrieval.get("rerank_weights"),
            enable_graph_retrieval=(
                1
                if retrieve_type == RetrieveType.HYBRID
                and int(first.get("enable_graph_retrieval") or 0) == 1
                else 0
            ),
        )
        context = await build_app_knowledge_context(
            app.id,
            source=KnowledgeRetrievalSource.AGENT,
            trace_id=uuid.uuid4().hex,
            expected_workspace_id=app.workspace_id,
        )
        results = await get_knowledge_retriever().retrieve(request, context)
        chunks: list[dict[str, Any]] = []
        for document in results.chunks or []:
            metadata = getattr(document, "metadata", None) or {}
            chunks.append(
                {
                    "content": getattr(document, "page_content", "") or "",
                    "document_id": metadata.get("document_id"),
                    "file_name": metadata.get("file_name"),
                    "knowledge_id": metadata.get("knowledge_id"),
                    "score": metadata.get("score"),
                }
            )
        return chunks

    async def _memory_context(self, app: App) -> tuple[str, str]:
        from .public_chat_context import _prepare_public_memory_context_async

        storage_type, user_rag_memory_id = await _prepare_public_memory_context_async(
            self._db, app.workspace_id
        )
        return storage_type or "neo4j", user_rag_memory_id or ""

    async def _add_review(
        self,
        app: App,
        principal: Principal,
        *,
        kind: str,
        status: str,
        result: dict[str, Any] | None = None,
        rubric: dict[str, Any] | None = None,
        score: int | None = None,
        snapshot: dict[str, Any] | None = None,
    ) -> AppDshReview:
        now = utcnow_naive()
        row = AppDshReview(
            id=uuid.uuid4(),
            app_id=app.id,
            workspace_id=app.workspace_id,
            kind=kind,
            status=status,
            score=score,
            rubric=rubric or {},
            result=result or {},
            config_snapshot=snapshot or {},
            requested_by=principal.actor_id,
            created_at=now,
            updated_at=now,
        )
        self._db.add(row)
        await self._db.commit()
        await self._db.refresh(row)
        return row

    async def _rule_score(
        self,
        app_id: uuid.UUID,
        config: dict[str, Any],
        model_config_id: uuid.UUID | None,
        principal: Principal,
    ) -> tuple[list[dict[str, Any]], int]:
        prompt = str(config.get("system_prompt") or "").strip()
        if not prompt:
            prompt_score, prompt_detail = 0, "未填写系统提示词"
        elif len(prompt) < 40:
            prompt_score, prompt_detail = 10, "系统提示词过短"
        elif len(prompt) < 120:
            prompt_score, prompt_detail = 20, "系统提示词可进一步细化"
        else:
            prompt_score, prompt_detail = 30, "系统提示词完整"

        model_score, model_detail = 0, "未绑定模型"
        if model_config_id is not None:
            try:
                from .model_service import ModelConfigService

                await ModelConfigService.get_runtime_model_view_async(
                    self._db, model_config_id, tenant_id=principal.tenant_id
                )
                model_score, model_detail = 25, "模型可用"
            except Exception:  # noqa: BLE001 - scoring must not abort the evaluation
                model_score, model_detail = 0, "模型不可用或不属于当前租户"

        tools = _enabled_tool_ids(config)
        tool_score = 10 if tools else 0
        tool_detail = f"启用 {len(tools)} 个工具" if tools else "未绑定工具"

        kb_count = len(_knowledge_bases(config))
        memory_on = _memory_enabled(config)
        knowledge_score = (5 if kb_count else 0) + (5 if memory_on else 0)
        knowledge_detail = f"知识库 {kb_count} 个，记忆{'开启' if memory_on else '关闭'}"

        skill_count = len(_skill_ids(config))
        skill_score = 10 if skill_count else 0
        skill_detail = f"启用 {skill_count} 个技能" if skill_count else "未绑定技能"

        test_score, test_detail = await self._test_run_score(app_id)

        dimensions = [
            {
                "key": "system_prompt",
                "label": "系统提示词",
                "score": prompt_score,
                "max": _RUBRIC_MAX["system_prompt"],
                "detail": prompt_detail,
            },
            {
                "key": "model",
                "label": "模型配置",
                "score": model_score,
                "max": _RUBRIC_MAX["model"],
                "detail": model_detail,
            },
            {
                "key": "tools",
                "label": "工具",
                "score": tool_score,
                "max": _RUBRIC_MAX["tools"],
                "detail": tool_detail,
            },
            {
                "key": "knowledge_memory",
                "label": "知识库与记忆",
                "score": knowledge_score,
                "max": _RUBRIC_MAX["knowledge_memory"],
                "detail": knowledge_detail,
            },
            {
                "key": "skills",
                "label": "技能",
                "score": skill_score,
                "max": _RUBRIC_MAX["skills"],
                "detail": skill_detail,
            },
            {
                "key": "test_run",
                "label": "试运行",
                "score": test_score,
                "max": _RUBRIC_MAX["test_run"],
                "detail": test_detail,
            },
        ]
        return dimensions, sum(item["score"] for item in dimensions)

    async def _test_run_score(self, app_id: uuid.UUID) -> tuple[int, str]:
        stmt = (
            select(AppDshReview)
            .where(AppDshReview.app_id == app_id, AppDshReview.kind == "test_run")
            .order_by(AppDshReview.created_at.desc())
            .limit(1)
        )
        row = (await self._db.scalars(stmt)).first()
        if row is None:
            return 0, "尚未试运行"
        if row.status == "completed":
            return _RUBRIC_MAX["test_run"], "最近试运行成功"
        return 5, "最近试运行失败"

    async def _llm_judge(
        self,
        principal: Principal,
        app: App,
        config: dict[str, Any],
        dimensions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        model_config_id = config.get("model_config_id")
        if not model_config_id:
            return {"status": "unavailable", "reason": "no model configured"}
        user_text = "\n".join(
            [
                f"应用名称：{app.name}",
                f"系统提示词：{str(config.get('system_prompt') or '')[:2000]}",
                f"启用工具数：{len(_enabled_tool_ids(config))}",
                f"知识库数：{len(_knowledge_bases(config))}",
                f"记忆：{'开启' if _memory_enabled(config) else '关闭'}",
                f"技能数：{len(_skill_ids(config))}",
                "规则评分明细："
                + "；".join(
                    f"{item['label']} {item['score']}/{item['max']}" for item in dimensions
                ),
            ]
        )
        try:
            data = await get_model_invoke_client().call(
                InvokeRequest(
                    config_id=uuid.UUID(str(model_config_id)),
                    type=ModelType.LLM,
                    params={
                        "messages": [
                            {"role": "system", "content": _JUDGE_PROMPT},
                            {"role": "user", "content": user_text},
                        ],
                        "temperature": 0,
                    },
                    stream=False,
                ),
                ModelCallContext(
                    actor_id=principal.actor_id,
                    actor_name=None,
                    tenant_id=principal.tenant_id,
                    workspace_id=principal.workspace_id or app.workspace_id,
                    trace_id=get_trace_id() or uuid.uuid4().hex,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - judge is best-effort
            logger.warning("dsh evaluator judge unavailable app_id=%s error=%s", app.id, exc)
            return {"status": "unavailable", "reason": str(exc)[:300]}
        content = data.get("content") if isinstance(data, dict) else None
        if not isinstance(content, str):
            return {"status": "invalid", "reason": "judge returned no content"}
        parsed = _extract_json_object(content)
        if parsed is None:
            return {"status": "invalid", "reason": content[:300]}
        score = parsed.get("score")
        if not isinstance(score, int) or isinstance(score, bool):
            return {"status": "invalid", "reason": content[:300]}
        score = max(0, min(100, score))
        return {
            "status": "ok",
            "score": score,
            "comments": str(parsed.get("comments") or "")[:500],
        }


def _extract_json_object(text: str) -> dict[str, Any] | None:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match is None:
        return None
    try:
        parsed = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


class DshBuilderService:
    """Sync builder plane used by the in-product creation assistant."""

    def __init__(self, db: Session) -> None:
        self._db = db

    def create_draft(
        self,
        principal: Principal,
        *,
        name: str,
        description: str | None,
        icon: str | None,
    ) -> dict[str, Any]:
        if principal.workspace_id is None:
            raise BusinessException("缺少工作空间上下文", BizCode.INVALID_PARAMETER)
        from .app_service import AppService

        payload = app_schema.AppCreate(
            name=name,
            description=description or None,
            icon=icon or None,
            type=AppType.DSH_AGENT.value,
            agent_config=app_schema.AgentConfigCreate(
                memory=app_schema.MemoryConfig(enabled=False),
                features=app_schema.AppFeatures(dsh_review_gate=True),
            ),
        )
        app = AppService(self._db).create_app(
            user_id=principal.actor_id,
            workspace_id=principal.workspace_id,
            data=payload,
            tenant_id=principal.tenant_id,
        )
        return self._draft_dto(app)

    def update_draft_config(
        self,
        principal: Principal,
        app_id: str,
        changes: dict[str, Any],
    ) -> dict[str, Any]:
        app = self._load_app(principal, app_id)
        agent_cfg = get_agent_config(self._db, app.id)
        if agent_cfg is None:
            now = utcnow_naive()
            agent_cfg = AgentConfig(
                id=uuid.uuid4(),
                app_id=app.id,
                is_active=True,
                features={"dsh_review_gate": True},
                created_at=now,
                updated_at=now,
            )
            self._db.add(agent_cfg)

        if "system_prompt" in changes:
            agent_cfg.system_prompt = str(changes.get("system_prompt") or "") or None

        if "model_config_id" in changes:
            raw = changes.get("model_config_id")
            model_id = _parse_uuid(raw) if raw else None
            if raw and model_id is None:
                raise BusinessException("模型配置无效", BizCode.INVALID_PARAMETER)
            if model_id is not None:
                from .model_ref_gate import raise_model_unavailable, resolve_invoke_ref

                if (
                    resolve_invoke_ref(
                        self._db, model_id, tenant_id=principal.tenant_id
                    )
                    is None
                ):
                    raise_model_unavailable(
                        self._db, model_id, tenant_id=principal.tenant_id
                    )
            agent_cfg.default_model_config_id = model_id

        if "tool_ids" in changes:
            tool_ids = [
                str(item)
                for item in (changes.get("tool_ids") or [])
                if _parse_uuid(item) is not None
            ]
            tools = [{"enabled": True, "tool_id": tool_id} for tool_id in tool_ids]
            agent_cfg.tools = ToolService(self._db).validate_tool_selection(
                principal.tenant_id, tools, agent_cfg.tools
            )

        if "skill_ids" in changes:
            skill_ids = {
                value
                for value in (_parse_uuid(item) for item in (changes.get("skill_ids") or []))
                if value is not None
            }
            if skill_ids - available_skill_ids(
                self._db, skill_ids, principal.tenant_id
            ):
                raise BusinessException("引用的技能不可用", BizCode.INVALID_PARAMETER)
            agent_cfg.skills = {"skill_ids": sorted(str(item) for item in skill_ids)}

        if "kb_ids" in changes:
            kb_ids = {
                value
                for value in (_parse_uuid(item) for item in (changes.get("kb_ids") or []))
                if value is not None
            }
            if kb_ids - available_knowledge_ids(
                self._db, kb_ids, app.workspace_id
            ).keys():
                raise BusinessException("引用的知识库不可用", BizCode.INVALID_PARAMETER)
            existing = {
                str(entry.get("kb_id")): entry
                for entry in _knowledge_bases(
                    {"knowledge_retrieval": agent_cfg.knowledge_retrieval or {}}
                )
            }
            retrieval = dict(agent_cfg.knowledge_retrieval or {})
            retrieval["knowledge_bases"] = [
                existing.get(str(kb_id)) or _default_kb_entry(kb_id)
                for kb_id in sorted(kb_ids, key=str)
            ]
            retrieval.setdefault("merge_strategy", "weighted")
            agent_cfg.knowledge_retrieval = retrieval

        if "memory_enabled" in changes:
            agent_cfg.memory = {"enabled": bool(changes.get("memory_enabled"))}

        features = dict(agent_cfg.features or {})
        features["dsh_review_gate"] = True
        agent_cfg.features = features
        agent_cfg.updated_at = utcnow_naive()
        self._db.commit()
        self._db.refresh(agent_cfg)
        return self._draft_dto(app)

    def get_draft(self, principal: Principal, app_id: str) -> dict[str, Any]:
        app = self._load_app(principal, app_id)
        return self._draft_dto(app)

    def submit_review(
        self,
        principal: Principal,
        app_id: str,
        *,
        notes: str,
    ) -> dict[str, Any]:
        app = self._load_app(principal, app_id)
        agent_cfg = get_agent_config(self._db, app.id)
        if agent_cfg is None:
            raise _config_invalid("application has no draft configuration")
        snapshot = draft_config_snapshot(agent_cfg)
        evaluation = self._latest_review(app.id, "evaluation")
        if (
            evaluation is None
            or evaluation.status != "passed"
            or evaluation.config_snapshot != snapshot
        ):
            raise _biz_error(BizCode.RUNTIME_EVALUATION_REQUIRED)
        now = utcnow_naive()
        row = AppDshReview(
            id=uuid.uuid4(),
            app_id=app.id,
            workspace_id=app.workspace_id,
            kind="review",
            status="pending",
            rubric={},
            result={"submitted_snapshot": snapshot},
            config_snapshot=snapshot,
            requested_by=principal.actor_id,
            notes=notes or "",
            created_at=now,
            updated_at=now,
        )
        self._db.add(row)
        self._db.commit()
        self._db.refresh(row)
        return _review_dto(row) or {}

    def approve_review(
        self,
        principal: Principal,
        app_id: str,
        *,
        notes: str,
    ) -> dict[str, Any]:
        app = self._load_app(principal, app_id)
        agent_cfg = get_agent_config(self._db, app.id)
        if agent_cfg is None:
            raise _config_invalid("application has no draft configuration")
        review = self._pending_review(app.id)
        if review is None:
            raise _biz_error(BizCode.RUNTIME_REVIEW_REQUIRED)
        assert_dsh_approvable(self._db, app, agent_cfg=agent_cfg)

        from .app_service import AppService

        service = AppService(self._db)
        next_version = (
            self._db.scalar(
                select(func.max(AppRelease.version)).where(
                    AppRelease.app_id == app.id
                )
            )
            or 0
        ) + 1
        release = service.publish(
            app_id=app.id,
            publisher_id=principal.actor_id,
            version_name=f"v{next_version}",
            workspace_id=principal.workspace_id,
            release_notes=notes or None,
            skip_review_gate=True,
        )
        review.status = "approved"
        review.decided_by = principal.actor_id
        if notes:
            review.notes = notes
        review.updated_at = utcnow_naive()
        self._db.commit()
        return {
            "review": _review_dto(review),
            "release": {
                "id": str(release.id),
                "version": release.version,
                "version_name": release.version_name,
                "published_at": to_timestamp_ms(release.published_at),
            },
        }

    def reject_review(
        self,
        principal: Principal,
        app_id: str,
        *,
        notes: str,
    ) -> dict[str, Any]:
        app = self._load_app(principal, app_id)
        review = self._pending_review(app.id)
        if review is None:
            raise _biz_error(BizCode.RUNTIME_REVIEW_REQUIRED)
        review.status = "rejected"
        review.decided_by = principal.actor_id
        review.notes = notes or review.notes or ""
        review.updated_at = utcnow_naive()
        self._db.commit()
        return _review_dto(review) or {}

    # ------------------------------------------------------------- internal

    def _load_app(self, principal: Principal, app_id: str) -> App:
        app_uuid = _parse_uuid(app_id)
        app = self._db.get(App, app_uuid) if app_uuid is not None else None
        if app is None or not app.is_active:
            raise BusinessException("应用不存在", BizCode.APP_NOT_FOUND)
        if app.type != AppType.DSH_AGENT:
            raise _config_invalid("application is not a dsh_agent")
        if principal.workspace_id and app.workspace_id != principal.workspace_id:
            raise _forbidden("application belongs to another workspace")
        return app

    def _latest_review(self, app_id: uuid.UUID, kind: str) -> AppDshReview | None:
        stmt = (
            select(AppDshReview)
            .where(AppDshReview.app_id == app_id, AppDshReview.kind == kind)
            .order_by(AppDshReview.created_at.desc())
            .limit(1)
        )
        return self._db.scalars(stmt).first()

    def _pending_review(self, app_id: uuid.UUID) -> AppDshReview | None:
        stmt = (
            select(AppDshReview)
            .where(
                AppDshReview.app_id == app_id,
                AppDshReview.kind == "review",
                AppDshReview.status == "pending",
            )
            .order_by(AppDshReview.created_at.desc())
            .limit(1)
        )
        return self._db.scalars(stmt).first()

    def _draft_dto(self, app: App) -> dict[str, Any]:
        agent_cfg = get_agent_config(self._db, app.id)
        config = _config_from_agent(agent_cfg) if agent_cfg is not None else {}
        review = self._latest_review(app.id, "review")
        evaluation = self._latest_review(app.id, "evaluation")
        test_run = self._latest_review(app.id, "test_run")
        dto = _draft_config_dto(config)
        if agent_cfg is not None:
            dto["model_config_id"] = (
                str(agent_cfg.default_model_config_id)
                if agent_cfg.default_model_config_id
                else ""
            )
        return {
            "app_id": str(app.id),
            "name": app.name,
            "description": app.description or "",
            "icon": app.icon or "",
            "type": app.type,
            "status": app.status,
            "current_release_id": (
                str(app.current_release_id) if app.current_release_id else ""
            ),
            "config": dto,
            "review_gate": bool(
                isinstance(agent_cfg.features, dict)
                and agent_cfg.features.get("dsh_review_gate")
            ) if agent_cfg is not None else False,
            "latest_evaluation": _review_dto(evaluation),
            "latest_review": _review_dto(review),
            "latest_test_run": _review_dto(test_run),
            "created_at": to_timestamp_ms(app.created_at),
            "updated_at": to_timestamp_ms(app.updated_at),
        }


def _default_kb_entry(kb_id: uuid.UUID) -> dict[str, Any]:
    return {
        "kb_id": str(kb_id),
        "top_k": 3,
        "similarity_threshold": 0.7,
        "vector_similarity_weight": 0.5,
        "retrieve_type": "hybrid",
    }


__all__ = [
    "DRAFT_RELEASE_KEY",
    "EVALUATION_PASS_SCORE",
    "DshAgentRuntimeService",
    "DshBuilderService",
]
