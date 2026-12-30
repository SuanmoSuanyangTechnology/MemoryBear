# -*- coding: UTF-8 -*-
# Author: Eternity
# @Email: 1533512157@qq.com
# @Time : 2025/12/15 19:50
import logging
import re
from asyncio import Lock
from collections import defaultdict
from copy import deepcopy
from typing import Any, Generic

from pydantic import BaseModel

from .runtime_schema import ExecutionContext
from ..variable.base_variable import VariableType, DEFAULT_VALUE
from ..variable.variable_objects import T, create_variable_instance, ArrayVariable, FileVariable

logger = logging.getLogger(__name__)

VARIABLE_PATTERN = re.compile(r"\{\{\s*(.*?)\s*}}")


class LazyVariableDict:
    def __init__(self, source, literal):
        self._source: dict[str, VariableStruct[Any]] = source
        self._literal: bool = literal
        self._cache = {}

    def keys(self):
        # A dict view exposes the internal mapping via .mapping, letting
        # templates reach VariableStruct objects (e.g. parse_raw -> pickle).
        return list(self._source)

    def _resolve(self, key):
        if key in self._cache:
            return self._cache[key]
        var_struct = self._source.get(key)
        if var_struct is None:
            return None
        raw = var_struct.instance.get_value()
        # In literal mode, dict/list keep structure so Jinja2 can access subfields (e.g. .type)
        value = raw if (not self._literal or isinstance(raw, (dict, list))) else var_struct.instance.to_literal()
        self._cache[key] = value
        return value

    def get(self, key, default=None):
        value = self._resolve(key)
        return default if value is None else value

    def __getitem__(self, key):
        value = self._resolve(key)
        if value is None:
            raise KeyError(key)
        return value

    def __getattr__(self, key):
        if key.startswith('_'):
            raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{key}'")
        return self._resolve(key)

    def __contains__(self, key):
        return key in self._source

    def __iter__(self):
        return iter(self._source)

    def __len__(self):
        return len(self._source)


class VariableSelector:
    """Variable selector.
    
    Path representation used to reference variables.
    """

    def __init__(self, path: list[str]):
        """Initialize the variable selector.
        
        Args:
            path: Variable path, e.g. ["sys", "message"] or ["node_A", "output"].
        """
        if not path or len(path) < 1:
            raise ValueError("变量路径不能为空")

        self.path = path
        self.namespace = path[0]  # sys, var, or node_id
        self.key = path[1] if len(path) > 1 else None

    @classmethod
    def from_string(cls, selector_str: str) -> "VariableSelector":
        """Create a selector from a string.
        
        Args:
            selector_str: Selector string, e.g. "sys.message" or "node_A.output".
        
        Returns:
            A VariableSelector instance.
        """
        path = selector_str.split(".")
        return cls(path)

    def __str__(self) -> str:
        return ".".join(self.path)

    def __repr__(self) -> str:
        return f"VariableSelector({self.path})"


class VariableStruct(BaseModel, Generic[T]):
    """A typed variable struct.

    Represents a runtime variable with an associated logical type and
    a concrete value object.

    This class bridges the static type system (via generics) and the
    runtime type system (via ``VariableType``).

    Attributes:
        type:
            Logical variable type descriptor used for runtime validation,
            serialization, and workflow type checking.
        instance:
            The concrete variable object. The actual Python type is
            represented by the generic parameter ``T`` (e.g. StringVariable,
            NumberVariable, ArrayVariable[StringVariable]).
        mut:
            Whether the variable is mutable.
    """
    type: VariableType
    instance: T
    mut: bool

    model_config = {
        "arbitrary_types_allowed": True
    }


