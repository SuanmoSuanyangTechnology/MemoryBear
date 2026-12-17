"""Enterprise scene-name adapter used by workspace statistics."""

from uuid import UUID

from src.application.ports.workspace_statistics import WorkspaceSceneNameLookup
from src.infrastructure.memory_enterprise import MemoryEnterpriseManager


class MemoryEnterpriseWorkspaceSceneNames(WorkspaceSceneNameLookup):
    def __init__(self, manager: MemoryEnterpriseManager) -> None:
        self._manager = manager

    def own_scene_names(self, scene_ids: list[UUID], tenant_id: UUID) -> dict[str, str]:
        # A failed lookup must abort the snapshot so the worker can retry it.
        if not self._manager.enabled:
            return {}
        names: dict[str, str] = {}
        for start in range(0, len(scene_ids), 500):
            names.update(self._manager.own_scene_names(scene_ids[start : start + 500], tenant_id))
        return names
