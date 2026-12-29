"""Versioned management over the shared knowledge rules and configuration rows."""

import logging
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.dependencies import Principal
from ..api.query_validation import parse_uuid_filter
from ..api.schemas.knowledge import KnowledgeCreate, KnowledgeUpdate
from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..errors.model_errors import MODEL_FIELD_ROLES, ModelFailure, model_error
from ..models.owned import Knowledge, PermissionType
from ..models.references import Workspace
from ..parser_configuration import KnowledgeConfiguration, to_api
from ..parser_configuration.api import create_configuration, patch_configuration
from ..parser_configuration.legacy import immutable_field
from ..repositories import knowledge as repository
from ..repositories import knowledge_v1 as directory_repository
from ..repositories import qa
from ..repositories.parser_configuration import document_chunk_groups, knowledge_configuration
from ..repositories.reference import ReferenceRepository
from ..utils.datetime_utils import to_timestamp_ms
from . import knowledge as shared
from .chunk_policy import with_inherited_method
from .folder_hierarchy import validate_knowledge_hierarchy
from .knowledge_model_validation import (
    validate_requested_knowledge_model_availability,
    validate_requested_knowledge_models,
)

logger = logging.getLogger(__name__)

MODEL_FIELDS = ("embedding", "reranker", "llm")
MULTIMODAL_MODEL_FIELDS = ("image2text", "audio2text", "video2text")
SUMMARY_FIELDS = (
    "id",
    "workspace_id",
    "created_by",
    "parent_id",
    "name",
    "description",
    "avatar",
    "permission_id",
    "embedding_id",
    "reranker_id",
    "llm_id",
    "doc_num",
    "chunk_num",
    "parser_id",
    "external_id",
    "status",
)


async def get_knowledge(
    db: AsyncSession,
    knowledge_id: UUID,
    principal: Principal,
    *,
    for_update: bool = False,
) -> Knowledge:
    owner = await repository.get_knowledge_by_id_in_workspace_async(
        db, knowledge_id, principal.workspace_id, for_update=for_update,
    )
    if owner is None or owner.status == 2:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND", status_code=404)
    return owner


