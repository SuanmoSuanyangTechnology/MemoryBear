"""管理端 FAQ 异步导入入口。"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from ...application.runtime import ProcessRuntime
from ...services import wiki_faq_import as service
from ..dependencies import Principal, get_runtime, manager_principal
from ..import_payload import JSON_ENVELOPE_BYTES, read_import_payload
from ..permission_dependencies import exempt
from ..schemas.common import SuccessEnvelope, success
from .wiki_faq import scope_for

router = APIRouter(prefix="/knowledges/{kb_id}/faqs/import", tags=["wiki-faq"])


class FAQImportItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    standard_question: StrictStr
    standard_answer: StrictStr
    source_position: int = Field(ge=1, strict=True)


class FAQImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["append", "replace"]
    items: list[FAQImportItem] = Field(min_length=1)


class FAQImportActiveTask(BaseModel):
    task_id: UUID | None = Field(description="排队中或执行中的导入任务 ID，无任务时为 null")


async def read_payload(request: Request, max_bytes: int) -> FAQImportRequest:
    return await read_import_payload(request, max_bytes, FAQImportRequest)


@router.post(
    "",
    status_code=202,
    response_model=SuccessEnvelope[dict],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["mode", "items"],
                        "properties": {
                            "mode": {"type": "string", "enum": ["append", "replace"]},
                            "items": {
                                "type": "array",
                                "minItems": 1,
                                "items": FAQImportItem.model_json_schema(),
                            },
                        },
                    },
                }
            },
        }
    },
)
@exempt("待确认")
async def submit_import(
    request: Request,
    kb_id: UUID,
    principal: Annotated[Principal, Depends(manager_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
):
    payload = await read_payload(request, runtime.settings.max_file_size + JSON_ENVELOPE_BYTES)
    return success(
        await service.submit(runtime, scope_for(kb_id, principal), principal.actor_id, payload)
    )


@router.get(
    "",
    response_model=SuccessEnvelope[FAQImportActiveTask],
    summary="查询当前 FAQ 导入任务",
)
@exempt("待确认")
async def import_active_task(
    kb_id: UUID,
    principal: Annotated[Principal, Depends(manager_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
):
    task_id = await service.active_task_id(runtime, scope_for(kb_id, principal))
    return success({"task_id": task_id})


@router.get(
    "/{task_id}",
    response_model=SuccessEnvelope[dict],
)
@exempt("待确认")
async def import_progress(
    kb_id: UUID,
    task_id: UUID,
    principal: Annotated[Principal, Depends(manager_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
):
    return success(await service.progress(runtime, scope_for(kb_id, principal), task_id))
