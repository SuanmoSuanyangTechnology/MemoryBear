"""模型管理面端点（27 个；M7-3 机械移植自老单体 ``app/controllers/model_controller.py``）。

- 路径与声明顺序与宿主逐条对应（含 `/{model_id}` 静态段先声明、`/provider/apikeys`
  先于 `/{model_id}/apikeys` 的路由遮蔽约束）——M7-4 前缀代理按同路径直转
- 身份换内部头主体（``Principal``）：``tenant_id`` / ``actor_id`` / ``actor_name``
  分别对应宿主 ``current_user`` 的 tenant_id / id / username
- 配额装饰器换服务侧实现（D-M7-4），签名按 kwargs 取 ``db``/``principal``
"""

import json
import logging
import uuid
from typing import Any, Optional

import httpx
from error_core.diagnostics import format_diagnostics
from error_core.messages import user_message
from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse
from mem_permission.enforcement import (
    require_tenant_action,
    require_tenant_read,
    require_tenant_menu,
)
from observability_core.trace import get_trace_id
from pydantic import NaiveDatetime
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ...errors import BizCode, BusinessException
from ...i18n import get_current_locale
from ...infrastructure.model_provider_config import get_model_provider_metadata
from ...models.models_model import LoadBalanceStrategy, ModelConfig, ModelProvider, ModelType
from ...permission_runtime import configure_permission_runtime, get_permission_user
from ...runtime import ProcessRuntime
from ...schemas import model_schema
from ...schemas.custom_connection import (
    CreateConnection,
    DiscoverModels,
    EditConnection,
    EditModel,
)
from ...services import custom_connection
from ...services.composite_members import management_views
from ...services.model_channel_service import ChannelApiKeyService
from ...services.model_impact_service import collect_model_impact
from ...services.model_plaza_service import ModelPlazaService
from ...services.model_profile_view import wire_model_base, wire_model_config
from ...services.model_quota import check_model_activation_quota, check_model_quota
from ...services.model_service import ModelBaseService, ModelConfigService
from ...services.platform_probe import ProbeContext
from ...services.workspace_model_options import get_knowledge_model_options
from ..dependencies import (
    InvokePrincipal,
    Principal,
    get_async_db,
    get_invoke_principal,
    get_principal,
    get_runtime,
    get_sync_db,
)
from ..schemas.common import fail, success
from ..schemas.response_schema import ApiResponse, KnowledgeModelOptionsResponse

logger = logging.getLogger(__name__)

configure_permission_runtime()
router = APIRouter(
    prefix="/models",
    tags=["Models"],
)


def _parse_model_types(raw: list[str] | None) -> list[ModelType]:
    """``type`` query values (repeated / comma-separated) → enums; unknown values are a 400, not a 500."""
    if not raw:
        return []
    flat = [part.strip() for item in raw for part in item.split(",") if part.strip()]
    unique = list(dict.fromkeys(flat))
    try:
        return [ModelType(value.lower()) for value in unique]
    except ValueError as exc:
        raise BusinessException(
            f"未知的模型类型: {exc}", BizCode.INVALID_PARAMETER
        ) from exc


def _model_in_use_response(exc: BusinessException) -> JSONResponse | None:
    """模型被业务引用（RESOURCE_IN_USE）时渲染 409 信封；其他业务异常返回 None。

    全局异常处理器会丢弃 context，故此处按既有 JSONResponse 先例自行渲染。
    影响面清单只进入诊断串 ``error``，失败响应 ``data`` 恒为 ``{}``。
    """
    impact = exc.context.get("impact") if exc.code == BizCode.RESOURCE_IN_USE else None
    if impact is None:
        return None
    code = exc.code.value if isinstance(exc.code, BizCode) else exc.code
    locale = get_current_locale()
    msg = user_message(code, locale) or exc.message
    detail = exc.message
    if impact:
        detail = f"{detail} impact={json.dumps(impact, ensure_ascii=False, separators=(',', ':'))}"
    error = format_diagnostics(trace_id=get_trace_id(), detail=detail)
    return JSONResponse(status_code=409, content=fail(code, msg, error=error))


_LIST = ('tenant.models', None, 'custom_model')
_GROUP = ('tenant.models', None, 'manage_group')
_ACCOUNT = ('tenant.account', None, None)
_filter_read = require_tenant_read(_LIST, _GROUP)
_base_read = require_tenant_read(_LIST, _GROUP, _ACCOUNT)
_group_read = require_tenant_read(_GROUP, _ACCOUNT)
_list_read = require_tenant_read(_LIST, _ACCOUNT)


async def _grouped_models_read(
    request: Request, is_composite: Optional[bool] = Query(None),
    user=Depends(get_permission_user), db=Depends(get_async_db),
):
    # 分组编辑器需要普通模型候选；混合结果需两个入口，账户中心独立授权。
    if is_composite is False:
        return await _base_read(request, user, db)
    await _group_read(request, user, db)
    if is_composite is None:
        await _list_read(request, user, db)