async def project_knowledges(
    db: AsyncSession,
    owners: list[Knowledge],
    *,
    shared_sources: dict[UUID, Knowledge | None] | None = None,
) -> list[dict[str, Any]]:
    if not owners:
        return []
    workspace_id = cast(UUID, owners[0].workspace_id)
    if shared_sources is None:
        shared_sources = await directory_repository.get_shared_sources(
            db, workspace_id,
            [cast(UUID, owner.id) for owner in owners
             if owner.permission_id == PermissionType.Share],
        )
    effective = {owner.id: owner for owner in owners}
    for owner in owners:
        if owner.permission_id != PermissionType.Share:
            continue
        if owner.id not in shared_sources:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND", status_code=404)
        source = shared_sources[owner.id]
        if source is None or source.status == 2:
            raise KnowledgeError.from_code("KB_SHARE_SOURCE_UNAVAILABLE")
        effective[owner.id] = source
    users = await ReferenceRepository.get_users(
        db,
        list({cast(UUID, owner.created_by) for owner in owners}),
    )
    users_by_id = {user.id: user for user in users}
    workspace_ids = {user.current_workspace_id for user in users if user.current_workspace_id}
    workspace_ids.update(
        source.workspace_id for source in shared_sources.values() if source is not None
    )
    workspaces = (
        (await db.execute(select(Workspace).where(Workspace.id.in_(workspace_ids)))).scalars().all()
    )
    workspace_names = {workspace.id: workspace.name for workspace in workspaces}
    model_ids = {
        getattr(owner, f"{field}_id")
        for owner in effective.values()
        for field in MODEL_FIELDS + MULTIMODAL_MODEL_FIELDS
    }
    models = await ReferenceRepository.get_model_configs(db, list(model_ids - {None}))
    bases = await ReferenceRepository.get_model_bases(
        db,
        list({cast(UUID, model.model_id) for model in models if model.model_id}),
    )
    bases_by_id = {base.id: base for base in bases}
    summaries = {
        model.id: shared._model_summary(model, bases_by_id.get(model.model_id)).model_dump(
            mode="json"
        )
        for model in models
    }
    parent_ids = {
        cast(UUID | None, owner.parent_id)
        for owner in owners if owner.permission_id != PermissionType.Share
    }
    folders = await directory_repository.get_ancestor_folders(db, workspace_id, parent_ids)
    paths = {
        parent_id: folder_path(parent_id, folders)
        for parent_id in parent_ids
    }
    qa_data = await qa.summaries(db, {source.id for source in effective.values() if source.is_qa})
    groups = await document_chunk_groups(db, {
        source.id for source in effective.values()
        if not source.is_qa and not source.is_folder and source.configuration is not None
        and source.configuration.chunk_method is None
    })
    result = []
    for owner in owners:
        user = users_by_id.get(owner.created_by)
        if user is None:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_CREATOR_NOT_FOUND")
        source = effective[owner.id]
        is_shared = owner.permission_id == PermissionType.Share
        config = with_inherited_method(
            knowledge_configuration(source), groups.get(source.id, set()),
        )
        item = {field: getattr(owner, field) for field in SUMMARY_FIELDS}
        if is_shared:
            for field in ("name", "description", "avatar", "doc_num", "chunk_num"):
                item[field] = getattr(source, field)
        item.update(
            {
                "type": "Folder" if owner.is_folder else "document",
                "source": config.source,
                "index_strategy": config.index_strategy,
                "processing_configuration": to_api(config),
                "folder_path": [] if is_shared else paths[cast(UUID | None, owner.parent_id)],
                "is_shared": is_shared,
                "source_status": source.status if is_shared else None,
                "source_workspace": {
                    "id": source.workspace_id,
                    "name": workspace_names.get(source.workspace_id),
                } if is_shared else None,
                "created_at": to_timestamp_ms(cast(datetime, owner.created_at)),
                "updated_at": to_timestamp_ms(cast(datetime, owner.updated_at)),
                "created_user": shared._user_summary(
                    user,
                    cast(str | None, workspace_names.get(user.current_workspace_id)),
                ).model_dump(mode="json"),
            }
        )
        if source.is_qa:
            if source.id not in qa_data:
                raise qa.missing()
            item.update(
                type="qa", parser_id=None, processing_configuration=None, **qa_data[source.id]
            )
        for field in MODEL_FIELDS:
            model_id = getattr(source, f"{field}_id")
            item[f"{field}_id"] = model_id
            item[field] = summaries.get(model_id)
        for field in MULTIMODAL_MODEL_FIELDS:
            item[field] = summaries.get(getattr(source, f"{field}_id"))
        result.append(item)
    return result


def folder_path(parent_id: UUID | None, folders: dict) -> list[dict[str, Any]]:
    path = []
    seen = set()
    while parent_id in folders:
        if parent_id in seen:
            return []
        seen.add(parent_id)
        folder = folders[parent_id]
        path.append({"id": folder.id, "name": folder.name})
        parent_id = folder.parent_id
    return list(reversed(path))


async def folder_tree(
    db: AsyncSession, principal: Principal, parent_id: UUID | None = None,
    keywords: str | None = None,
) -> dict[str, Any]:
    keywords = (keywords or "").strip()
    if keywords:
        if parent_id is not None:
            raise KnowledgeError.from_code(
                "KB_VALIDATION_ERROR", status_code=422,
                diagnostic="query.parent_id: cannot be combined with folder search keywords",
            )
        return await _search_folder_tree(db, principal.workspace_id, keywords)
    if parent_id is not None and await directory_repository.get_folder(
        db, principal.workspace_id, parent_id,
    ) is None:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND", status_code=404)
    folders = await directory_repository.get_folder_children(db, principal.workspace_id, parent_id)
    counts, children = await directory_repository.directory_counts(
        db, principal.workspace_id, [folder.id for folder in folders],
    )
    return {
        "folders": [
            {
                "id": folder.id,
                "name": folder.name,
                "parent_id": parent_id,
                "knowledge_count": counts.get(folder.id, 0),
                "has_children": folder.id in children,
            }
            for folder in folders
        ],
    }


