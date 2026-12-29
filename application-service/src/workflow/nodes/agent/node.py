"""
Agent node implementation

A workflow node with autonomous reasoning + tool calling (ReAct / Function Calling).

Internally reuses the ``LangChainAgent`` execution engine to drive the tool-calling
loop and the ``ToolService`` + ``LangchainToolWrapper`` tool adaptation layer.
Configuration and execution flow mirror the LLM node
(error_handle / memory / thinking).
"""

import asyncio
import logging
import json
import uuid
from copy import deepcopy
from typing import Any

from langchain_core.messages import AIMessage
from langgraph.config import get_stream_writer
from sqlalchemy import select

from ....agent.langchain_agent import DEFAULT_AGENT_ROLE_PROMPT, LangChainAgent
from ....errors import BizCode
from ....errors import BusinessException
from ...engine.state_manager import WorkflowState
from ...engine.variable_pool import VariablePool
from .config import AgentNodeConfig
from ..base_node import BaseNode
from ....utils.workflow_node_types import HttpErrorHandle
from ....utils.model_parameter_defaults import DEFAULT_MAX_TOKENS
from ..llm.config import strip_unsupported_llm_params, validate_llm_param_constraints
from ...variable.base_variable import FileObject, VariableType
from ....db import get_async_db_context, get_db_read
from ....integrations.knowledge.contracts import KnowledgeRetrievalSource
from ....integrations.model.errors import ModelInvokeCancelledError
from ....models import ModelFeature
from ....models.workspace_model import Workspace
from ....schemas.app_schema import FileInput, TransferMethod
from ....schemas.model_schema import ModelInfo
from ....services.context_engine_manager import ContextEngineManager
from ....services.model_service import ModelConfigService
from ....services.published_agent_runner import PublishedAgentRunner
from ....services.tool_service import ToolService
from ....tools.langchain_adapter import LangchainAdapter, plan_tool_selections

logger = logging.getLogger(__name__)