_grouped_models_read.__permission_spec__ = _base_read.__permission_spec__
_plaza_read = require_tenant_menu('tenant.models')
_add_model = require_tenant_action('tenant.models', 'add_model')
_custom_model = require_tenant_action('tenant.models', 'custom_model')
_create_connection = require_tenant_action('tenant.models', 'create_connection')
_update_model = require_tenant_action('tenant.models', 'update_connection')
_delete_model = require_tenant_action('tenant.models', 'delete_model')
_update_group = require_tenant_action('tenant.models', 'manage_group')
_custom_write = [Depends(_custom_model), Depends(_create_connection)]
_custom_edit = [Depends(_custom_model), Depends(_update_model)]
_custom_delete = [Depends(_custom_model), Depends(_delete_model)]
_connection_delete = [Depends(_custom_model), Depends(require_tenant_action('tenant.models', 'delete_connection'))]
_discover = [Depends(_custom_model), Depends(require_tenant_action('tenant.models', 'fetch_models'))]


async def _plaza_connection(
    request: Request,
    connection_id: uuid.UUID | None = Query(None),
    user: Any = Depends(get_permission_user),
    db: AsyncSession = Depends(get_async_db),
) -> uuid.UUID | None:
    if connection_id is not None:
        await _custom_model(request, user, db)
        await _update_model(request, user, db)
    return connection_id


def _model_guard(*, deleting: bool):
    custom = _delete_model if deleting else _update_model

    async def guard(
        request: Request, model_id: uuid.UUID, user=Depends(get_permission_user),
        db: AsyncSession = Depends(get_async_db), principal: Principal = Depends(get_principal),
    ) -> None:
        # 与 delete_model 的取消添加判断保持一致：自带 SpeedBear Key 不是广场模型。
        row = (await db.execute(select(ModelConfig.provider, ModelConfig.is_public,
            ModelConfig.model_id, ModelConfig.channel_id).where(
            ModelConfig.id == model_id, ModelConfig.tenant_id == principal.tenant_id,
            ModelConfig.custom_removed_at.is_(None),
        ))).one_or_none()
        if row is not None and row.provider == ModelProvider.COMPOSITE:
            return await _update_group(request, user, db)
        if (deleting and row is not None and row.provider == ModelProvider.SPEEDBEAR
                and not row.is_public and row.model_id is not None and row.channel_id is None):
            return await _add_model(request, user, db)
        await _custom_model(request, user, db)
        await custom(request, user, db)

    alternatives = (_GROUP, _LIST)
    if deleting:
        alternatives += (('tenant.models', None, 'add_model'),)
    guard.__permission_spec__ = {**custom.__permission_spec__, 'alternatives': alternatives}
    return guard


_model_write = _model_guard(deleting=False)
_model_delete = _model_guard(deleting=True)


@router.get("/custom", response_model=ApiResponse, dependencies=[Depends(_custom_model)])
def list_custom_connections(
    db: Session = Depends(get_sync_db), principal: Principal = Depends(get_principal),
) -> dict:
    return success(data=custom_connection.list_connections(db, principal.tenant_id))


async def _custom_client(runtime: ProcessRuntime = Depends(get_runtime)) -> httpx.AsyncClient:
    return runtime.model_runtime.pool.custom_clients().async_client


@router.post("/custom/discover", response_model=ApiResponse, dependencies=_discover)
async def discover_custom_models(
    request: Request, body: DiscoverModels, client: httpx.AsyncClient = Depends(_custom_client),
    db: AsyncSession = Depends(get_async_db),
    principal: Principal = Depends(get_principal),
    user: Any = Depends(get_permission_user),
) -> dict:
    async def require_edit() -> None:
        await _update_model(request, user, db)

    return success(data=await custom_connection.discover_models(
        db, principal.tenant_id, body, client, require_edit=require_edit
    ))


@router.post("/custom/connections", response_model=ApiResponse, dependencies=_custom_write)
def create_custom_connection(
    body: CreateConnection, db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal),
    client: httpx.AsyncClient = Depends(_custom_client),
) -> dict | JSONResponse:
    try:
        return success(data=custom_connection.create_connection(
            db, principal.tenant_id, principal.actor_id, body, client
        ))
    except BusinessException as exc:
        if exc.code != BizCode.RESOURCE_ALREADY_EXISTS:
            raise
        return JSONResponse(status_code=409, content=fail(BizCode.RESOURCE_ALREADY_EXISTS.value, exc.message, data=exc.context))


@router.patch("/custom/connections/{connection_id}", response_model=ApiResponse,
              dependencies=_custom_edit)
def edit_custom_connection(
    connection_id: uuid.UUID, body: EditConnection, db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal),
    client: httpx.AsyncClient = Depends(_custom_client),
) -> dict:
    return success(data=custom_connection.maintain(db, principal, connection_id, body, client=client))


@router.patch("/custom/models/{config_id}", response_model=ApiResponse, dependencies=_custom_edit)
def edit_custom_model(
    config_id: uuid.UUID, body: EditModel, db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal),
    client: httpx.AsyncClient = Depends(_custom_client),
) -> dict:
    return success(data=custom_connection.maintain(db, principal, config_id, body, client=client))


