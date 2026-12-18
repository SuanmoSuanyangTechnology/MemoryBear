"""Management Wiki endpoints for reading published pages and their relationships."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from collections import Counter
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import WrapValidator

from ...application.runtime import ProcessRuntime
from ...errors import KnowledgeError
from ...errors.mapping import map_wiki_error
from ...rag.wiki.config import WikiError
from ...repositories.wiki import read
from ...services.wiki.runtime import transaction
from ..dependencies import Principal, get_principal, get_runtime, is_manager_request
from ..permission_dependencies import KNOWLEDGE_READ
from ..query_validation import localized_query_validation
from ..schemas.common import SuccessEnvelope, success

logger = logging.getLogger(__name__)
_in_flight = Counter()
_activity_lock = threading.Lock()

router = APIRouter(prefix="/knowledges/{kb_id}/wiki", tags=["wiki"])
PrincipalDep = Annotated[Principal, Depends(get_principal)]
RuntimeDep = Annotated[ProcessRuntime, Depends(get_runtime)]


def _scope(kb_id, principal):
    return {
        "kb_id": str(kb_id),
        "tenant_id": str(principal.tenant_id),
        "workspace_id": str(principal.workspace_id),
    }


def _types(value):
    values = tuple(part.strip() for part in (value or "").split(",") if part.strip())
    if set(values) - {"summary", "entity", "concept"}:
        raise KnowledgeError.from_code("KB_VALIDATION_ERROR")
    return tuple(sorted(set(values)))


def _tracked_read(runtime, operation, scope, key, kwargs):
    # HTTP 协程取消后线程中的查询可能还在运行。按实际事务生命周期统计，不缓存结果。
    with _activity_lock:
        _in_flight[key] += 1
        active = _in_flight[key]
    try:
        if active > 1:
            logger.info(
                "Wiki 等价查询并发 operation=%s kb_id=%s query=%s active=%d",
                operation.__name__, scope["kb_id"], key, active,
            )
        return transaction(runtime, operation, scope, **kwargs)
    finally:
        with _activity_lock:
            _in_flight[key] -= 1
            if not _in_flight[key]:
                del _in_flight[key]


async def _read(runtime, operation, scope, **kwargs):
    # 摘要只在本进程关联同范围、同参数的访问，不记录原始搜索内容。
    key = hash(json.dumps([operation.__name__, scope, kwargs], sort_keys=True, default=str))
    try:
        return await asyncio.to_thread(_tracked_read, runtime, operation, scope, key, kwargs)
    except asyncio.CancelledError:
        logger.info(
            "Wiki 请求取消 operation=%s kb_id=%s query=%s",
            operation.__name__, scope["kb_id"], key,
        )
        raise
    except WikiError as exc:
        raise map_wiki_error(exc) from exc


def _response(request, data):
    return success(data=data, msg="Wiki request completed")


@router.get(
    "/pages",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def list_pages(
    request: Request,
    kb_id: uuid.UUID,
    principal: PrincipalDep,
    runtime: RuntimeDep,
    document_id: Annotated[uuid.UUID | None, WrapValidator(localized_query_validation)] = None,
    page_types: str | None = None,
    keyword: str | None = Query(
        None, description="搜索 Wiki 标题、摘要和正文，不区分大小写的字面包含匹配；"
        "忽略首尾空白，空白不过滤，% 和 _ 按普通字符匹配。",
    ),
    sort_by: Annotated[
        Literal["id", "folder_path"],
        Query(description="排序方式。id 按页面 ID 排序，folder_path 按目录树顺序排序后分页。"),
    ] = "id",
    page: int = Query(1, ge=1),
    pagesize: int = Query(50, ge=1, le=200),
    limit: int | None = Query(None, ge=1, le=200, include_in_schema=False),
):
    pagesize = pagesize if "pagesize" in request.query_params else limit or pagesize
    return _response(
        request,
        await _read(
            runtime,
            read.list_pages,
            _scope(kb_id, principal),
            document_id=document_id if is_manager_request(request) else None,
            keyword=(keyword or "").strip(),
            page_types=_types(page_types),
            sort_by=sort_by,
            page=page,
            pagesize=pagesize,
            legacy=limit is not None and "pagesize" not in request.query_params,
        ),
    )


@router.get(
    "/pages/{page_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def page_detail(
    request: Request,
    kb_id: uuid.UUID,
    page_id: uuid.UUID,
    principal: PrincipalDep,
    runtime: RuntimeDep,
):
    return _response(
        request, await _read(runtime, read.detail, _scope(kb_id, principal), page_id=page_id)
    )


@router.get(
    "/tree",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def tree(
    request: Request,
    kb_id: uuid.UUID,
    principal: PrincipalDep,
    runtime: RuntimeDep,
    folder_id: uuid.UUID | None = None,
    page_types: str | None = None,
    page: int = Query(1, ge=1),
    pagesize: int = Query(50, ge=1, le=200),
    cursor: str | None = Query(
        None, pattern=r"^[01]:[0-9a-fA-F-]{36}$", include_in_schema=False
    ),
    limit: int | None = Query(None, ge=1, le=200, include_in_schema=False),
):
    if cursor:
        try:
            uuid.UUID(cursor[2:])
        except ValueError:
            raise KnowledgeError.from_code("KB_VALIDATION_ERROR") from None
    pagesize = pagesize if "pagesize" in request.query_params else limit or pagesize
    cursor = None if "page" in request.query_params else cursor
    return _response(
        request,
        await _read(
            runtime,
            read.tree,
            _scope(kb_id, principal),
            folder_id=str(folder_id) if folder_id else None,
            page_types=_types(page_types),
            page=page,
            pagesize=pagesize,
            cursor=cursor,
            legacy=(
                limit is not None
                and "page" not in request.query_params
                and "pagesize" not in request.query_params
            ),
        ),
    )


@router.get(
    "/index",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def index(request: Request, kb_id: uuid.UUID, principal: PrincipalDep, runtime: RuntimeDep):
    return _response(request, await _read(runtime, read.index, _scope(kb_id, principal)))


@router.get(
    "/graph",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def graph(
    request: Request,
    kb_id: uuid.UUID,
    principal: PrincipalDep,
    runtime: RuntimeDep,
    mode: Literal["overview", "ego"] = "overview",
    center_page_id: uuid.UUID | None = None,
    types: str | None = None,
    depth: int = Query(1, ge=1, le=2),
    limit: int = Query(500, ge=1, le=5000),
):
    if mode == "ego" and center_page_id is None:
        raise KnowledgeError.from_code("KB_VALIDATION_ERROR")
    return _response(
        request,
        await _read(
            runtime,
            read.graph,
            _scope(kb_id, principal),
            mode=mode,
            center_page_id=center_page_id,
            page_types=_types(types),
            depth=depth,
            node_limit=min(limit, runtime.settings.kb_wiki_graph_node_limit),
            edge_limit=runtime.settings.kb_wiki_graph_edge_limit,
        ),
    )
