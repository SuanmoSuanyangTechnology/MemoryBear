"""问答库仅复制库级配置。副本使用全新的空数据集和检索代次。"""

from uuid import uuid4

from ...errors import KnowledgeError
from ...models.owned import KnowledgeType, PermissionType, QASettings
from ...parser_configuration.api import create_configuration
from ...repositories import knowledge as repo
from ...repositories import qa
from ...repositories.parser_configuration import AsyncParserConfigurationRepository
from ..knowledge import _conflict
from ..knowledge_copy import choose_copy_name
from ..knowledge_model_validation import validate_requested_knowledge_models
from ..knowledge_v1 import project_knowledges
from .library import validate_fields


async def copy_library(db, owner, principal, name):
    source = await qa.library(db, owner.id, principal, write=True)
    parent_id = owner.parent_id or principal.workspace_id
    if parent_id != principal.workspace_id:
        folder = await repo.get_knowledge_by_id_in_workspace_async(
            db, parent_id, principal.workspace_id
        )
        if not folder or folder.type != KnowledgeType.FOLDER or folder.status != 1:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_COPY_PARENT_INVALID")

    models = {
        "embedding_id": source.embedding_id,
        "llm_id": owner.llm_id,
        "reranker_id": owner.reranker_id,
    }
    await validate_requested_knowledge_models(db, models, principal.tenant_id)
    await repo.lock_knowledge_copy_names_async(db, principal.workspace_id)
    name = (name or "").strip()
    if not name:
        prefix = owner.name[:43]
        occupied = await repo.get_knowledge_copy_names_async(db, principal.workspace_id, prefix)
        name = choose_copy_name(prefix, occupied)
    validate_fields({"name": name})
    if len(name) > 50:
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR", status_code=422, diagnostic="名称最多 50 字"
        )
    if await repo.get_knowledge_by_name_async(db, name, principal.workspace_id):
        raise _conflict(name)
    item = repo.stage_knowledge_copy(
        db,
        {
            "id": uuid4(),
            "name": name,
            "description": owner.description,
            "avatar": owner.avatar,
            "workspace_id": principal.workspace_id,
            "created_by": principal.actor_id,
            "type": KnowledgeType.QA,
            "permission_id": PermissionType.Private,
            "status": 1,
            "parent_id": parent_id,
            "doc_num": 0,
            "chunk_num": 0,
            **models,
        },
    )
    config = create_configuration({"type": "qa"})
    await AsyncParserConfigurationRepository(db).write_knowledge(item, lambda _: config, lock=False)
    item.parser_id = None
    db.add(
        QASettings(
            kb_id=item.id,
            workspace_id=principal.workspace_id,
            tenant_id=principal.tenant_id,
            **source.config,
        )
    )
    await db.flush()
    data = (await project_knowledges(db, [item]))[0]
    await db.commit()
    return data
