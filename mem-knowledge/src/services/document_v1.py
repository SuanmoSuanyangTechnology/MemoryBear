"""Document configuration commands over the shared file and configuration repositories."""

from asyncio import to_thread
from copy import deepcopy
from hashlib import sha256
from typing import Any, cast
from uuid import UUID, uuid4

from error_core.messages import code_catalog
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.dependencies import Principal
from ..api.schemas.document_v1 import ProcessingDispatchResult
from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..models.owned import Document, Knowledge
from ..parser_configuration import DocumentConfiguration, Scope, from_api, new_configuration, to_api
from ..parser_configuration.api import configuration_error
from ..parser_configuration.conversion import get_path
from ..parser_configuration.entities import ConfigurationError, KnowledgeConfiguration
from ..repositories.parser_configuration import (
    ParserConfigurationRepository,
    document_configuration,
    knowledge_configuration,
)
from ..repositories.reference import ReferenceRepository
from ..tasks.dispatch import TaskDispatcher
from . import document as shared
from . import file as file_service
from . import knowledge as knowledge_service
from .chunk_policy import (
    confirm_pending_document,
    inherit_pending_chunking,
    inherited_configuration,
    validate_document_chunk_mode,
)
from .document_models import DOCUMENT_MEDIA_FIELDS, load_workspace_media_models_async
from .document_processing import document_media_field
from .document_upload_policy import validate_document_upload_extension
from .knowledge_file_storage import generate_kb_file_key
from .knowledge_model_validation import (
    validate_requested_knowledge_model_availability,
    validate_requested_knowledge_models,
)


async def require_knowledge(db: AsyncSession, kb_id: UUID, principal: Principal) -> Knowledge:
    knowledge = await knowledge_service.get_knowledge(db, kb_id, principal)
    if knowledge is None or knowledge.status == 2:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
    return knowledge


async def get_document(db: AsyncSession, document_id: UUID, principal: Principal) -> Document:
    document = await shared.get_document(db, document_id, principal)
    if document is None:
        raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
    await require_knowledge(db, cast(UUID, document.kb_id), principal)
    return document


def document_to_data(
    document: Document, configuration: DocumentConfiguration | None = None,
) -> dict[str, Any]:
    effective = configuration or document_configuration(document)
    data = shared.document_to_data(document, effective)
    data.pop("parser_config")
    data["processing_configuration"] = to_api(effective)
    return data


async def document_detail_data(
    db: AsyncSession, document: Document, principal: Principal,
) -> dict[str, Any]:
    return await shared.document_detail_data(db, document, principal, project=document_to_data)


def document_preset(knowledge: KnowledgeConfiguration) -> DocumentConfiguration:
    values = new_configuration(Scope.DOCUMENT).model_dump()
    for name in values.keys() - {"extras"}:
        if hasattr(knowledge, name):
            values[name] = deepcopy(getattr(knowledge, name))
    values["chunk_method"] = knowledge.chunk_method or "custom"
    values["auto_questions"] = knowledge.auto_questions or 0
    return DocumentConfiguration.model_validate(values)


def merge_configuration(
    current: DocumentConfiguration,
    nested: dict[str, Any],
    knowledge: KnowledgeConfiguration,
) -> DocumentConfiguration:
    try:
        config = cast(DocumentConfiguration, from_api(nested, current))
        if knowledge.index_strategy == "wiki" and config.auto_questions:
            raise ConfigurationError("wiki_qa_conflict", "auto_questions")
        return config
    except ConfigurationError as exc:
        raise configuration_error(exc) from None


async def validate_models(
    db: AsyncSession,
    configuration: DocumentConfiguration,
    knowledge: KnowledgeConfiguration,
    principal: Principal,
    runtime: ProcessRuntime,
    filename: str,
) -> None:
    models = {
        field_name: getattr(configuration, f"{kind}_model_id") or (
            getattr(knowledge, field_name) if configuration.multimodal_enabled else None
        )
        for kind, field_name in DOCUMENT_MEDIA_FIELDS.items()
    }
    await validate_requested_knowledge_models(db, models, principal.tenant_id)
    # 空间回退不写入文档，只检查本文件实际使用的默认模型，避免无关的失效渠道阻塞上传。
    field = document_media_field(filename)
    if configuration.multimodal_enabled and models[field] is None:
        workspace = await ReferenceRepository.get_workspace(db, principal.workspace_id)
        if workspace is not None:
            defaults = await load_workspace_media_models_async(
                db, configuration, knowledge, workspace,
            )
            if field in defaults:
                models[field] = defaults[field].model_config_id
    await validate_requested_knowledge_model_availability(models, principal, runtime.model_runtime)