@router.delete("/custom/models/{config_id}", response_model=ApiResponse, dependencies=_custom_delete)
def remove_custom_model(
    config_id: uuid.UUID, version: NaiveDatetime, db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal),
) -> dict:
    return success(data=custom_connection.maintain(
        db, principal, config_id, EditModel(version=version), delete=True
    ))


@router.delete("/custom/connections/{connection_id}", response_model=ApiResponse,
               dependencies=_connection_delete)
def delete_custom_connection(
    connection_id: uuid.UUID, version: NaiveDatetime, db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal),
) -> dict:
    return success(data=custom_connection.maintain(
        db, principal, connection_id, EditConnection(version=version), delete=True
    ))


@router.get("/knowledge-options", response_model=KnowledgeModelOptionsResponse)
def list_knowledge_model_options(
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_sync_db),
):
    """当前租户可用于知识库各选择框的模型，无候选时返回空数组。"""
    return success(data=get_knowledge_model_options(db, tenant_id=principal.tenant_id))


@router.get("/type", response_model=ApiResponse, dependencies=[Depends(_filter_read)])
def get_model_types():
    return success(msg="获取模型类型成功", data=list(ModelType))


@router.get("/provider", response_model=ApiResponse, dependencies=[Depends(_filter_read)])
def get_model_providers(
    principal: Principal = Depends(get_principal),
    model_type: ModelType | None = Query(None, description="按支持的模型类型筛选供应商"),
):
    _ = principal
    return success(msg="获取模型提供商成功", data=get_model_provider_metadata(model_type))


@router.get("/strategy", response_model=ApiResponse)
def get_model_strategies():
    return success(msg="获取模型策略成功", data=list(LoadBalanceStrategy))


@router.get("", response_model=ApiResponse)
def get_model_list(
        type: Optional[list[str]] = Query(None, description="模型类型筛选（支持多个，如 ?type=LLM 或 ?type=LLM,EMBEDDING）"),
        provider: Optional[model_schema.ModelProvider] = Query(None, description="提供商筛选(基于API Key)"),
        is_active: Optional[bool] = Query(None, description="激活状态筛选"),
        is_public: Optional[bool] = Query(None, description="公开状态筛选"),
        is_available: Optional[bool] = Query(None, description="可用性筛选（已启用且未弃用且渠道候选非空）"),
        search: Optional[str] = Query(None, description="搜索关键词"),
        db: Session = Depends(get_sync_db),
        principal: Principal = Depends(get_principal)
):
    """
    获取模型配置列表（全量返回裸数组，不分页）

    支持多个 type 参数：
    - 单个：?type=LLM
    - 多个（逗号分隔）：?type=LLM,EMBEDDING
    - 多个（重复参数）：?type=LLM&type=EMBEDDING

    is_available=true 时仅返回"已启用且未弃用且渠道候选非空"的模型（服务端全量探测后过滤），
    供选择器隐藏已禁用/已弃用/无渠道模型；is_deprecated 详情见响应字段。
    """
    logger.info(
        f"获取模型配置列表请求: type={type}, provider={provider}, is_available={is_available}, tenant_id={principal.tenant_id}")

    try:
        type_list = _parse_model_types(type)

        logger.info(f"获取模型type_list: {type_list}")
        query = model_schema.ModelConfigQuery(
            type=type_list,
            provider=provider,
            is_active=is_active,
            is_public=is_public,
            is_available=is_available,
            search=search
        )

        logger.debug(f"开始获取模型配置列表: {query.model_dump()}")
        models = ModelConfigService.get_model_list(db=db, query=query, tenant_id=principal.tenant_id)
        logger.info(f"模型配置列表获取成功: 数量={len(models)}")
        return success(data=models, msg="模型配置列表获取成功")
    except Exception as e:
        logger.error(f"获取模型配置列表失败: {str(e)}")
        raise


