"""知识库按普通（含 QA）和父子两组冻结分块方式。"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ..errors import KnowledgeError
from ..models.owned import Knowledge, PermissionType
from ..parser_configuration import DocumentConfiguration, KnowledgeConfiguration
from ..repositories.parser_configuration import (
    ParserConfigurationRepository,
    document_chunk_groups,
    knowledge_configuration,
)


async def _parent_child_mode(
    db: AsyncSession, kb_id: UUID, config: KnowledgeConfiguration,
) -> bool | None:
    if config.chunk_method is not None:
        return config.chunk_method == "parent_child"
    # QA 导入和旧上传入口可能没有初始化库级策略。只在空库允许自由选组。
    groups = await document_chunk_groups(db, kb_id)
    if not groups:
        return None
    if None in groups or len(groups) != 1:
        raise KnowledgeError.from_code("KB_DOCUMENT_CHUNK_MODE_CHANGE_FORBIDDEN")
    return next(iter(groups))


async def effective_parent_child_mode(db: AsyncSession, owner: Knowledge) -> bool | None:
    if owner.permission_id == PermissionType.Share:
        owner = await db.run_sync(
            lambda session: ParserConfigurationRepository(session).effective_owner(owner.id)
        )
    if owner.configuration is None:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_PARSER_CONFIG_INVALID")
    return await _parent_child_mode(db, owner.id, knowledge_configuration(owner))


async def validate_chunk_method(
    db: AsyncSession, kb_id: UUID, config: KnowledgeConfiguration, method: str | None,
) -> None:
    mode = await _parent_child_mode(db, kb_id, config)
    if mode is not None and (method is None or mode != (method == "parent_child")):
        raise KnowledgeError.from_code("KB_DOCUMENT_CHUNK_MODE_CHANGE_FORBIDDEN")


async def validate_document_chunk_mode(
    db: AsyncSession,
    kb_id: UUID,
    knowledge: KnowledgeConfiguration,
    document: DocumentConfiguration,
    *,
    current: DocumentConfiguration | None = None,
) -> None:
    if (
        current is not None
        and document.chunk_method == current.chunk_method
        and document.doc_type == current.doc_type
    ):
        return
    if document.doc_type == "qa" and document.chunk_method == "parent_child":
        raise KnowledgeError.from_code("KB_DOCUMENT_CHUNK_MODE_CHANGE_FORBIDDEN")
    await validate_chunk_method(db, kb_id, knowledge, document.chunk_method)