async def patch_document_configuration(
    db: AsyncSession, document_id: UUID, nested: dict[str, Any],
    principal: Principal, runtime: ProcessRuntime,
) -> Document:
    document = await shared.get_document(db, document_id, principal)
    if document is None:
        raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
    owner = await require_knowledge(db, cast(UUID, document.kb_id), principal)
    knowledge = knowledge_configuration(owner)
    current = document_configuration(document)
    initial = current
    if document.chunk_policy_pending:
        preset = await inherited_configuration(db, owner.id, knowledge)
        initial = inherit_pending_chunking(current, preset)
    proposed = merge_configuration(initial, nested, knowledge)
    await validate_document_chunk_mode(
        db, owner.id, knowledge, proposed,
        current=None if document.chunk_policy_pending else current,
    )
    # 渠道检查可能访问模型服务，必须在文档条件更新之前完成。
    await validate_models(db, proposed, knowledge, principal, runtime, document.file_name)
    # 空分组和关键词等辅助参数不代表已选择切分规则。0 是有效的重叠量和问题数。
    selects_group = any(
        get_path(nested, path, None) is not None
        for path in (
            "chunking.method", "chunking.max_tokens", "chunking.overlap_tokens",
            "chunking.delimiters", "chunking.parent.mode", "chunking.parent.max_tokens",
            "chunking.parent.delimiters", "qa.questions_per_chunk", "parsing.document_kind",
        )
    )
    saved = await db.run_sync(
        lambda session: ParserConfigurationRepository(session).update_document_configuration(
            document, owner, current, knowledge, proposed, confirm_group=selects_group,
        )
    )
    if not saved:
        raise KnowledgeError.from_code("KB_CONFLICT", diagnostic="configuration changed")
    return document


async def prepare_rechunk(
    db: AsyncSession,
    document_id: UUID,
    principal: Principal,
) -> shared.ParseDocumentSnapshot:
    document = await get_document(db, document_id, principal)
    file = await file_service.get_file(
        db,
        cast(UUID, document.file_id),
        principal,
        cast(UUID, document.kb_id),
    )
    if file is None:
        raise KnowledgeError.from_code("KB_FILE_NOT_FOUND")
    if not file.file_key or not str(file.file_key).strip():
        raise KnowledgeError.from_code("KB_FILE_STORAGE_KEY_MISSING")
    snapshot = shared.ParseDocumentSnapshot(
        document_id,
        str(file.file_key),
        str(file.file_name),
        cast(UUID, document.kb_id) if document_configuration(document).doc_type == "qa" else None,
    )
    if document.chunk_policy_pending:
        await confirm_pending_document(db, document)
        await db.commit()
    return snapshot


def processing_from_dispatch(result: shared.ParseDispatchResult, locale: str) -> dict[str, Any]:
    task_id = None
    if result.task_id:
        try:
            parsed = UUID(result.task_id)
            task_id = str(parsed) if parsed.int else None
        except (ValueError, TypeError, AttributeError):
            pass
    if result.error is not None:
        status = (
            "dispatch_failed"
            if result.publication in {"not_attempted", "not_published"}
            else "dispatch_unknown"
        )
    elif result.publication == "published":
        status = "submitted" if task_id else "dispatch_unknown"
    else:
        status = "already_processing"
    data: dict[str, Any] = {"status": status}
    if task_id and status != "dispatch_failed":
        data["task_id"] = task_id
    if status in {"dispatch_failed", "dispatch_unknown"}:
        code = (
            "KB_TASK_DISPATCH_FAILED" if status == "dispatch_failed" else "KB_TASK_DISPATCH_UNKNOWN"
        )
        data["error"] = {"code": code, "message": code_catalog(locale)[code]}
    return ProcessingDispatchResult.model_validate(data).model_dump(mode="json", exclude_none=True)


async def dispatch_processing(
    runtime: ProcessRuntime,
    snapshot: shared.ParseDocumentSnapshot,
    locale: str,
) -> dict[str, Any]:
    result = await shared.claim_and_dispatch_parse(
        runtime,
        TaskDispatcher(runtime=runtime, classify_preparation_errors=True),
        snapshot,
        preserve_unknown=True,
    )
    return processing_from_dispatch(result, locale)


async def prepare_upload(
    db: AsyncSession,
    kb_id: UUID,
    parent_id: UUID,
    filename: str,
    content: bytes,
    nested: dict[str, Any],
    principal: Principal,
    runtime: ProcessRuntime,
) -> file_service.UploadPlan:
    extension = validate_document_upload_extension(filename)
    knowledge = await require_knowledge(db, kb_id, principal)
    await file_service.require_parent_folder(db, kb_id, parent_id, principal)
    preset = await inherited_configuration(db, kb_id, knowledge_configuration(knowledge))
    configuration = merge_configuration(document_preset(preset), nested, preset)
    await validate_document_chunk_mode(db, kb_id, preset, configuration)
    await validate_models(db, configuration, preset, principal, runtime, filename)
    file_id = uuid4()
    return file_service.UploadPlan(
        file_id=file_id,
        file_key=generate_kb_file_key(kb_id, file_id, extension),
        kb_id=kb_id,
        parent_id=parent_id,
        created_by=principal.actor_id,
        file_name=filename,
        file_ext=extension,
        file_size=len(content),
        parser_id=str(knowledge.parser_id),
        configuration=configuration,
        digest=(await to_thread(sha256, content)).hexdigest(),
    )
