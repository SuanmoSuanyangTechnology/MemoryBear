"""Regression tests for the shared working-memory read surface."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from src.common.errors import BizCode
from src.modules.working_memory.handler import WorkingMemoryHandler
from src.services.conversation_detail import ConversationDetailService
from src.services.working_memory import WorkingMemoryService

CONTEXT = SimpleNamespace(workspace_id=UUID(int=1), tenant_id=UUID(int=2), actor_id=UUID(int=3))
ORIGIN, TARGET, CONVERSATION = UUID(int=4), UUID(int=5), UUID(int=6)


def test_unsupported_source_keeps_legacy_empty_page_without_a_user_lookup():
    service = WorkingMemoryService(SimpleNamespace(postgres=None))
    service.users.resolve_in_workspace = AsyncMock()
    handler = WorkingMemoryHandler(service=service)

    result = asyncio.run(handler.get_source_messages(
        CONTEXT, str(ORIGIN), "unsupported", 1, 20, None, None, None,
    ))

    assert result.msg == "unsupported source"
    assert result.data.items == []
    assert result.data.page.total == 0
    service.users.resolve_in_workspace.assert_not_called()


def test_user_errors_keep_the_legacy_envelope_across_read_handlers():
    service = WorkingMemoryService(SimpleNamespace(postgres=None))
    service.users.resolve_in_workspace = AsyncMock(return_value=None)
    handler = WorkingMemoryHandler(service=service)
    detail_service = ConversationDetailService(SimpleNamespace(postgres=None, task_bridge=None))
    detail_service.users.resolve_in_workspace = AsyncMock(return_value=None)
    detail_service.repo.read = AsyncMock()
    handler.detail_service = detail_service

    for method, args in (
        (handler.get_conversations, (1, 20)),
        (handler.get_messages, (str(CONVERSATION), 1, 20, None, None, None)),
        (handler.get_sources, ()),
        (handler.get_source_messages, ("mcp", 1, 20, None, None, None)),
        (handler.get_detail, (str(CONVERSATION),)),
    ):
        result = asyncio.run(method(CONTEXT, str(ORIGIN), *args))
        assert result.status_code == 200
        payload = json.loads(result.body)
        assert payload["code"] == BizCode.USER_NOT_FOUND
        assert payload["msg"] == "用户不存在或不属于当前工作区"
    detail_service.repo.read.assert_not_awaited()


def test_existing_detail_without_updated_at_is_returned_without_regeneration():
    service = ConversationDetailService(SimpleNamespace(postgres=None, task_bridge=None))
    service.users.resolve_in_workspace = AsyncMock(return_value=SimpleNamespace(id=TARGET))
    service.repo.read = AsyncMock(return_value={
        "updated_at": None,
        "detail_id": ORIGIN,
        "write_cursor": 9,
        "theme": "已保存的主题",
        "question": ["已保存的问题"],
        "summary": "已保存的总结",
        "takeaways": ["已保存的结论"],
        "info_score": 87,
    })
    service._generate_detail = AsyncMock()

    result = asyncio.run(service.detail(CONTEXT, str(ORIGIN), str(CONVERSATION)))

    assert result.theme == "已保存的主题"
    assert result.summary == "已保存的总结"
    assert result.info_score == 87
    service.repo.read.assert_awaited_once_with(
        CONTEXT.workspace_id, CONTEXT.tenant_id, TARGET, CONVERSATION
    )
    service._generate_detail.assert_not_awaited()


def test_detail_uses_the_resolved_user_for_reads_and_generation():
    service = ConversationDetailService(SimpleNamespace(postgres=None, task_bridge=None))
    service.users.resolve_in_workspace = AsyncMock(return_value=SimpleNamespace(id=TARGET))
    service.repo.read = AsyncMock(
        return_value={"updated_at": None, "detail_id": None, "write_cursor": 9}
    )
    service._generate_detail = AsyncMock()

    asyncio.run(service.detail(CONTEXT, str(ORIGIN), str(CONVERSATION)))

    service.users.resolve_in_workspace.assert_awaited_once_with(ORIGIN, CONTEXT.workspace_id)
    service.repo.read.assert_awaited_once_with(
        CONTEXT.workspace_id, CONTEXT.tenant_id, TARGET, CONVERSATION
    )
    service._generate_detail.assert_awaited_once_with(
        workspace_id=CONTEXT.workspace_id,
        tenant_id=CONTEXT.tenant_id,
        actor_id=CONTEXT.actor_id,
        end_user_id=TARGET,
        conversation_id=CONVERSATION,
        source_version=(9, None),
    )