async def _search_folder_tree(
    db: AsyncSession, workspace_id: UUID, keywords: str,
) -> dict[str, Any]:
    matches = await directory_repository.search_folders(db, workspace_id, keywords)
    if not matches:
        return {"folders": []}
    folders = await directory_repository.get_ancestor_folders(
        db, workspace_id, {folder.parent_id for folder in matches},
    )
    folders.update((folder.id, folder) for folder in matches)
    valid_paths = {}
    for match in matches:
        path = set()
        current = match.id
        while current in folders and current not in valid_paths and current not in path:
            path.add(current)
            parent_id = folders[current].parent_id
            current = None if parent_id == workspace_id else parent_id
        valid = current not in path and valid_paths.get(current, True)
        valid_paths.update((folder_id, valid) for folder_id in path)
    skipped = sum(not valid_paths[match.id] for match in matches)
    if skipped:
        logger.warning(
            "Skip folder search matches with ancestor cycle: workspace_id=%s count=%s",
            workspace_id, skipped,
        )
    ordered = sorted(
        (folder for folder_id, folder in folders.items() if valid_paths.get(folder_id)),
        key=lambda folder: (
            folder.created_at is None, folder.created_at or datetime.min, folder.id,
        ),
        reverse=True,
    )
    counts, children = await directory_repository.directory_counts(
        db, workspace_id, [folder.id for folder in ordered],
    )
    match_ids = {folder.id for folder in matches}
    nodes = {
        folder.id: {
            "id": folder.id,
            "name": folder.name,
            "parent_id": (
                folder.parent_id
                if folder.parent_id != workspace_id and valid_paths.get(folder.parent_id)
                else None
            ),
            "knowledge_count": counts.get(folder.id, 0),
            "has_children": folder.id in children,
            "is_match": folder.id in match_ids,
            "children": [],
        }
        for folder in ordered
    }
    roots = []
    for node in nodes.values():
        if node["parent_id"] is None:
            roots.append(node)
        else:
            nodes[node["parent_id"]]["children"].append(node)
    return {"folders": roots}


async def selection_to_data(_db: AsyncSession, knowledge: Knowledge) -> dict[str, Any]:
    """Project the fields consumed by knowledge association controls."""
    return {
        "id": str(knowledge.id),
        "name": knowledge.name,
        "type": knowledge.type,
        "doc_num": knowledge.doc_num,
        "status": knowledge.status,
        "updated_at": to_timestamp_ms(knowledge.updated_at),
    }


async def add_qa_counts(db, items):
    def flatten(rows):
        for item in rows:
            if item.get("type") == "QA":
                yield item
            yield from flatten(item.get("children") or [])

    rows = {UUID(str(item["id"])): item for item in flatten(items)}
    if not rows:
        return
    from ..models.owned import KnowledgeShare

    targets = dict(
        (
            await db.execute(
                select(KnowledgeShare.target_kb_id, KnowledgeShare.source_kb_id).where(
                    KnowledgeShare.target_kb_id.in_(rows)
                )
            )
        ).all()
    )
    summaries = await qa.summaries(db, {targets.get(i, i) for i in rows})
    for key, row in rows.items():
        row["qa_count"] = summaries.get(targets.get(key, key), {}).get("qa_count", 0)


