"""Append daily memory totals for all active workspaces."""

import logging
import time

from src.application.ports.memory_increment import MemoryIncrementRepository
from src.application.shared.background import BackgroundWorkResult
from src.domain.shared.clock import to_iso_z

logger = logging.getLogger(__name__)


class WriteAllWorkspacesMemory:
    def __init__(self, repository: MemoryIncrementRepository) -> None:
        self._repository = repository

    def execute(self, *, attempt_token: str) -> BackgroundWorkResult:
        start = time.monotonic()
        try:
            workspaces = self._repository.active_workspace_totals()
        except Exception as exc:
            logger.exception("查询工作空间记忆总量失败 task_id=%s", attempt_token)
            return BackgroundWorkResult(
                "FAILURE", {"error": str(exc), "elapsed_time": time.monotonic() - start}
            )

        if not workspaces:
            logger.warning("没有找到活跃的工作空间 task_id=%s", attempt_token)
            return BackgroundWorkResult(
                "SUCCESS",
                {
                    "message": "没有找到活跃的工作空间",
                    "workspace_count": 0,
                    "workspace_results": [],
                    "elapsed_time": time.monotonic() - start,
                },
            )

        results = []
        success_count = total_memory = 0
        for workspace in workspaces:
            result: dict[str, object] = {
                "workspace_id": str(workspace.workspace_id),
                "workspace_name": workspace.workspace_name,
            }
            try:
                increment_id, created_at = self._repository.append(
                    workspace.workspace_id, workspace.total_num
                )
                result.update(
                    status="SUCCESS",
                    total_num=workspace.total_num,
                    end_user_count=workspace.end_user_count,
                    memory_increment_id=str(increment_id),
                    created_at=to_iso_z(created_at),
                )
                success_count += 1
                total_memory += workspace.total_num
            except Exception as exc:
                logger.exception(
                    "写入记忆总量失败 task_id=%s workspace_id=%s",
                    attempt_token,
                    workspace.workspace_id,
                )
                result.update(status="FAILURE", error=str(exc), total_num=0, end_user_count=0)
            results.append(result)

        message = f"成功处理 {success_count}/{len(workspaces)} 个工作空间，总记忆量: {total_memory}"
        logger.info("%s task_id=%s", message, attempt_token)
        return BackgroundWorkResult(
            "SUCCESS",
            {
                "message": message,
                "workspace_count": len(workspaces),
                "success_count": success_count,
                "total_memory": total_memory,
                "workspace_results": results,
                "elapsed_time": time.monotonic() - start,
            },
        )
