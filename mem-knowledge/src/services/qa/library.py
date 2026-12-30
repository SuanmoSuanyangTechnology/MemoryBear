"""问答库建库与配置。重建期间检索继续使用旧绑定和旧代次。"""

from dataclasses import replace
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from ...api.schemas.qa_entries import checked_text
from ...errors import KnowledgeError
from ...models.owned import Knowledge, PermissionType, QAEntry, QASettings
from ...repositories import knowledge as repo
from ...repositories import qa
from ...repositories.reference import ReferenceRepository
from ...utils.datetime_utils import utcnow_naive
from ..folder_hierarchy import validate_knowledge_hierarchy
from ..knowledge_model_validation import (
    validate_requested_knowledge_model_availability,
    validate_requested_knowledge_models,
)
from . import builds


def validate_fields(fields):
    for name in ("name", "description", "avatar", "external_id"):
        value = fields.get(name)
        if value is not None:
            try:
                checked_text(value)
            except ValueError as exc:
                raise KnowledgeError.from_code(
                    "KB_VALIDATION_ERROR", status_code=422, diagnostic=f"{name} 含无效字符"
                ) from exc


async def resolve_models(db, principal, values, runtime, *, create=False):
    workspace = await ReferenceRepository.get_workspace(db, principal.workspace_id)
    if workspace is None or workspace.tenant_id != principal.tenant_id or not workspace.is_active:
        raise qa.missing()
    models = {}
    for field, attr in (
        ("embedding_id", "embedding"),
        ("reranker_id", "rerank"),
        ("llm_id", "llm"),
    ):
        if field in values or create:
            value = values.get(field) or getattr(workspace, attr, None)
            try:
                models[field] = UUID(str(value)) if value else None
            except ValueError as exc:
                raise KnowledgeError.from_code(
                    "KB_VALIDATION_ERROR",
                    status_code=422,
                    diagnostic=f"{field} 空间默认模型 ID 无效",
                ) from exc
    for field, code in (
        ("embedding_id", "KB_WORKSPACE_EMBEDDING_MODEL_NOT_CONFIGURED"),
        ("reranker_id", "KB_WORKSPACE_RERANK_MODEL_NOT_CONFIGURED"),
        ("llm_id", "KB_WORKSPACE_LLM_MODEL_NOT_CONFIGURED"),
    ):
        if field in models and not models[field]:
            raise KnowledgeError.from_code(code)
    await validate_requested_knowledge_models(db, models, principal.tenant_id)
    # 远程可用性检查前结束只读事务，不占用连接等待模型服务。
    await db.commit()
    await validate_requested_knowledge_model_availability(models, principal, runtime.model_runtime)
    return models


async def create(db, values, principal, runtime, configuration):
    from ...api.schemas.knowledge import KnowledgeCreate
    from ..knowledge import _prepare_knowledge_create

    fields = dict(values)
    validate_fields(fields)
    config = fields.pop("qa_config")
    fields.update(await resolve_models(db, principal, fields, runtime, create=True))
    fields.update(type="QA", permission_id=PermissionType.Private)
    await db.run_sync(
        validate_knowledge_hierarchy,
        principal.workspace_id,
        fields,
        runtime.settings.kb_knowledge_folder_max_depth,
    )
    prepared = await _prepare_knowledge_create(
        db,
        KnowledgeCreate.model_validate(fields),
        principal,
        workspace_id=principal.workspace_id,
        check_name=True,
        configuration=configuration,
    )
    owner = await repo.create_knowledge_async(
        db, prepared, configuration=configuration, commit=False
    )
    owner.parser_id = None
    db.add(
        QASettings(
            kb_id=owner.id,
            workspace_id=principal.workspace_id,
            tenant_id=principal.tenant_id,
            **config,
        )
    )
    await db.commit()
    return owner


async def _queue_switch(db, lib, actor, embedding, config):
    """仅提交切换意图。Worker 校验完成后再同时发布新模型、索引和配置。"""
    total = await db.scalar(select(func.count()).where(lib.active, QAEntry.is_enabled))
    job = qa.stage(
        db,
        lib.kb_id,
        actor,
        "rebuild",
        {
            "embedding_id": str(embedding),
            "generation": str(uuid4()),
            "dataset": str(lib.dataset_id),
            "config": config,
            "total": total,
        },
    )
    job.progress = {"processed": 0, "total": total}
    try:
        await db.flush()
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        raise qa.conflict("当前库正在导入或切换嵌入模型，请稍后再试") from exc
    version = await qa.advance(db, lib, expected_version=True, rebuild_id=job.id)
    job.args = {**job.args, "base_version": version}


