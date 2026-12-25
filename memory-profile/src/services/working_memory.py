"""Working-memory read use cases (T01–T04).

Every normalization rule mirrors the monolith's ``memory_working_controller``
and the repositories it calls: same silent page clamp, same keyword stripping,
same inclusive/exclusive timestamp window, same ``hasnext`` arithmetic.
All four reads resolve the active user within the caller's workspace.
Transport concerns (envelope, msg strings) stay in the module
handler; business validation failures raise :class:`ProfileError` carrying the
monolith's exact code/message so the handler can reproduce the legacy
``fail(...)`` envelope.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

from src.common.errors import BizCode, ProfileError
from src.common.normalization import datetime_to_epoch_ms, epoch_ms_to_datetime
from src.infrastructure.file_service import FileServiceError
from src.middleware.auth import MemoryPrincipal
from src.repositories.working_memory import API_MCP_SOURCES, WorkingMemoryRepository
from src.runtime import ProfileRuntime
from src.schemas.working_memory import (
    ConversationItem,
    ConversationsData,
    MessageItem,
    MessagesData,
    PageInfo,
    SourceMessageItem,
    SourceMessagesData,
    SourceStatItem,
)

from src.services.end_user import EndUserService

logger = logging.getLogger(__name__)


def _parse_dialog_at_to_ms(dialog_at: str | None) -> int | None:
    """Parse an ISO-8601 ``dialog_at`` string to millisecond timestamp."""

    if not dialog_at:
        return None
    try:
        return datetime_to_epoch_ms(datetime.fromisoformat(dialog_at))
    except (ValueError, TypeError):
        return None


def _normalize_keyword(keyword: str | None) -> str | None:
    """Monolith ``_normalize_message_filters``: strip; empty after strip → None."""

    normalized = keyword.strip() if keyword is not None else None
    return None if normalized == "" else normalized


def _validate_date_window(start_date: int | None, end_date: int | None) -> None:
    """Monolith ``_normalize_message_filters`` guard (BusinessException path)."""

    if start_date is not None and end_date is not None and start_date > end_date:
        raise ProfileError(
            BizCode.INVALID_PARAMETER,
            "start_date 不能大于 end_date",
        )


def _coerce_uuid(value: object) -> uuid.UUID | None:
    """Return ``value`` as a UUID when it is a usable id."""

    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _upload_file_id(entry: object) -> uuid.UUID | None:
    """Return an attachment entry's ``upload_file_id`` when it is a usable UUID."""

    return _coerce_uuid(entry.get("upload_file_id")) if isinstance(entry, dict) else None


async def resolve_working_memory_user(
    context: MemoryPrincipal,
    end_user_id: str,
    users: EndUserService,
) -> uuid.UUID:
    """Apply the shared user lookup and failure contract to working-memory reads."""

    uid = _coerce_uuid(end_user_id)
    if uid is None:
        raise ProfileError(BizCode.INVALID_PARAMETER, "无效用户 ID")
    user = await users.resolve_in_workspace(uid, context.workspace_id)
    if user is None:
        raise ProfileError(BizCode.USER_NOT_FOUND, "用户不存在或不属于当前工作区")
    return user.id


