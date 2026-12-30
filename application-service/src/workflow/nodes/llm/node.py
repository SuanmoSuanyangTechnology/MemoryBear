"""
LLM node implementation

Calls an LLM model for text generation.
"""

import asyncio
import logging
import json
import re
import uuid
from copy import deepcopy
from typing import Any

from langchain_core.messages import AIMessage

from ....errors import BizCode
from ....errors import BusinessException
from ....integrations.model.errors import ModelInvokeCancelledError
from ....model_clients import RedBearChatModel
from ...engine.state_manager import WorkflowState
from ...engine.variable_pool import VariablePool
from ..base_node import BaseNode
from ....utils.workflow_node_types import HttpErrorHandle
from .config import (
    JsonOutputFieldConfig,
    LLMNodeConfig,
    normalize_json_output_fields,
    validate_llm_param_constraints,
    strip_unsupported_llm_params,
    _MULTIMODAL_COMPATIBLE_PROVIDERS,
)
from ...variable.base_variable import VariableType
from ....db import get_async_db_context
from ....schemas.model_schema import ModelInfo
from ....services.context_engine_manager import ContextEngineManager
from ....services.model_service import ModelConfigService
from ....models.models_model import Modality, ModelFeature, ModelProvider

logger = logging.getLogger(__name__)


