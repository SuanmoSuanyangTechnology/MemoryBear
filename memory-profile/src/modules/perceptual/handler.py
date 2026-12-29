"""HTTP handlers for perceptual memory reads."""

from __future__ import annotations

from src.common.errors import BizCode, LocalizedProfileError, ProfileError
from src.common.responses import ApiResponse
from src.common.validation import parse_required_uuid
from src.middleware.auth import MemoryPrincipal
from src.runtime import ProfileRuntime
from src.schemas.perceptual import LatestMemory, MemoryCount, MemoryTimeline, PerceptualType
from src.services.perceptual import PerceptualMemoryService

CountApiResponse = ApiResponse[MemoryCount]
TimelineApiResponse = ApiResponse[MemoryTimeline]
LatestApiResponse = ApiResponse[LatestMemory]


class PerceptualMemoryHandler:
    def __init__(
        self,
        runtime: ProfileRuntime | None = None,
        *,
        service: PerceptualMemoryService | None = None,
    ) -> None:
        if service is not None:
            self.service = service
        elif runtime is not None:
            self.service = PerceptualMemoryService(runtime)
        else:
            raise ValueError("Either runtime or service must be provided")

    async def count(self, context: MemoryPrincipal, end_user_id: str) -> CountApiResponse:
        data = await self._read(
            self.service.count,
            "memory.perceptual.error.count_failed",
            end_user_id=parse_required_uuid(end_user_id),
            workspace_id=context.workspace_id,
        )
        return CountApiResponse(data=data, msg="Memory statistics retrieved successfully")

    async def timeline(
        self,
        context: MemoryPrincipal,
        end_user_id: str,
        *,
        perceptual_type: PerceptualType | None,
        page: int,
        page_size: int,
        start_time: int | None = None,
        end_time: int | None = None,
        keyword: str | None = None,
    ) -> TimelineApiResponse:
        if start_time is not None and end_time is not None and start_time > end_time:
            raise LocalizedProfileError(
                BizCode.INVALID_PARAMETER,
                "memory.perceptual.error.invalid_time_window",
                detail=f"start={start_time}, end={end_time}",
                status_code=400,
            )
        data = await self._read(
            self.service.timeline,
            "memory.perceptual.error.timeline_failed",
            end_user_id=parse_required_uuid(end_user_id),
            workspace_id=context.workspace_id,
            perceptual_type=perceptual_type,
            page=page,
            page_size=page_size,
            start_time=start_time,
            end_time=end_time,
            keyword=keyword,
        )
        return TimelineApiResponse(
            data=data,
            msg="Perceptual memory timeline retrieved successfully",
        )

    async def latest(
        self,
        context: MemoryPrincipal,
        end_user_id: str,
        perceptual_type: PerceptualType,
    ) -> LatestApiResponse:
        label = {
            PerceptualType.VISION: "visual",
            PerceptualType.AUDIO: "audio",
            PerceptualType.TEXT: "text",
        }[perceptual_type]
        data = await self._read(
            self.service.latest,
            f"memory.perceptual.error.latest_{label}_failed",
            end_user_id=parse_required_uuid(end_user_id),
            workspace_id=context.workspace_id,
            perceptual_type=perceptual_type,
        )
        payload = data if data is not None else {}
        return LatestApiResponse(
            data=payload,
            msg=(
                f"Latest {label} memory retrieved successfully"
                if data is not None
                else f"No {label} memory available"
            ),
        )

    @staticmethod
    async def _read(method, message_key: str, **kwargs):
        try:
            return await method(**kwargs)
        except ProfileError:
            raise
        except Exception as exc:
            raise LocalizedProfileError(
                BizCode.INTERNAL_ERROR, message_key, status_code=200
            ) from exc
