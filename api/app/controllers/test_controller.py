import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Path, status
from fastapi.responses import StreamingResponse
from langchain_core.prompts import ChatPromptTemplate
from redbear_model.contracts import requires_bound_routing
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.error_codes import BizCode
from app.core.exceptions import BusinessException
from app.core.logging_config import get_api_logger
from app.core.models import RedBearChatModel, RedBearRerank
from app.core.models.embedding import RedBearEmbeddings
from app.core.response_utils import success
from app.db import get_db
from app.dependencies import (
    CurrentUserSnapshot,
    get_current_user,
    get_current_user_async,
)
from app.integrations.model.invoke_backend import RemoteInvokeRef, context_from_ref
from app.integrations.model.runtime import get_model_service_sync_client
from app.schemas.app_schema import AppChatRequest
from app.schemas.response_schema import ApiResponse
from app.services.conversation_service import ConversationService
from app.services.handoffs_service import (
    get_handoffs_service_for_app,
    reset_handoffs_service_cache,
)
from app.services.model_service import ModelConfigService

# 获取API专用日志器
api_logger = get_api_logger()


def _require_test_routes_enabled() -> None:
    """环境门禁：ENABLE_TEST_ROUTES 关闭时全部 /test 路由按 404 隐藏（默认关闭）。"""
    if not settings.ENABLE_TEST_ROUTES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


router = APIRouter(
    prefix="/test",
    tags=["test"],
    dependencies=[Depends(_require_test_routes_enabled)],
)


# ==================== 原有测试接口 ====================

def _test_model_ref(
    model_id: uuid.UUID,
    current_user: Annotated[CurrentUserSnapshot, Depends(get_current_user_async)],
    db: Annotated[Session, Depends(get_db)],
) -> tuple[RemoteInvokeRef, bool]:
    if current_user.tenant_id is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="缺少调用租户")
    config = ModelConfigService.get_model_by_id(db, model_id, tenant_id=current_user.tenant_id)
    if not config.is_active:
        raise BusinessException("模型配置不可用", BizCode.INVALID_PARAMETER)
    ref = RemoteInvokeRef(
        config_id=model_id, tenant_id=current_user.tenant_id,
        workspace_id=current_user.current_workspace_id, actor_id=current_user.id,
    )
    platform = config.provider == "speedbear" or (
        config.provider == "composite" and any(
            isinstance(member, dict) and member.get("provider") == "speedbear"
            for member in (config.config or {}).get("members") or ()
        )
    )
    probe = requires_bound_routing(config.provider, config.custom_channel_id, config.config)
    return ref, probe or platform


_TestModelRef = Annotated[tuple[RemoteInvokeRef, bool], Depends(_test_model_ref)]


def _probe(ref: RemoteInvokeRef, kind: str, message: str) -> dict:
    result = get_model_service_sync_client().call(
        "POST", "/internal/v1/models/validate", context=context_from_ref(ref),
        payload={"model_config_id": str(ref.config_id), "model_type": kind, "test_message": message},
    )
    envelope = result.payload if isinstance(result.payload, dict) else {}
    data = envelope.get("data")
    if result.status_code != 200 or envelope.get("code") != 0 or not isinstance(data, dict):
        if envelope.get("code") == BizCode.QUOTA_EXCEEDED:
            raise BusinessException("额度不足", BizCode.QUOTA_EXCEEDED)
        raise BusinessException("模型验证服务暂不可用", BizCode.SERVICE_UNAVAILABLE)
    if data.get("failure_reason") == "quota_exceeded":
        raise BusinessException("额度不足", BizCode.QUOTA_EXCEEDED)
    if data.get("valid") is not True:
        raise BusinessException("模型验证失败", BizCode.MODEL_CONFIG_INVALID)
    return data


@router.get("/llm/{model_id}", response_model=ApiResponse)
def test_llm(target: _TestModelRef) -> dict:
    ref, probe = target
    if probe:
        question = "What is LangChain?"
        answer = _probe(ref, "llm", question)
        return success(msg="测试LLM成功", data={"question": question, "answer": answer["response"]})
    try:
        # sync def 路由（线程池执行）：同步站点用阻塞面构造，异步面未装
        llm = RedBearChatModel.for_invoke_sync_ref(ref)

        template = """Question: {question}

Answer: Let's think step by step."""
        prompt = ChatPromptTemplate.from_template(template)
        chain = prompt | llm
        answer = chain.invoke({"question": "What is LangChain?"})
        return success(msg="测试LLM成功", data={"question": "What is LangChain?", "answer": answer})
       
    except Exception as e:
        api_logger.error("测试LLM失败: %s", type(e).__name__)
        raise