class LLMNode(BaseNode):
    """LLM node
    
    Supports streaming and non-streaming output using LangChain's standard message format.
    
    Configuration examples (multiple message formats supported):
    
    1. Simple text format:
    {
        "type": "llm",
        "config": {
            "model_id": "uuid",
            "prompt": "Please analyze: {{sys.message}}",
            "temperature": 0.7,
            "max_tokens": 8000
        }
    }
    
    2. LangChain message format (recommended):
    {
        "type": "llm",
        "config": {
            "model_id": "uuid",
            "messages": [
                {
                    "role": "system",
                    "content": "You are a professional AI assistant."
                },
                {
                    "role": "user",
                    "content": "{{sys.message}}"
                }
            ],
            "temperature": 0.7,
            "max_tokens": 8000
        }
    }
    
    Supported role types:
    - system: system message (SystemMessage)
    - user/human: user message (HumanMessage)
    - ai/assistant: AI message (AIMessage)
    """

    def __init__(self, node_config: dict[str, Any], workflow_config: dict[str, Any], down_stream_nodes: list[str]):
        super().__init__(node_config, workflow_config, down_stream_nodes)
        self.typed_config: LLMNodeConfig | None = None
        self.messages = []
        self.history_messages = []
        self.model_info: ModelInfo | None = None
        self._param_warnings: list[str] = []

    @staticmethod
    def _config_value(value: Any) -> Any:
        if isinstance(value, dict) and "defaultValue" in value:
            return value.get("defaultValue")
        return value

    @classmethod
    def _is_json_output_requested(cls, config: dict[str, Any]) -> bool:
        return bool(cls._config_value(config.get("json_output")))

    @classmethod
    def _is_structured_output_requested(cls, config: dict[str, Any]) -> bool:
        if not cls._is_json_output_requested(config):
            return False
        if "structured_output" in config:
            return bool(cls._config_value(config.get("structured_output")))
        return bool(normalize_json_output_fields(cls._config_value(config.get("json_output_fields"))))

    @staticmethod
    def _supports_json_output(feature_set: set[str]) -> bool:
        return ModelFeature.JSON_OUTPUT in feature_set

    @staticmethod
    def _should_inject_json_prompt(
            json_output: bool,
            response_format_json: bool,
            feature_set: set[str],
    ) -> bool:
        return json_output or (
            response_format_json and ModelFeature.JSON_OUTPUT in feature_set
        )

    def _json_output_fields(self) -> list[JsonOutputFieldConfig]:
        if not self._is_structured_output_requested(self.config):
            return []
        return normalize_json_output_fields(self._config_value(self.config.get("json_output_fields")))

    def _output_types(self) -> dict[str, VariableType]:
        output_types = {
            "output": VariableType.STRING,
            "branch_signal": VariableType.STRING,
            "error_message": VariableType.STRING,
            "reasoning_content": VariableType.STRING,
            "token_usage": VariableType.OBJECT,
            "param_warnings": VariableType.ARRAY_STRING,
            "history": VariableType.ARRAY_OBJECT,
        }
        if self._is_structured_output_requested(self.config):
            output_types["structured_output"] = VariableType.OBJECT
        return output_types

    @staticmethod
    def _strip_json_code_fence(content: str) -> str:
        stripped = content.strip()
        if not stripped.startswith("```") or not stripped.endswith("```"):
            return stripped
        lines = stripped.splitlines()
        if len(lines) < 2:
            return stripped
        return "\n".join(lines[1:-1]).strip()

    @classmethod
    def _parse_json_object(cls, content: str) -> dict[str, Any] | None:
        if not isinstance(content, str) or not content.strip():
            return None

        candidates = [content.strip(), cls._strip_json_code_fence(content)]
        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed

        decoder = json.JSONDecoder()
        search_text = candidates[-1]
        for index, char in enumerate(search_text):
            if char != "{":
                continue
            try:
                parsed, _end = decoder.raw_decode(search_text[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
        return None

    @staticmethod
    def _collect_field_paths(
            fields: list[JsonOutputFieldConfig],
            parent_path: str = "",
    ) -> tuple[list[str], list[str]]:
        """Recursively collect all required and optional field dot-paths.

        Returns two lists: required_paths and optional_paths.
        For example, with parent_path="customer.address" and a field
        named "district" that is optional, the path would be
        "customer.address.district".
        """
        required_paths: list[str] = []
        optional_paths: list[str] = []
        for field in fields:
            path = f"{parent_path}.{field.name}" if parent_path else field.name
            if field.required:
                required_paths.append(path)
            else:
                optional_paths.append(path)
            # Recurse into children of object / array[object] fields
            if field.children and field.type in {VariableType.OBJECT, VariableType.ARRAY_OBJECT}:
                child_required, child_optional = LLMNode._collect_field_paths(
                    field.children, path,
                )
                required_paths.extend(child_required)
                optional_paths.extend(child_optional)
        return required_paths, optional_paths

    def _build_json_prompt_suffix(self) -> str:
        fields = self._json_output_fields()
        if not fields:
            return "\n请仅输出一个合法JSON对象，不要输出Markdown代码块或额外说明。"
        field_list = ", ".join(self._format_json_output_field(field) for field in fields)
        required_paths, optional_paths = self._collect_field_paths(fields)
        parts = [
            "\n请仅输出一个合法JSON对象。",
            f"顶层字段必须且只能包含: {field_list}。",
            "字段名必须完全一致。",
        ]
        if required_paths:
            parts.append(f"必填字段({', '.join(required_paths)})不可省略，无法确定时返回合理的占位值。")
        if optional_paths:
            parts.append(f"可选字段({', '.join(optional_paths)})可以省略或返回null。")
        parts.append("不要输出Markdown代码块或额外说明。")
        return " ".join(parts)

    @staticmethod
    def _format_json_output_field(field: JsonOutputFieldConfig) -> str:
        """Format a field for the prompt suffix, including description if present.

        Examples:
            - "name"(string, required)
            - "name"(string, optional, user full name)
            - "address"(object, required: "city"(string), "zip"(number))
            - "address"(object, optional, address info: "city"(string), "zip"(number))
        """
        desc_part = f", {field.description}" if field.description else ""
        required_label = "required" if field.required else "optional"
        if field.children and field.type in {VariableType.OBJECT, VariableType.ARRAY_OBJECT}:
            children = ", ".join(LLMNode._format_json_output_field(child) for child in field.children)
            return f'"{field.name}"({field.type.value}, {required_label}{desc_part}: {children})'
        return f'"{field.name}"({field.type.value}, {required_label}{desc_part})'

    @staticmethod
    def _json_schema_for_field(field: JsonOutputFieldConfig, *, nullable: bool = True) -> dict[str, Any]:
        field_type = field.type
        # Optional (required=False) scalar fields allow null; required fields do not
        effective_nullable = nullable if field.required else True
        scalar_type_map = {
            VariableType.STRING: "string",
            VariableType.NUMBER: "number",
            VariableType.BOOLEAN: "boolean",
        }
        array_item_type_map = {
            VariableType.ARRAY_STRING: "string",
            VariableType.ARRAY_NUMBER: "number",
        }
        if field_type in scalar_type_map:
            json_type = scalar_type_map[field_type]
            schema = {"type": [json_type, "null"] if effective_nullable else json_type}
        elif field_type == VariableType.OBJECT:
            schema: dict[str, Any] = {"type": ["object", "null"] if effective_nullable else "object"}
            if field.children:
                schema["properties"] = {
                    child.name: LLMNode._json_schema_for_field(child, nullable=False)
                    for child in field.children
                }
                schema["required"] = [child.name for child in field.children if child.required]
                schema["additionalProperties"] = False
            else:
                schema["additionalProperties"] = True
        elif field_type in array_item_type_map:
            item_schema: dict[str, Any] = {"type": array_item_type_map[field_type]}
            schema = {"type": ["array", "null"], "items": item_schema}
        elif field_type == VariableType.ARRAY_OBJECT:
            # Build the items schema from children only — the items object
            # schema does NOT carry the array's own description.
            item_schema = LLMNode._json_schema_for_field(
                JsonOutputFieldConfig(name=field.name, type=VariableType.OBJECT, required=field.required, children=field.children),
                nullable=False,
            )
            schema = {"type": ["array", "null"], "items": item_schema}
        else:
            return {}
        # Inject description into JSON Schema for all field types
        if field.description:
            schema["description"] = field.description
        return schema

    def _build_structured_response_format(self) -> dict[str, Any] | None:
        if not self._is_structured_output_requested(self.config):
            return None
        fields = self._json_output_fields()
        if not fields:
            return None
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "structured_output",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        field.name: self._json_schema_for_field(field, nullable=False)
                        for field in fields
                    },
                    "required": [field.name for field in fields if field.required],
                    "additionalProperties": False,
                },
            },
        }

    # ------------------------------------------------------------------
    # Structured output helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _schema_default(fields: list[JsonOutputFieldConfig]) -> dict[str, Any]:
        """Build a complete default dict from the schema definition.

        Every field defined in json_output_fields — including nested children
        inside ``object`` and ``array[object]`` — gets a null / empty default.
        The result serves as a template that can be merged with the model's
        actual response so that *all* schema-defined fields appear in
        ``structured_output``, even when the model omits them.

        - required=True, ``object`` → dict with all children (recursively)
        - required=True, ``array[object]`` → empty list ``[]``
        - required=True, other types → None
        - required=False, ``object`` with children → dict with all children
          (recursively, each child defaults to null) so the full schema
          structure is always visible in ``structured_output``
        - required=False, ``array[object]`` → empty list ``[]``
        - required=False, other types → None
        """
        result: dict[str, Any] = {}
        for field in fields:
            if field.type == VariableType.OBJECT:
                result[field.name] = LLMNode._schema_default(field.children) if field.children else {}
            elif field.type == VariableType.ARRAY_OBJECT:
                result[field.name] = []
            else:
                result[field.name] = None
        return result

    @staticmethod
    def _fill_object_defaults(
            value: Any,
            children: list[JsonOutputFieldConfig],
    ) -> Any:
        """Merge a model-returned object with the schema defaults.

        For each child field defined in the schema:
        - If the model returned a value, keep it (and recursively fill
          nested object/array[object] children).
        - If the model omitted it:
          - ``object`` with children → fill full schema default dict so
            all sub-fields are visible in ``structured_output``
          - ``array[object]`` → fill ``[]``
          - other types → fill ``None``

        This ensures that *every* schema-defined field appears in
        ``structured_output``, whether required or optional.
        """
        if not isinstance(value, dict):
            return value
        merged = dict(value)
        for child in children:
            if child.name in merged:
                if child.type == VariableType.OBJECT and child.children:
                    merged[child.name] = LLMNode._fill_object_defaults(
                        merged[child.name], child.children,
                    )
                elif child.type == VariableType.ARRAY_OBJECT and child.children:
                    merged[child.name] = LLMNode._fill_array_object_items(
                        merged[child.name], child.children,
                    )
            else:
                # Model omitted this field → fill schema default
                if child.type == VariableType.OBJECT:
                    merged[child.name] = LLMNode._schema_default(child.children) if child.children else {}
                elif child.type == VariableType.ARRAY_OBJECT:
                    merged[child.name] = []
                else:
                    merged[child.name] = None
        return merged

    @staticmethod
    def _fill_array_object_items(
            value: Any,
            children: list[JsonOutputFieldConfig],
    ) -> Any:
        """Ensure every object inside an array[object] has all defined sub-fields.

        For each object in the array, merge it with the schema defaults so
        missing child fields appear as null rather than being absent entirely.
        """
        if not isinstance(value, list):
            return value
        return [
            LLMNode._fill_object_defaults(item, children)
            if isinstance(item, dict)
            else item
            for item in value
        ]

    def _append_structured_output(self, result: dict[str, Any]) -> dict[str, Any]:
        if not self._is_structured_output_requested(self.config):
            return result

        fields = self._json_output_fields()
        raw_output = str(result.get("output") or "")
        parsed = self._parse_json_object(raw_output)

        # Build the complete schema default — every field, including nested
        # children, appears (null / {} / []) even if the model omits it.
        schema_default = self._schema_default(fields)

        if parsed is None:
            logger.warning(
                f"节点 {self.node_id}: JSON 结构化输出解析失败。"
                f"raw_output 长度={len(raw_output)}, "
                f"前200字符={raw_output[:200]}"
            )
            # Return the full schema default when parsing fails
            result["structured_output"] = schema_default
            return result

        if fields:
            # Merge model response into schema defaults so every defined
            # field is present — model data fills in, missing keys stay null.
            result["structured_output"] = self._fill_object_defaults(parsed, fields)
            logger.info(
                f"节点 {self.node_id}: structured_output 解析成功。"
                f"parsed keys={list(parsed.keys())}, "
                f"requested fields=[{', '.join(f.name for f in fields)}]"
            )
        else:
            result["structured_output"] = parsed
        return result

    def _render_context(self, message: str, variable_pool: VariablePool):
        context = f"<context>{self._render_template(self.typed_config.context, variable_pool, strict=False)}</context>"
        return message.replace("{{context}}", context)

    def _extract_reasoning_content(self, content: str) -> tuple[str, str]:
        import re
        pattern = r'<think>(.*?)</think>'
        matches = re.findall(pattern, content, re.DOTALL)
        reasoning_content = '\n'.join(matches)
        cleaned_content = re.sub(pattern, '', content, flags=re.DOTALL).strip()
        return cleaned_content, reasoning_content

    @staticmethod
    def _content_to_text(content: Any) -> str:
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            text_parts: list[str] = []
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") == "text" or "text" in item:
                        text_parts.append(str(item.get("text") or ""))
                elif isinstance(item, str):
                    text_parts.append(item)
            return "".join(text_parts)
        if isinstance(content, dict):
            return str(content.get("text") or "")
        return str(content)

    def _is_inside_reasoning_block(self, text: str, pos: int) -> bool:
        import re
        think_ranges = [(m.start(), m.end()) for m in re.finditer(r' thinking(.*?) response', text, re.DOTALL)]
        for start, end in think_ranges:
            if start <= pos < end:
                return True
        last_open = text.rfind(' thinking')
        last_close = text.rfind(' response')
        if last_open != -1 and (last_close == -1 or last_open > last_close) and pos >= last_open:
            return True
        return False

    def _apply_stop_sequences(self, text: str) -> tuple[str, bool]:
        if not (self.typed_config.stop.enable and self.typed_config.stop.value):
            return text, False
        stop_sequences = self.typed_config.stop.value[:4]
        for seq in stop_sequences:
            idx = 0
            while True:
                pos = text.find(seq, idx)
                if pos == -1:
                    break
                if not self._is_inside_reasoning_block(text, pos):
                    return text[:pos], True
                idx = pos + len(seq)
        return text, False

    async def _load_model_info_async(
        self,
        model_id: uuid.UUID,
        variable_pool: VariablePool,
    ) -> ModelInfo:
        """Runtime model view: always the non-decrypted view (credentials never leave the model service; identical for streaming and non-streaming)."""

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
            current_input: str,
            workflow_messages: list[dict[str, Any]],
            window_size: int,
            model_config_id: str,
    ) -> list[dict[str, Any]] | None:
        async with get_async_db_context() as db:
            return await ContextEngineManager(db).prepare_workflow_history_prefix(
                features=features,
                conversation_id=conversation_id,
                scope_key=f"node:{self.node_id}",
                current_input=current_input,
                workflow_messages=workflow_messages,
                window_size=window_size,
                model_config_id=model_config_id,
            )

    async def _run_after_workflow_turn_async(self, **kwargs: Any) -> None:
        async with get_async_db_context() as db:
            await ContextEngineManager(db).after_workflow_turn(**kwargs)

    def _parse_typed_config(self) -> LLMNodeConfig:
        if not self.config.get("model_id"):
            raise BusinessException(
                f"节点 {self.node_id} 缺少 model_id 配置",
                code=BizCode.MODEL_NOT_CONFIGURED,
            )
        return LLMNodeConfig(**self.config)

    async def _prepare_llm(
            self,
            state: WorkflowState,
            variable_pool: VariablePool,
            stream: bool = False
    ) -> RedBearChatModel:
        """Prepare the LLM instance (shared logic)

        Both streaming and non-streaming calls go through the model service invoke
        (the host holds no credentials).

        Args:
            variable_pool: Variable pool

        Returns:
            (llm, messages_or_prompt): LLM instance and the message list or prompt string
        """
        prepare_started_at = asyncio.get_running_loop().time()
        model_info_ms = 0.0
        history_prefix_ms = 0.0

        self.typed_config = self._parse_typed_config()

        model_id = self.typed_config.model_id

        model_info_started_at = asyncio.get_running_loop().time()
        model_info = await self._load_model_info_async(model_id, variable_pool)
        model_info_ms = (asyncio.get_running_loop().time() - model_info_started_at) * 1000
        self.model_info = model_info

        param_warnings = validate_llm_param_constraints(
            config=self.typed_config,
            features=model_info.features or [],
            provider=model_info.provider or "",
        )
        if param_warnings:
            for w in param_warnings:
                logger.warning(f"节点 {self.node_id} 参数限制警告: {w} (模型={model_info.model_name}, 提供商={model_info.provider})")
            self._param_warnings.extend(param_warnings)

        # 4. Create the LLM instance (using the extracted data)
        # Note: streaming is expressed via for_invoke(streaming=...) and is not part of the request params
        extra_params: dict[str, Any] = {}
        
        if self.typed_config.temperature is not None:
            extra_params["temperature"] = self.typed_config.temperature
        if self.typed_config.max_tokens is not None:
            extra_params["max_tokens"] = self.typed_config.max_tokens
        
        if self.typed_config.top_p.enable and self.typed_config.top_p.value is not None:
            extra_params["top_p"] = self.typed_config.top_p.value
        if self.typed_config.top_k.enable and self.typed_config.top_k.value is not None:
            extra_params["top_k"] = self.typed_config.top_k.value
        if self.typed_config.seed.enable and self.typed_config.seed.value is not None:
            extra_params["seed"] = self.typed_config.seed.value
        if self.typed_config.repetition_penalty.enable and self.typed_config.repetition_penalty.value is not None:
            extra_params["repetition_penalty"] = self.typed_config.repetition_penalty.value
        if self.typed_config.frequency_penalty.enable and self.typed_config.frequency_penalty.value is not None:
            extra_params["frequency_penalty"] = self.typed_config.frequency_penalty.value
        if self.typed_config.presence_penalty.enable and self.typed_config.presence_penalty.value is not None:
            extra_params["presence_penalty"] = self.typed_config.presence_penalty.value
        if self.typed_config.stop.enable and self.typed_config.stop.value:
            extra_params["stop"] = self.typed_config.stop.value[:4]
        
        if self.typed_config.search:
            extra_params["enable_search"] = True

        feature_set = set(model_info.features or [])
        if ModelFeature.THINKING_ONLY in feature_set:
            deep_thinking = True
        elif "enable" in self.typed_config.thinking.model_fields_set:
            deep_thinking = self.typed_config.thinking.enable
        else:
            deep_thinking = ModelFeature.THINKING in feature_set
        thinking_budget_tokens = self.typed_config.thinking.budget.value if (
            self.typed_config.thinking.budget.enable and self.typed_config.thinking.budget.value is not None
        ) else None

        json_output = bool(self.typed_config.json_output)
        response_format_json = (
            self.typed_config.response_format.enable and
            self.typed_config.response_format.value == "json_object"
        )

        # response_format is an independent API option. It must not turn the
        # json_output switch on or off.
        if response_format_json and ModelFeature.JSON_OUTPUT in feature_set:
            extra_params["response_format"] = {"type": "json_object"}

        # If the model lacks JSON output capability, disable the json_output
        # switch. The warning is already produced by validation.
        supports_json_output = self._supports_json_output(feature_set)
        if json_output and not supports_json_output:
            json_output = False

        structured_output = self._is_structured_output_requested(self.config) and json_output
        inject_json_prompt = self._should_inject_json_prompt(
            json_output,
            response_format_json,
            feature_set,
        )
        logger.info(
            f"节点 {self.node_id}: json_output={json_output}, "
            f"structured_output={structured_output}, "
            f"response_format_json={response_format_json}, "
            f"inject_json_prompt={inject_json_prompt}, "
            f"typed_config.json_output={self.typed_config.json_output}, "
            f"typed_config.structured_output={self.typed_config.structured_output}, "
            f"features={model_info.features}, "
            f"has_json_output={ModelFeature.JSON_OUTPUT in feature_set}, "
            f"supports_json_output={supports_json_output}"
        )
        # Structured output (strict json_schema) is controlled by the user via the LLM
        # node's "structured output" toggle; no capability validation is done — sending
        # and handling are covered by the fallback chain (prompt injection +
        # _parse_json_object + _fill_object_defaults).
        if structured_output:
            response_format = self._build_structured_response_format()
            if response_format:
                extra_params["response_format"] = response_format

        if self.typed_config.extra_headers.enable and self.typed_config.extra_headers.value:
            try:
                extra_headers_dict = json.loads(self.typed_config.extra_headers.value)
                extra_params["default_headers"] = extra_headers_dict
            except json.JSONDecodeError as e:
                logger.warning(f"节点 {self.node_id}: 额外请求头 JSON 解析失败: {e}")

        # Strip provider-unsupported parameters so they never reach the API call
        extra_params, strip_warnings = strip_unsupported_llm_params(
            extra_params, model_info.provider or ""
        )
        if strip_warnings:
            for w in strip_warnings:
                logger.warning(f"节点 {self.node_id} 参数安全剥离: {w} (模型={model_info.model_name}, 提供商={model_info.provider})")
            self._param_warnings = (self._param_warnings or []) + strip_warnings

        # Vision: only enable for providers whose LLM class accepts
        # OpenAI-style multimodal content format ([{type: text, text: ...}]).
        # DashScope now runs the OpenAI-compatible API for all models
        # (ChatTongyi retired), but if the model itself declares image input
        # we trust that flag and pass multimodal content through.
        effective_vision = self.typed_config.vision
        if effective_vision:
            try:
                provider_enum = ModelProvider(model_info.provider.lower())
            except ValueError:
                provider_enum = None
            has_vision_capability = Modality.IMAGE in set(model_info.input_modalities or [])
            is_compatible = (
                provider_enum in _MULTIMODAL_COMPATIBLE_PROVIDERS
                or has_vision_capability
            )
            if not is_compatible:
                effective_vision = False
                logger.warning(
                    f"节点 {self.node_id}: 模型提供商 {model_info.provider} 不支持 "
                    f"OpenAI 多模态内容格式，已自动关闭 vision")

        if stream:
            # Streaming goes through the runtime invoke: the host no longer decrypts
            # credentials. streaming=True routes the node's ainvoke through _astream so
            # the callback surface emits on_chat_model_stream token events.
            llm = RedBearChatModel.for_invoke(
                model_info,
                params={
                    **extra_params,
                    "deep_thinking": deep_thinking,
                    "thinking_budget_tokens": thinking_budget_tokens,
                    "json_output": json_output,
                },
                streaming=True,
            )
        else:
            # Non-streaming goes through the runtime invoke: the host no longer decrypts
            # credentials; routing / channel switching / attribution live in the model
            # service. Thinking/JSON switches cross the boundary as per-request
            # parameters (the service re-arbitrates against capability facts), so no
            # duplicate filtering is done here.
            llm = RedBearChatModel.for_invoke(
                model_info,
                params={
                    **extra_params,
                    "deep_thinking": deep_thinking,
                    "thinking_budget_tokens": thinking_budget_tokens,
                    "json_output": json_output,
                },
            )

        logger.debug(
            f"创建 LLM 实例: provider={model_info.provider}, model={model_info.model_name}, streaming={stream}")

        messages_config = self.typed_config.messages
        if messages_config:
            # Use the LangChain message format
            messages = []
            for msg_config in messages_config:
                role = msg_config.role.lower()
                content_template = msg_config.content
                content_template = self._render_context(content_template, variable_pool)
                content = self._render_template(content_template, variable_pool, strict=False)
                # Create the matching message object for the role
                if role == "system":
                    messages.append({
                        "role": "system",
                        "content": await self.process_message(
                            model_info,
                            content,
                            effective_vision,
                        )
                    })
                elif role in ["user", "human"]:
                    messages.append({
                        "role": "user",
                        "content": await self.process_message(model_info, content, effective_vision)
                    })
                elif role in ["ai", "assistant"]:
                    messages.append({
                        "role": "assistant",
                        "content": await self.process_message(model_info, content, effective_vision)
                    })
                else:
                    logger.warning(f"未知的消息角色: {role}，默认使用 user")
                    messages.append({
                        "role": "user",
                        "content": await self.process_message(model_info, content, effective_vision)
                    })

            if self.typed_config.vision_input and effective_vision:
                file_content = []
                files_instance = variable_pool.get_instance(self.typed_config.vision_input)
                from ...variable.variable_objects import ArrayVariable, FileVariable
                if isinstance(files_instance, ArrayVariable):
                    file_list = files_instance.value  # list[FileVariable]
                elif isinstance(files_instance, FileVariable):
                    file_list = [files_instance]  # wrap single file
                else:
                    file_list = []
                for file in file_list:
                    content = await self.process_message(model_info, file.value, effective_vision)
                    if content:
                        file_content.extend(content)
                if messages and messages[-1]["role"] == 'user':
                    messages[-1]['content'] = messages[-1]["content"] + file_content
                else:
                    messages.append({"role": "user", "content": file_content})

            if self.typed_config.memory.enable:
                history_message = []
                conversation_id = self.get_variable("sys.conversation_id", variable_pool, default="", strict=False)
                history_prefix = None
                if conversation_id:
                    history_prefix_started_at = asyncio.get_running_loop().time()
                    history_prefix = await self._prepare_history_prefix_async(
                        features=self.workflow_config.get("features", {}),
                        conversation_id=conversation_id,
                        current_input=self._content_to_text(messages[-1]["content"]) if messages else "",
                        workflow_messages=state.get("messages", []),
                        window_size=self.typed_config.memory.window_size,
                        model_config_id=self.typed_config.model_id,
                    )
                    history_prefix_ms = (asyncio.get_running_loop().time() - history_prefix_started_at) * 1000

                history_messages = deepcopy(history_prefix) if history_prefix is not None else deepcopy(
                    state["messages"][-self.typed_config.memory.window_size:]
                )
                for message in history_messages:
                    if isinstance(message["content"], list):
                        file_content = []
                        for file in message["content"]:
                            content = await self.process_message(model_info, file, effective_vision)
                            if content:
                                file_content.extend(content)
                        history_message.append(
                            {"role": message["role"], "content": file_content}
                        )
                    else:
                        if history_prefix is None:
                            message["content"] = await self.process_message(
                                model_info,
                                message["content"],
                                effective_vision
                            )
                        history_message.append(message)
                messages = messages[:-1] + history_message + messages[-1:]
                self.history_messages = history_message
            self.messages = messages
        else:
            # Simple prompt format (backward compatible) - wrapped into a standard
            # message list for compatibility with all providers
            prompt_template = self.config.get("prompt", "")
            rendered = self._render_template(prompt_template, variable_pool, strict=False)
            self.messages = [{"role": "user", "content": rendered}]

        # Inject the JSON prompt fallback for all providers so JSON output is guided even
        # when the API-level response_format does not take effect
        if inject_json_prompt:
            json_prompt_suffix = self._build_json_prompt_suffix()
            system_msg = next((m for m in self.messages if m["role"] == "system"), None)
            if system_msg:
                if isinstance(system_msg["content"], list):
                    # Multimodal format: append suffix to the last text object
                    for item in reversed(system_msg["content"]):
                        if isinstance(item, dict) and item.get("type") == "text":
                            item["text"] += json_prompt_suffix
                            break
                    else:
                        system_msg["content"].append({"type": "text", "text": json_prompt_suffix})
                else:
                    system_msg["content"] += json_prompt_suffix
            else:
                self.messages.insert(0, {"role": "system", "content": json_prompt_suffix})

        logger.info(
            "[TIMING] workflow.llm_prepare node_id=%s stream=%s total_ms=%.2f model_info_ms=%.2f "
            "history_prefix_ms=%.2f message_count=%s history_count=%s memory_enabled=%s provider=%s model=%s",
            self.node_id,
            stream,
            (asyncio.get_running_loop().time() - prepare_started_at) * 1000,
            model_info_ms,
            history_prefix_ms,
            len(self.messages) if isinstance(self.messages, list) else 0,
            len(self.history_messages),
            self.typed_config.memory.enable,
            model_info.provider,
            model_info.model_name,
        )

        return llm

    async def execute(self, state: WorkflowState, variable_pool: VariablePool):
        """Execute the LLM call in non-streaming mode
        
        Args:
            state: Workflow state
            variable_pool: Variable pool
        
        Returns:
            dict: {"llm_result": AIMessage, "branch_signal": "SUCCESS"} on success,
                  {"llm_result": None, "branch_signal": "ERROR"} on branch error
        """
        llm = await self._prepare_llm(state, variable_pool, False)
        max_attempts = self.typed_config.retry.max_attempts + 1 if self.typed_config.retry.enable else 1
        last_error = None
        
        for attempt in range(max_attempts):
            try:
                logger.info(f"节点 {self.node_id} 开始执行 LLM 调用（非流式），尝试 {attempt + 1}/{max_attempts}")

                response = await llm.ainvoke(self.messages)
                
                if hasattr(response, 'content'):
                    content = self.process_model_output(response.content)
                else:
                    content = str(response)
                
                reasoning_content = ""
                if self.typed_config.enable_reasoning_content_extraction:
                    additional_kwargs = getattr(response, 'additional_kwargs', None) or {}
                    reasoning_content = additional_kwargs.get("reasoning_content") or additional_kwargs.get("reasoning", "")
                    if reasoning_content:
                        content, _ = self._extract_reasoning_content(content)
                    else:
                        content, reasoning_content = self._extract_reasoning_content(content)

                content, _ = self._apply_stop_sequences(content)

                logger.info(f"节点 {self.node_id} LLM 调用完成，输出长度: {len(content)}")

                result = {
                    "llm_result": AIMessage(content=content, response_metadata={
                        **response.response_metadata,
                        "token_usage": getattr(response, 'usage_metadata', None) or response.response_metadata.get(
                            'token_usage'),
                        "reasoning_content": reasoning_content if reasoning_content else None
                    }),
                    "branch_signal": "SUCCESS",
                }
                
                result["reasoning_content"] = reasoning_content
                result["history"] = self.history_messages
                
                if hasattr(self, '_param_warnings') and self._param_warnings:
                    result["param_warnings"] = self._param_warnings

                if self.typed_config.memory.enable:
                    conversation_id = self.get_variable("sys.conversation_id", variable_pool, default="", strict=False)
                    if conversation_id:
                        current_user_msg = next(
                            (m["content"] for m in reversed(self.messages) if m.get("role") == "user"), ""
                        )
                        _kwargs = dict(
                            features=self.workflow_config.get("features", {}),
                            conversation_id=conversation_id,
                            scope_key=f"node:{self.node_id}",
                            workflow_messages=state.get("messages", []) + [
                                {"role": "user", "content": current_user_msg},
                                {"role": "assistant", "content": content},
                            ],
                            window_size=self.typed_config.memory.window_size,
                            model_config_id=self.typed_config.model_id,
                        )
                        asyncio.create_task(self._run_after_workflow_turn_async(**_kwargs))
                
                return result
                
            except ModelInvokeCancelledError:
                raise
            except Exception as e:
                last_error = e
                logger.error(f"节点 {self.node_id} LLM 调用失败（尝试 {attempt + 1}/{max_attempts}）: {e}")
                
                if attempt < max_attempts - 1 and self.typed_config.retry.enable:
                    await asyncio.sleep(self.typed_config.retry.retry_interval / 1000)
                else:
                    break
        
        return self._handle_llm_error(last_error)

    def _extract_input(self, state: WorkflowState, variable_pool: VariablePool) -> dict[str, Any]:
        """Extract input data (for recording)"""

        return {
            "prompt": self.messages if isinstance(self.messages, str) else None,
            "messages": [
                {"role": msg.get("role"), "content": msg.get("content", "")}
                for msg in self.messages
            ] if isinstance(self.messages, list) else None,
            "config": {
                "model_id": self.config.get("model_id"),
                "temperature": self.config.get("temperature"),
                "max_tokens": self.config.get("max_tokens")
            }
        }

    def _extract_extra_fields(self, business_result: Any) -> dict:
        llm_result = business_result.get("llm_result") if isinstance(business_result, dict) else business_result
        if isinstance(llm_result, AIMessage):
            meta = llm_result.response_metadata or {}
            return {"process": {
                "finish_reason": meta.get("finish_reason") or meta.get("stop_reason"),
                "model": self.model_info.model_name,
            }}
        return {}

    def _extract_output(self, business_result: Any) -> dict:
        """Extract output variables from the business result

        Supports both the new and legacy formats:
        - New format: {"llm_result": AIMessage, "branch_signal": "SUCCESS", "reasoning_content": "..."}
        - Legacy format: AIMessage (backward compatible)
        """
        if isinstance(business_result, dict) and "branch_signal" in business_result:
            llm_result = business_result.get("llm_result")
            result = {}
            if isinstance(llm_result, AIMessage):
                result = {
                    "output": llm_result.content,
                    "branch_signal": business_result["branch_signal"],
                }
            else:
                result = {
                    "output": str(llm_result) if llm_result else "",
                    "branch_signal": business_result["branch_signal"],
                }
            result["error_message"] = business_result.get("error_message") or ""
            result["reasoning_content"] = business_result.get("reasoning_content") or ""
            result["history"] = business_result.get("history") or []
            if business_result.get("param_warnings"):
                result["param_warnings"] = business_result["param_warnings"]
            token_usage = self._extract_token_usage(business_result)
            result["token_usage"] = token_usage or {}
            return self._append_structured_output(result)
        # Legacy format, backward compatible
        if isinstance(business_result, AIMessage):
            result = {
                "output": business_result.content,
                "branch_signal": "SUCCESS",
                "reasoning_content": "",
                "token_usage": self._extract_token_usage(business_result) or {},
            }
            return self._append_structured_output(result)
        result = {"output": str(business_result), "branch_signal": "SUCCESS", "reasoning_content": "", "token_usage": {}}
        return self._append_structured_output(result)

    def _extract_token_usage(self, business_result: Any) -> dict[str, int] | None:
        """Extract token usage from the business result"""
        llm_result = business_result
        if isinstance(business_result, dict):
            llm_result = business_result.get("llm_result", business_result)
        if isinstance(llm_result, AIMessage) and hasattr(llm_result, 'response_metadata'):
            usage = llm_result.response_metadata.get('token_usage')
            if usage:
                return {
                    "prompt_tokens": usage.get('input_tokens', 0),
                    "completion_tokens": usage.get('output_tokens', 0),
                    "total_tokens": usage.get('total_tokens', 0)
                }
        return None

    @staticmethod
    def _format_error_message(error: Exception) -> str:
        """Return a bounded user-facing error message without credential values."""
        details = " ".join(str(error).split())
        details = re.sub(
            r"(?i)(api[_-]?key|authorization|bearer|token|password)\s*[:=]\s*[^\s,;]+",
            r"\1=[REDACTED]",
            details,
        )
        details = re.sub(r"\bsk-[A-Za-z0-9_-]+\b", "[REDACTED]", details)
        if not details:
            return "模型调用失败，请稍后重试。"
        return f"模型调用失败：{details[:500]}"

    def _handle_llm_error(self, error: Exception) -> dict:
        """Handle LLM call errors; behavior is determined by the error_handle configuration
        
        Args:
            error: The exception caught from the LLM call
        
        Returns:
            dict: {"llm_result": None, "branch_signal": "ERROR"} for branch mode,
                  or default output for default mode
        
        Raises:
            The original exception (when error_handle.method is NONE)
        """
        if self.typed_config is None:
            raise error

        match self.typed_config.error_handle.method:
            case HttpErrorHandle.NONE:
                raise error
            case HttpErrorHandle.DEFAULT:
                logger.warning(
                    f"节点 {self.node_id}: LLM 调用失败，返回默认输出"
                )
                default_output = self.typed_config.error_handle.output or ""
                return {
                    "llm_result": AIMessage(content=default_output, response_metadata={}),
                    "branch_signal": "SUCCESS",
                }
            case HttpErrorHandle.BRANCH:
                logger.warning(
                    f"节点 {self.node_id}: LLM 调用失败，切换到异常处理分支"
                )
                return {
                    "llm_result": None,
                    "branch_signal": "ERROR",
                    "error_message": self._format_error_message(error),
                }
        raise error

    async def execute_stream(self, state: WorkflowState, variable_pool: VariablePool):
        """Execute the LLM call in streaming mode (with retry on failure)
        
        Args:
            state: Workflow state
            variable_pool: Variable pool
        
        Yields:
            Text chunks or completion markers
        """
        self.typed_config = self._parse_typed_config()
        max_attempts = self.typed_config.retry.max_attempts + 1 if self.typed_config.retry.enable else 1
        last_error = None
        # Branch-mode LLM chunks may be sent optimistically before SUCCESS/ERROR
        # routing is resolved. BaseNode attaches this marker to node_chunk events;
        # retries/final failures emit rollback controls below.
        self._provisional_error_branch_stream = (
            self.typed_config.error_handle.method == HttpErrorHandle.BRANCH
        )

        for attempt in range(max_attempts):
            self._stream_attempt = attempt + 1
            try:
                attempt_started_at = asyncio.get_running_loop().time()
                llm = await self._prepare_llm(state, variable_pool, True)
                prepare_done_at = asyncio.get_running_loop().time()

                logger.info(f"节点 {self.node_id} 开始执行 LLM 调用（流式），尝试 {attempt + 1}/{max_attempts}")

                full_response = ""
                chunk_count = 0
                full_reasoning_content = ""
                stop_sequences = self.typed_config.stop.value[:4] if (self.typed_config.stop.enable and self.typed_config.stop.value) else None
                # Stop-sequence handling changes visible text and therefore uses
                # canonical buffering. Other modes keep true token streaming;
                # reconcile remains the defensive correction for any provider-
                # specific post-processing difference.
                need_buffer = bool(stop_sequences)
                reasoning_done_sent = False

                last_meta_data = {}
                last_usage_metadata = {}
                first_chunk_at: float | None = None
                model_stream_started_at = asyncio.get_running_loop().time()
                async for chunk in llm.astream(self.messages):
                    if first_chunk_at is None:
                        first_chunk_at = asyncio.get_running_loop().time()
                        logger.info(
                            "[TIMING] workflow.llm_stream_first_chunk node_id=%s attempt=%s prepare_ms=%.2f first_chunk_ms=%.2f "
                            "provider=%s model=%s",
                            self.node_id,
                            attempt + 1,
                            (prepare_done_at - attempt_started_at) * 1000,
                            (first_chunk_at - model_stream_started_at) * 1000,
                            self.model_info.provider if self.model_info else "",
                            self.model_info.model_name if self.model_info else "",
                        )
                    if hasattr(chunk, 'content'):
                        content = self.process_model_output(chunk.content)
                    else:
                        content = str(chunk)
                    if hasattr(chunk, 'response_metadata') and chunk.response_metadata:
                        last_meta_data = chunk.response_metadata
                    if hasattr(chunk, 'usage_metadata') and chunk.usage_metadata:
                        last_usage_metadata = chunk.usage_metadata
                    reasoning_chunk = ""
                    if self.typed_config.enable_reasoning_content_extraction:
                        additional_kwargs = getattr(chunk, 'additional_kwargs', None) or {}
                        reasoning_chunk = additional_kwargs.get("reasoning_content") or additional_kwargs.get("reasoning", "")
                        if reasoning_chunk:
                            full_reasoning_content += reasoning_chunk
                            yield {"__final__": False, "chunk": reasoning_chunk, "field": "reasoning_content"}

                    if content:
                        # When reasoning_content has been received but current chunk
                        # has no new reasoning, reasoning is complete. Emit the done
                        # signal now so the stream-output cursor advances past the
                        # reasoning_content segment before output chunks arrive.
                        if self.typed_config.enable_reasoning_content_extraction \
                                and full_reasoning_content \
                                and not reasoning_done_sent \
                                and not reasoning_chunk:
                            reasoning_done_sent = True
                            yield {"__final__": False, "chunk": "", "done": True, "field": "reasoning_content"}

                        full_response += content

                        if stop_sequences:
                            full_response, truncated = self._apply_stop_sequences(full_response)
                            if truncated:
                                chunk_count += 1
                                break

                        chunk_count += 1
                        if not need_buffer:
                            yield {"__final__": False, "chunk": content, "field": "output"}

                # Emit reasoning_content done signal if it wasn't sent
                # during the loop (e.g. model had no reasoning, or every
                # chunk contained reasoning_content).
                if self.typed_config.enable_reasoning_content_extraction and not reasoning_done_sent:
                    yield {"__final__": False, "chunk": "", "done": True, "field": "reasoning_content"}

                reasoning_content = ""
                if self.typed_config.enable_reasoning_content_extraction:
                    if full_reasoning_content:
                        reasoning_content = full_reasoning_content
                        full_response, _ = self._extract_reasoning_content(full_response)
                    else:
                        full_response, reasoning_content = self._extract_reasoning_content(full_response)

                full_response, _ = self._apply_stop_sequences(full_response)

                # Buffered modes publish the normalized canonical value rather
                # than replaying raw provider chunks. This keeps reconciliation
                # exact for stop sequences spanning chunks and reasoning markup.
                if need_buffer and full_response:
                    yield {"__final__": False, "chunk": full_response, "field": "output"}

                yield {
                    "__final__": False,
                    "chunk": "",
                    "done": True,
                    "field": "output"
                }

                logger.info(f"节点 {self.node_id} LLM 调用完成，输出长度: {len(full_response)}, 总 chunks: {chunk_count}")
                stream_finished_at = asyncio.get_running_loop().time()
                logger.info(
                    "[TIMING] workflow.llm_stream_done node_id=%s attempt=%s total_ms=%.2f prepare_ms=%.2f "
                    "first_chunk_ms=%s stream_body_ms=%.2f chunk_count=%s provider=%s model=%s",
                    self.node_id,
                    attempt + 1,
                    (stream_finished_at - attempt_started_at) * 1000,
                    (prepare_done_at - attempt_started_at) * 1000,
                    round((first_chunk_at - model_stream_started_at) * 1000, 2) if first_chunk_at is not None else None,
                    (stream_finished_at - (first_chunk_at or model_stream_started_at)) * 1000,
                    chunk_count,
                    self.model_info.provider if self.model_info else "",
                    self.model_info.model_name if self.model_info else "",
                )

                final_message = AIMessage(
                    content=full_response,
                    response_metadata={
                        **last_meta_data,
                        "token_usage": last_usage_metadata or last_meta_data.get('token_usage'),
                        "reasoning_content": reasoning_content if reasoning_content else None
                    }
                )

                result = {"llm_result": final_message, "branch_signal": "SUCCESS"}
                result["reasoning_content"] = reasoning_content
                result["history"] = self.history_messages

                if hasattr(self, '_param_warnings') and self._param_warnings:
                    result["param_warnings"] = self._param_warnings

                if self.typed_config.memory.enable:
                    conversation_id = self.get_variable("sys.conversation_id", variable_pool, default="", strict=False)
                    if conversation_id:
                        current_user_msg = next(
                            (m["content"] for m in reversed(self.messages) if m.get("role") == "user"), ""
                        )
                        _kwargs = dict(
                            features=self.workflow_config.get("features", {}),
                            conversation_id=conversation_id,
                            scope_key=f"node:{self.node_id}",
                            workflow_messages=state.get("messages", []) + [
                                {"role": "user", "content": current_user_msg},
                                {"role": "assistant", "content": full_response},
                            ],
                            window_size=self.typed_config.memory.window_size,
                            model_config_id=self.typed_config.model_id,
                        )
                        asyncio.create_task(self._run_after_workflow_turn_async(**_kwargs))

                yield {"__final__": True, "result": result}
                return

            except ModelInvokeCancelledError:
                raise
            except Exception as e:
                last_error = e
                logger.error(f"节点 {self.node_id} LLM 流式调用失败（尝试 {attempt + 1}/{max_attempts}）: {e}")

                if attempt < max_attempts - 1 and self.typed_config.retry.enable:
                    # Remove chunks from the failed attempt before retrying. This
                    # is an internal stream control; it never terminates the SSE.
                    yield {
                        "__stream_control__": "rollback",
                        "attempt": attempt + 1,
                        "reason": "retry",
                        "final": False,
                    }
                    await asyncio.sleep(self.typed_config.retry.retry_interval / 1000)
                else:
                    break

        logger.error(f"节点 {self.node_id} LLM 流式调用最终失败，已重试 {max_attempts} 次")
        # Roll back the final attempt before returning DEFAULT/ERROR routing or
        # re-raising in NONE mode. The workflow itself remains responsible for
        # selecting the configured error branch.
        yield {
            "__stream_control__": "rollback",
            "attempt": max_attempts,
            "reason": "final_error",
            "final": True,
        }
        error_result = self._handle_llm_error(last_error)
        yield {"__final__": True, "result": error_result}