class WorkingMemoryService:
    """T01–T04 read use cases; holds data access, owns no transport detail."""

    def __init__(self, runtime: ProfileRuntime) -> None:
        self.runtime = runtime
        self.repo = WorkingMemoryRepository(runtime.postgres)
        self.users = EndUserService.from_postgres(runtime.postgres)

    async def _resolve_user(self, context: MemoryPrincipal, end_user_id: str) -> uuid.UUID:
        return await resolve_working_memory_user(context, end_user_id, self.users)

    # ── T01: conversations ───────────────────────────────────────────────────

    async def conversations_page(
        self,
        *,
        context: MemoryPrincipal,
        end_user_id: str,
        page: int,
        pagesize: int,
    ) -> ConversationsData:
        # Silent clamp — matches monolith behaviour exactly.
        page = max(1, page)
        page_size = max(1, min(pagesize, 100))

        uid = await self._resolve_user(context, end_user_id)
        items_raw, total = await self.repo.list_conversations_by_end_user(
            uid, workspace_id=context.workspace_id, tenant_id=context.tenant_id,
            page=page, page_size=page_size,
        )
        return ConversationsData(
            items=[ConversationItem(**item) for item in items_raw],
            total=total,
            page=PageInfo(
                page=page,
                pagesize=page_size,
                total=total,
                hasnext=(page * page_size) < total,
            ),
        )

    # ── T02: messages ────────────────────────────────────────────────────────

    async def messages_page(
        self,
        *,
        context: MemoryPrincipal,
        end_user_id: str,
        conversation_id: str,
        page: int,
        pagesize: int,
        keyword: str | None,
        start_date: int | None,
        end_date: int | None,
    ) -> MessagesData:
        _validate_date_window(start_date, end_date)
        start_at = epoch_ms_to_datetime(start_date)
        end_at = epoch_ms_to_datetime(end_date)
        end_at_exclusive = end_at + timedelta(milliseconds=1) if end_at is not None else None

        cid = _coerce_uuid(conversation_id)
        if cid is None:
            raise ProfileError(BizCode.INVALID_PARAMETER, "无效会话 ID")
        uid = await self._resolve_user(context, end_user_id)
        items_raw, total = await self.repo.page_messages_by_conversation(
            cid, end_user_id=uid, workspace_id=context.workspace_id, tenant_id=context.tenant_id,
            page=page,
            pagesize=pagesize,
            keyword=_normalize_keyword(keyword),
            start_at=start_at,
            end_at_exclusive=end_at_exclusive,
        )
        await self._resolve_upload_file_urls(items_raw, context)
        items = [
            MessageItem(
                id=row["id"],
                conversation_id=row["conversation_id"],
                role=row["role"],
                content=row["content"],
                status=row["status"],
                meta_data=row.get("meta_data") or {},
                created_at=datetime_to_epoch_ms(row["created_at"]) or 0,
                feedback_type=row.get("feedback_type"),
                feedback_content=row.get("feedback_content"),
                is_favorited=row.get("is_favorited"),
                version=row.get("version", 1),
                is_current=row.get("is_current", True),
                parent_message_id=row.get("parent_message_id"),
            )
            for row in items_raw
        ]
        return MessagesData(
            items=items,
            page=PageInfo(
                page=page,
                pagesize=pagesize,
                total=total,
                hasnext=(page * pagesize) < total,
            ),
        )

    async def _resolve_upload_file_urls(
        self, rows: list[dict[str, Any]], context: MemoryPrincipal
    ) -> None:
        """Fill ``meta_data.files[].url`` for locally uploaded attachments.

        Chat persists a ``local_file`` attachment as ``upload_file_id`` with a
        null ``url``. Ask file-service for the metadata of those ids scoped to
        the caller's tenant and workspace (completed files only), then build the
        same permanent URL the API uses for its own read surfaces. Enrichment is
        best effort: if file-service is unavailable, no URL is filled and the
        message page still returns.
        """

        if not self.runtime.file_service.enabled:
            return
        base_url = self.runtime.settings.file_local_server_url.rstrip("/")
        if not base_url:
            return

        wanted: dict[str, uuid.UUID] = {}
        for row in rows:
            meta = row.get("meta_data")
            files = meta.get("files") if isinstance(meta, dict) else None
            if not isinstance(files, list):
                continue
            for entry in files:
                if not isinstance(entry, dict) or entry.get("url"):
                    continue
                file_id = _upload_file_id(entry)
                if file_id is not None:
                    wanted.setdefault(str(file_id), file_id)
        if not wanted:
            return

        try:
            records = await self.runtime.file_service.get_metadata_batch(
                list(wanted.values()),
                tenant_id=context.tenant_id,
                workspace_id=context.workspace_id,
                actor_id=context.actor_id,
                actor_kind=context.actor_kind,
                completed_only=True,
            )
        except FileServiceError as exc:
            logger.warning(
                "working-memory attachment metadata lookup failed: error=%s", exc
            )
            return

        url_by_id: dict[str, str] = {}
        for record in records:
            record_id = _coerce_uuid(record.get("file_id"))
            if record_id is not None:
                url_by_id[str(record_id)] = (
                    f"{base_url}/storage/permanent/{record_id}"
                )
        if not url_by_id:
            return

        for row in rows:
            meta = row.get("meta_data")
            files = meta.get("files") if isinstance(meta, dict) else None
            if not isinstance(files, list):
                continue
            hydrated: list[Any] = []
            changed = False
            for entry in files:
                if isinstance(entry, dict) and not entry.get("url"):
                    file_id = _upload_file_id(entry)
                    url = url_by_id.get(str(file_id)) if file_id is not None else None
                    if url:
                        entry = {**entry, "url": url}
                        changed = True
                hydrated.append(entry)
            if changed and isinstance(meta, dict):
                row["meta_data"] = {**meta, "files": hydrated}

    # ── T03: sources ─────────────────────────────────────────────────────────

    async def source_stats(
        self, *, context: MemoryPrincipal, end_user_id: str
    ) -> list[SourceStatItem]:
        uid = await self._resolve_user(context, end_user_id)
        rows = await self.repo.working_memory_source_stats(
            uid, workspace_id=context.workspace_id, tenant_id=context.tenant_id
        )
        return [
            SourceStatItem(
                source=row["source"],
                message_count=row["message_count"],
                # Parity: the monolith serializes MAX(created_at) as-is (null
                # when every row in the group has a NULL created_at).
                latest_at=datetime_to_epoch_ms(row["latest_at"]),
            )
            for row in rows
        ]

    # ── T04: source_messages ─────────────────────────────────────────────────

    async def source_messages_page(
        self,
        *,
        context: MemoryPrincipal,
        end_user_id: str,
        source: str,
        page: int,
        pagesize: int,
        keyword: str | None,
        start_date: int | None,
        end_date: int | None,
    ) -> SourceMessagesData | None:
        """Paged messages for one API/MCP source.

        Returns ``None`` when ``source`` is unsupported: the monolith answers
        with a success envelope whose items are empty and whose msg is
        "unsupported source", so the handler owns that payload.
        """

        _validate_date_window(start_date, end_date)
        if source not in API_MCP_SOURCES:
            return None
        uid = await self._resolve_user(context, end_user_id)
        start_at = epoch_ms_to_datetime(start_date)
        end_at = epoch_ms_to_datetime(end_date)
        end_at_exclusive = end_at + timedelta(milliseconds=1) if end_at is not None else None

        items_raw, total = await self.repo.page_messages_by_source(
            uid,
            source,
            workspace_id=context.workspace_id,
            tenant_id=context.tenant_id,
            page=page,
            pagesize=pagesize,
            keyword=_normalize_keyword(keyword),
            start_at=start_at,
            end_at_exclusive=end_at_exclusive,
        )
        items = [
            SourceMessageItem(
                role=row["role"],
                content=row["content"],
                message_seq=row["message_seq"],
                created_at=datetime_to_epoch_ms(row["created_at"]) or 0,
                dialog_at=_parse_dialog_at_to_ms(row["dialog_at"]),
            )
            for row in items_raw
        ]
        return SourceMessagesData(
            items=items,
            source=source,
            page=PageInfo(
                page=page,
                pagesize=pagesize,
                total=total,
                hasnext=(page * pagesize) < total,
            ),
        )