async def list_knowledges(
    db: AsyncSession, principal: Principal, *, allow_qa: bool, **query,
) -> dict[str, Any]:
    if query.get("is_shared") and query.get("parent_id") not in (None, principal.workspace_id):
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR", status_code=422,
            diagnostic="query.parent_id: shared knowledge has no folder hierarchy",
        )
    try:
        query["kb_ids"] = parse_uuid_filter(query["kb_ids"], field="kb_ids")
        exclude_types = query.get("exclude_types")
        query["exclude_types"] = (
            {item.strip() for item in exclude_types.split(",")} if exclude_types else set()
        )
        accepted = {"Folder", "document", "qa"} if allow_qa else {"Folder", "document"}
        if query["exclude_types"] - accepted:
            raise KnowledgeError.from_code(
                "KB_VALIDATION_ERROR",
                diagnostic=f"query.exclude_types: expected values from {sorted(accepted)}",
            )
        if not allow_qa:
            query["exclude_types"].add("qa")
        total, owners, sources = await directory_repository.list_knowledges(
            db, principal.workspace_id, **query
        )
    except KnowledgeError as exc:
        if exc.code != "KB_VALIDATION_ERROR":
            raise
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR",
            status_code=422,
            diagnostic=exc.diagnostic,
        ) from None
    items = await project_knowledges(db, owners, shared_sources=sources)
    return {
        "items": items,
        "page": {
            "page": query["page"],
            "pagesize": query["pagesize"],
            "total": total,
            "hasnext": query["page"] * query["pagesize"] < total,
        },
    }


async def _workspace_multimodal_defaults(
    db: AsyncSession, config: KnowledgeConfiguration, workspace: Workspace | None,
    principal: Principal, runtime: ProcessRuntime,
) -> dict[str, UUID]:
    if not config.multimodal_enabled or workspace is None:
        return {}
    inherited = config.model_copy()
    await shared._inherit_workspace_media_models(db, config, inherited, workspace)
    candidates = {
        field: getattr(inherited, field)
        for field in shared._WORKSPACE_MEDIA_MODEL_FIELDS
        if getattr(config, field) is None and getattr(inherited, field) is not None
    }
    available = await validate_requested_knowledge_model_availability(
        candidates, principal, runtime.model_runtime, optional_defaults=True,
    )
    return {
        f"{shared._WORKSPACE_MEDIA_MODEL_FIELDS[field]}_model_id": model_id
        for field, model_id in candidates.items() if model_id in available
    }


async def create_knowledge(
    db: AsyncSession,
    values: dict[str, Any],
    principal: Principal,
    runtime: ProcessRuntime,
) -> Knowledge:
    config = create_configuration(values)
    if config.knowledge_type == "QA":
        from .qa import library

        return await library.create(db, values, principal, runtime, config)
    owner_values = {
        key: value
        for key, value in values.items()
        if key not in {"processing_configuration", "type", "source", "index_strategy"}
    }
    owner_values.update(
        {
            "type": config.knowledge_type,
            "image2text_id": config.image2text_id,
            "audio2text_id": config.audio2text_id,
            "video2text_id": config.video2text_id,
        }
    )
    await db.run_sync(
        validate_knowledge_hierarchy,
        principal.workspace_id,
        owner_values,
        runtime.settings.kb_knowledge_folder_max_depth,
    )
    prepared = await shared._prepare_knowledge_create(
        db,
        KnowledgeCreate.model_validate(owner_values),
        principal,
        workspace_id=principal.workspace_id,
        check_name=True,
        configuration=config,
    )
    if config.knowledge_type != "Folder":
        models = {
            field: getattr(prepared, field)
            for field in (
                "embedding_id",
                "reranker_id",
                "llm_id",
                "image2text_id",
                "audio2text_id",
                "video2text_id",
            )
        }
        await validate_requested_knowledge_models(db, models, principal.tenant_id)
        await validate_requested_knowledge_model_availability(
            models, principal, runtime.model_runtime
        )
        if config.multimodal_enabled:
            workspace = await ReferenceRepository.get_workspace(db, principal.workspace_id)
            inherited = await _workspace_multimodal_defaults(
                db, config, workspace, principal, runtime,
            )
            config = patch_configuration(config, {"multimodal": inherited})
    return await repository.create_knowledge_async(db, prepared, configuration=config)


