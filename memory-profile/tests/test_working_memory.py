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

    for method, args in (
        (handler.get_conversations, (1, 20)),
        (handler.get_messages, (str(CONVERSATION), 1, 20, None, None, None)),
        (handler.get_sources, ()),
        (handler.get_source_messages, ("mcp", 1, 20, None, None, None)),
    ):
        result = asyncio.run(method(CONTEXT, str(ORIGIN), *args))
        assert result.status_code == 200
        assert json.loads(result.body)["code"] == BizCode.USER_NOT_FOUND


def test_detail_uses_the_resolved_user_for_reads_and_generation():
    service = ConversationDetailService(SimpleNamespace(postgres=None, task_bridge=None))
    service.users.resolve_in_workspace = AsyncMock(return_value=SimpleNamespace(id=TARGET))
    service.repo.read = AsyncMock(return_value={"updated_at": None, "detail_id": None, "write_cursor": 9})
    service._generate_detail = AsyncMock()

    asyncio.run(service.detail(CONTEXT, str(ORIGIN), str(CONVERSATION)))

    service.users.resolve_in_workspace.assert_awaited_once_with(ORIGIN, CONTEXT.workspace_id)
    service.repo.read.assert_awaited_once_with(CONTEXT.workspace_id, CONTEXT.tenant_id, TARGET, CONVERSATION)
    service._generate_detail.assert_awaited_once_with(
        workspace_id=CONTEXT.workspace_id,
        tenant_id=CONTEXT.tenant_id,
        actor_id=CONTEXT.actor_id,
        end_user_id=TARGET,
        conversation_id=CONVERSATION,
        source_version=(9, None),
    )