@router.get("/new", response_model=ApiResponse, dependencies=[Depends(_grouped_models_read)])
def get_model_list_new(
    type: Optional[list[str]] = Query(None, description="模型类型筛选（支持多个，如 ?type=LLM 或 ?type=LLM,EMBEDDING）"),
    provider: Optional[model_schema.ModelProvider] = Query(None, description="提供商筛选(基于ModelConfig)"),
    is_active: Optional[bool] = Query(None, description="激活状态筛选"),
    is_public: Optional[bool] = Query(None, description="公开状态筛选"),
    is_available: Optional[bool] = Query(None, description="可用性筛选（已启用且未弃用且渠道候选非空）"),
    search: Optional[str] = Query(None, description="搜索关键词"),
    is_composite: Optional[bool] = Query(None, description="组合模型筛选"),
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """
    获取模型配置列表

    支持多个 type 参数：
    - 单个：?type=LLM
    - 多个（逗号分隔）：?type=LLM,EMBEDDING
    - 多个（重复参数）：?type=LLM&type=EMBEDDING
    """
    logger.info(f"获取模型配置列表请求: type={type}, provider={provider}, tenant_id={principal.tenant_id}")

    try:
        type_list = _parse_model_types(type)

        logger.info(f"获取模型type_list: {type_list}")
        query = model_schema.ModelConfigQueryNew(
            type=type_list,
            provider=provider,
            is_active=is_active,
            is_public=is_public,
            is_available=is_available,
            is_composite=is_composite,
            search=search
        )

        logger.debug(f"开始获取模型配置列表: {query.model_dump()}")
        result = ModelConfigService.get_model_list_new(db=db, query=query, tenant_id=principal.tenant_id)
        logger.info(f"模型配置列表获取成功: 分组数={len(result)}, 总模型数={sum(len(item['models']) for item in result)}")
        return success(data=result, msg="模型配置列表获取成功")
    except Exception as e:
        logger.error(f"获取模型配置列表失败: {str(e)}")
        raise


@router.get("/model_plaza", response_model=ApiResponse,
            dependencies=[Depends(_plaza_read)])
def get_model_plaza_list(
    type: Optional[ModelType] = Query(None, description="模型类型"),
    provider: Optional[ModelProvider] = Query(None, description="供应商"),
    is_official: Optional[bool] = Query(None, description="是否官方模型"),
    is_deprecated: Optional[bool] = Query(None, description="是否弃用"),
    search: Optional[str] = Query(None, description="搜索关键词"),
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """模型广场查询接口（按供应商分组）"""

    query = model_schema.ModelBaseQuery(
        type=type,
        provider=provider,
        is_official=is_official,
        is_deprecated=is_deprecated,
        search=search
    )
    result = ModelBaseService.get_model_base_list(db=db, query=query, tenant_id=principal.tenant_id)
    return success(data=result, msg="模型广场列表获取成功")


@router.get("/model_plaza/{model_base_id}", response_model=ApiResponse, dependencies=[Depends(_plaza_read)])
def get_model_base_by_id(
    model_base_id: uuid.UUID,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """获取基础模型详情"""

    result = ModelBaseService.get_model_base_by_id(db=db, model_base_id=model_base_id)
    return success(data=wire_model_base(result), msg="基础模型获取成功")


@router.post("/model_plaza", response_model=ApiResponse)
def create_model_base(
    data: model_schema.ModelBaseCreate,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """创建基础模型"""

    result = ModelBaseService.create_model_base(db=db, data=data)
    return success(data=wire_model_base(result), msg="基础模型创建成功")


@router.put("/model_plaza/{model_base_id}", response_model=ApiResponse)
def update_model_base(
    model_base_id: uuid.UUID,
    data: model_schema.ModelBaseUpdate,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """更新基础模型"""

    # 不允许更改type类型
    if data.type is not None or data.provider is not None:
        raise BusinessException("不允许更改模型类型和供应商", BizCode.INVALID_PARAMETER)

    result = ModelBaseService.update_model_base(db=db, model_base_id=model_base_id, data=data)
    return success(data=wire_model_base(result), msg="基础模型更新成功")


@router.delete("/model_plaza/{model_base_id}", response_model=ApiResponse)
def delete_model_base(
    model_base_id: uuid.UUID,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """停用基础模型（软停用；引用面清单随响应返回，前端据此提示影响范围）"""

    impact = ModelBaseService.delete_model_base(db=db, model_base_id=model_base_id)
    return success(data=impact, msg="基础模型已停用")


@router.post("/model_plaza/{model_base_id}/add", response_model=ApiResponse,
             dependencies=[Depends(_add_model)])
def add_model_from_plaza(
    model_base_id: uuid.UUID,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal),
    connection_id: uuid.UUID | None = Depends(_plaza_connection),
) -> dict:
    """从模型广场添加模型到模型列表"""
    result = ModelBaseService.add_model_from_plaza(
        db=db, model_base_id=model_base_id, tenant_id=principal.tenant_id, connection_id=connection_id
    )
    return success(data=wire_model_config(result), msg="模型添加成功")


@router.get(
    "/plaza",
    response_model=ApiResponse,
    dependencies=[Depends(_plaza_read)],
)
def get_tenant_model_plaza(
    page: int = Query(1, ge=1, description="页码"),
    pagesize: int = Query(20, ge=1, le=100, description="每页数量"),
    keyword: Optional[str] = Query(None, max_length=255, description="搜索名称、描述或标签"),
    only_added: bool = Query(False, description="仅看本租户已添加模型"),
    model_type: Optional[str] = Query(None, alias="type", description="模型类型筛选"),
    is_official: Optional[bool] = Query(None, description="是否官方模型"),
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal),
) -> dict:
    data = ModelPlazaService.list_plaza(
        db,
        tenant_id=principal.tenant_id,
        page=page,
        pagesize=pagesize,
        keyword=keyword,
        only_added=only_added,
        model_type=model_type,
        is_official=is_official,
    )
    return success(data=data, msg="模型广场列表获取成功")


@router.post(
    "/plaza/{model_base_id}/add",
    response_model=ApiResponse,
    dependencies=[Depends(_add_model)],
)
def add_model_from_tenant_plaza(
    model_base_id: uuid.UUID,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal),
) -> dict:
    data = ModelPlazaService.add_from_plaza(
        db, tenant_id=principal.tenant_id, model_base_id=model_base_id
    )
    return success(data=data, msg="模型添加成功")


@router.get("/composite", response_model=ApiResponse, dependencies=[Depends(_group_read)])
def get_composite_models(
    search: str | None = Query(None, max_length=255, description="按分组名称模糊搜索"),
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal),
) -> dict:
    """查询可见的模型分组和按调度顺序排列的成员。"""
    return success(data=ModelConfigService.get_composite_list(db, principal.tenant_id, search))


@router.get("/{model_id}", response_model=ApiResponse)
def get_model_by_id(
    model_id: uuid.UUID,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
) -> dict:
    """
    根据ID获取模型配置（管理详情；弃用模型返回 200 并携带 is_deprecated 标记）
    """
    logger.info(f"获取模型配置请求: model_id={model_id}, tenant_id={principal.tenant_id}")

    try:
        logger.debug(f"开始获取模型配置: model_id={model_id}")
        result_orm = ModelConfigService.get_model_detail(db=db, model_id=model_id, tenant_id=principal.tenant_id)
        logger.info(f"模型配置获取成功: {result_orm.name}")

        if result_orm.provider == ModelProvider.COMPOSITE:
            detail = management_views(db, principal.tenant_id, [result_orm])[model_id]
            return success(data=detail, msg="模型配置获取成功")
        result_pydantic = wire_model_config(result_orm)
        result_pydantic.is_available = ModelConfigService.is_model_available(
            db, result_orm, principal.tenant_id
        )
        return success(data=result_pydantic, msg="模型配置获取成功")
    except Exception as e:
        logger.error(f"获取模型配置失败: model_id={model_id} - {str(e)}")
        raise


@router.post("", response_model=ApiResponse,
             dependencies=_custom_write)
async def create_model(
    model_data: model_schema.ModelConfigCreate,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """
    创建自定义模型

    - 内嵌 credential 必填：config 与点名渠道单事务落库
    - ASR 模型在实际调用时校验凭据；其他模型仍在创建时做活体验证
    """
    logger.info(f"创建模型配置请求: {model_data.name}, 用户: {principal.actor_name}, tenant_id={principal.tenant_id}")

    try:
        logger.debug(f"开始创建模型配置: {model_data.name}")
        result_orm = await ModelConfigService.create_model(
            db=db, model_data=model_data, tenant_id=principal.tenant_id,
            created_by=principal.actor_id,
        )
        logger.info(f"模型配置创建成功: {result_orm.name} (ID: {result_orm.id})")

        # 将ORM对象转换为Pydantic模型
        result = wire_model_config(result_orm)

        return success(data=result, msg="模型配置创建成功")
    except Exception as e:
        logger.error(f"创建模型配置失败: {model_data.name} - {str(e)}")
        raise


@router.post("/composite", response_model=ApiResponse,
             dependencies=[Depends(_update_group)])
@check_model_quota
def create_composite_model(
    model_data: model_schema.CompositeModelCreate,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
) -> dict:
    """创建分组，按提交顺序调度同类型成员。"""
    logger.info(f"创建组合模型请求: {model_data.name}, 用户: {principal.actor_name}, tenant_id={principal.tenant_id}")

    try:
        result_orm = ModelConfigService.create_composite_model(db=db, model_data=model_data, tenant_id=principal.tenant_id)
        logger.info(f"组合模型创建成功: {result_orm.name} (ID: {result_orm.id})")

        result = wire_model_config(result_orm).model_dump(mode="json")
        result["routing_strategy"] = model_data.routing_strategy
        return success(data=result, msg="组合模型创建成功")
    except Exception as e:
        logger.error(f"创建组合模型失败: {model_data.name} - {str(e)}")
        raise


@router.put("/composite/{model_id}", response_model=ApiResponse,
            dependencies=[Depends(_update_group)])
@check_model_activation_quota
def update_composite_model(
    model_id: uuid.UUID,
    model_data: model_schema.CompositeModelCreate,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
) -> dict | JSONResponse:
    """更新组合模型"""
    logger.info(f"更新组合模型请求: model_id={model_id}, 用户: {principal.actor_name}")

    try:
        if model_data.type is not None:
            raise BusinessException("不允许更改模型类型", BizCode.INVALID_PARAMETER)
        result_orm = ModelConfigService.update_composite_model(
            db=db, model_id=model_id, model_data=model_data, principal=principal
        )
        logger.info(f"组合模型更新成功: {result_orm.name} (ID: {model_id})")

        result = wire_model_config(result_orm).model_dump(mode="json")
        result["routing_strategy"] = model_data.routing_strategy
        return success(data=result, msg="组合模型更新成功")
    except BusinessException as exc:
        if exc.code != BizCode.RESOURCE_IN_USE:
            raise
        return JSONResponse(status_code=409, content=fail(BizCode.RESOURCE_IN_USE.value, exc.message))
    except Exception as e:
        logger.error(f"更新组合模型失败: model_id={model_id} - {str(e)}")
        raise


@router.delete("/composite/{model_id}", response_model=ApiResponse, dependencies=[Depends(_update_group)])
def delete_composite_model(
    model_id: uuid.UUID,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
) -> dict | JSONResponse:
    """删除组合模型"""
    logger.info(f"删除组合模型请求: model_id={model_id}, 用户: {principal.actor_name}")

    try:
        ModelConfigService.delete_model(db=db, model_id=model_id, principal=principal, composite_only=True)
        logger.info(f"组合模型删除成功: model_id={model_id}")
        return success(data={}, msg="组合模型删除成功")
    except BusinessException as exc:
        response = _model_in_use_response(exc)
        if response is None:
            raise
        logger.warning(f"组合模型被业务引用，拒绝删除: model_id={model_id}, total={exc.context['impact']['total']}")
        return response
    except Exception as e:
        logger.error(f"删除组合模型失败: model_id={model_id} - {str(e)}")
        raise


@router.put("/{model_id}", response_model=ApiResponse, dependencies=[Depends(_model_write)])
@check_model_activation_quota
def update_model(
    model_id: uuid.UUID,
    model_data: model_schema.ModelConfigUpdate,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
) -> dict | JSONResponse:
    """
    更新模型配置（启用前做渠道可用性预检：无候选 409，组合成员为空 400；
    显式禁用命中业务引用 409，影响面清单仅进入诊断串 error）
    """
    logger.info(f"更新模型配置请求: model_id={model_id}, 用户: {principal.actor_name}, tenant_id={principal.tenant_id}")

    if model_data.type is not None or model_data.provider is not None:
        raise BusinessException("不允许更改模型类型和供应商", BizCode.INVALID_PARAMETER)

    if model_data.is_active is not None:
        model_config = ModelConfigService.get_editable_model(db, model_id, principal.tenant_id)
        if model_data.is_active:
            ChannelApiKeyService.assert_enableable(db, model_config, principal.tenant_id)
        elif model_config.is_active:
            # 显式禁用（true→false 跃迁）引用门禁（D13②）：编辑已禁用模型不误拦
            impact = collect_model_impact(db, [model_id])
            if impact["total"] > 0:
                logger.warning(f"模型被业务引用，拒绝禁用: model_id={model_id}, total={impact['total']}")
                exc = BusinessException(
                    f"模型正被 {impact['total']} 处业务引用，无法禁用",
                    BizCode.RESOURCE_IN_USE,
                    context={"impact": impact},
                )
                response = _model_in_use_response(exc)
                if response is not None:
                    return response
                raise exc

    try:
        logger.debug(f"开始更新模型配置: model_id={model_id}")
        result_orm = ModelConfigService.update_model(db=db, model_id=model_id, model_data=model_data, tenant_id=principal.tenant_id)
        logger.info(f"模型配置更新成功: {result_orm.name} (ID: {model_id})")

        # 将ORM对象转换为Pydantic模型
        result_pydantic = wire_model_config(result_orm)

        return success(data=result_pydantic, msg="模型配置更新成功")
    except Exception as e:
        logger.error(f"更新模型配置失败: model_id={model_id} - {str(e)}")
        raise


@router.delete("/{model_id}", response_model=ApiResponse, dependencies=[Depends(_model_delete)])
def delete_model(
    model_id: uuid.UUID,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
) -> dict | JSONResponse:
    """
    删除模型配置
    """
    logger.info(f"删除模型配置请求: model_id={model_id}, 用户: {principal.actor_name}, tenant_id={principal.tenant_id}")

    try:
        logger.debug(f"开始删除模型配置: model_id={model_id}")
        ModelConfigService.delete_model(db=db, model_id=model_id, principal=principal)
        logger.info(f"模型配置删除成功: model_id={model_id}")
        return success(data={}, msg="模型配置删除成功")
    except BusinessException as exc:
        response = _model_in_use_response(exc)
        if response is None:
            raise
        logger.warning(f"模型被业务引用，拒绝删除: model_id={model_id}, total={exc.context['impact']['total']}")
        return response
    except Exception as e:
        logger.error(f"删除模型配置失败: model_id={model_id} - {str(e)}")
        raise


# ---------- Provider 域凭据（provider 级公共渠道；声明必须先于 /{model_id}/apikeys） ----------
@router.get("/provider/apikeys", response_model=ApiResponse, dependencies=[Depends(_custom_model)])
def list_provider_api_keys(
    provider: Optional[str] = Query(None, description="供应商筛选"),
    is_active: Optional[bool] = Query(None, description="渠道启停筛选"),
    source: Optional[str] = Query(None, description="来源筛选（manual/platform/import）"),
    page: int = Query(1, ge=1, description="页码"),
    pagesize: int = Query(10, ge=1, le=100, description="每页数量"),
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """获取租户 provider 级公共凭据列表（脱敏；覆盖该供应商全部未点名模型；点名渠道在模型域管理）"""
    logger.info(f"获取渠道凭据列表请求: provider={provider}, 用户: {principal.actor_name}")

    try:
        result = ChannelApiKeyService.list_provider_keys(
            db=db,
            tenant_id=principal.tenant_id,
            provider=provider,
            is_active=is_active,
            source=source,
            page=page,
            pagesize=pagesize,
        )
        return success(data=result, msg="渠道凭据列表获取成功")
    except Exception as e:
        logger.error(f"获取渠道凭据列表失败: {str(e)}")
        raise


@router.post("/provider/apikeys", response_model=ApiResponse, dependencies=_custom_write)
async def create_provider_api_key(
    api_key_data: model_schema.ProviderApiKeyCreate,
    response: Response,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """
    登记供应商公共凭据（覆盖该供应商全部未点名模型）

    登记前服务端自选锚点模型做一次活体验证，失败 400 零落库。
    同凭据同端点已存在时幂等合并（200，不覆盖既有属性）；命中同凭据点名行时
    原地升级为 provider 级（200，覆盖集扩展为全量）；新建 201。
    """
    logger.info(f"登记供应商公共凭据请求: provider={api_key_data.provider}, 用户: {principal.actor_name}")

    try:
        result, action = await ChannelApiKeyService.create_provider_key(
            db=db,
            data=api_key_data,
            tenant_id=principal.tenant_id,
            created_by=principal.actor_id,
        )
        if action == "created":
            response.status_code = status.HTTP_201_CREATED
        msg = {
            "created": "凭据登记成功",
            "upgraded": "凭据已合并，该渠道已升级为 provider 级公共凭据",
        }.get(action, "凭据已存在（合并到既有渠道）")
        logger.info(f"供应商公共凭据登记完成: provider={api_key_data.provider} action={action}")
        return success(data=result, msg=msg)
    except Exception as e:
        logger.error(f"登记供应商公共凭据失败: {str(e)}")
        raise


@router.get("/provider/apikeys/{apikey_id}", response_model=ApiResponse, dependencies=[Depends(_custom_model)])
def get_provider_api_key(
    apikey_id: uuid.UUID,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """获取渠道凭据详情（脱敏；删除影响面 = model_names 覆盖清单）"""
    logger.info(f"获取渠道凭据详情请求: apikey_id={apikey_id}, 用户: {principal.actor_name}")

    try:
        result = ChannelApiKeyService.get_provider_key(
            db=db, apikey_id=apikey_id, tenant_id=principal.tenant_id
        )
        return success(data=result, msg="渠道凭据获取成功")
    except Exception as e:
        logger.error(f"获取渠道凭据失败: apikey_id={apikey_id} - {str(e)}")
        raise


@router.put("/provider/apikeys/{apikey_id}", response_model=ApiResponse, dependencies=_custom_edit)
async def update_provider_api_key(
    apikey_id: uuid.UUID,
    api_key_data: model_schema.ProviderApiKeyUpdate,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """更新渠道凭据（属性 / 启停 / 重填凭据；model_names 不可改）。

    provider 级渠道重填 api_key 前先做活体验证，失败 400 零落库。
    """
    logger.info(f"更新渠道凭据请求: apikey_id={apikey_id}, 用户: {principal.actor_name}")

    try:
        result = await ChannelApiKeyService.update_provider_key(
            db=db, apikey_id=apikey_id, data=api_key_data, tenant_id=principal.tenant_id
        )
        return success(data=result, msg="渠道凭据更新成功")
    except Exception as e:
        logger.error(f"更新渠道凭据失败: apikey_id={apikey_id} - {str(e)}")
        raise


@router.delete("/provider/apikeys/{apikey_id}", response_model=ApiResponse, dependencies=_connection_delete)
def delete_provider_api_key(
    apikey_id: uuid.UUID,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """删除渠道凭据本体（不可恢复；影响面由列表/详情前置提示）"""
    logger.info(f"删除渠道凭据请求: apikey_id={apikey_id}, 用户: {principal.actor_name}")

    try:
        ChannelApiKeyService.delete_provider_key(
            db=db, apikey_id=apikey_id, tenant_id=principal.tenant_id
        )
        logger.info(f"渠道凭据删除成功: apikey_id={apikey_id}")
        return success(msg="渠道凭据删除成功")
    except Exception as e:
        logger.error(f"删除渠道凭据失败: apikey_id={apikey_id} - {str(e)}")
        raise


# ---------- 模型域凭据（点名渠道列表 + 登记 + 解绑） ----------
@router.get("/{model_id}/apikeys", response_model=ApiResponse, dependencies=[Depends(_custom_model)])
def get_model_api_keys(
    model_id: uuid.UUID,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """
    获取模型级（点名）渠道列表（脱敏；含停用，停用态可在此重新启用）

    管理面口径（非运行期候选链）：不含供应商公共备援；启停/编辑复用
    `PUT /models/provider/apikeys/{apikey_id}`，解绑走本域 DELETE。
    """
    logger.info(f"获取模型渠道凭据列表请求: model_id={model_id}, 用户: {principal.actor_name}")

    try:
        result = ChannelApiKeyService.list_model_candidates(
            db=db, model_id=model_id, tenant_id=principal.tenant_id
        )
        logger.info(f"模型渠道凭据列表获取成功: 数量={len(result)}")
        return success(data=result, msg="模型渠道凭据列表获取成功")
    except Exception as e:
        logger.error(f"获取模型渠道凭据列表失败: model_id={model_id} - {str(e)}")
        raise


@router.post("/{model_id}/apikeys", response_model=ApiResponse, status_code=status.HTTP_201_CREATED,
             dependencies=_custom_write)
async def create_model_api_key(
    model_id: uuid.UUID,
    api_key_data: model_schema.ApiKeyRegister,
    response: Response,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """
    为模型登记点名凭据（provider/真实模型名由服务端按模型配置读取）

    ASR 模型在实际调用时校验凭据；其他模型登记前做一次活体验证。
    同凭据同端点已存在时幂等合并（公共渠道吸收为 no-op）。
    新建 201；幂等合并/吸收 200。
    """
    logger.info(f"登记模型凭据请求: model_id={model_id}, 用户: {principal.actor_name}")

    try:
        result, action = await ChannelApiKeyService.add_model_key(
            db=db,
            model_id=model_id,
            data=api_key_data,
            tenant_id=principal.tenant_id,
            created_by=principal.actor_id,
        )
        if action != "created":
            response.status_code = status.HTTP_200_OK
        msg = "凭据登记成功" if action == "created" else "凭据已存在（合并到既有渠道）"
        logger.info(f"模型凭据登记完成: model_id={model_id} action={action}")
        return success(data=result, msg=msg)
    except Exception as e:
        logger.error(f"登记模型凭据失败: model_id={model_id} - {str(e)}")
        raise


@router.delete("/{model_id}/apikeys/{apikey_id}", response_model=ApiResponse,
               dependencies=_connection_delete)
def unbind_model_api_key(
    model_id: uuid.UUID,
    apikey_id: uuid.UUID,
    db: Session = Depends(get_sync_db),
    principal: Principal = Depends(get_principal)
):
    """
    解绑模型凭据（点名渠道移除该模型；移除后无点名模型则凭据随之删除）

    供应商公共凭据不可在此解绑，请前往 Provider 域停用/删除。
    """
    logger.info(
        f"解绑模型凭据请求: model_id={model_id}, apikey_id={apikey_id}, 用户: {principal.actor_name}"
    )

    try:
        result = ChannelApiKeyService.unbind_model_key(
            db=db, model_id=model_id, apikey_id=apikey_id, tenant_id=principal.tenant_id
        )
        logger.info(f"模型凭据解绑成功: model_id={model_id}, apikey_id={apikey_id} deleted={result['deleted']}")
        msg = "凭据解绑成功（该凭据已随之删除）" if result["deleted"] else "凭据解绑成功"
        return success(data=result, msg=msg)
    except Exception as e:
        logger.error(f"解绑模型凭据失败: model_id={model_id}, apikey_id={apikey_id} - {str(e)}")
        raise


@router.post("/validate", response_model=ApiResponse)
async def validate_model_config(
    request: Request,
    validate_data: model_schema.ModelValidateRequest,
    db: Session = Depends(get_sync_db),
    principal: InvokePrincipal = Depends(get_invoke_principal),
    runtime: ProcessRuntime = Depends(get_runtime),
) -> dict:
    """
    验证模型配置是否有效

    支持验证不同类型的模型：
    - llm: 大语言模型
    - embedding: 向量模型
    - rerank: 重排序模型

    二选一形态：候选明文凭据（model_name/provider/api_key），或既有配置
    config_id（凭据与能力列由服务内解析，明文不出宿主边界）。平台试调记录实际用量，
    actor 可缺省（宿主 SSO 等无用户身份的调用方）；tenant 头仍必填。
    """
    logger.info(
        f"验证模型配置请求: {validate_data.model_name or validate_data.model_config_id} "
        f"({validate_data.model_type}), 用户: {principal.actor_name or '-'}"
    )

    result = await ModelConfigService.validate_model_config(
        db=db,
        model_name=validate_data.model_name,
        provider=validate_data.provider,
        api_key=validate_data.api_key,
        api_base=validate_data.api_base,
        model_type=validate_data.model_type,
        test_message=validate_data.test_message,
        input_modalities=validate_data.input_modalities,
        output_modalities=validate_data.output_modalities,
        features=validate_data.features,
        model_config_id=validate_data.model_config_id,
        context=ProbeContext.from_request(request, principal),
        client_pool=runtime.model_runtime.pool,
        tenant_id=principal.tenant_id,
    )

    return success(data=model_schema.ModelValidateResponse(**result), msg="验证完成")
