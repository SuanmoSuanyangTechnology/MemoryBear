"""Knowledge business behavior copied from the legacy async service."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from redbear_model import ModelProfile
from sqlalchemy import or_, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.dependencies import Principal
from ..api.query_validation import parse_uuid_filter
from ..api.schemas.knowledge import (
    KnowledgeCreate,
    KnowledgeUpdate,
    ModelConfigSummary,
    UserSummary,
)
from ..errors import KnowledgeError, public_text
from ..errors.model_errors import MODEL_FIELD_ROLES, ModelFailure, model_error
from ..models.owned import Knowledge, KnowledgeType, PermissionType
from ..models.references import ModelBase, ModelConfig, ModelProvider, User
from ..parser_configuration import KnowledgeConfiguration, to_legacy, to_runtime
from ..parser_configuration.api import patch_configuration
from ..parser_configuration.legacy import update_knowledge_configuration
from ..rag.knowledge_graph.config import GraphPipeline
from ..repositories import knowledge as knowledge_repository
from ..repositories.chunk_builds import switch_embedding_index
from ..repositories.knowledge_share import (
    get_knowledgeshare_by_id_async,
    get_knowledgeshare_by_target_kb_id_in_source_workspace_async,
)
from ..repositories.parser_configuration import (
    AsyncParserConfigurationRepository,
    ParserConfigurationRepository,
    knowledge_configuration,
)
from ..repositories.reference import ReferenceRepository
from ..repositories.wiki.deliveries import clear_deliveries_for_knowledge
from ..utils.datetime_utils import to_timestamp_ms, utcnow_naive
from .chunk_policy import validate_chunk_method
from .folder_hierarchy import validate_knowledge_hierarchy
from .knowledge_model_validation import (
    matches_knowledge_model_field,
    validate_requested_knowledge_models,
)
from .legacy_projection import project_knowledge
from .write_validation import validate_write_fields

if TYPE_CHECKING:
    from .document import ParseDocumentSnapshot

logger = logging.getLogger(__name__)

_SHARE_MIRRORED_MODEL_FIELDS = (
    ("embedding_id", "embedding"),
    ("reranker_id", "reranker"),
    ("llm_id", "llm"),
    ("image2text_id", "image2text"),
    ("audio2text_id", "audio2text"),
    ("video2text_id", "video2text"),
)
_SHARED_STATUS_UPDATE_FIELDS = frozenset({"status"})
_SHARED_STATUS_VALUES = frozenset({1, 2})
_WORKSPACE_MEDIA_MODEL_FIELDS = {
    "image2text_id": "vision",
    "audio2text_id": "audio",
    "video2text_id": "video",
}


@dataclass(frozen=True)
class KnowledgeSnapshot:
    id: uuid.UUID
    workspace_id: uuid.UUID
    parser_config: dict[str, Any]


def knowledge_snapshot(knowledge: Knowledge) -> KnowledgeSnapshot:
    return KnowledgeSnapshot(
        id=knowledge.id,
        workspace_id=knowledge.workspace_id,
        parser_config=to_runtime(knowledge_configuration(knowledge)),
    )


def _not_found(code: str = "KB_KNOWLEDGE_NOT_FOUND") -> KnowledgeError:
    return KnowledgeError.from_code(code)


def _conflict(knowledge_name: str) -> KnowledgeError:
    return KnowledgeError.from_code(
        "KB_KNOWLEDGE_NAME_EXISTS",
        params={"knowledge_name": public_text(knowledge_name)},
    )


def _reference_not_found(code: str) -> KnowledgeError:
    return KnowledgeError.from_code(code)


def _as_uuid(value: object) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _enum_value(value: object) -> str:
    return str(getattr(value, "value", value)).lower()


def _workspace_media_model_is_compatible(
    field_name: str,
    model: ModelConfig,
    tenant_id: uuid.UUID,
) -> bool:
    provider = _enum_value(model.provider)
    accessible = model.tenant_id == tenant_id or (
        provider == ModelProvider.SPEEDBEAR.value and bool(model.is_public)
    )
    if not bool(model.is_active) or not accessible:
        return False
    # 三新列为权威源（契约 v2 单一口径；旧列仅回滚窗口读侧兜底，与 _model_summary 同源）
    profile = ModelProfile.from_stored_fields(
        model_id=model.id,
        tenant_id=model.tenant_id,
        type=model.type,
        provider=model.provider,
        input_modalities=model.input_modalities or (),
        output_modalities=model.output_modalities or (),
        features=model.features or (),
        capabilities=model.capability or (),
        is_omni=bool(model.is_omni),
    )
    return field_name in _WORKSPACE_MEDIA_MODEL_FIELDS and matches_knowledge_model_field(
        field_name, profile, provider,
    )


async def _inherit_workspace_media_models(
    db: AsyncSession,
    create_data: KnowledgeCreate | KnowledgeConfiguration,
    knowledge: KnowledgeCreate | KnowledgeConfiguration,
    workspace,
) -> None:
    pending: dict[str, uuid.UUID] = {}
    for field_name, workspace_field in _WORKSPACE_MEDIA_MODEL_FIELDS.items():
        if getattr(create_data, field_name) is not None:
            continue
        raw_model_id = getattr(workspace, workspace_field, None)
        if raw_model_id is None:
            continue
        try:
            pending[field_name] = _as_uuid(raw_model_id)
        except (TypeError, ValueError, AttributeError):
            logger.warning(
                "Skip invalid workspace media model reference: workspace_id=%s field=%s",
                workspace.id,
                workspace_field,
            )

    if not pending:
        return

    models = await ReferenceRepository.get_model_configs(
        db,
        list(dict.fromkeys(pending.values())),
    )
    models_by_id = {model.id: model for model in models}
    for field_name, model_id in pending.items():
        model = models_by_id.get(model_id)
        if model is not None and _workspace_media_model_is_compatible(
            field_name,
            model,
            workspace.tenant_id,
        ):
            setattr(knowledge, field_name, model_id)
            continue
        logger.warning(
            "Skip incompatible workspace media model: workspace_id=%s field=%s model_id=%s",
            workspace.id,
            _WORKSPACE_MEDIA_MODEL_FIELDS[field_name],
            model_id,
        )


def build_knowledge_list_filters(
    principal: Principal,
    *,
    parent_id: uuid.UUID | None,
    keywords: str | None,
    kb_ids: str | None,
    status: int | None = None,
) -> list:
    filters = [Knowledge.workspace_id == principal.workspace_id]
    if keywords:
        filters.append(
            or_(
                Knowledge.name.ilike(f"%{keywords}%"),
                Knowledge.description.ilike(f"%{keywords}%"),
            )
        )
    parsed_ids = parse_uuid_filter(kb_ids, field="kb_ids")
    if parsed_ids:
        filters.append(Knowledge.id.in_(parsed_ids))
    else:
        filters.append(
            Knowledge.parent_id
            == (parent_id if parent_id is not None else principal.workspace_id)
        )
    if status is not None:
        filters.append(Knowledge.status == status)
    elif not kb_ids:
        filters.append(Knowledge.status != 2)
    filters.append(Knowledge.permission_id != PermissionType.Memory)
    return filters


def _user_summary(user: User, current_workspace_name: str | None) -> UserSummary:
    return UserSummary(
        id=user.id,
        username=user.username,
        email=user.email,
        is_active=user.is_active,
        is_superuser=user.is_superuser,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
        current_workspace_id=user.current_workspace_id,
        current_workspace_name=current_workspace_name,
        preferred_language=user.preferred_language,
        phone=user.phone,
    )


def _model_summary(
    model: ModelConfig,
    model_base: ModelBase | None,
) -> ModelConfigSummary:
    # 三新列为权威源（契约 v2 单一口径；旧列仅作回滚窗口读侧兜底，M10 随列删）
    profile = ModelProfile.from_stored_fields(
        model_id=model.id,
        tenant_id=model.tenant_id,
        type=model.type,
        provider=model.provider,
        input_modalities=model.input_modalities or (),
        output_modalities=model.output_modalities or (),
        features=model.features or (),
        capabilities=model.capability or (),
        is_omni=bool(model.is_omni),
    )
    return ModelConfigSummary(
        id=model.id,
        name=model.name,
        display_name=model.display_name,
        type=model.type,
        logo=model.logo,
        description=model.description,
        provider=model.provider,
        config=model.config,
        is_active=model.is_active,
        is_public=model.is_public,
        load_balance_strategy=model.load_balance_strategy,
        input_modalities=[str(modality.value) for modality in profile.input_modalities],
        output_modalities=[str(modality.value) for modality in profile.output_modalities],
        features=[str(feature.value) for feature in profile.features],
        model_id=model.model_id,
        created_at=model.created_at,
        updated_at=model.updated_at,
        is_deprecated=bool(model_base and model_base.is_deprecated),
    )


async def knowledge_to_data(
    db: AsyncSession,
    knowledge: Knowledge,
) -> dict[str, Any]:
    user = await ReferenceRepository.get_user(db, knowledge.created_by)
    if user is None:
        raise _reference_not_found("KB_KNOWLEDGE_CREATOR_NOT_FOUND")
    current_workspace = None
    if user.current_workspace_id is not None:
        current_workspace = await ReferenceRepository.get_workspace(
            db,
            user.current_workspace_id,
        )

    model_ids = [
        model_id
        for model_id in (
            knowledge.embedding_id,
            knowledge.reranker_id,
            knowledge.llm_id,
            knowledge.image2text_id,
            knowledge.audio2text_id,
            knowledge.video2text_id,
        )
        if model_id is not None
    ]
    models = await ReferenceRepository.get_model_configs(db, model_ids)
    models_by_id = {model.id: model for model in models}
    base_ids = [model.model_id for model in models if model.model_id is not None]
    model_bases = await ReferenceRepository.get_model_bases(db, base_ids)
    bases_by_id = {model_base.id: model_base for model_base in model_bases}

    created_user = _user_summary(
        user,
        current_workspace.name if current_workspace else None,
    )
    summaries = {}
    for id_field, model_field in _SHARE_MIRRORED_MODEL_FIELDS:
        model_id = getattr(knowledge, id_field)
        model = models_by_id.get(model_id)
        summaries[model_field] = (
            _model_summary(model, bases_by_id.get(model.model_id)) if model else None
        )

    return project_knowledge(knowledge, created_user, summaries).model_dump(mode="json")


async def build_knowledge_detail_data(
    db: AsyncSession,
    knowledge: Knowledge,
) -> dict[str, Any]:
    data = await knowledge_to_data(db, knowledge)
    if knowledge.permission_id != PermissionType.Share:
        return data
    share = await get_knowledgeshare_by_id_async(db, knowledge.id)
    if share is None:
        return data
    source = await knowledge_repository.get_knowledge_by_id_async(db, share.source_kb_id)
    if source is None or source.status == 2:
        return data
    source_data = await knowledge_to_data(db, source)
    for id_field, model_field in _SHARE_MIRRORED_MODEL_FIELDS:
        data[id_field] = source_data[id_field]
        data[model_field] = source_data[model_field]
    return data


async def _build_folder_trees(
    db: AsyncSession,
    items: list[Knowledge],
    workspace_id: uuid.UUID,
    status: int | None = None,
    *,
    project: Callable[[AsyncSession, Knowledge], Awaitable[dict[str, Any]]] = knowledge_to_data,
) -> list[dict[str, Any]]:
    folder_ids = [item.id for item in items if item.type == KnowledgeType.FOLDER]
    if not folder_ids:
        return [await project(db, item) for item in items]

    children_by_parent: dict[uuid.UUID, list[Knowledge]] = {}
    pending_parent_ids = list(folder_ids)
    visited_parent_ids: set[uuid.UUID] = set()
    all_folder_ids = list(folder_ids)
    while pending_parent_ids:
        current_parent_ids = [
            parent_id
            for parent_id in pending_parent_ids
            if parent_id not in visited_parent_ids
        ]
        if not current_parent_ids:
            break
        visited_parent_ids.update(current_parent_ids)
        children = await knowledge_repository.get_knowledges_by_parent_ids_async(
            db,
            current_parent_ids,
            workspace_id,
            status=status,
        )
        pending_parent_ids = []
        for child in children:
            if project is knowledge_to_data and child.is_qa:
                continue
            children_by_parent.setdefault(child.parent_id, []).append(child)
            if child.type == KnowledgeType.FOLDER:
                all_folder_ids.append(child.id)
                pending_parent_ids.append(child.id)

    knowledge_ids_by_folder: dict[uuid.UUID, set[uuid.UUID]] = {}

    def collect(folder_id: uuid.UUID, ancestors: set[uuid.UUID]) -> set[uuid.UUID]:
        if folder_id in knowledge_ids_by_folder:
            return knowledge_ids_by_folder[folder_id]
        if folder_id in ancestors:
            return set()
        knowledge_ids = {folder_id}
        next_ancestors = ancestors | {folder_id}
        for child in children_by_parent.get(folder_id, []):
            if child.id in next_ancestors:
                continue
            knowledge_ids.add(child.id)
            if child.type == KnowledgeType.FOLDER:
                knowledge_ids.update(collect(child.id, next_ancestors))
        knowledge_ids_by_folder[folder_id] = knowledge_ids
        return knowledge_ids

    for folder_id in dict.fromkeys(all_folder_ids):
        collect(folder_id, set())
    counted_ids = list(
        {
            knowledge_id
            for knowledge_ids in knowledge_ids_by_folder.values()
            for knowledge_id in knowledge_ids
        }
    )
    document_counts = await knowledge_repository.get_document_counts_by_knowledge_ids_async(
        db,
        counted_ids,
    )
    folder_counts = {
        folder_id: sum(document_counts.get(knowledge_id, 0) for knowledge_id in ids)
        for folder_id, ids in knowledge_ids_by_folder.items()
    }

    async def build_item(
        item: Knowledge,
        ancestors: set[uuid.UUID],
    ) -> dict[str, Any]:
        data = await project(db, item)
        if item.id in folder_counts:
            data["doc_num"] = folder_counts[item.id]
        if item.type == KnowledgeType.FOLDER:
            next_ancestors = ancestors | {item.id}
            data["children"] = [
                await build_item(child, next_ancestors)
                for child in children_by_parent.get(item.id, [])
                if child.id not in next_ancestors
            ]
        return data

    return [await build_item(item, set()) for item in items]


async def list_knowledges(
    db: AsyncSession,
    principal: Principal,
    *,
    parent_id: uuid.UUID | None,
    page: int,
    pagesize: int,
    orderby: str | None,
    desc: bool,
    keywords: str | None,
    kb_ids: str | None,
    status: int | None = None,
    project: Callable[[AsyncSession, Knowledge], Awaitable[dict[str, Any]]] = knowledge_to_data,
) -> tuple[int, list[dict[str, Any]]]:
    filters = build_knowledge_list_filters(
        principal,
        parent_id=parent_id,
        keywords=keywords,
        kb_ids=kb_ids,
        status=status,
    )
    if project is knowledge_to_data:
        filters.append(Knowledge.type.is_distinct_from("QA"))
    total, items = await knowledge_repository.get_knowledges_paginated_async(
        db,
        filters,
        page,
        pagesize,
        orderby,
        desc,
    )
    return total, await _build_folder_trees(
        db, items, principal.workspace_id, status=status, project=project,
    )


async def get_knowledge(
    db: AsyncSession,
    knowledge_id: uuid.UUID,
    principal: Principal,
) -> Knowledge | None:
    owner = await knowledge_repository.get_knowledge_by_id_in_workspace_async(
        db,
        knowledge_id,
        principal.workspace_id,
    )
    # 原有文档及旧版配置入口不能绕过独立问答库的发布与权限规则。
    return None if owner is not None and owner.is_qa else owner


def _is_shared_status_update(update_fields: dict[str, Any]) -> bool:
    return (
        update_fields.keys() == _SHARED_STATUS_UPDATE_FIELDS
        and update_fields.get("status") in _SHARED_STATUS_VALUES
    )


async def _resolve_knowledge_update_target(
    db: AsyncSession,
    knowledge_id: uuid.UUID,
    update_fields: dict[str, Any],
    principal: Principal,
    *,
    allow_qa_share: bool = False,
) -> Knowledge | None:
    knowledge = await get_knowledge(db, knowledge_id, principal)
    if knowledge is not None:
        return knowledge
    if not _is_shared_status_update(update_fields):
        return None

    share = await get_knowledgeshare_by_target_kb_id_in_source_workspace_async(
        db,
        knowledge_id,
        principal.workspace_id,
    )
    if share is None or share.target_kb_id != knowledge_id:
        return None

    source = await knowledge_repository.get_knowledge_by_id_in_workspace_async(
        db,
        share.source_kb_id,
        principal.workspace_id,
    )
    if source is None or (source.is_qa and (not allow_qa_share or source.status == 2)):
        return None

    target = await knowledge_repository.get_knowledge_by_id_async(db, knowledge_id)
    if (
        target is None
        or target.workspace_id != share.target_workspace_id
        or target.permission_id != PermissionType.Share
    ):
        return None
    return target


async def _prepare_knowledge_create(
    db: AsyncSession,
    create_data: KnowledgeCreate,
    principal: Principal,
    *,
    workspace_id: uuid.UUID,
    check_name: bool,
    configuration: KnowledgeConfiguration | None = None,
) -> KnowledgeCreate:
    knowledge = create_data.model_copy(deep=True)
    knowledge.workspace_id = workspace_id
    knowledge.created_by = principal.actor_id
    if knowledge.parent_id is None:
        knowledge.parent_id = workspace_id

    if check_name and await knowledge_repository.get_knowledge_by_name_async(
        db,
        knowledge.name,
        workspace_id,
    ):
        raise _conflict(knowledge.name)
    if knowledge.external_id and await knowledge_repository.get_knowledge_by_external_id_async(
        db,
        knowledge.external_id,
        workspace_id,
    ):
        raise KnowledgeError.from_code(
            "KB_EXTERNAL_ID_EXISTS",
        )

    workspace = await ReferenceRepository.get_workspace(db, workspace_id)
    if workspace is None:
        raise _reference_not_found("KB_WORKSPACE_NOT_FOUND")
    if configuration is not None and configuration.knowledge_type in {"Folder", "QA"}:
        return knowledge
    if (
        configuration is not None and configuration.index_strategy == "wiki"
        and knowledge.permission_id == PermissionType.Share
    ):
        # A shared Wiki uses the source bindings, never the target workspace defaults.
        source_models = {field: getattr(knowledge, field) for field in ("embedding_id", "llm_id")}
        for field, model_id in source_models.items():
            if model_id is None:
                raise model_error(MODEL_FIELD_ROLES[field], ModelFailure.CONFIG_INVALID)
        await validate_requested_knowledge_models(db, source_models, principal.tenant_id)
        return knowledge
    if knowledge.embedding_id is None:
        if not workspace.embedding:
            raise _reference_not_found("KB_WORKSPACE_EMBEDDING_MODEL_NOT_CONFIGURED")
        knowledge.embedding_id = _as_uuid(workspace.embedding)
    if knowledge.reranker_id is None:
        if not workspace.rerank:
            raise _reference_not_found("KB_WORKSPACE_RERANK_MODEL_NOT_CONFIGURED")
        knowledge.reranker_id = _as_uuid(workspace.rerank)
    if knowledge.llm_id is None:
        if not workspace.llm:
            raise _reference_not_found("KB_WORKSPACE_LLM_MODEL_NOT_CONFIGURED")
        knowledge.llm_id = _as_uuid(workspace.llm)
    if configuration is None:
        await _inherit_workspace_media_models(db, create_data, knowledge, workspace)
    return knowledge


async def create_knowledge(
    db: AsyncSession,
    create_data: KnowledgeCreate,
    principal: Principal,
    *,
    max_folder_depth: int,
) -> Knowledge:
    if create_data.type == KnowledgeType.QA:
        raise KnowledgeError.from_code("KB_VALIDATION_ERROR", status_code=422)
    requested_parent_id = create_data.parent_id
    if requested_parent_id and requested_parent_id != principal.workspace_id:
        parent = await get_knowledge(db, requested_parent_id, principal)
        if parent is None:
            raise _not_found("KB_PARENT_KNOWLEDGE_NOT_FOUND")
    if create_data.type == KnowledgeType.FOLDER:
        await db.run_sync(
            validate_knowledge_hierarchy, principal.workspace_id,
            create_data.model_dump(exclude_unset=True), max_folder_depth,
        )
    await validate_requested_knowledge_models(
        db,
        create_data.model_dump(exclude_unset=True),
        principal.tenant_id,
    )
    knowledge = await _prepare_knowledge_create(
        db,
        create_data,
        principal,
        workspace_id=principal.workspace_id,
        check_name=True,
    )
    from ..rag.wiki.config import read_wiki_config

    if read_wiki_config(knowledge.parser_config).enabled:
        await validate_requested_knowledge_models(
            db, {"llm_id": knowledge.llm_id}, principal.tenant_id
        )
    validate_write_fields(knowledge.model_dump(), integers=("doc_num", "chunk_num"))
    return await knowledge_repository.create_knowledge_async(db, knowledge)


async def create_shared_knowledge(
    db: AsyncSession,
    create_data: KnowledgeCreate,
    principal: Principal,
    target_workspace_id: uuid.UUID,
    configuration: KnowledgeConfiguration,
) -> Knowledge:
    knowledge = await _prepare_knowledge_create(
        db,
        create_data,
        principal,
        workspace_id=target_workspace_id,
        check_name=False,
        configuration=configuration if configuration.index_strategy == "wiki" else None,
    )
    return await knowledge_repository.create_knowledge_async(
        db,
        knowledge,
        configuration=configuration,
    )


async def update_knowledge(
    db: AsyncSession,
    knowledge_id: uuid.UUID,
    update_data: KnowledgeUpdate,
    principal: Principal,
) -> KnowledgeMutationOutcome:
    plan = await prepare_knowledge_update(
        db,
        knowledge_id,
        update_data,
        principal,
    )
    return await apply_knowledge_update(db, plan, principal)


@dataclass(frozen=True)
class KnowledgeUpdatePlan:
    knowledge_id: uuid.UUID
    update_fields: dict[str, Any]
    parser_config_update: dict[str, Any] | None = None
    write_input_error: KnowledgeError | None = None
    processing_configuration: dict[str, Any] | None = None
    shared_status: int | None = None
    enables_graph: bool = False


@dataclass(frozen=True)
class KnowledgeMutationOutcome:
    response_data: dict[str, Any] | None
    knowledge_id: uuid.UUID
    parser_config: dict[str, Any]
    invalidate_workspace_id: uuid.UUID | None
    wiki_backfill_required: bool = False
    wiki_backfill_task_id: str | None = None
    wiki_backfill_upper_at_ms: int | None = None
    reparse_documents: tuple[ParseDocumentSnapshot, ...] = ()
    missing_sources: int = 0
    graph_enabled_before: bool | None = None


async def prepare_knowledge_update(
    db: AsyncSession,
    knowledge_id: uuid.UUID,
    update_data: KnowledgeUpdate,
    principal: Principal,
    *,
    max_folder_depth: int | None = None,
    processing_configuration: dict[str, Any] | None = None,
    allow_qa_share: bool = False,
) -> KnowledgeUpdatePlan:
    if update_data.type == KnowledgeType.QA:
        raise KnowledgeError.from_code("KB_VALIDATION_ERROR", status_code=422)
    update_dict = update_data.model_dump(exclude_unset=True)
    knowledge = await _resolve_knowledge_update_target(
        db,
        knowledge_id,
        update_dict,
        principal,
        allow_qa_share=allow_qa_share,
    )
    if knowledge is None:
        raise _not_found()
    current_config = knowledge_configuration(knowledge)
    next_config = update_knowledge_configuration(current_config, update_dict)
    if processing_configuration is not None:
        next_config = patch_configuration(next_config, processing_configuration)
    if {"parent_id", "status", "type"} & update_dict.keys():
        from ..application.bootstrap import get_settings

        await db.run_sync(
            validate_knowledge_hierarchy, knowledge.workspace_id, update_dict,
            max_folder_depth if max_folder_depth is not None
            else get_settings().kb_knowledge_folder_max_depth,
            knowledge.id,
        )
        await db.refresh(knowledge)
    if "name" in update_dict and update_dict["name"] != knowledge.name:
        if await knowledge_repository.get_knowledge_by_name_async(
            db,
            update_dict["name"],
            principal.workspace_id,
        ):
            raise _conflict(update_dict["name"])
    if "parser_config" in update_dict:
        update_dict["parser_config"] = to_legacy(next_config)
    await validate_requested_knowledge_models(db, update_dict, principal.tenant_id)
    write_input_error = None
    try:
        validate_write_fields(
            update_dict,
            integers=("doc_num", "chunk_num", "status"),
            non_nullable=("name", "status"),
        )
    except KnowledgeError as exc:
        # An old model or Wiki rejection still takes precedence over a write error.
        write_input_error = exc
    plan = KnowledgeUpdatePlan(
        knowledge_id=knowledge.id,
        update_fields=update_dict,
        write_input_error=write_input_error,
        parser_config_update=(
            update_data.parser_config if "parser_config" in update_data.model_fields_set else None
        ),
        processing_configuration=processing_configuration,
        # Only the source-workspace share lookup can resolve a remote target.
        shared_status=(
            update_dict["status"] if knowledge.workspace_id != principal.workspace_id
            and _is_shared_status_update(update_dict) else None
        ),
    )
    if write_input_error is None and (
        "parser_config" in update_dict or processing_configuration is not None
    ):
        plan = replace(
            plan, enables_graph=not current_config.graph_enabled and next_config.graph_enabled,
        )
        await _check_chunk_mode(db, knowledge, current_config, next_config)
    return plan


async def _check_chunk_mode(
    db: AsyncSession,
    knowledge: Knowledge,
    current: KnowledgeConfiguration,
    proposed: KnowledgeConfiguration,
) -> None:
    if not knowledge.is_folder and proposed.chunk_method != current.chunk_method:
        await validate_chunk_method(db, knowledge.id, current, proposed.chunk_method)


class _ReparseBusy(Exception):
    def __init__(self, generation: tuple[uuid.UUID | None, str | None]):
        super().__init__("source document locked")
        self.generation = generation


async def apply_knowledge_update(
    db: AsyncSession,
    plan: KnowledgeUpdatePlan,
    principal: Principal,
    *,
    wiki_backfill_batch_size: int | None = None,
    max_folder_depth: int | None = None,
) -> KnowledgeMutationOutcome:
    # 仅重试换模型时未取得全部文档的事务。回滚后再等，发布消息仍只发生在提交之后。
    generation = None
    for delay in (0, 0.02, 0.05, 0.1, 0.2, 0.4, 0.6):
        if delay:
            await asyncio.sleep(delay)
        try:
            return await _apply_knowledge_update_once(
                db, plan, principal, generation,
                wiki_backfill_batch_size=wiki_backfill_batch_size,
                max_folder_depth=max_folder_depth,
            )
        except _ReparseBusy as exc:
            await db.rollback()
            generation = exc.generation
    raise KnowledgeError.from_code("KB_CONFLICT", diagnostic="source documents busy")


async def _apply_knowledge_update_once(
    db: AsyncSession,
    plan: KnowledgeUpdatePlan,
    principal: Principal,
    generation: tuple[uuid.UUID | None, str | None] | None,
    *,
    wiki_backfill_batch_size: int | None,
    max_folder_depth: int | None,
) -> KnowledgeMutationOutcome:
    knowledge = await _resolve_knowledge_update_target(
        db,
        plan.knowledge_id,
        plan.update_fields,
        principal,
        allow_qa_share=plan.shared_status is not None,
    )
    if knowledge is None:
        raise _not_found()
    if {"parent_id", "status", "type"} & plan.update_fields.keys():
        from ..application.bootstrap import get_settings

        await db.run_sync(
            validate_knowledge_hierarchy, knowledge.workspace_id, plan.update_fields,
            max_folder_depth if max_folder_depth is not None
            else get_settings().kb_knowledge_folder_max_depth,
            knowledge.id,
        )
        await db.refresh(knowledge)

    # 等待校验期间可能已被删除。保留原有的状态恢复入口。
    scope = (Knowledge.id == knowledge.id) & (Knowledge.workspace_id == knowledge.workspace_id)
    if "status" not in plan.update_fields:
        scope &= Knowledge.status != 2

    # 仅改展示字段时直接更新指定列，不预锁主记录，也不回写解析配置。
    if (
        plan.update_fields.keys() <= {"name", "description", "avatar"}
        and not plan.processing_configuration
        and plan.write_input_error is None
    ):
        saved = await db.scalar(
            update(Knowledge)
            .where(scope)
            .values(**plan.update_fields, updated_at=utcnow_naive())
            .returning(Knowledge)
            .execution_options(populate_existing=True)
        )
        if saved is None:
            raise _not_found()
        outcome = await build_knowledge_mutation_outcome(db, saved)
        await db.commit()
        return outcome

    # 鉴权和远程校验完成后再串行合并配置。主键不变，允许并发外键检查。
    knowledge = await db.scalar(
        select(Knowledge).where(scope)
        .with_for_update(key_share=True).execution_options(populate_existing=True)
    )
    if knowledge is None:
        raise _not_found()
    current_generation = (knowledge.embedding_id, knowledge.chunk_index_name)
    if generation is not None and generation != current_generation:
        raise KnowledgeError.from_code("KB_CONFLICT", diagnostic="embedding changed")
    current_config = knowledge_configuration(knowledge)
    update_fields = dict(plan.update_fields)
    if "parser_config" in update_fields:
        update_fields["parser_config"] = plan.parser_config_update
    next_config = update_knowledge_configuration(current_config, update_fields)
    if plan.processing_configuration is not None:
        next_config = patch_configuration(next_config, plan.processing_configuration)
    wiki_enabled_before = current_config.index_strategy in {"wiki", "rag_wiki"}
    wiki_enabled_after = next_config.index_strategy in {"wiki", "rag_wiki"}
    if wiki_enabled_after and (not wiki_enabled_before or "llm_id" in update_fields):
        llm_id = update_fields.get("llm_id", knowledge.llm_id)
        if llm_id is None:
            raise KnowledgeError.from_code("KB_WIKI_MODEL_REQUIRED")
        await validate_requested_knowledge_models(db, {"llm_id": llm_id}, principal.tenant_id)
    if plan.write_input_error is not None:
        raise plan.write_input_error
    # 仅首次选组需要复核准备后提交的文档，使用 EXISTS，避免在锁内做全库去重。
    if current_config.chunk_method is not None:
        await _check_chunk_mode(db, knowledge, current_config, next_config)
    elif not knowledge.is_folder and next_config.chunk_method is not None:
        await db.run_sync(
            lambda session: ParserConfigurationRepository(session).check_initial_group(
                knowledge.id, parent=next_config.chunk_method == "parent_child",
            )
        )
    if not current_config.graph_enabled and next_config.graph_enabled:
        # 并发关闭图谱后，本次保存可能变成未经授权的开启操作。
        if not plan.enables_graph:
            raise KnowledgeError.from_code("KB_CONFLICT")
        next_config = next_config.model_copy(
            update={"graph_pipeline": GraphPipeline.EVIDENCE.value}
        )
    await AsyncParserConfigurationRepository(db).write_knowledge(
        knowledge, lambda _: next_config, lock=False,
    )
    snapshots = ()
    missing_sources = 0
    if (
        "embedding_id" in update_fields and update_fields["embedding_id"] != knowledge.embedding_id
        and current_config.index_strategy in {"rag", "rag_wiki"}
        and not knowledge.is_folder
    ):
        from .knowledge_commands import stage_reparse

        await switch_embedding_index(db, knowledge, update_fields["embedding_id"])
        try:
            snapshots, missing_sources = await stage_reparse(db, knowledge.id)
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) != "55P03":
                raise
            raise _ReparseBusy(current_generation) from exc
        knowledge.chunk_num = 0
    for field, value in update_fields.items():
        if field != "parser_config" and hasattr(knowledge, field):
            setattr(knowledge, field, value)
    knowledge.updated_at = utcnow_naive()
    if update_fields.get("status") == 2:
        await clear_deliveries_for_knowledge(db, knowledge.id)
    await db.flush()
    await db.refresh(knowledge)
    outcome = replace(
        await build_knowledge_mutation_outcome(db, knowledge),
        reparse_documents=snapshots,
        missing_sources=missing_sources,
        graph_enabled_before=(
            current_config.graph_enabled
            if "parser_config" in update_fields or plan.processing_configuration is not None
            else None
        ),
    )
    wiki_enable_transition = not wiki_enabled_before and wiki_enabled_after
    registered = 0
    try:
        if wiki_enable_transition:
            from ..application.bootstrap import get_settings
            from .wiki.backfill import register_backfill

            task_id = str(uuid.uuid4())
            upper_at_ms = to_timestamp_ms(utcnow_naive())
            batch_size = (
                wiki_backfill_batch_size if wiki_backfill_batch_size is not None
                else get_settings().kb_wiki_backfill_batch_size
            )
            registered = await db.run_sync(lambda session: register_backfill(
                session, knowledge.id, upper_at_ms, task_id, batch_size,
            ))
            outcome = replace(
                outcome, wiki_backfill_required=registered > 0,
                wiki_backfill_task_id=task_id if registered else None,
                wiki_backfill_upper_at_ms=upper_at_ms if registered else None,
            )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    if wiki_enable_transition:
        logger.info("Wiki 补录待处理登记已提交 knowledge_id=%s admission_id=%s documents=%s",
                    knowledge.id, outcome.wiki_backfill_task_id, registered)
    return outcome


async def build_knowledge_mutation_outcome(
    db: AsyncSession,
    knowledge: Knowledge,
    *,
    invalidate_workspace_id: uuid.UUID | None = None,
) -> KnowledgeMutationOutcome:
    workspace_id = (
        knowledge.workspace_id
        if knowledge.name == "USER_RAG_MERORY"
        else invalidate_workspace_id
    )
    return KnowledgeMutationOutcome(
        response_data=await knowledge_to_data(db, knowledge),
        knowledge_id=knowledge.id,
        parser_config=to_runtime(knowledge_configuration(knowledge)),
        invalidate_workspace_id=workspace_id,
    )


async def invalidate_storage_type_cache(
    redis_manager: Any,
    workspace_id: uuid.UUID,
) -> None:
    try:
        client = await redis_manager.client()
        pattern = f"cache:storage_type:{workspace_id}:*"
        async for key in client.scan_iter(match=pattern, count=500):
            await client.unlink(key)
    except Exception as exc:
        logger.warning(
            "Failed to invalidate storage type cache error_type=%s",
            type(exc).__name__,
        )


async def soft_delete_knowledge(
    db: AsyncSession,
    knowledge_id: uuid.UUID,
    principal: Principal,
    *,
    allow_qa: bool = False,
) -> KnowledgeMutationOutcome:
    knowledge = await knowledge_repository.get_knowledge_by_id_in_workspace_async(
        db, knowledge_id, principal.workspace_id, for_update=True,
    )
    if knowledge is None:
        raise _not_found()
    if knowledge.is_qa:
        from ..repositories import qa

        if not allow_qa:
            raise qa.missing()
        if knowledge.permission_id == PermissionType.Share:
            raise KnowledgeError.from_code("KB_HTTP_FORBIDDEN")
        if knowledge.status != 2:
            lib = await qa.library(db, knowledge.id, principal, write=True)
            await qa.advance(db, lib)
            qa.stage(db, knowledge.id, principal.actor_id, "cleanup", {"purge": True})
    knowledge.status = 2
    knowledge.updated_at = utcnow_naive()
    # 与 Worker 保持先锁知识库、再操作页面投递的顺序。
    await clear_deliveries_for_knowledge(db, knowledge.id)
    await db.flush()
    outcome = KnowledgeMutationOutcome(
        response_data=None,
        knowledge_id=knowledge.id,
        parser_config=to_runtime(knowledge_configuration(knowledge)),
        invalidate_workspace_id=(
            knowledge.workspace_id if knowledge.name == "USER_RAG_MERORY" else None
        ),
    )
    await db.commit()
    return outcome