class VariablePool:
    """Variable pool.

    Manages all variables during workflow execution, including storage,
    namespacing, and concurrency control.

    Variable namespace conventions:
        - ``sys.*``:
            System variables (e.g. message, execution_id, workspace_id,
            user_id, conversation_id).
        - ``conv.*``:
            Conversation-level variables that persist across multiple turns.
        - ``env.*``:
            Workflow-level environment variables. Read-only at runtime.
        - ``<node_id>.*``:
            Variables produced by workflow nodes.
    """

    def __init__(self):
        """Initialize the variable pool.

        Attributes:
            self.locks:
                A per-key lock table used for fine-grained concurrency control.

            self.variables:
                Storage for all variables managed by the pool.
        """
        self.locks = defaultdict(Lock)
        self.variables: dict[str, dict[str, VariableStruct[Any]]] = {"sys": {}, "conv": {}, "env": {}}
        self.secret_values: set[str] = set()

    @staticmethod
    def transform_selector(selector):
        variable_literal = VARIABLE_PATTERN.sub(r"\1", selector).strip()
        selector = VariableSelector.from_string(variable_literal).path
        if len(selector) < 2:
            raise ValueError(f"Selector not valid - {selector}")
        return selector

    def _get_variable_struct(
            self,
            selector: str
    ) -> VariableStruct[T] | None:
        """Retrieve a variable struct from the variable pool.

        Args:
            selector:
                Variable selector, either:
                - A string variable literal (e.g. "{{ sys.message }}")

        Returns:
            The variable's struct if it exists; otherwise returns None.
        """
        selector = self.transform_selector(selector)

        namespace = selector[0]
        variable_name = selector[1]

        namespace_variables = self.variables.get(namespace)
        if namespace_variables is None:
            return None

        var_instance = namespace_variables.get(variable_name)
        if var_instance is None:
            return None
        return var_instance

    @classmethod
    def _extract_path(cls, value: Any, fields: list[str]) -> Any:
        """Drill into dict/object/list values with an arbitrary-depth field path."""
        if not fields:
            return value

        field = fields[0]
        rest = fields[1:]

        if isinstance(value, list):
            return [
                cls._extract_path(
                    item.get(field) if isinstance(item, dict) else getattr(item, field, None),
                    rest,
                )
                for item in value
            ]
        if not isinstance(value, dict):
            raise KeyError(f"Variable is not an object or array, cannot access field '{field}'")
        return cls._extract_path(value.get(field), rest)

    @classmethod
    def _path_exists(cls, value: Any, fields: list[str]) -> bool:
        if not fields:
            return True

        field = fields[0]
        rest = fields[1:]

        if isinstance(value, list):
            return any(
                cls._path_exists(
                    item.get(field) if isinstance(item, dict) else getattr(item, field, None),
                    rest,
                )
                for item in value
            )
        if isinstance(value, dict):
            return field in value and cls._path_exists(value.get(field), rest)
        return hasattr(value, field) and cls._path_exists(getattr(value, field), rest)

    def get_instance(
            self,
            selector: str,
            default: Any = None,
            strict: bool = True
    ):
        """Retrieve a variable instance from the variable pool.

        Args:
            selector:
                Variable selector as a string variable literal (e.g. "{{ sys.message }}").
            default:
                The value to return if the variable does not exist.
            strict:
                If True, raises KeyError when the variable does not exist.

        Returns:
            The variable instance object if it exists; otherwise returns `default`.

        Raises:
            KeyError: If strict is True and the variable does not exist.
        """
        variable_struct = self._get_variable_struct(selector)
        if variable_struct is None:
            if strict:
                raise KeyError(f"{selector} not exist")
            return default

        return variable_struct.instance

    def get_value(
            self,
            selector: str,
            default: Any = None,
            strict: bool = True,
    ) -> Any:
        """Retrieve a variable value from the variable pool.

        Args:
            selector:
                Variable selector, either:
                - A list of path components (e.g. ["sys", "message"])
                - A string variable literal (e.g. "{{ sys.message }}")
            default:
                The value to return if the variable does not exist.
            strict:
                If True, raises KeyError when the variable does not exist.

        Returns:
            The variable's value if it exists; otherwise returns `default`.

        Raises:
            KeyError: If strict is True and the variable does not exist.
        """
        path = self.transform_selector(selector)
        variable_struct = self._get_variable_struct(selector)
        if variable_struct is None:
            if strict:
                raise KeyError(f"{selector} not exist")
            return default
        value = variable_struct.instance.get_value()
        if len(path) > 2:
            return self._extract_path(value, path[2:])
        return value

    def get_literal(
            self,
            selector: str,
            default: Any = None,
            strict: bool = True,
    ) -> Any:
        """Retrieve a variable value from the variable pool.

        Args:
            selector:
                Variable selector, either:
                - A list of path components (e.g. ["sys", "message"])
                - A string variable literal (e.g. "{{ sys.message }}")
            default:
                The value to return if the variable does not exist.
            strict:
                If True, raises KeyError when the variable does not exist.

        Returns:
            The variable's value if it exists; otherwise returns `default`.

        Raises:
            KeyError: If strict is True and the variable does not exist.
        """
        path = self.transform_selector(selector)
        variable_struct = self._get_variable_struct(selector)
        if variable_struct is None:
            if strict:
                raise KeyError(f"{selector} not exist")
            return default
        if len(path) > 2:
            value = self._extract_path(variable_struct.instance.get_value(), path[2:])
            return str(value) if value is not None else ""
        return variable_struct.instance.to_literal()

    async def set(
            self,
            selector: str,
            value: Any
    ):
        """Set a variable value.
        
        Args:
            selector: Variable selector.
            value: Variable value.

        Note:
            - Only conversation variables (conv.*) can be set.
            - System variables and node outputs are read-only.
        """
        variable_struct = self._get_variable_struct(selector)
        if variable_struct is None:
            raise KeyError(f"Variable {selector} is not defined")
        if not variable_struct.mut:
            raise KeyError(f"{selector} cannot be modified")
        async with self.locks[selector]:
            variable_struct.instance.set(value)

    async def new(
            self,
            namespace: str,
            key: str,
            value: Any,
            var_type: VariableType | None,
            mut: bool
    ):
        if self.has(f"{namespace}.{key}"):
            try:
                await self.set(f"{namespace}.{key}", value)
            except KeyError:
                pass
            except TypeError:
                # The existing instance may be a placeholder of a different
                # type (e.g. STRING placeholders pre-populated from graph
                # state during workflow resume). It is replaced by the
                # correctly-typed instance created below, so a type mismatch
                # on the stale instance must not abort node execution.
                pass
        instance = create_variable_instance(var_type, value)
        variable_struct = VariableStruct(type=var_type, instance=instance, mut=mut)
        namespace_variable = self.variables.get(namespace)
        if namespace_variable is None:
            self.variables[namespace] = {
                key: variable_struct
            }
        else:
            self.variables[namespace][key] = variable_struct

    def has(self, selector: str) -> bool:
        """Check whether a variable exists.
        
        Args:
            selector: Variable selector.
        
        Returns:
            Whether the variable exists.
        """
        path = self.transform_selector(selector)
        struct = self._get_variable_struct(selector)
        if struct is None:
            return False
        if len(path) > 2:
            return self._path_exists(struct.instance.get_value(), path[2:])
        return True

    def lazy_namespace(self, namespace: str, literal: bool = False) -> LazyVariableDict:
        return LazyVariableDict(self.variables.get(namespace, {}), literal)

    def lazy_all_node_outputs(self, literal: bool = False) -> dict[str, LazyVariableDict]:
        return {
            ns: LazyVariableDict(vars_dict, literal)
            for ns, vars_dict in self.variables.items()
            if ns not in ("sys", "conv", "env")
        }

    def get_all_system_vars(self, literal=False) -> dict[str, Any]:
        """Get all system variables.
        
        Returns:
            Dictionary of system variables.
        """
        sys_namespace = self.variables.get("sys", {})
        if literal:
            return {k: v.instance.to_literal() for k, v in sys_namespace.items()}
        return {k: v.instance.get_value() for k, v in sys_namespace.items()}

    def get_all_conversation_vars(self, literal=False) -> dict[str, Any]:
        """Get all conversation variables.
        
        Returns:
            Dictionary of conversation variables.
        """
        conv_namespace = self.variables.get("conv", {})
        if literal:
            return {k: v.instance.to_literal() for k, v in conv_namespace.items()}
        return {k: v.instance.get_value() for k, v in conv_namespace.items()}

    def get_all_environment_vars(self, literal=False) -> dict[str, Any]:
        """Get all environment variables."""
        env_namespace = self.variables.get("env", {})
        if literal:
            return {k: v.instance.to_literal() for k, v in env_namespace.items()}
        return {k: v.instance.get_value() for k, v in env_namespace.items()}

    def register_secret_value(self, value: Any) -> None:
        if value in (None, "", "__SECRET__"):
            return
        self.secret_values.add(str(value))

    def get_secret_values(self) -> list[str]:
        return list(self.secret_values)

    def get_all_node_outputs(self, literal=False) -> dict[str, Any]:
        """Get all node outputs (runtime variables).
        
        Returns:
            Node output dictionary keyed by node ID.
        """
        if literal:
            runtime_vars = {
                namespace: {
                    k: v.instance.to_literal()
                    for k, v in vars_dict.items()
                }
                for namespace, vars_dict in self.variables.items()
                if namespace not in ("sys", "conv", "env")
            }
        else:
            runtime_vars = {
                namespace: {
                    k: v.instance.get_value()
                    for k, v in vars_dict.items()
                }
                for namespace, vars_dict in self.variables.items()
                if namespace not in ("sys", "conv", "env")
            }
        return runtime_vars

    def get_node_output(self, node_id: str, default: Any = None, strict: bool = True) -> dict[str, Any] | None:
        """Get the output of a specified node (runtime variables).
        
        Args:
            node_id: Node ID.
            default: Default value.
            strict: Whether to use strict mode.
        
        Returns:
            Node output, or None.
        """
        node_namespace = self.variables.get(node_id)
        if node_namespace:
            return {k: v.instance.get_value() for k, v in node_namespace.items()}
        if strict:
            raise KeyError(f"node {node_id} output not exist")
        else:
            return default

    def copy(self, pool: 'VariablePool'):
        self.variables = deepcopy(pool.variables)

    def is_file_variable(self, selector):
        variable_struct = self.get_instance(selector, default=None, strict=False)
        if variable_struct is None:
            return False
        if isinstance(variable_struct, FileVariable):
            return True
        elif isinstance(variable_struct, ArrayVariable) and variable_struct.child_type == FileVariable:
            return True
        return False

    def to_dict(self) -> dict[str, Any]:
        """Export as a dictionary.
        
        Returns:
            Dictionary containing all variables.
        """
        return {
            "system": self.get_all_system_vars(),
            "conversation": self.get_all_conversation_vars(),
            "environment": self.get_all_environment_vars(),
            "nodes": self.get_all_node_outputs()  # Read from runtime_vars
        }

    def __repr__(self) -> str:
        sys_vars = self.get_all_system_vars()
        conv_vars = self.get_all_conversation_vars()
        runtime_vars = self.get_all_node_outputs()

        return (
            f"VariablePool(\n"
            f"  system_vars={len(sys_vars)},\n"
            f"  conversation_vars={len(conv_vars)},\n"
            f"  runtime_vars={len(runtime_vars)}\n"
            f")"
        )