class AgentNode(BaseNode):
    """Agent node

    Supports streaming and non-streaming output. The agent loops autonomously through
    reasoning, tool selection and tool calls until it reaches the final answer.

    Configuration example:
    {
        "type": "agent",
        "config": {
            "model_id": "uuid",
            "system_prompt": "You are a professional research assistant.",
            "message": "{{ sys.message }}",
            "tools": [
                {"tool_id": "uuid", "tool_type": "builtin", "operation": null, "enabled": true}
            ],
            "max_iterations": 10
        }
    }
    """

    def __init__(self, node_config: dict[str, Any], workflow_config: dict[str, Any], down_stream_nodes: list[str]):
        super().__init__(node_config, workflow_config, down_stream_nodes)
        self.typed_config: AgentNodeConfig | None = None
        self.model_info: ModelInfo | None = None
        self._rendered_message: str = ""
        self._rendered_context: str = ""
        self._param_warnings: list[str] = []
        self._citations: list[dict[str, Any]] = []
        self._reference_meta: dict[str, Any] = {}

    def _output_types(self) -> dict[str, VariableType]:
        return {
            "output": VariableType.STRING,
            "branch_signal": VariableType.STRING,
            "reasoning_content": VariableType.STRING,
            "token_usage": VariableType.OBJECT,
            "files": VariableType.ARRAY_FILE,
            "json": VariableType.ARRAY_OBJECT,
            "param_warnings": VariableType.ARRAY_STRING,
            "citations": VariableType.ARRAY_OBJECT,
            "reference_meta": VariableType.OBJECT,
        }

    # ------------------------------------------------------------------
    # Preparation stage
    # ------------------------------------------------------------------
    def _resolve_tenant_id(self, variable_pool: VariablePool) -> Any:
        """Resolve the tenant ID (needed for tool loading)"""
        tenant_id = self.get_variable("sys.tenant_id", variable_pool, strict=False)
        if tenant_id:
            return tenant_id

        workspace_id = self.get_variable("sys.workspace_id", variable_pool, strict=False)
        if workspace_id:
            from ....repositories.tool_repository import ToolRepository
            with get_db_read() as db:
                tenant_id = ToolRepository.get_tenant_id_by_workspace_id(db, workspace_id)
        return tenant_id

    async def _resolve_tenant_id_async(self, variable_pool: VariablePool) -> Any:
        tenant_id = self.get_variable("sys.tenant_id", variable_pool, strict=False)
        if tenant_id:
            return tenant_id

        workspace_id = self.get_variable("sys.workspace_id", variable_pool, strict=False)
        if not workspace_id:
            return None

        async with get_async_db_context() as db:
            return (
                await db.execute(
                    select(Workspace.tenant_id).where(Workspace.id == workspace_id)
                )
            ).scalar_one_or_none()

    async def _load_tools_async(
            self,
            variable_pool: VariablePool,
            state: WorkflowState,
    ) -> list:
        """Load tool-library tools plus the agent's built-in knowledge base / long-term memory tools."""
        selectors = [s for s in (self.typed_config.tools or []) if s.enabled]
        user_id = self.get_variable("sys.user_id", variable_pool, strict=False)
        workspace_id = self.get_variable("sys.workspace_id", variable_pool, strict=False)
        # Regular tool-library tools run under the real conversation whenever one
        # exists; only conversational workflows carry it.
        conversation_id = self.get_variable("sys.conversation_id", variable_pool, strict=False)
        if not conversation_id:
            # Single-node dry run / conversation-less workflow: fixed sandbox directory ID
            # derived by WorkflowService (only partitions the sandbox directory).
            conversation_id = (
                state.get("__debug_conversation_id")
                or self.get_variable("sys.sandbox_session_id", variable_pool, strict=False)
            )
        langchain_tools = []

        # Regular tools need tenant context; the built-in knowledge/memory tools must not
        # be blocked when tenant resolution for regular tools fails.
        if selectors:
            tenant_id = await self._resolve_tenant_id_async(variable_pool)
            if not tenant_id:
                logger.warning(f"节点 {self.node_id}: 缺少租户 ID，跳过工具库工具加载")
            else:
                async with get_async_db_context() as db:
                    tool_service = ToolService(db)
                    instances = {}
                    selections = plan_tool_selections(
                        (selector.tool_id, selector.operation)
                        for selector in selectors
                    )
                    for tool_id, operation in selections:
                        try:
                            tool_instance = instances.get(tool_id)
                            if tool_instance is None:
                                tool_instance = await tool_service.get_tool_instance_async(tool_id, tenant_id)
                                if not tool_instance:
                                    logger.warning(f"节点 {self.node_id}: 工具 {tool_id} 不存在或未激活，已跳过")
                                    continue
                                tool_instance.set_runtime_context(
                                    user_id=user_id,
                                    workspace_id=workspace_id,
                                    conversation_id=conversation_id,
                                )
                                instances[tool_id] = tool_instance
                            langchain_tools.extend(
                                LangchainAdapter.convert_selection(tool_instance, operation)
                            )
                        except Exception as e:
                            logger.error(f"节点 {self.node_id}: 加载工具 {tool_id} 失败: {e}")

        # Knowledge base retrieval tool: reuses the standard retrieval adapter and
        # parameter semantics of Agent applications.
        knowledge_config = self.typed_config.knowledge_retrieval
        if knowledge_config and knowledge_config.knowledge_bases:
            try:
                from ....services.draft_run_service import create_knowledge_retrieval_tool

                kb_config = knowledge_config.model_dump(mode="json")
                kb_ids = [str(kb.kb_id) for kb in knowledge_config.knowledge_bases]
                kb_tool = create_knowledge_retrieval_tool(
                    kb_config,
                    kb_ids,
                    user_id,
                    app_id=self.workflow_config.get("app_id"),
                    workspace_id=workspace_id,
                    source=KnowledgeRetrievalSource.AGENT,
                    uploaded_files=variable_pool.get_value("{{sys.files}}", strict=False),
                )
                if kb_tool:
                    langchain_tools.append(kb_tool)
                    logger.debug(
                        f"节点 {self.node_id}: 已添加知识库检索工具",
                        extra={"kb_ids": kb_ids},
                    )
            except Exception as e:
                logger.error(f"节点 {self.node_id}: 加载知识库检索工具失败: {e}", exc_info=True)

        # Long-term memory tool: reuses the Agent application tool and the storage
        # context of this workflow run.
        memory_config = self.typed_config.long_term_memory
        if memory_config.enable:
            if not user_id:
                logger.warning(f"节点 {self.node_id}: 缺少用户 ID，跳过长期记忆工具加载")
            elif not workspace_id:
                logger.warning(f"节点 {self.node_id}: 缺少工作空间 ID，跳过长期记忆工具加载")
            else:
                try:
                    from ....memory.memory_service import create_long_term_memory_tool
                    from ....services.memory_config_service import MemoryConfigService

                    workspace_uuid = uuid.UUID(str(workspace_id))
                    config_id = await MemoryConfigService().get_workspace_active_config_id_async(
                        workspace_uuid, user_id,
                    )

                    # create_long_term_memory_tool checks 'enabled' internally; align it here
                    memory_tool = create_long_term_memory_tool(
                        {**memory_config.model_dump(), "enabled": memory_config.enable},
                        user_id,
                        workspace_uuid,
                        state.get("memory_storage_type") or "neo4j",
                        state.get("user_rag_memory_id") or "",
                        config_id=config_id,
                        app_id=self.workflow_config.get("app_id"),
                    )
                    if memory_tool:
                        langchain_tools.append(memory_tool)
                        logger.debug(f"节点 {self.node_id}: 已添加长期记忆工具")
                except Exception as e:
                    logger.error(f"节点 {self.node_id}: 加载长期记忆工具失败: {e}", exc_info=True)

        # Sandbox tools are not configurable: with ENABLE_SANDBOX_SERVICE on, every Agent node
        # run carries the full set. Drop stale configured copies first so names never collide.
        # In a single-node dry run the stable debug session id must win over a real
        # conversation restored from the debug snapshot, otherwise the kernel executes under
        # an id the finally cleanup never closes (kernel leak + cross-run state bleed).
        sandbox_conversation_id = (
            state.get("__debug_conversation_id")
            or conversation_id
            or self.get_variable("sys.sandbox_session_id", variable_pool, strict=False)
        )
        try:
            from ....tools.builtin.sandbox_default import build_sandbox_tools, drop_sandbox_tools

            langchain_tools = drop_sandbox_tools(langchain_tools)
            langchain_tools.extend(
                build_sandbox_tools(
                    user_id=user_id,
                    workspace_id=workspace_id,
                    conversation_id=sandbox_conversation_id,
                )
            )
        except Exception as e:
            logger.error(f"节点 {self.node_id}: 加载沙箱工具失败: {e}", exc_info=True)

        logger.debug(f"节点 {self.node_id} 加载了 {len(langchain_tools)} 个工具")
        return langchain_tools

    async def _load_model_info_async(self, model_id: uuid.UUID, variable_pool: VariablePool) -> ModelInfo:
        # Non-decrypted view: credential decryption and routing happen in the model
        # service; the host carries only configuration references and per-request parameters
        tenant_id = await self.resolve_tenant_id_async(variable_pool)

        async with get_async_db_context() as db:
            return await ModelConfigService.get_runtime_model_view_async(
                db,
                model_id,
                tenant_id=tenant_id,
            )

    async def _prepare_history_prefix_async(
            self,
            *,
            features: dict[str, Any],
            conversation_id: str,
            message: str,
            workflow_messages: list[dict[str, Any]],
            window_size: int,
            model_config_id: str,
    ) -> list[dict[str, Any]] | None:
        async with get_async_db_context() as db:
            return await ContextEngineManager(db).prepare_workflow_history_prefix(
                features=features,
                conversation_id=conversation_id,
                scope_key=f"node:{self.node_id}",
                current_input=message,
                workflow_messages=workflow_messages,
                window_size=window_size,
                model_config_id=model_config_id,
            )

    async def _run_after_workflow_turn_async(self, **kwargs: Any) -> None:
        async with get_async_db_context() as db:
            await ContextEngineManager(db).after_workflow_turn(**kwargs)

    def _build_history(self, state: WorkflowState) -> list[dict[str, str]]:
        """Build history messages (when memory is enabled)"""
        if not self.typed_config.memory.enable:
            return []

        state_messages = state.get("messages", [])
        if self.typed_config.memory.enable_window:
            window_size = self.typed_config.memory.window_size or 20
            state_messages = state_messages[-window_size:]
        history_messages = deepcopy(state_messages)
        history = []
        for message in history_messages:
            role = message.get("role")
            content = message.get("content")
            # Agent history supports plain text only; skip multimodal content blocks
            if role in ("user", "assistant") and isinstance(content, str):
                history.append({"role": role, "content": content})
        return history

    @staticmethod
    def _merge_context_prefix_into_agent(
            system_prompt: str,
            history_prefix: list[dict[str, Any]],
    ) -> tuple[str, list[dict[str, str]]]:
        merged_system_parts = [system_prompt] if system_prompt else []
        history: list[dict[str, str]] = []
        for message in history_prefix or []:
            role = message.get("role")
            content = message.get("content")
            if role == "system":
                merged_system_parts.append(str(content or ""))
            elif role in ("user", "assistant") and isinstance(content, str):
                history.append({"role": role, "content": content})
        merged_system_prompt = "\n\n".join(part for part in merged_system_parts if part).strip()
        return merged_system_prompt, history

    @staticmethod
    def _selector_to_literal(selector: Any) -> str | None:
        if isinstance(selector, str):
            selector = selector.strip()
            if not selector:
                return None
            if selector.startswith("{{") and selector.endswith("}}"):
                return selector
            return "{{" + selector + "}}"
        return None

    @staticmethod
    def _context_value_to_text(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value, ensure_ascii=False)
        except TypeError:
            return str(value)

    def _resolve_context(self, variable_pool: VariablePool) -> str:
        context = self.typed_config.context if self.typed_config else ""
        if not context:
            return ""

        selector = self._selector_to_literal(context)
        if not selector:
            return ""

        value = variable_pool.get_value(selector, default=None, strict=False)
        return self._context_value_to_text(value)

    @staticmethod
    def _inject_context(message: str, context: str) -> str:
        if not context.strip():
            return message
        context_block = f"<context>\n{context}\n</context>"
        if "{{context}}" in message:
            return message.replace("{{context}}", context_block)
        return f"{message}\n\n{context_block}" if message else context_block

    async def _prepare_agent(
            self,
            state: WorkflowState,
            variable_pool: VariablePool,
            stream: bool = False
    ) -> tuple[LangChainAgent, str, list[dict[str, str]], str]:
        """Parse the configuration and create a LangChainAgent instance

        Returns:
            (agent, message, history, strategy)
        """
        self.typed_config = AgentNodeConfig(**self.config)
        self._param_warnings = []

        model_config = self.typed_config.model
        params = model_config.completion_params
        model_id = model_config.model_id
        if not model_id:
            raise BusinessException(
                f"节点 {self.node_id} 缺少 model_id 配置，请先选择模型",
                code=BizCode.MODEL_NOT_CONFIGURED,
            )

        # 1. Render templates
        context = self._resolve_context(variable_pool)
        system_prompt = self._render_template(
            self.typed_config.system_prompt or "", variable_pool, strict=False
        )
        message_template = self.typed_config.message or ""
        if context.strip() and "{{context}}" in message_template:
            message_template = self._inject_context(message_template, context)
            message = self._render_template(message_template, variable_pool, strict=False)
        else:
            message = self._render_template(message_template, variable_pool, strict=False)
            message = self._inject_context(message, context)
        self._rendered_message = message
        self._rendered_context = context

        # 2. Load the model configuration
        model_info = await self._load_model_info_async(model_id, variable_pool)
        self.model_info = model_info

        param_warnings = validate_llm_param_constraints(
            config=params,
            features=model_info.features or [],
            provider=model_info.provider or "",
        )
        if param_warnings:
            for warning in param_warnings:
                logger.warning(
                    f"Node {self.node_id} model parameter warning: {warning} "
                    f"(model={model_info.model_name}, provider={model_info.provider})"
                )
            self._param_warnings.extend(param_warnings)

        # 3. Load tools
        langchain_tools = await self._load_tools_async(variable_pool, state)

        # 4. Build history
        history = self._build_history(state)
        if self.typed_config.memory.enable:
            conversation_id = self.get_variable("sys.conversation_id", variable_pool, default="", strict=False)
            if conversation_id:
                history_prefix = await self._prepare_history_prefix_async(
                    features=self.workflow_config.get("features", {}),
                    conversation_id=conversation_id,
                    message=message,
                    workflow_messages=state.get("messages", []),
                    window_size=self.typed_config.memory.window_size,
                    model_config_id=model_id,
                )
                if history_prefix is not None:
                    system_prompt, history = self._merge_context_prefix_into_agent(system_prompt, history_prefix)

        # 5. Thinking mode parameters
        feature_set = set(model_info.features or [])
        if ModelFeature.THINKING_ONLY in feature_set:
            deep_thinking = True
        elif "enable" in params.thinking.model_fields_set:
            deep_thinking = params.thinking.enable
        else:
            deep_thinking = ModelFeature.THINKING in feature_set
        thinking_budget_tokens = params.thinking.budget.value if (
            params.thinking.budget.enable and params.thinking.budget.value is not None
        ) else None

        # 6. Create the LangChainAgent
        extra_params: dict[str, Any] = {}
        if params.top_p.enable and params.top_p.value is not None:
            extra_params["top_p"] = params.top_p.value
        if params.top_k.enable and params.top_k.value is not None:
            extra_params["top_k"] = params.top_k.value
        if params.seed.enable and params.seed.value is not None:
            extra_params["seed"] = params.seed.value
        if params.repetition_penalty.enable and params.repetition_penalty.value is not None:
            extra_params["repetition_penalty"] = params.repetition_penalty.value
        if params.frequency_penalty.enable and params.frequency_penalty.value is not None:
            extra_params["frequency_penalty"] = params.frequency_penalty.value
        if params.presence_penalty.enable and params.presence_penalty.value is not None:
            extra_params["presence_penalty"] = params.presence_penalty.value
        if params.stop.enable and params.stop.value:
            extra_params["stop"] = params.stop.value[:4]
        if params.search:
            extra_params["enable_search"] = True

        json_output = params.json_output or (
            params.response_format.enable
            and params.response_format.value == "json_object"
        )
        if params.response_format.enable and params.response_format.value == "text":
            json_output = False

        if json_output and ModelFeature.JSON_OUTPUT not in set(model_info.features or []):
            json_output = False

        if params.extra_headers.enable and params.extra_headers.value:
            try:
                extra_headers_dict = json.loads(params.extra_headers.value)
                extra_params["default_headers"] = extra_headers_dict
            except json.JSONDecodeError as e:
                logger.warning(f"Node {self.node_id}: extra_headers JSON parse failed: {e}")

        extra_params, strip_warnings = strip_unsupported_llm_params(
            extra_params, model_info.provider or ""
        )
        if strip_warnings:
            for warning in strip_warnings:
                logger.warning(
                    f"Node {self.node_id} stripped unsupported model parameter: {warning} "
                    f"(model={model_info.model_name}, provider={model_info.provider})"
                )
            self._param_warnings.extend(strip_warnings)

        strategy = self.typed_config.strategy
        # Remote mode: identity/capability facts come from the non-decrypted view;
        # credential-derived parameters are no longer sent upstream
        agent = LangChainAgent(
            model_name=model_info.model_name,
            model_view=model_info,
            provider=model_info.provider or "openai",
            temperature=params.temperature if params.temperature is not None else 0.7,
            max_tokens=params.max_tokens if params.max_tokens is not None else DEFAULT_MAX_TOKENS,
            system_prompt=system_prompt or DEFAULT_AGENT_ROLE_PROMPT,
            tools=langchain_tools,
            streaming=stream,
            max_iterations=self.typed_config.max_iterations,
            strategy=strategy,
            deep_thinking=deep_thinking,
            thinking_budget_tokens=thinking_budget_tokens,
            json_output=json_output,
            top_p=extra_params.get("top_p"),
            top_k=extra_params.get("top_k"),
            seed=extra_params.get("seed"),
            repetition_penalty=extra_params.get("repetition_penalty"),
            frequency_penalty=extra_params.get("frequency_penalty"),
            presence_penalty=extra_params.get("presence_penalty"),
            enable_search=bool(extra_params.get("enable_search")),
            stop=extra_params.get("stop"),
            extra_headers=extra_params.get("default_headers"),
        )

        return agent, message, history, strategy

    # ------------------------------------------------------------------
    # Published Agent application reference mode
    # ------------------------------------------------------------------
    @staticmethod
    def _is_exact_selector(value: str) -> bool:
        value = value.strip()
        return value.startswith("{{") and value.endswith("}}") and value.count("{{") == 1

    def _resolve_reference_variables(self, variable_pool: VariablePool) -> dict[str, Any]:
        variables: dict[str, Any] = {}
        raw_mapping = self.typed_config.variable_mapping or {}
        if isinstance(raw_mapping, list):
            mapping = {
                str(item.get("name")): item.get("value")
                for item in raw_mapping
                if isinstance(item, dict) and item.get("name")
            }
        else:
            mapping = raw_mapping
        for name, binding in mapping.items():
            if isinstance(binding, str) and self._is_exact_selector(binding):
                variables[name] = variable_pool.get_value(binding, default=None, strict=False)
            elif isinstance(binding, str):
                variables[name] = self._render_template(binding, variable_pool, strict=False)
            else:
                variables[name] = self._resolve_config(binding, variable_pool)
        return variables

    @staticmethod
    def _to_file_input(value: FileObject | dict[str, Any]) -> FileInput:
        if isinstance(value, FileObject):
            data = value.model_dump(exclude={"content_cache"})
            content = value.get_content()
        else:
            data = dict(value)
            content = data.pop("content", None)

        file_id = data.get("file_id") or data.get("upload_file_id")
        transfer_method = data.get("transfer_method") or (
            "local_file" if file_id else "remote_url"
        )
        file_input = FileInput(
            type=data.get("type"),
            transfer_method=TransferMethod(transfer_method),
            upload_file_id=file_id,
            url=data.get("url") or None,
            file_type=data.get("origin_file_type") or data.get("mime_type"),
            name=data.get("name"),
            size=data.get("size"),
        )
        if content:
            file_input.set_content(content)
        return file_input

    def _resolve_reference_files(self, variable_pool: VariablePool) -> list[FileInput]:
        selector = self.typed_config.files
        if not selector:
            return []
        if self._is_exact_selector(selector):
            value = variable_pool.get_value(selector, default=[], strict=False)
        else:
            value = variable_pool.get_value(self._selector_to_literal(selector), default=[], strict=False)

        values = value if isinstance(value, list) else [value]
        result: list[FileInput] = []
        for item in values:
            if isinstance(item, FileObject):
                result.append(self._to_file_input(item))
            elif isinstance(item, dict) and (
                item.get("is_file") or item.get("file_id") or item.get("upload_file_id") or item.get("url")
            ):
                result.append(self._to_file_input(item))
            elif item is not None:
                logger.warning("节点 %s: 忽略无效的引用 Agent 文件输入: %r", self.node_id, item)
        return result

    def _build_reference_history(
        self,
        state: WorkflowState,
        current_message: str,
    ) -> list[dict[str, str]]:
        # Same switch as inline mode: memory off means the referenced agent gets no
        # workflow history. enable_window/window_size cap the history; without a
        # window the most recent 20 messages are passed.
        memory = self.typed_config.memory
        if not memory.enable:
            return []
        history: list[dict[str, str]] = []
        for item in deepcopy(state.get("messages", [])):
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            content = item.get("content")
            if role in ("user", "assistant") and isinstance(content, str):
                history.append({"role": role, "content": content})

        # Resume or retry paths may already have put this turn's user message into state;
        # the reference agent receives current_message separately, so deduplicate
        # defensively and keep only a complete history ending with an assistant turn.
        if history and history[-1]["role"] == "user" and history[-1]["content"] == current_message:
            history.pop()
        while history and history[-1]["role"] != "assistant":
            history.pop()
        window_size = (memory.window_size or 20) if memory.enable_window else 20
        return history[-window_size:]

    def _prepare_reference_inputs(
        self,
        state: WorkflowState,
        variable_pool: VariablePool,
    ) -> tuple[str, dict[str, Any], list[FileInput], list[dict[str, str]]]:
        context = self._resolve_context(variable_pool)
        message_template = self.typed_config.message or ""
        if context.strip() and "{{context}}" in message_template:
            message_template = self._inject_context(message_template, context)
            message = self._render_template(message_template, variable_pool, strict=False)
        else:
            message = self._render_template(message_template, variable_pool, strict=False)
            message = self._inject_context(message, context)
        self._rendered_message = message
        self._rendered_context = context
        return (
            message,
            self._resolve_reference_variables(variable_pool),
            self._resolve_reference_files(variable_pool),
            self._build_reference_history(state, message),
        )

    def _reference_runtime_context(
        self, state: WorkflowState, variable_pool: VariablePool
    ) -> tuple[uuid.UUID, str | None, str | None]:
        workspace_id = self.get_variable("sys.workspace_id", variable_pool, strict=False)
        if not workspace_id:
            raise BusinessException("引用 Agent 执行缺少 workspace_id", BizCode.WORKSPACE_NO_ACCESS)
        user_id = self.get_variable("sys.user_id", variable_pool, strict=False)
        # The referenced Agent's sandbox tools key their instance by conversation and
        # refuse to run without one, so resolve it here exactly like _prepare_tools does
        # (same fallbacks: conversation-less workflows get a stable directory id).
        conversation_id = self.get_variable("sys.conversation_id", variable_pool, strict=False)
        if not conversation_id:
            conversation_id = (
                state.get("__debug_conversation_id")
                or self.get_variable("sys.sandbox_session_id", variable_pool, strict=False)
            )
        return (
            uuid.UUID(str(workspace_id)),
            str(user_id) if user_id else None,
            str(conversation_id) if conversation_id else None,
        )

    async def _execute_reference(
        self,
        state: WorkflowState,
        variable_pool: VariablePool,
    ) -> dict[str, Any]:
        reference = self.typed_config.reference
        message, variables, files, history = self._prepare_reference_inputs(state, variable_pool)
        workspace_id, user_id, conversation_id = self._reference_runtime_context(state, variable_pool)
        result = await PublishedAgentRunner().run(
            app_id=reference.app_id,
            release_policy=reference.release_policy,
            release_id=reference.release_id,
            workspace_id=workspace_id,
            user_id=user_id,
            message=message,
            variables=variables,
            files=files,
            history=history,
            conversation_id=conversation_id,
            storage_type=state.get("memory_storage_type"),
            user_rag_memory_id=state.get("user_rag_memory_id"),
        )
        content = result.get("message", "")
        reasoning_content = result.get("reasoning_content") or ""
        usage = result.get("usage") or {}
        self._citations = result.get("citations") or []
        self._reference_meta = result.get("reference_meta") or {}
        return {
            "llm_result": AIMessage(
                content=content,
                response_metadata={"token_usage": usage, "reasoning_content": reasoning_content or None},
            ),
            "branch_signal": "SUCCESS",
            "reasoning_content": reasoning_content,
            "citations": self._citations,
            "reference_meta": self._reference_meta,
            "param_warnings": [],
        }

    async def _execute_reference_stream(
        self,
        state: WorkflowState,
        variable_pool: VariablePool,
    ):
        reference = self.typed_config.reference
        message, variables, files, history = self._prepare_reference_inputs(state, variable_pool)
        workspace_id, user_id, conversation_id = self._reference_runtime_context(state, variable_pool)
        full_response = ""
        full_reasoning = ""
        usage: dict[str, Any] = {}
        agent_log: dict[str, Any] = {}
        reasoning_done_sent = False

        async for event in PublishedAgentRunner().run_stream(
            app_id=reference.app_id,
            release_policy=reference.release_policy,
            release_id=reference.release_id,
            workspace_id=workspace_id,
            user_id=user_id,
            message=message,
            variables=variables,
            files=files,
            history=history,
            conversation_id=conversation_id,
            storage_type=state.get("memory_storage_type"),
            user_rag_memory_id=state.get("user_rag_memory_id"),
        ):
            event_type = event.get("type")
            data = event.get("data") or {}
            if event_type == "message":
                chunk = data.get("content", "")
                if chunk:
                    if full_reasoning and not reasoning_done_sent:
                        reasoning_done_sent = True
                        yield {"__final__": False, "chunk": "", "done": True, "field": "reasoning_content"}
                    full_response += chunk
                    yield {"__final__": False, "chunk": chunk, "field": "output"}
            elif event_type == "reasoning":
                chunk = data.get("content", "")
                if chunk:
                    full_reasoning += chunk
                    yield {"__final__": False, "chunk": chunk, "field": "reasoning_content"}
            elif event_type == "tool_start":
                self._emit_tool_event("agent_tool_start", data)
            elif event_type == "tool_end":
                self._emit_tool_event("agent_tool_end", data)
            elif event_type == "tool_error":
                self._emit_tool_event("agent_tool_error", data)
            elif event_type == "agent_log":
                agent_log = data.get("data") or data
                self._emit_agent_log_event(agent_log)
            elif event_type == "sub_usage":
                usage = {"total_tokens": data.get("total_tokens", 0)}
            elif event_type == "end":
                usage = data.get("usage") or usage
                self._citations = data.get("citations") or []
                self._reference_meta = data.get("reference_meta") or {}

        if full_reasoning and not reasoning_done_sent:
            yield {"__final__": False, "chunk": "", "done": True, "field": "reasoning_content"}
        yield {"__final__": False, "chunk": "", "done": True, "field": "output"}
        yield {
            "__final__": True,
            "result": {
                "llm_result": AIMessage(
                    content=full_response,
                    response_metadata={"token_usage": usage, "reasoning_content": full_reasoning or None},
                ),
                "branch_signal": "SUCCESS",
                "reasoning_content": full_reasoning,
                "agent_log": agent_log,
                "citations": self._citations,
                "reference_meta": self._reference_meta,
                "param_warnings": [],
            },
        }

    # ------------------------------------------------------------------
    # Non-streaming execution
    # ------------------------------------------------------------------
    async def execute(self, state: WorkflowState, variable_pool: VariablePool) -> dict[str, Any]:
        """Non-streaming execution"""
        self.typed_config = AgentNodeConfig(**self.config)

        try:
            if self.typed_config.mode == "reference":
                logger.info("节点 %s 开始执行已发布 Agent 引用（非流式）", self.node_id)
                return await self._execute_reference(state, variable_pool)

            agent, message, history, strategy = await self._prepare_agent(state, variable_pool, stream=False)

            logger.info(f"节点 {self.node_id} 开始执行 Agent（非流式，策略={strategy}）")

            result = await agent.chat(message=message, history=history)
            content = result.get("content", "")
            reasoning_content = result.get("reasoning_content", "") or ""
            usage = result.get("usage", {}) or {}
            agent_log = result.get("agent_log") or {}

            logger.info(f"节点 {self.node_id} Agent 执行完成，输出长度: {len(content)}")

            if self.typed_config.memory.enable:
                conversation_id = self.get_variable("sys.conversation_id", variable_pool, default="", strict=False)
                if conversation_id:
                    _kwargs = dict(
                        features=self.workflow_config.get("features", {}),
                        conversation_id=conversation_id,
                        scope_key=f"node:{self.node_id}",
                        workflow_messages=state.get("messages", []) + [
                            {"role": "user", "content": message},
                            {"role": "assistant", "content": content},
                        ],
                        window_size=self.typed_config.memory.window_size,
                        model_config_id=self.typed_config.model.model_id,
                    )
                    asyncio.create_task(self._run_after_workflow_turn_async(**_kwargs))

            return {
                "llm_result": AIMessage(
                    content=content,
                    response_metadata={
                        "token_usage": usage,
                        "reasoning_content": reasoning_content or None,
                    }
                ),
                "branch_signal": "SUCCESS",
                "reasoning_content": reasoning_content,
                "agent_log": agent_log,
                "param_warnings": self._param_warnings or [],
            }

        except ModelInvokeCancelledError:
            raise
        except Exception as e:
            logger.error(f"节点 {self.node_id} Agent 执行失败: {e}")
            return self._handle_agent_error(e)

    # ------------------------------------------------------------------
    # Streaming execution
    # ------------------------------------------------------------------
    async def execute_stream(self, state: WorkflowState, variable_pool: VariablePool):
        """Streaming execution"""
        self.typed_config = AgentNodeConfig(**self.config)

        try:
            if self.typed_config.mode == "reference":
                logger.info("节点 %s 开始执行已发布 Agent 引用（流式）", self.node_id)
                async for item in self._execute_reference_stream(state, variable_pool):
                    yield item
                return

            agent, message, history, strategy = await self._prepare_agent(state, variable_pool, stream=True)

            logger.info(f"节点 {self.node_id} 开始执行 Agent（流式，策略={strategy}）")

            full_response = ""
            full_reasoning = ""
            total_tokens = 0
            agent_log = {}
            reasoning_done_sent = False

            async for event in agent.chat_stream(message=message, history=history):
                # 1. Text content chunk (str)
                if isinstance(event, str):
                    if event:
                        if full_reasoning and not reasoning_done_sent:
                            reasoning_done_sent = True
                            yield {"__final__": False, "chunk": "", "done": True, "field": "reasoning_content"}

                        full_response += event
                        yield {"__final__": False, "chunk": event, "field": "output"}
                # 2. Token usage count (int)
                elif isinstance(event, int):
                    total_tokens = event
                # 3. Structured event (dict)
                elif isinstance(event, dict):
                    etype = event.get("type")
                    if etype == "reasoning":
                        rc = event.get("content", "")
                        if rc:
                            full_reasoning += rc
                            yield {"__final__": False, "chunk": rc, "field": "reasoning_content"}
                    elif etype == "tool_start":
                        self._emit_tool_event("agent_tool_start", event)
                    elif etype == "tool_end":
                        self._emit_tool_event("agent_tool_end", event)
                    elif etype == "tool_error":
                        self._emit_tool_event("agent_tool_error", event)
                    elif etype == "agent_log":
                        self._emit_agent_log_event(event.get("data") or {})
                    elif etype == "agent_log_final":
                        agent_log = event.get("data") or {}
                    # node_executions events are for recording only; the workflow layer does not handle them

            # End-of-reasoning signal (advances the streaming cursor)
            if full_reasoning and not reasoning_done_sent:
                yield {"__final__": False, "chunk": "", "done": True, "field": "reasoning_content"}

            # End-of-output signal
            yield {"__final__": False, "chunk": "", "done": True, "field": "output"}

            logger.info(f"节点 {self.node_id} Agent 流式执行完成，输出长度: {len(full_response)}")

            if self.typed_config.memory.enable:
                conversation_id = self.get_variable("sys.conversation_id", variable_pool, default="", strict=False)
                if conversation_id:
                    _kwargs = dict(
                        features=self.workflow_config.get("features", {}),
                        conversation_id=conversation_id,
                        scope_key=f"node:{self.node_id}",
                        workflow_messages=state.get("messages", []) + [
                            {"role": "user", "content": message},
                            {"role": "assistant", "content": full_response},
                        ],
                        window_size=self.typed_config.memory.window_size,
                        model_config_id=self.typed_config.model.model_id,
                    )
                    asyncio.create_task(self._run_after_workflow_turn_async(**_kwargs))

            final_message = AIMessage(
                content=full_response,
                response_metadata={
                    "token_usage": {"total_tokens": total_tokens} if total_tokens else {},
                    "reasoning_content": full_reasoning or None,
                }
            )

            yield {
                "__final__": True,
                "result": {
                    "llm_result": final_message,
                    "branch_signal": "SUCCESS",
                    "reasoning_content": full_reasoning,
                    "agent_log": agent_log,
                    "param_warnings": self._param_warnings or [],
                }
            }

        except ModelInvokeCancelledError:
            raise
        except Exception as e:
            logger.error(f"节点 {self.node_id} Agent 流式执行失败: {e}")
            error_result = self._handle_agent_error(e)
            yield {"__final__": True, "result": error_result}

    def _emit_tool_event(self, event_type: str, event: dict) -> None:
        """Push tool-call intermediate state events to the frontend via the stream writer"""
        try:
            writer = get_stream_writer()
            writer({
                "type": event_type,
                "node_id": self.node_id,
                "step_id": event.get("step_id"),
                "tool_name": event.get("name"),
                "tool_input": event.get("input"),
                "tool_output": event.get("output"),
                "error": event.get("error"),
                "meta": event.get("meta"),
            })
        except Exception as e:
            logger.debug(f"节点 {self.node_id}: 推送工具事件 {event_type} 失败: {e}")

    def _emit_agent_log_event(self, agent_log: dict) -> None:
        """Push Agent execution trace snapshots to the frontend via the stream writer"""
        try:
            writer = get_stream_writer()
            writer({
                "type": "agent_log",
                "data": {
                    "node_id": self.node_id,
                    "agent_log": agent_log,
                }
            })
        except Exception as e:
            logger.debug(f"节点 {self.node_id}: 推送 Agent 执行日志失败: {e}")

    # ------------------------------------------------------------------
    # Error handling
    # ------------------------------------------------------------------
    def _handle_agent_error(self, error: Exception | None) -> dict:
        """Handle Agent execution errors (consistent with LLMNode._handle_llm_error)"""
        if self.typed_config is None:
            raise error

        match self.typed_config.error_handle.method:
            case HttpErrorHandle.NONE:
                raise error
            case HttpErrorHandle.DEFAULT:
                logger.warning(f"节点 {self.node_id}: Agent 执行失败，返回默认输出")
                default_output = self.typed_config.error_handle.output or ""
                return {
                    "llm_result": AIMessage(content=default_output, response_metadata={}),
                    "branch_signal": "SUCCESS",
                    "reasoning_content": "",
                    "param_warnings": self._param_warnings or [],
                }
            case HttpErrorHandle.BRANCH:
                logger.warning(f"节点 {self.node_id}: Agent 执行失败，切换到异常处理分支")
                return {
                    "llm_result": None,
                    "branch_signal": "ERROR",
                    "reasoning_content": "",
                    "param_warnings": self._param_warnings or [],
                }
        raise error

    # ------------------------------------------------------------------
    # Output / input extraction
    # ------------------------------------------------------------------
    def _extract_input(self, state: WorkflowState, variable_pool: VariablePool) -> dict[str, Any]:
        if self.config.get("mode", "inline") == "reference":
            reference = self.config.get("reference") or {}
            return {
                "message": self._rendered_message,
                "context": self._rendered_context,
                "variables": self._resolve_config(self.config.get("variable_mapping") or {}, variable_pool),
                "config": {
                    "mode": "reference",
                    "app_id": str(reference.get("app_id")) if reference.get("app_id") else None,
                    "release_policy": reference.get("release_policy"),
                    "release_id": str(reference.get("release_id")) if reference.get("release_id") else None,
                },
            }

        model_config = self.config.get("model") if isinstance(self.config.get("model"), dict) else {}
        model_id = model_config.get("model_id") or self.config.get("model_id")
        return {
            "message": self._rendered_message,
            "context": self._rendered_context,
            "config": {
                "model_id": str(model_id) if model_id else None,
                "max_iterations": self.config.get("max_iterations"),
                "tools": [
                    t.get("tool_id") for t in (self.config.get("tools") or [])
                    if isinstance(t, dict)
                ],
            }
        }

    def _extract_extra_fields(self, business_result: Any) -> dict:
        llm_result = business_result.get("llm_result") if isinstance(business_result, dict) else business_result
        if isinstance(llm_result, AIMessage):
            process = {}
            extra = {"process": process}
            if isinstance(business_result, dict) and business_result.get("agent_log"):
                extra["agent_log"] = business_result.get("agent_log")
            if isinstance(business_result, dict) and business_result.get("citations"):
                extra["citations"] = business_result.get("citations")
            if isinstance(business_result, dict) and business_result.get("reference_meta"):
                extra["reference_meta"] = business_result.get("reference_meta")
            return extra
        return {}

    def _extract_output(self, business_result: Any) -> dict:
        """Extract output variables from the business result"""
        if isinstance(business_result, dict) and "branch_signal" in business_result:
            llm_result = business_result.get("llm_result")
            if isinstance(llm_result, AIMessage):
                output = llm_result.content
            else:
                output = str(llm_result) if llm_result else ""
            result = {
                "output": output,
                "branch_signal": business_result["branch_signal"],
                "reasoning_content": business_result.get("reasoning_content") or "",
                "token_usage": self._extract_token_usage(business_result) or {},
                "files": business_result.get("files") or [],
                "json": business_result.get("json") or [],
                "param_warnings": business_result.get("param_warnings") or [],
                "citations": business_result.get("citations") or [],
                "reference_meta": business_result.get("reference_meta") or {},
            }
            return result
        if isinstance(business_result, AIMessage):
            return {
                "output": business_result.content,
                "branch_signal": "SUCCESS",
                "reasoning_content": "",
                "token_usage": self._extract_token_usage(business_result) or {},
                "files": [],
                "json": [],
                "param_warnings": [],
                "citations": [],
                "reference_meta": {},
            }
        return {
            "output": str(business_result),
            "branch_signal": "SUCCESS",
            "reasoning_content": "",
            "token_usage": {},
            "files": [],
            "json": [],
            "param_warnings": [],
        }

    def _extract_token_usage(self, business_result: Any) -> dict[str, int] | None:
        """Extract token usage from the business result"""
        llm_result = business_result
        if isinstance(business_result, dict):
            llm_result = business_result.get("llm_result", business_result)
        if isinstance(llm_result, AIMessage) and hasattr(llm_result, 'response_metadata'):
            usage = llm_result.response_metadata.get('token_usage') or {}
            if usage:
                return {
                    "prompt_tokens": usage.get('prompt_tokens', 0),
                    "completion_tokens": usage.get('completion_tokens', 0),
                    "total_tokens": usage.get('total_tokens', 0),
                }
        return None
