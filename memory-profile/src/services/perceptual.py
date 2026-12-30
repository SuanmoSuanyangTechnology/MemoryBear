"""Perceptual memory query service."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from src.common.errors import BizCode, LocalizedProfileError
from src.common.normalization import datetime_to_epoch_ms
from src.repositories.perceptual import (
    MemoryPerceptualRepository,
)
from src.schemas.perceptual import (
    AudioModal,
    FileStorageService,
    LatestMemory,
    MemoryCount,
    MemoryTimeline,
    PerceptualContent,
    PerceptualType,
    TextModal,
    TimelineItem,
    VisualModal,
)
from src.services.end_user import EndUserService

if TYPE_CHECKING:
    from src.runtime import ProfileRuntime

_MAX_EPOCH_MS = 253402300799998
_EPOCH_NAIVE = datetime(1970, 1, 1)


def _epoch_ms_to_naive_utc(value: int, name: str) -> datetime:
    if value < 0 or value > _MAX_EPOCH_MS:
        raise LocalizedProfileError(
            BizCode.INVALID_PARAMETER,
            "memory.perceptual.error.invalid_time_bound",
            message_params={"name": name},
            detail=f"{name}={value}",
            status_code=400,
        )
    return _EPOCH_NAIVE + timedelta(milliseconds=value)


class PerceptualMemoryService:
    def __init__(
        self,
        runtime: ProfileRuntime | None = None,
        *,
        repository: MemoryPerceptualRepository | None = None,
        end_users: EndUserService | None = None,
    ) -> None:
        if repository is not None:
            self.repository = repository
        elif runtime is not None:
            self.repository = MemoryPerceptualRepository(runtime.postgres)
        else:
            raise ValueError("Either runtime or repository must be provided")
        if end_users is not None:
            self.end_users = end_users
        elif runtime is not None:
            self.end_users = EndUserService.from_postgres(runtime.postgres)
        else:
            raise ValueError("Either runtime or end_users must be provided")

    async def _require_end_user(self, end_user_id: UUID, workspace_id: UUID) -> None:
        if not await self.end_users.exists_in_workspace(end_user_id, workspace_id):
            raise LocalizedProfileError(
                BizCode.USER_NOT_FOUND,
                "memory.errors.user_not_found",
                detail_key="memory.errors.user_not_in_workspace",
                status_code=200,
            )

    async def count(self, *, end_user_id: UUID, workspace_id: UUID) -> MemoryCount:
        await self._require_end_user(end_user_id, workspace_id)
        counts = await self.repository.count_by_type(end_user_id, workspace_id)
        return MemoryCount.model_validate(
            {
                "total": sum(counts.values()),
                "by_type": {
                    "vision": counts.get(PerceptualType.VISION.value, 0),
                    "audio": counts.get(PerceptualType.AUDIO.value, 0),
                    "text": counts.get(PerceptualType.TEXT.value, 0),
                    "conversation": counts.get(PerceptualType.CONVERSATION.value, 0),
                },
            }
        )

    async def timeline(
        self,
        *,
        end_user_id: UUID,
        workspace_id: UUID,
        perceptual_type: PerceptualType | None,
        page: int,
        pagesize: int,
        start_time: int | None = None,
        end_time: int | None = None,
        keyword: str | None = None,
    ) -> MemoryTimeline:
        await self._require_end_user(end_user_id, workspace_id)
        normalized_keyword = keyword.strip() if keyword is not None else None
        if not normalized_keyword:
            normalized_keyword = None
        start_at = (
            _epoch_ms_to_naive_utc(start_time, "start_time")
            if start_time is not None
            else None
        )
        end_at_exclusive = None
        if end_time is not None:
            end_at = _epoch_ms_to_naive_utc(end_time, "end_time")
            end_at_exclusive = end_at + timedelta(milliseconds=1)
        rows, total = await self.repository.timeline(
            end_user_id=end_user_id,
            workspace_id=workspace_id,
            perceptual_type=(int(perceptual_type) if perceptual_type is not None else None),
            page=page,
            pagesize=pagesize,
            keyword=normalized_keyword,
            start_at=start_at,
            end_at_exclusive=end_at_exclusive,
        )
        return MemoryTimeline.create(
            page=page,
            pagesize=pagesize,
            total=total,
            items=[self._timeline_item(row) for row in rows],
        )

    async def latest(
        self,
        *,
        end_user_id: UUID,
        workspace_id: UUID,
        perceptual_type: PerceptualType,
    ) -> LatestMemory | None:
        await self._require_end_user(end_user_id, workspace_id)
        row = await self.repository.latest(
            end_user_id=end_user_id,
            workspace_id=workspace_id,
            perceptual_type=int(perceptual_type),
        )
        if row is None:
            return None
        return LatestMemory.model_validate(self._latest_item(row, perceptual_type))

    def _timeline_item(self, row: dict[str, Any]) -> TimelineItem:
        meta_data = row.get("meta_data") or {}
        content = meta_data.get("content", {})
        parsed = (
            PerceptualContent(**content)
            if content
            else PerceptualContent(topic="Unknown", domain="Unknown", keywords=[])
        )
        return TimelineItem(
            id=row["id"],
            perceptual_type=PerceptualType(row["perceptual_type"]),
            storage_service=FileStorageService(row["storage_service"]),
            file_path=row["file_path"],
            file_name=row["file_name"],
            file_ext=row["file_ext"],
            summary=row["summary"],
            meta_data=meta_data,
            topic=parsed.topic,
            domain=parsed.domain,
            keywords=parsed.keywords,
            created_time=datetime_to_epoch_ms(row["created_time"]),
        )

    def _latest_item(self, row: dict[str, Any], perceptual_type: PerceptualType) -> dict[str, Any]:
        meta_data = row.get("meta_data") or {}
        modalities = meta_data.get("modalities")
        content = meta_data.get("content")
        if not modalities:
            raise ValueError(f"Modalities not defined, perceptual memory_id={row['id']}")
        if not content:
            raise ValueError(f"Content not defined, perceptual memory_id={row['id']}")
        parsed = PerceptualContent(**content)
        modal_type = {
            PerceptualType.VISION: VisualModal,
            PerceptualType.AUDIO: AudioModal,
            PerceptualType.TEXT: TextModal,
        }.get(perceptual_type)
        if modal_type is None:
            raise ValueError("Unsupported perceptual type")
        detail = modal_type(**modalities).model_dump()
        return {
            "id": str(row["id"]),
            "file_name": row["file_name"],
            "file_path": row["file_path"],
            "storage_type": row["storage_service"],
            "summary": row["summary"],
            "keywords": parsed.keywords,
            "topic": parsed.topic,
            "domain": parsed.domain,
            "created_time": datetime_to_epoch_ms(row["created_time"]),
            **detail,
        }