class VariablePoolInitializer:
    def __init__(self, workflow_config: dict):
        self.workflow_config = workflow_config

    async def initialize(
            self,
            variable_pool: VariablePool,
            input_data: dict,
            execution_context: ExecutionContext
    ) -> None:
        await self._init_conversation_vars(variable_pool, input_data)
        await self._init_environment_vars(variable_pool)
        await self._init_system_vars(variable_pool, input_data, execution_context)

    async def _init_conversation_vars(
            self,
            variable_pool: VariablePool,
            input_data: dict
    ):
        init_conv_vars: list[dict] = self.workflow_config.get("variables") or []
        runtime_conv_vars: dict[str, Any] = input_data.get("conv", {})

        for var_def in init_conv_vars:
            var_name = var_def.get("name")
            var_default = runtime_conv_vars.get(var_name, var_def.get("default"))
            var_type = var_def.get("type")
            if var_name:
                if var_default:
                    var_value = var_default
                else:
                    var_value = DEFAULT_VALUE(var_type)
                # Convert FileInput-format dicts to full FileObject dicts
                if var_type == VariableType.FILE:
                    if not var_value:
                        var_value = None
                    else:
                        var_value = await self._resolve_file_default(var_value)
                        if not var_value:
                            var_value = None
                elif var_type == VariableType.ARRAY_FILE:
                    if not var_value:
                        var_value = []
                    else:
                        resolved = []
                        for item in var_value:
                            f = await self._resolve_file_default(item)
                            if f:
                                resolved.append(f)
                        var_value = resolved
                await variable_pool.new(
                    namespace="conv",
                    key=var_name,
                    value=var_value,
                    var_type=var_type,
                    mut=True
                )

    async def _init_environment_vars(
            self,
            variable_pool: VariablePool,
    ):
        init_env_vars: list[dict] = self.workflow_config.get("environment_variables") or []

        for var_def in init_env_vars:
            var_name = var_def.get("name")
            value_type = var_def.get("value_type")
            var_value = var_def.get("value")
            required = bool(var_def.get("required"))
            if not var_name:
                continue

            runtime_type = VariableType.NUMBER if value_type == "number" else VariableType.STRING
            if var_value is None:
                var_value = DEFAULT_VALUE(runtime_type)
            if required and (var_value in ("", None) or (value_type == "secret" and var_value == "__SECRET__")):
                raise ValueError(f"必填环境变量 '{var_name}' 尚未配置")
            if value_type == "secret":
                variable_pool.register_secret_value(var_value)

            await variable_pool.new(
                namespace="env",
                key=var_name,
                value=var_value,
                var_type=runtime_type,
                mut=False
            )

    @staticmethod
    async def _resolve_file_default(file_def: dict) -> dict | None:
        """Accept only already-resolved FileObject dicts (is_file=True).
        FileInput-format dicts are converted at save time by WorkflowService._resolve_variables_file_defaults.
        """
        if not isinstance(file_def, dict):
            return None
        if file_def.get("is_file"):
            return file_def
        return None

    @staticmethod
    async def _init_system_vars(
            variable_pool: VariablePool,
            input_data: dict,
            context: ExecutionContext
    ):
        user_files = input_data.get("files") or []
        conversations = input_data.get("conv_messages", [])
        conversation_index = len(conversations) // 2

        input_variables = input_data.get("variables") or {}
        sys_vars = {
            "conversation_index": (conversation_index, VariableType.NUMBER),
            "conversation_id": (input_data.get("conversation_id") or "", VariableType.STRING),
            "execution_id": (context.execution_id, VariableType.STRING),
            "workspace_id": (context.workspace_id, VariableType.STRING),
            "user_id": (context.user_id, VariableType.STRING),
            "input_variables": (input_variables, VariableType.OBJECT),
            "files": (user_files, VariableType.ARRAY_FILE)
        }
        if input_data.get("sandbox_session_id"):
            # Only a conversation-less whole-workflow run has this; the sandbox
            # tools use it to partition the directory, it is not a conversation ID.
            sys_vars["sandbox_session_id"] = (input_data["sandbox_session_id"], VariableType.STRING)
        if input_data.get("trigger") is not None:
            sys_vars["trigger"] = (input_data.get("trigger"), VariableType.OBJECT)
        if input_data.get("trigger_payload") is not None:
            sys_vars["trigger_payload"] = (input_data.get("trigger_payload"), VariableType.OBJECT)
        if "message" in input_data and input_data.get("message") is not None:
            sys_vars["message"] = (input_data.get("message"), VariableType.STRING)
        for key, var_def in sys_vars.items():
            value = var_def[0]
            var_type = var_def[1]
            await variable_pool.new(
                namespace='sys',
                key=key,
                value=value,
                var_type=var_type,
                mut=False
            )
