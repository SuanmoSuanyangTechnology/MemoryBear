"""Workbench session lifecycle on top of the remote runtime control plane.

The binding table is the authoritative workbench view (ownership, title,
selected model, normalized status); the control plane owns engine sessions,
trajectories, sandboxes and approvals. Every single-session operation first
resolves the binding by ``(id, tenant, workspace, user)`` so that "invisible"
and "missing" collapse into the same 6040 answer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx

from ..config import AgentRuntimeSettings
from ..db import DatabaseManager
from ..errors import BizCode, BusinessException
from ..models.runtime_session import RuntimeSession
from ..repositories.runtime_session_repository import RuntimeSessionRepository
from .engine_client import EngineClient, EngineSessionMissing
from .event_mapper import (
    CP_STATUS_TO_SESSION_STATUS,
    encode_sse,
    iter_sse_frames,
    map_frame,
    now_ms,
    session_status_for_frame,
)
from .facade_service import ModelServiceClient
from .model_catalog import ensure_model_visible
from .model_token import issue_model_token
from .session_runtime import SessionRuntimeConfig, SessionRuntimeProvider

logger = logging.getLogger(__name__)

_CHAT_ALLOWED_STATUSES = frozenset({"idle", "hibernated", "failed"})
_HIBERNATE_ALLOWED_STATUSES = frozenset({"idle", "failed"})
_RECONCILABLE_STATUSES = frozenset({"running", "waiting_approval"})
_TERMINAL_FINALIZE_STATUSES = frozenset({"idle", "waiting_approval", "failed"})

_MODEL_PROVIDER = "openai-compatible"


@dataclass(frozen=True)
class Principal:
    """Caller identity resolved by the auth middleware."""

    user_id: str
    tenant_id: str
    workspace_id: str

    def log_context(self) -> dict[str, str]:
        return {
            "user_id": self.user_id,
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
        }


def to_dto(row: RuntimeSession) -> dict[str, Any]:
    dto: dict[str, Any] = {
        "runtime_session_id": row.id,
        "title": row.title,
        "target_type": row.target_type,
        "app_id": row.app_id,
        "model_config_id": row.model_config_id,
        "runtime_session_status": row.runtime_session_status,
        "require_approval_tools": _decode_tools(row.require_approval_tools),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }
    if row.app_release_id:
        dto["app_release_id"] = row.app_release_id
    if row.external_key:
        dto["external_key"] = row.external_key
    if row.end_user_id:
        dto["end_user_id"] = row.end_user_id
    return dto


class SessionService:
    def __init__(
        self,
        settings: AgentRuntimeSettings,
        database: DatabaseManager,
        engine: EngineClient,
        models: ModelServiceClient,
    ) -> None:
        self._settings = settings
        self._database = database
        self._engine = engine
        self._models = models
        self._provider: SessionRuntimeProvider | None = None
        self._background: set[asyncio.Task[None]] = set()

    def attach_provider(self, provider: SessionRuntimeProvider) -> None:
        """Wire the app/builder runtime provider after construction."""

        self._provider = provider

    async def aclose(self) -> None:
        for task in list(self._background):
            task.cancel()
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)

    # ------------------------------------------------------------------ CRUD

    async def create(
        self,
        principal: Principal,
        *,
        title: str,
        model_config_id: str,
        target_type: str = "runtime",
        require_approval_tools: list[str] | None = None,
    ) -> dict[str, Any]:
        if target_type != "runtime":
            raise BusinessException(
                f"target_type {target_type!r} is not supported yet",
                BizCode.INVALID_PARAMETER,
            )
        await ensure_model_visible(self._models, principal, model_config_id)
        now = now_ms()
        row = RuntimeSession(
            id=str(uuid.uuid4()),
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            user_id=principal.user_id,
            title=title,
            target_type="runtime",
            model_config_id=model_config_id,
            runtime_session_status="idle",
            require_approval_tools=json.dumps(
                list(require_approval_tools or []), ensure_ascii=False
            ),
            created_at=now,
            updated_at=now,
        )
        async with self._database.async_session() as db:
            await RuntimeSessionRepository(db).add(row)
        logger.info(
            "runtime session created id=%s model_config_id=%s %s",
            row.id,
            row.model_config_id,
            principal.log_context(),
        )
        return to_dto(row)

    async def list_sessions(self, principal: Principal) -> list[dict[str, Any]]:
        async with self._database.async_session() as db:
            rows = await RuntimeSessionRepository(db).list_for_owner(
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                user_id=principal.user_id,
            )
        stale = [
            row
            for row in rows
            if row.engine_session_id and row.runtime_session_status in _RECONCILABLE_STATUSES
        ]
        if stale:
            await asyncio.gather(
                *(self._reconcile(row) for row in stale), return_exceptions=True
            )
        return [to_dto(row) for row in rows]

    async def get(self, principal: Principal, runtime_session_id: str) -> dict[str, Any]:
        row = await self._load_owned(principal, runtime_session_id)
        await self._reconcile(row)
        return to_dto(row)

    async def rename(
        self, principal: Principal, runtime_session_id: str, title: str
    ) -> dict[str, Any]:
        row = await self._load_owned(principal, runtime_session_id)
        row.title = title
        row.updated_at = now_ms()
        await self._apply(row.id, title=title, updated_at=row.updated_at)
        return to_dto(row)

    async def delete(self, principal: Principal, runtime_session_id: str) -> None:
        row = await self._load_owned(principal, runtime_session_id)
        if row.engine_session_id:
            try:
                await self._engine.delete_session(row.engine_session_id)
            except EngineSessionMissing:
                logger.info(
                    "engine session already gone id=%s engine_session_id=%s",
                    row.id,
                    row.engine_session_id,
                )
        async with self._database.async_session() as db:
            await RuntimeSessionRepository(db).remove(row)
        logger.info("runtime session deleted id=%s", runtime_session_id)

    # ------------------------------------------------------------ turn flows

    async def open_chat(
        self,
        principal: Principal,
        runtime_session_id: str,
        *,
        prompt: str,
        attachments: list[dict[str, str]],
    ) -> tuple[RuntimeSession, httpx.Response]:
        row = await self._load_owned(principal, runtime_session_id)
        if row.runtime_session_status not in _CHAT_ALLOWED_STATUSES:
            raise BusinessException(
                f"session is {row.runtime_session_status}, chat is not allowed",
                BizCode.RUNTIME_STATE_CONFLICT,
            )
        payload: dict[str, Any] = {"prompt": prompt}
        if attachments:
            payload["attachments"] = attachments
        try:
            response = await self._open_chat_stream(row, payload)
        except EngineSessionMissing:
            await self._reset_engine(row)
            response = await self._open_chat_stream(row, payload)
        await self._mark_running(row)
        return row, response

    async def open_approve(
        self,
        principal: Principal,
        runtime_session_id: str,
        *,
        approved: bool,
        feedback: str,
    ) -> tuple[RuntimeSession, httpx.Response]:
        row = await self._load_owned(principal, runtime_session_id)
        if row.runtime_session_status != "waiting_approval":
            raise BusinessException(
                f"session is {row.runtime_session_status}, no approval pending",
                BizCode.RUNTIME_APPROVAL_INVALID,
            )
        if not row.engine_session_id:
            raise BusinessException(
                "session has no engine session", BizCode.RUNTIME_STATE_CONFLICT
            )
        await self._ensure_fresh_token(row)
        try:
            response = await self._engine.open_approve(
                row.engine_session_id, {"approved": approved, "feedback": feedback}
            )
        except EngineSessionMissing:
            await self._reset_engine(row)
            raise BusinessException(
                "engine session is gone, the pending approval cannot be resumed",
                BizCode.RUNTIME_APPROVAL_INVALID,
            ) from None
        await self._mark_running(row)
        return row, response

    async def iter_turn_events(
        self, row: RuntimeSession, response: httpx.Response
    ) -> AsyncIterator[str]:
        """Relay one CP execution stream as normalized MemoryBear SSE frames."""

        terminal_status: str | None = None
        last_error: str | None = None
        try:
            async for event_name, data_text in iter_sse_frames(response.aiter_lines()):
                frame = map_frame(row.id, event_name, data_text)
                if frame is None:
                    continue
                if frame.data.get("error"):
                    last_error = str(frame.data["error"])
                status = session_status_for_frame(frame)
                if status is not None:
                    terminal_status = status
                yield encode_sse(frame)
        except httpx.HTTPError as exc:
            logger.warning("turn stream aborted id=%s error=%s", row.id, exc)
            terminal_status = "failed"
            last_error = str(exc)
            frame = map_frame(row.id, "error", json.dumps({"error": str(exc)}))
            if frame is not None:
                yield encode_sse(frame)
        finally:
            try:
                await response.aclose()
            except httpx.HTTPError:
                pass
            self._schedule_finalize(row.id, terminal_status or "idle", last_error)

    async def cancel(self, principal: Principal, runtime_session_id: str) -> dict[str, bool]:
        row = await self._load_owned(principal, runtime_session_id)
        if row.runtime_session_status != "running":
            raise BusinessException(
                f"session is {row.runtime_session_status}, cancel is not allowed",
                BizCode.RUNTIME_STATE_CONFLICT,
            )
        if not row.engine_session_id:
            await self._reset_engine(row)
            return {"cancelled": True}
        try:
            await self._engine.cancel(row.engine_session_id)
        except EngineSessionMissing:
            await self._reset_engine(row)
            return {"cancelled": True}
        await self._apply_status(row, "idle")
        logger.info("runtime session cancelled id=%s", row.id)
        return {"cancelled": True}

    async def hibernate(
        self, principal: Principal, runtime_session_id: str
    ) -> dict[str, Any]:
        row = await self._load_owned(principal, runtime_session_id)
        if row.runtime_session_status not in _HIBERNATE_ALLOWED_STATUSES:
            raise BusinessException(
                f"session is {row.runtime_session_status}, hibernate is not allowed",
                BizCode.RUNTIME_STATE_CONFLICT,
            )
        if row.engine_session_id:
            try:
                await self._engine.hibernate(row.engine_session_id)
            except EngineSessionMissing:
                await self._reset_engine(row)
                return to_dto(row)
        await self._apply_status(row, "hibernated")
        return to_dto(row)

    async def wake(self, principal: Principal, runtime_session_id: str) -> dict[str, Any]:
        row = await self._load_owned(principal, runtime_session_id)
        if row.runtime_session_status != "hibernated":
            raise BusinessException(
                f"session is {row.runtime_session_status}, wake is not allowed",
                BizCode.RUNTIME_STATE_CONFLICT,
            )
        if row.engine_session_id:
            try:
                await self._engine.wake(row.engine_session_id)
            except EngineSessionMissing:
                await self._reset_engine(row)
                return to_dto(row)
        await self._apply_status(row, "idle")
        return to_dto(row)

    # ---------------------------------------------------------------- events

    async def open_events(
        self, principal: Principal, runtime_session_id: str
    ) -> tuple[RuntimeSession, httpx.Response]:
        row = await self._load_owned(principal, runtime_session_id)
        if not row.engine_session_id:
            raise BusinessException(
                "session has no engine session yet",
                BizCode.RUNTIME_STATE_CONFLICT,
            )
        try:
            response = await self._engine.open_events(row.engine_session_id)
        except EngineSessionMissing:
            await self._reset_engine(row)
            raise BusinessException(
                "engine session is gone", BizCode.RUNTIME_STATE_CONFLICT
            ) from None
        return row, response

    async def iter_event_frames(
        self, row: RuntimeSession, response: httpx.Response
    ) -> AsyncIterator[str]:
        """Relay the live CP event feed; no terminal state is written back."""

        try:
            async for event_name, data_text in iter_sse_frames(response.aiter_lines()):
                frame = map_frame(row.id, event_name, data_text)
                if frame is not None:
                    yield encode_sse(frame)
        finally:
            try:
                await response.aclose()
            except httpx.HTTPError:
                pass

    # ----------------------------------------------------------------- files

    async def list_files(
        self, principal: Principal, runtime_session_id: str
    ) -> dict[str, Any]:
        row = await self._require_engine(principal, runtime_session_id)
        try:
            return await self._engine.list_files(row.engine_session_id or "")
        except EngineSessionMissing:
            raise _file_not_found(runtime_session_id) from None

    async def read_file(
        self, principal: Principal, runtime_session_id: str, path: str
    ) -> dict[str, Any]:
        row = await self._require_engine(principal, runtime_session_id)
        try:
            return await self._engine.read_file(row.engine_session_id or "", path)
        except EngineSessionMissing:
            raise _file_not_found(runtime_session_id) from None

    async def open_file(
        self, principal: Principal, runtime_session_id: str, path: str, *, download: bool
    ) -> httpx.Response:
        row = await self._require_engine(principal, runtime_session_id)
        try:
            return await self._engine.open_file(
                row.engine_session_id or "", path, download=download
            )
        except EngineSessionMissing:
            raise _file_not_found(runtime_session_id) from None

    # -------------------------------------------------------------- internal

    async def _load_owned(
        self, principal: Principal, runtime_session_id: str
    ) -> RuntimeSession:
        async with self._database.async_session() as db:
            row = await RuntimeSessionRepository(db).get_for_owner(
                runtime_session_id,
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                user_id=principal.user_id,
            )
        if row is None:
            raise BusinessException(
                f"runtime session {runtime_session_id} not found",
                BizCode.RUNTIME_SESSION_NOT_FOUND,
            )
        return row

    async def _require_engine(
        self, principal: Principal, runtime_session_id: str
    ) -> RuntimeSession:
        row = await self._load_owned(principal, runtime_session_id)
        if not row.engine_session_id:
            raise _file_not_found(runtime_session_id)
        return row

    async def _open_chat_stream(
        self, row: RuntimeSession, payload: dict[str, Any]
    ) -> httpx.Response:
        await self._ensure_engine(row)
        await self._ensure_fresh_token(row)
        return await self._engine.open_chat(row.engine_session_id or "", payload)

    async def _runtime_config(
        self, row: RuntimeSession
    ) -> SessionRuntimeConfig | None:
        if self._provider is None:
            return None
        if not row.app_id and row.target_type not in ("app", "builder"):
            return None
        return await self._provider.build(row)

    async def _ensure_engine(self, row: RuntimeSession) -> None:
        if row.engine_session_id:
            return
        runtime_cfg = await self._runtime_config(row)
        if (
            runtime_cfg is not None
            and runtime_cfg.model_config_id
            and runtime_cfg.model_config_id != row.model_config_id
        ):
            row.model_config_id = runtime_cfg.model_config_id
            row.updated_at = now_ms()
            await self._apply(
                row.id, model_config_id=row.model_config_id, updated_at=row.updated_at
            )
        token, expires_at_ms = self._issue_token(row)
        payload: dict[str, Any] = {
            "title": row.title,
            "tenantId": row.tenant_id,
            "modelConfig": self._model_config(row, token),
            "requireApprovalTools": _decode_tools(row.require_approval_tools),
        }
        if runtime_cfg is not None:
            if runtime_cfg.require_approval_tools is not None:
                payload["requireApprovalTools"] = runtime_cfg.require_approval_tools
            if runtime_cfg.system_prompt:
                payload["systemPrompt"] = runtime_cfg.system_prompt
            if runtime_cfg.skills:
                payload["skills"] = runtime_cfg.skills
            assert self._provider is not None
            mcp_servers = self._provider.mcp_servers(row, token)
            if mcp_servers:
                payload["mcpServers"] = mcp_servers
        created = await self._engine.create_session(payload)
        engine_session_id = created.get("id") if isinstance(created, dict) else None
        if not isinstance(engine_session_id, str) or not engine_session_id:
            raise BusinessException(
                "remote runtime returned no session id", BizCode.RUNTIME_UNAVAILABLE
            )
        row.engine_session_id = engine_session_id
        row.token_expires_at = expires_at_ms
        row.updated_at = now_ms()
        await self._apply(
            row.id,
            engine_session_id=engine_session_id,
            token_expires_at=expires_at_ms,
            updated_at=row.updated_at,
        )
        logger.info(
            "engine session created id=%s engine_session_id=%s",
            row.id,
            engine_session_id,
        )

    async def _ensure_fresh_token(self, row: RuntimeSession) -> None:
        if not row.engine_session_id:
            return
        expires_at_ms = row.token_expires_at
        margin_ms = self._settings.agent_runtime_model_token_refresh_margin_s * 1000
        if expires_at_ms is not None and expires_at_ms - now_ms() >= margin_ms:
            return
        token, fresh_expires_at_ms = self._issue_token(row)
        await self._engine.update_model(
            row.engine_session_id, self._model_config(row, token)
        )
        if self._provider is not None and (
            row.app_id or row.target_type in ("app", "builder")
        ):
            # The resource-bridge MCP header carries the same token; keep the
            # control-plane session copy in sync before it expires.
            await self._engine.update_runtime(
                row.engine_session_id,
                {"mcpServers": self._provider.mcp_servers(row, token)},
            )
        row.token_expires_at = fresh_expires_at_ms
        row.updated_at = now_ms()
        await self._apply(
            row.id, token_expires_at=fresh_expires_at_ms, updated_at=row.updated_at
        )
        logger.info(
            "model token refreshed id=%s expires_at=%s", row.id, fresh_expires_at_ms
        )

    def _issue_token(self, row: RuntimeSession) -> tuple[str, int]:
        return issue_model_token(
            self._settings.agent_runtime_model_token_secret.get_secret_value(),
            tenant_id=row.tenant_id,
            user_id=row.user_id,
            workspace_id=row.workspace_id,
            runtime_session_id=row.id,
            model_config_id=row.model_config_id,
            ttl_s=self._settings.agent_runtime_model_token_ttl_s,
            app_id=row.app_id or "",
            app_release_id=row.app_release_id or "",
            external_key=row.external_key or "",
            builder=row.target_type == "builder",
        )

    def _model_config(self, row: RuntimeSession, token: str) -> dict[str, Any]:
        return {
            "provider": _MODEL_PROVIDER,
            "baseUrl": self._settings.agent_runtime_facade_base_url,
            "apiKey": token,
            "modelName": row.model_config_id,
            "maxSteps": self._settings.agent_runtime_max_steps,
            "inputModalities": self._settings.input_modalities,
        }

    async def _reconcile(self, row: RuntimeSession) -> None:
        if not row.engine_session_id or row.runtime_session_status not in _RECONCILABLE_STATUSES:
            return
        try:
            payload = await self._get_engine_session(row.engine_session_id)
        except EngineSessionMissing:
            await self._reset_engine(row)
            return
        except BusinessException as exc:
            logger.warning(
                "session reconcile skipped id=%s code=%s error=%s",
                row.id,
                exc.code,
                exc.message,
            )
            return
        session = payload.get("session") if isinstance(payload.get("session"), dict) else payload
        mapped = CP_STATUS_TO_SESSION_STATUS.get(str(session.get("status")))
        if mapped and mapped != row.runtime_session_status:
            logger.info(
                "session reconciled id=%s %s -> %s",
                row.id,
                row.runtime_session_status,
                mapped,
            )
            await self._apply_status(row, mapped)

    async def _get_engine_session(self, engine_session_id: str) -> dict[str, Any]:
        try:
            return await self._engine.get_session(engine_session_id)
        except BusinessException as exc:
            if exc.code != BizCode.RUNTIME_UNAVAILABLE:
                raise
            return await self._engine.get_session(engine_session_id)

    async def _mark_running(self, row: RuntimeSession) -> None:
        await self._apply_status(row, "running")

    async def _apply_status(self, row: RuntimeSession, status: str) -> None:
        row.runtime_session_status = status
        row.updated_at = now_ms()
        await self._apply(
            row.id, runtime_session_status=status, updated_at=row.updated_at
        )

    async def _reset_engine(self, row: RuntimeSession) -> None:
        logger.info(
            "engine session reset id=%s stale_engine_session_id=%s",
            row.id,
            row.engine_session_id,
        )
        row.engine_session_id = None
        row.token_expires_at = None
        row.runtime_session_status = "idle"
        row.updated_at = now_ms()
        await self._apply(
            row.id,
            engine_session_id=None,
            token_expires_at=None,
            runtime_session_status="idle",
            updated_at=row.updated_at,
        )

    async def _apply(self, runtime_session_id: str, **values: Any) -> None:
        async with self._database.async_session() as db:
            repository = RuntimeSessionRepository(db)
            row = await repository.get_by_id(runtime_session_id)
            if row is None:
                return
            for key, value in values.items():
                setattr(row, key, value)
            await repository.commit()

    def _schedule_finalize(
        self, runtime_session_id: str, status: str, error: str | None
    ) -> None:
        if status not in _TERMINAL_FINALIZE_STATUSES:
            status = "idle"
        task = asyncio.create_task(
            finalize_turn(self._database, runtime_session_id, status, error)
        )
        self._background.add(task)
        task.add_done_callback(self._background.discard)


async def finalize_turn(
    database: DatabaseManager,
    runtime_session_id: str,
    status: str,
    error: str | None,
) -> None:
    """Write the turn terminal state from a detached background task."""

    try:
        async with database.async_session() as db:
            repository = RuntimeSessionRepository(db)
            row = await repository.get_by_id(runtime_session_id)
            if row is None:
                return
            row.runtime_session_status = status
            row.last_error = (error or None) if status == "failed" else None
            row.updated_at = now_ms()
            await repository.commit()
        logger.info(
            "turn finalized id=%s status=%s error=%s",
            runtime_session_id,
            status,
            (error or "")[:200],
        )
    except Exception as exc:  # noqa: BLE001 - background task must never raise
        logger.warning(
            "turn finalize failed id=%s status=%s error=%s",
            runtime_session_id,
            status,
            exc,
        )


def _decode_tools(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed]


def _file_not_found(runtime_session_id: str) -> BusinessException:
    return BusinessException(
        f"session {runtime_session_id} has no workspace files",
        BizCode.RUNTIME_SESSION_NOT_FOUND,
    )


__all__ = [
    "Principal",
    "SessionService",
    "finalize_turn",
    "to_dto",
]
