"""Resolve saved document model choices and check workspace media eligibility."""

from dataclasses import dataclass
from uuid import UUID

from redbear_model import ModelConfigSnapshot, ModelProvider
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ..models.references import Workspace
from ..parser_configuration import DocumentConfiguration, KnowledgeConfiguration
from ..repositories.model_registry import AsyncSQLModelRegistry, SyncSQLModelRegistry
from .knowledge_model_validation import matches_knowledge_model_field

DOCUMENT_MEDIA_FIELDS = {
    "vision": "image2text_id",
    "audio": "audio2text_id",
    "video": "video2text_id",
}


@dataclass(frozen=True)
class DocumentModels:
    vision: UUID | None
    audio: UUID | None
    video: UUID | None
    sources: dict[str, str | None]


def _workspace_media_candidates(
    document: DocumentConfiguration,
    knowledge: KnowledgeConfiguration,
    workspace: Workspace,
) -> dict[str, UUID]:
    candidates: dict[str, UUID] = {}
    if not document.multimodal_enabled:
        return candidates
    for kind, field_name in DOCUMENT_MEDIA_FIELDS.items():
        if (
            getattr(document, f"{kind}_model_id") is not None
            or getattr(knowledge, field_name) is not None
        ):
            continue
        raw_id = getattr(workspace, kind, None)
        if raw_id is None:
            continue
        try:
            candidates[field_name] = UUID(str(raw_id))
        except ValueError:
            continue
    return candidates


def _can_inherit_workspace_model(
    field_name: str, model: ModelConfigSnapshot, workspace: Workspace,
) -> bool:
    return (
        (
            model.tenant_id == workspace.tenant_id
            or model.provider == ModelProvider.SPEEDBEAR and model.is_public
        )
        and model.is_active
        and not model.is_deprecated
        and matches_knowledge_model_field(field_name, model.profile, model.provider)
    )


def load_workspace_media_models(
    db: Session,
    document: DocumentConfiguration,
    knowledge: KnowledgeConfiguration,
    workspace: Workspace,
) -> dict[str, ModelConfigSnapshot]:
    registry = SyncSQLModelRegistry(db)
    models: dict[str, ModelConfigSnapshot] = {}
    for field_name, model_id in _workspace_media_candidates(document, knowledge, workspace).items():
        try:
            model = registry.get_model_config(model_id, workspace.tenant_id)
        except ValueError:
            continue
        if model is not None and _can_inherit_workspace_model(field_name, model, workspace):
            models[field_name] = model
    return models


async def load_workspace_media_models_async(
    db: AsyncSession,
    document: DocumentConfiguration,
    knowledge: KnowledgeConfiguration,
    workspace: Workspace,
) -> dict[str, ModelConfigSnapshot]:
    registry = AsyncSQLModelRegistry(db)
    models: dict[str, ModelConfigSnapshot] = {}
    for field_name, model_id in _workspace_media_candidates(document, knowledge, workspace).items():
        try:
            model = await registry.get_model_config(model_id, workspace.tenant_id)
        except ValueError:
            continue
        if model is not None and _can_inherit_workspace_model(field_name, model, workspace):
            models[field_name] = model
    return models


def resolve_document_models(
    document: DocumentConfiguration,
    knowledge: KnowledgeConfiguration,
    *,
    workspace_models: dict[str, ModelConfigSnapshot],
) -> DocumentModels:
    selected: dict[str, UUID | None] = {}
    sources: dict[str, str | None] = {}
    for kind, knowledge_field in DOCUMENT_MEDIA_FIELDS.items():
        selected[kind], sources[kind] = None, None
        if not document.multimodal_enabled:
            continue
        workspace_model = workspace_models.get(knowledge_field)
        for source, value in (
            ("document", getattr(document, f"{kind}_model_id")),
            ("knowledge", getattr(knowledge, knowledge_field)),
            ("workspace", workspace_model.model_config_id if workspace_model else None),
        ):
            if value:
                selected[kind], sources[kind] = UUID(str(value)), source
                break
    return DocumentModels(selected["vision"], selected["audio"], selected["video"], sources)