async def patch(db, owner, values, principal, runtime):
    from ..knowledge import _conflict

    if owner.permission_id != PermissionType.Private:
        raise KnowledgeError.from_code("KB_HTTP_FORBIDDEN")
    fields = dict(values)
    validate_fields(fields)
    if fields.pop("type", "qa") != "qa" or set(fields) - {
        "name",
        "description",
        "avatar",
        "parent_id",
        "embedding_id",
        "reranker_id",
        "llm_id",
        "qa_config",
    }:
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR",
            status_code=422,
            diagnostic="问答库不可变更类型或设置文档解析配置",
        )
    if (
        "name" in fields
        and (not fields["name"].strip() or len(fields["name"]) > 50)
        or len(fields.get("description") or "") > 500
    ):
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR",
            status_code=422,
            diagnostic="问答库名称需为 1–50 字，描述最多 500 字",
        )
    kb_id = owner.id
    # 首次编辑旧版未绑定三类模型的问答库时优先继承空间默认值。
    for key in ("embedding_id", "reranker_id", "llm_id"):
        if getattr(owner, key) is None:
            fields.setdefault(key, None)
    if fields.get("embedding_id") and str(fields["embedding_id"]) != str(owner.embedding_id):
        await qa.require_idle(db, kb_id)
    fields.update(await resolve_models(db, principal, fields, runtime))
    if "parent_id" in fields:
        fields["parent_id"] = fields["parent_id"] or principal.workspace_id
        await db.run_sync(
            validate_knowledge_hierarchy,
            principal.workspace_id,
            fields,
            runtime.settings.kb_knowledge_folder_max_depth,
            kb_id,
        )
    if "name" in fields:
        fields["name"] = fields["name"].strip()
        duplicate = await repo.get_knowledge_by_name_async(
            db, fields["name"], principal.workspace_id
        )
        if duplicate and duplicate.id != kb_id:
            raise _conflict(fields["name"])
    config = fields.pop("qa_config", None)
    embedding = fields.pop("embedding_id", None)
    lib = await qa.library(db, kb_id, principal, write=True)
    config = config or lib.config
    embedding = embedding or lib.embedding_id
    target = None
    switching = embedding != lib.embedding_id
    if switching or config != lib.config:
        await qa.require_idle(db, kb_id)
    if not switching and config != lib.config:
        # 只改问答索引选项保持同步保存，不对用户显示模型切换。
        target = replace(lib, generation=uuid4(), embedding_id=embedding, **config)
        model = await builds.embedding_snapshot(db, target)
        # 候选代次处于非活动状态。进程退出时也能回收，正常切换时同事务删除回收记录。
        cleanup = qa.stage(
            db,
            kb_id,
            principal.actor_id,
            "cleanup",
            {"drop_generation": str(target.generation)},
            delay=builds.RETAIN_SECONDS,
        )
        await db.commit()
        try:
            await builds.rebuild(runtime, lib, target, model)
        except KnowledgeError:
            raise
        except Exception as exc:
            raise KnowledgeError.from_code("KB_HTTP_UNAVAILABLE") from exc
    # 与删除、重建提交采用相同顺序，先更新库，再变更配置指针。
    current = await db.scalar(
        update(Knowledge)
        .where(
            Knowledge.id == kb_id,
            Knowledge.workspace_id == principal.workspace_id,
            Knowledge.status != 2,
            Knowledge.type == "QA",
            Knowledge.permission_id == PermissionType.Private,
            Knowledge.embedding_id == lib.embedding_id,
        )
        .values(**fields, updated_at=utcnow_naive())
        .returning(Knowledge)
        .execution_options(populate_existing=True, synchronize_session=False)
    )
    if current is None:
        raise qa.conflict("原库已变更，请刷新")
    if switching:
        await _queue_switch(db, lib, principal.actor_id, embedding, config)
    elif target is not None:
        await qa.require_idle(db, kb_id)
        await builds.activate(db, lib, target, principal.actor_id)
        await db.delete(cleanup)
    await db.commit()
    return current