@router.get("/embedding/{model_id}", response_model=ApiResponse)
def test_embedding(target: _TestModelRef) -> dict:
    ref, probe = target
    if probe:
        _probe(ref, "embedding", "我想找一个适合学习的地方。")
        return success(msg="测试LLM成功")
    model = RedBearEmbeddings.for_invoke(ref)

    data = [
        "最近哪家咖啡店评价最好？",
        "附近有没有推荐的咖啡厅？",
        "明天天气预报说会下雨。",
        "北京是中国的首都。",
        "我想找一个适合学习的地方。"
    ]
    model.embed_documents(data)
    query = "我想找一个适合学习的地方。"
    model.embed_query(query)

    return success(msg="测试LLM成功")
       

@router.get("/rerank/{model_id}", response_model=ApiResponse)
def test_rerank(target: _TestModelRef) -> dict:
    ref, probe = target
    if probe:
        result = _probe(ref, "rerank", "最近哪家咖啡店评价最好？")
        return success(msg="测试Rerank成功", data=result)
    model = RedBearRerank.for_invoke(ref)
    query = "最近哪家咖啡店评价最好？"
    data = [
        "最近哪家咖啡店评价最好？",
        "附近有没有推荐的咖啡厅？",
        "明天天气预报说会下雨。",
        "北京是中国的首都。",
        "我想找一个适合学习的地方。"
    ]
    scores = model.rerank(query=query, documents=data, top_n=3)
    return success(msg="测试Rerank成功", data={"query": query, "documents": data, "scores": scores})


# ==================== Handoffs 测试接口 ====================

@router.post("/handoffs/{app_id}")
async def test_handoffs(
    app_id: uuid.UUID = Path(..., description="应用 ID"),
    request: AppChatRequest = Body(...),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """测试 Agent Handoffs 功能
    
    演示 LangGraph 实现的多 Agent 协作和动态切换
    
    - 从数据库 multi_agent_config 获取 Agent 配置
    - 根据用户问题自动切换到合适的 Agent
    - 使用 conversation_id 保持会话状态
    - 通过 stream 参数控制是否流式输出
    
    事件类型（流式）：
    - start: 开始执行
    - agent: 当前 Agent 信息
    - message: 流式消息内容
    - handoff: Agent 切换事件
    - end: 执行结束
    - error: 错误信息
    """
    try:
        workspace_id = current_user.current_workspace_id

        # 获取或创建会话（同步 DB 工具卸载到线程池，避免阻塞事件循环）
        conversation_service = ConversationService(db)

        if request.conversation_id:
            # 验证会话存在
            conversation = await run_in_threadpool(
                conversation_service.get_conversation, uuid.UUID(request.conversation_id)
            )
            if not conversation:
                raise HTTPException(status_code=404, detail="会话不存在")
            conversation_id = str(conversation.id)
        else:
            # 创建新会话
            conversation = await run_in_threadpool(
                conversation_service.create_or_get_conversation,
                app_id=app_id,
                workspace_id=workspace_id,
                user_id=request.user_id,
                is_draft=True
            )
            conversation_id = str(conversation.id)

        # 根据 stream 参数决定返回方式
        if request.stream:
            # 流式返回
            service = await run_in_threadpool(
                get_handoffs_service_for_app, app_id, db, streaming=True
            )
            return StreamingResponse(
                service.chat_stream(
                    message=request.message,
                    conversation_id=conversation_id
                ),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no"
                }
            )
        else:
            # 非流式返回
            service = await run_in_threadpool(
                get_handoffs_service_for_app, app_id, db, streaming=False
            )
            result = await service.chat(
                message=request.message,
                conversation_id=conversation_id
            )
            return success(data=result, msg="Handoffs 测试成功")
        
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        api_logger.error(f"Handoffs 测试失败: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/handoffs/{app_id}/agents", response_model=ApiResponse)
def get_handoff_agents(
    app_id: uuid.UUID = Path(..., description="应用 ID"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    """获取应用的 Handoff Agent 列表"""
    try:
        service = get_handoffs_service_for_app(app_id, db, streaming=False)
        agents = service.get_agents()
        return success(data={"agents": agents}, msg="获取 Agent 列表成功")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        api_logger.error(f"获取 Agent 列表失败: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/handoffs/{app_id}/reset")
def reset_handoff_service(
    app_id: uuid.UUID = Path(..., description="应用 ID"),
    current_user=Depends(get_current_user)
):
    """重置指定应用的 Handoff 服务缓存"""
    reset_handoffs_service_cache(app_id)
    return success(msg="Handoff 服务已重置")
