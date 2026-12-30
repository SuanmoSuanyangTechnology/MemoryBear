"""知识库按普通（含 QA）和父子两组冻结分块方式。"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ..errors import KnowledgeError
from ..models.owned import Document, Knowledge, PermissionType
from ..parser_configuration import ConfigurationError, DocumentConfiguration, KnowledgeConfiguration
from ..parser_configuration.fields import Scope, fields_for
from ..repositories.parser_configuration import (
    ParserConfigurationRepository,
    document_chunk_groups,
    document_configuration,
    knowledge_configuration,
)


def with_inherited_method(
    config: KnowledgeConfiguration, groups: set[bool | None],
) -> KnowledgeConfiguration:
    """读取时不猜测混合或损坏数据的分组，也不改写存量记录。"""
    if config.chunk_method is not None or groups not in ({True}, {False}):
        return config
    parent = True in groups
    return config.model_copy(update={
        "chunk_method": "parent_child" if parent else "custom",
        "auto_questions": 0 if parent else config.auto_questions or 0,
    })


async def inherited_configuration(
    db: AsyncSession, kb_id: UUID, config: KnowledgeConfiguration, *, for_placeholder: bool = False,
) -> KnowledgeConfiguration:
    if config.chunk_method is not None:
        return config
    groups = await document_chunk_groups(db, {kb_id}, for_placeholder=for_placeholder)
    return with_inherited_method(config, groups.get(kb_id, set()))


async def effective_parent_child_mode(db: AsyncSession, owner: Knowledge) -> bool | None:
    if owner.permission_id == PermissionType.Share:
        try:
            owner = await db.run_sync(
                lambda session: ParserConfigurationRepository(session).effective_owner(owner.id)
            )
        except ConfigurationError as exc:
            raise KnowledgeError.from_code("KB_SHARE_SOURCE_UNAVAILABLE") from exc
        if owner.status == 2:
            raise KnowledgeError.from_code("KB_SHARE_SOURCE_UNAVAILABLE")
    if owner.configuration is None:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_PARSER_CONFIG_INVALID")
    config = await inherited_configuration(db, owner.id, knowledge_configuration(owner))
    return None if config.chunk_method is None else config.chunk_method == "parent_child"


async def validate_chunk_method(
    db: AsyncSession, kb_id: UUID, config: KnowledgeConfiguration, method: str | None,
) -> None:
    if config.chunk_method is None:
        groups = (await document_chunk_groups(db, {kb_id})).get(kb_id, set())
        if not groups or (method is not None and groups == {method == "parent_child"}):
            return
        raise KnowledgeError.from_code("KB_DOCUMENT_CHUNK_MODE_CHANGE_FORBIDDEN")
    if method is None or (config.chunk_method == "parent_child") != (method == "parent_child"):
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


def inherit_pending_chunking(
    document: DocumentConfiguration, knowledge: KnowledgeConfiguration,
) -> DocumentConfiguration:
    if knowledge.chunk_method is None:
        return document
    values = {
        spec.column: getattr(knowledge, spec.column)
        for spec in fields_for(Scope.DOCUMENT)
        if spec.api_path.startswith("chunking.") or spec.column == "auto_questions"
    }
    return document.model_copy(update=values)


async def confirm_pending_document(
    db: AsyncSession, document: Document, *, expected: DocumentConfiguration | None = None,
) -> None:
    """直接解析或手工创建首块时，将旧上传的占位配置确认为当前库的分组。"""
    if not document.chunk_policy_pending:
        return
    owner = await db.get(Knowledge, document.kb_id)
    if owner is None or owner.status == 2:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
    knowledge = knowledge_configuration(owner)
    current = document_configuration(document)
    preset = await inherited_configuration(db, owner.id, knowledge)
    proposed = inherit_pending_chunking(current, preset)
    if expected is not None and proposed != expected:
        raise KnowledgeError.from_code("KB_CONFLICT")
    await validate_document_chunk_mode(db, owner.id, knowledge, proposed)
    saved = await db.run_sync(
        lambda session: ParserConfigurationRepository(session).update_document_configuration(
            document, owner, current, knowledge, proposed,
        )
    )
    if not saved:
        raise KnowledgeError.from_code("KB_CONFLICT")