async def update_status(
    db: AsyncSession, knowledge_id: UUID, status: int, principal: Principal,
) -> dict[str, Any]:
    owner = await get_knowledge(db, knowledge_id, principal, for_update=True)
    if owner.is_qa and owner.permission_id == PermissionType.Share:
        raise KnowledgeError.from_code("KB_HTTP_FORBIDDEN")
    if owner.is_folder:
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR", status_code=422, diagnostic="Folder: unsupported status update",
        )
    if owner.permission_id == PermissionType.Memory:
        raise KnowledgeError.from_code("KB_HTTP_FORBIDDEN")

    data = (await project_knowledges(db, [owner]))[0]
    if owner.status != status:
        owner.status = status
        await db.commit()
        data["status"] = status
    return data


async def prepare_update(
    db: AsyncSession,
    knowledge_id: UUID,
    values: dict[str, Any],
    principal: Principal,
    runtime: ProcessRuntime,
) -> shared.KnowledgeUpdatePlan:
    owner = await get_knowledge(db, knowledge_id, principal)
    if (
        "permission_id" in values
        and values["permission_id"] != owner.permission_id
        and PermissionType.Share in {owner.permission_id, values["permission_id"]}
    ):
        raise immutable_field("permission_id")
    if "qa_config" in values:
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR", status_code=422, diagnostic="qa_config 仅适用于问答库"
        )
    config = knowledge_configuration(owner)
    for field, current in (
        ("type", "Folder" if owner.is_folder else "document"),
        ("source", config.source),
        ("index_strategy", config.index_strategy),
    ):
        if field in values and values[field] != current:
            raise immutable_field(field)
    if owner.is_folder and values.keys() - {"name", "type", "parent_id", "description", "avatar"}:
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR",
            status_code=422,
            diagnostic="Folder: unsupported field",
        )
    nested = values.get("processing_configuration", {})
    next_config = patch_configuration(config, nested)
    updates = {
        key: value
        for key, value in values.items()
        if key not in {"type", "source", "index_strategy", "processing_configuration"}
    }
    if "parent_id" in updates and updates["parent_id"] is None:
        updates["parent_id"] = principal.workspace_id
    models = {}
    if not owner.is_folder:
        workspace = await ReferenceRepository.get_workspace(db, principal.workspace_id)
        for field, workspace_field, missing in (
            ("embedding_id", "embedding", "KB_WORKSPACE_EMBEDDING_MODEL_NOT_CONFIGURED"),
            ("reranker_id", "rerank", "KB_WORKSPACE_RERANK_MODEL_NOT_CONFIGURED"),
            ("llm_id", "llm", "KB_WORKSPACE_LLM_MODEL_NOT_CONFIGURED"),
        ):
            model_id = updates.get(field, getattr(owner, field))
            if model_id is None:
                if field not in updates:
                    raise model_error(MODEL_FIELD_ROLES[field], ModelFailure.CONFIG_INVALID)
                default = getattr(workspace, workspace_field, None)
                if not default:
                    raise KnowledgeError.from_code(missing)
                model_id = UUID(str(default))
                updates[field] = model_id
            models[field] = model_id
        for field in ("image2text_id", "audio2text_id", "video2text_id"):
            models[field] = getattr(next_config, field)
        await validate_requested_knowledge_models(db, models, principal.tenant_id)
        await validate_requested_knowledge_model_availability(
            models, principal, runtime.model_runtime
        )
        inherited = await _workspace_multimodal_defaults(
            db, next_config, workspace, principal, runtime,
        )
        if inherited:
            nested = {
                **nested,
                "multimodal": {**nested.get("multimodal", {}), **inherited},
            }
    return await shared.prepare_knowledge_update(
        db,
        knowledge_id,
        KnowledgeUpdate.model_validate(updates),
        principal,
        max_folder_depth=runtime.settings.kb_knowledge_folder_max_depth,
        processing_configuration=nested,
    )
