"""JSON conversion tool - data format conversion."""
import json
import time
import xml.etree.ElementTree as ET
from typing import Any, Dict, List
from xml.dom import minidom

import yaml

from ..base import ToolParameter, ParameterType, ToolResult
from .base import BuiltinTool


class JsonTool(BuiltinTool):
    """JSON conversion tool - formatting, minification, validation and format conversion."""

    @property
    def name(self) -> str:
        return "json_tool"

    @property
    def description(self) -> str:
        return "JSON转换工具 - 数据格式转换：JSON格式化、JSON压缩、JSON验证、格式转换"

    @property
    def parameters(self) -> List[ToolParameter]:
        return [
            ToolParameter(
                name="operation",
                type=ParameterType.STRING,
                description="操作类型",
                required=True,
                enum=["insert", "replace", "delete", "parse"]
            ),
            ToolParameter(
                name="input_data",
                type=ParameterType.STRING,
                description="输入数据（JSON字符串、YAML字符串或XML字符串）",
                required=True
            ),
            ToolParameter(
                name="indent",
                type=ParameterType.INTEGER,
                description="JSON格式化缩进空格数",
                required=False,
                default=2,
                minimum=0,
                maximum=8
            ),
            ToolParameter(
                name="ensure_ascii",
                type=ParameterType.BOOLEAN,
                description="是否确保ASCII编码",
                required=False,
                default=False
            ),
            ToolParameter(
                name="sort_keys",
                type=ParameterType.BOOLEAN,
                description="是否对键进行排序",
                required=False,
                default=False
            ),
            ToolParameter(
                name="merge_data",
                type=ParameterType.STRING,
                description="要合并的JSON数据（用于merge操作）",
                required=False
            ),
            ToolParameter(
                name="json_path",
                type=ParameterType.STRING,
                description="JSON路径表达式（用于insert、replace、delete、parse操作，如：$.user.name或users[0].name）",
                required=False
            ),
            ToolParameter(
                name="new_value",
                type=ParameterType.STRING,
                description="新值（用于insert和replace操作）",
                required=False
            ),
            ToolParameter(
                name="old_text",
                type=ParameterType.STRING,
                description="要替换的原文本（用于replace操作）",
                required=False
            ),
            ToolParameter(
                name="new_text",
                type=ParameterType.STRING,
                description="替换后的新文本（用于replace操作）",
                required=False
            )
        ]

    async def execute(self, **kwargs) -> ToolResult:
        """Execute a JSON operation."""
        start_time = time.time()

        try:
            operation = kwargs.get("operation")
            input_data = kwargs.get("input_data")

            if not input_data:
                raise ValueError("input_data 参数是必需的")

            if operation == "format":
                result = self._format_json(input_data, kwargs)
            elif operation == "minify":
                result = self._minify_json(input_data)
            elif operation == "validate":
                result = self._validate_json(input_data)
            elif operation == "convert":
                result = self._convert_json(input_data)
            elif operation == "to_yaml":
                result = self._json_to_yaml(input_data)
            elif operation == "from_yaml":
                result = self._yaml_to_json(input_data, kwargs)
            elif operation == "to_xml":
                result = self._json_to_xml(input_data)
            elif operation == "from_xml":
                result = self._xml_to_json(input_data, kwargs)
            elif operation == "merge":
                result = self._merge_json(input_data, kwargs)
            elif operation == "extract":
                result = self._extract_json_path(input_data, kwargs)
            elif operation == "insert":
                result = self._insert_json_value(input_data, kwargs)
            elif operation == "replace":
                result = self._replace_json_value(input_data, kwargs)
            elif operation == "delete":
                result = self._delete_json_key(input_data, kwargs)
            elif operation == "parse":
                result = self._parse_json_value(input_data, kwargs)
            else:
                raise ValueError(f"不支持的操作类型: {operation}")

            execution_time = time.time() - start_time
            # Several operations (insert / replace / delete / parse) report a failed path
            # lookup as {"success": False, "error": ...} instead of raising, and used to be
            # flattened into a successful result carrying only result_data — so a mutation
            # that never happened looked applied and the reason was dropped entirely.
            if result.get("success") is False:
                return ToolResult.error_result(
                    error=str(result.get("error") or "JSON 操作未生效"),
                    error_code="JSON_OPERATION_FAILED",
                    execution_time=execution_time,
                )
            return ToolResult.success_result(
                data=result["result_data"],
                execution_time=execution_time
            )

        except Exception as e:
            execution_time = time.time() - start_time
            return ToolResult.error_result(
                error=str(e),
                error_code="JSON_ERROR",
                execution_time=execution_time
            )

    @staticmethod
    def _format_json(input_data: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Format JSON."""
        indent = kwargs.get("indent", 2)
        ensure_ascii = kwargs.get("ensure_ascii", False)
        sort_keys = kwargs.get("sort_keys", False)

        # Parse the JSON
        data = json.loads(input_data)

        # Format the output
        formatted = json.dumps(
            data,
            indent=indent,
            ensure_ascii=ensure_ascii,
            sort_keys=sort_keys,
            separators=(',', ': ')
        )

        return {
            "original_size": len(input_data),
            "formatted_size": len(formatted),
            "formatted_json": formatted,
            "is_valid": True,
            "settings": {
                "indent": indent,
                "ensure_ascii": ensure_ascii,
                "sort_keys": sort_keys
            }
        }

    @staticmethod
    def _minify_json(input_data: str) -> Dict[str, Any]:
        """Minify JSON."""
        # Parse and minify
        data = json.loads(input_data)
        minified = json.dumps(data, ensure_ascii=False, separators=(',', ':'))

        return {
            "original_size": len(input_data),
            "minified_size": len(minified),
            "compression_ratio": round((1 - len(minified) / len(input_data)) * 100, 2),
            "minified_json": minified,
            "is_valid": True
        }

    def _validate_json(self, input_data: str) -> Dict[str, Any]:
        """Validate JSON."""
        try:
            data = json.loads(input_data)

            # Structure statistics
            stats = self._analyze_json_structure(data)

            return {
                "is_valid": True,
                "error": None,
                "size": len(input_data),
                "structure": stats
            }

        except json.JSONDecodeError as e:
            return {
                "is_valid": False,
                "error": str(e),
                "error_line": getattr(e, 'lineno', None),
                "error_column": getattr(e, 'colno', None),
                "size": len(input_data)
            }

    @staticmethod
    def _convert_json(input_data: str) -> Dict[str, Any]:
        """Convert JSON to escaped ASCII form."""
        data = json.loads(input_data)
        converted = json.dumps(data, ensure_ascii=True, separators=(',', ':'))

        return {
            "converted_json": converted,
            "is_valid": True
        }

    @staticmethod
    def _json_to_yaml(input_data: str) -> Dict[str, Any]:
        """Convert JSON to YAML."""
        data = json.loads(input_data)
        yaml_output = yaml.dump(data, default_flow_style=False, allow_unicode=True, indent=2)

        return {
            "original_format": "json",
            "target_format": "yaml",
            "original_size": len(input_data),
            "converted_size": len(yaml_output),
            "converted_data": yaml_output
        }

    @staticmethod
    def _yaml_to_json(input_data: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Convert YAML to JSON."""
        indent = kwargs.get("indent", 2)
        ensure_ascii = kwargs.get("ensure_ascii", False)

        data = yaml.safe_load(input_data)
        json_output = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii)

        return {
            "original_format": "yaml",
            "target_format": "json",
            "original_size": len(input_data),
            "converted_size": len(json_output),
            "converted_data": json_output
        }

    @staticmethod
    def _json_to_xml(input_data: str) -> Dict[str, Any]:
        """Convert JSON to XML."""
        json_data = json.loads(input_data)

        def dict_to_xml(data, root_name="root"):
            """Recursively convert a dict to XML."""
            if isinstance(data, dict):
                if len(data) == 1 and not root_name == "root":
                    # Single-key dict: use that key as the root element
                    key, value = next(iter(data.items()))
                    return dict_to_xml(value, key)

                root = ET.Element(root_name)
                for key, value in data.items():
                    if isinstance(value, (dict, list)):
                        child = dict_to_xml(value, key)
                        root.append(child)
                    else:
                        child = ET.SubElement(root, key)
                        child.text = str(value)
                return root

            elif isinstance(data, list):
                root = ET.Element(root_name)
                for i, item in enumerate(data):
                    if isinstance(item, (dict, list)):
                        child = dict_to_xml(item, f"item_{i}")
                        root.append(child)
                    else:
                        child = ET.SubElement(root, f"item_{i}")
                        child.text = str(item)
                return root

            else:
                root = ET.Element(root_name)
                root.text = str(data)
                return root

        xml_element = dict_to_xml(json_data)
        xml_string = ET.tostring(xml_element, encoding='unicode')

        # Format the XML
        dom = minidom.parseString(xml_string)
        formatted_xml = dom.toprettyxml(indent="  ")

        # Remove blank lines
        formatted_xml = '\n'.join([line for line in formatted_xml.split('\n') if line.strip()])

        return {
            "original_format": "json",
            "target_format": "xml",
            "original_size": len(input_data),
            "converted_size": len(formatted_xml),
            "converted_data": formatted_xml
        }

    @staticmethod
    def _xml_to_json(input_data: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Convert XML to JSON."""
        indent = kwargs.get("indent", 2)

        def xml_to_dict(element):
            """Recursively convert an XML element to a dict."""
            result = {}

            # Handle attributes
            if element.attrib:
                result.update(element.attrib)

            # Handle text content
            if element.text and element.text.strip():
                if len(element) == 0:  # Leaf node
                    return element.text.strip()
                else:
                    result['text'] = element.text.strip()

            # Handle child elements
            for child in element:
                child_data = xml_to_dict(child)
                if child.tag in result:
                    # Duplicate tags become a list
                    if not isinstance(result[child.tag], list):
                        result[child.tag] = [result[child.tag]]
                    result[child.tag].append(child_data)
                else:
                    result[child.tag] = child_data

            return result

        root = ET.fromstring(input_data)
        data = {root.tag: xml_to_dict(root)}
        json_output = json.dumps(data, indent=indent, ensure_ascii=False)

        return {
            "original_format": "xml",
            "target_format": "json",
            "original_size": len(input_data),
            "converted_size": len(json_output),
            "converted_data": json_output
        }

    @staticmethod
    def _merge_json(input_data: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Merge JSON data."""
        merge_data = kwargs.get("merge_data")
        if not merge_data:
            raise ValueError("merge_data 参数是必需的")

        data1 = json.loads(input_data)
        data2 = json.loads(merge_data)

        def deep_merge(dict1, dict2):
            """Deep-merge two dicts."""
            result = dict1.copy()
            for key, value in dict2.items():
                if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                    result[key] = deep_merge(result[key], value)
                else:
                    result[key] = value
            return result

        if isinstance(data1, dict) and isinstance(data2, dict):
            merged = deep_merge(data1, data2)
        elif isinstance(data1, list) and isinstance(data2, list):
            merged = data1 + data2
        else:
            raise ValueError("无法合并不同类型的数据")

        merged_json = json.dumps(merged, indent=2, ensure_ascii=False)

        return {
            "operation": "merge",
            "original_size": len(input_data),
            "merge_size": len(merge_data),
            "result_size": len(merged_json),
            "merged_data": merged_json
        }

    @staticmethod
    def _extract_json_path(input_data: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Extract a value by JSON path."""
        json_path = kwargs.get("json_path")
        if not json_path:
            raise ValueError("json_path 参数是必需的")

        data = json.loads(input_data)

        # Simple JSONPath implementation (dot notation only)
        try:
            result = data
            if json_path.startswith('$.'):
                path_parts = json_path[2:].split('.')
            else:
                path_parts = json_path.split('.')

            for part in path_parts:
                if part.isdigit():
                    result = result[int(part)]
                else:
                    result = result[part]

            extracted_json = json.dumps(result, indent=2, ensure_ascii=False)

            return {
                "operation": "extract",
                "json_path": json_path,
                "found": True,
                "extracted_data": extracted_json,
                "data_type": type(result).__name__
            }

        except (KeyError, IndexError, TypeError) as e:
            return {
                "operation": "extract",
                "json_path": json_path,
                "found": False,
                "error": str(e),
                "extracted_data": None
            }

    @staticmethod
    def _insert_json_value(input_data: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Insert a value by JSON path."""
        json_path = kwargs.get("json_path")
        new_value = kwargs.get("new_value")

        if not json_path:
            raise ValueError("json_path 参数是必需的")
        if new_value is None:
            raise ValueError("new_value 参数是必需的")

        data = json.loads(input_data)

        try:
            parsed_value = json.loads(new_value)
        except (json.JSONDecodeError, TypeError):
            parsed_value = new_value

        # Parse the path
        path_parts = json_path.replace('$.', '').split('.')

        try:
            # Navigate to the parent node
            current = data
            for part in path_parts[:-1]:
                if '[' in part and ']' in part:
                    # Array index
                    key, index_str = part.split('[')
                    index = int(index_str.rstrip(']'))
                    if key:
                        current = current[key]
                    current = current[index]
                else:
                    current = current[part]

            # Insert the new value
            last_part = path_parts[-1]
            if '[' in last_part and ']' in last_part:
                # Array operation
                key, index_str = last_part.split('[')
                index = int(index_str.rstrip(']'))
                if key:
                    current[key][index] = parsed_value
                else:
                    current[index] = parsed_value
            else:
                # Object operation
                current[last_part] = parsed_value

            result_json = json.dumps(data, indent=2, ensure_ascii=False)

            return {
                "operation": "insert",
                "json_path": json_path,
                "success": True,
                "new_value": parsed_value,
                "result_data": result_json
            }

        except (KeyError, IndexError, TypeError, ValueError) as e:
            return {
                "operation": "insert",
                "json_path": json_path,
                "success": False,
                "error": str(e),
                "result_data": input_data
            }

    @staticmethod
    def _replace_json_value(input_data: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Replace text inside a value by JSON path."""
        json_path = kwargs.get("json_path")
        old_text = kwargs.get("old_text")
        new_text = kwargs.get("new_text")

        if not json_path:
            raise ValueError("json_path 参数是必需的")
        if old_text is None:
            raise ValueError("old_text 参数是必需的")
        if new_text is None:
            raise ValueError("new_text 参数是必需的")

        data = json.loads(input_data)

        # Parse the path
        path_parts = json_path.replace('$.', '').split('.')

        try:
            # Navigate to the target value
            current = data
            for part in path_parts[:-1]:
                if '[' in part and ']' in part:
                    key, index_str = part.split('[')
                    index = int(index_str.rstrip(']'))
                    if key:
                        current = current[key]
                    current = current[index]
                else:
                    current = current[part]

            # Read and replace the value
            last_part = path_parts[-1]
            if '[' in last_part and ']' in last_part:
                key, index_str = last_part.split('[')
                index = int(index_str.rstrip(']'))
                if key:
                    original_value = str(current[key][index])
                    current[key][index] = original_value.replace(old_text, new_text)
                else:
                    original_value = str(current[index])
                    current[index] = original_value.replace(old_text, new_text)
            else:
                original_value = str(current[last_part])
                current[last_part] = original_value.replace(old_text, new_text)

            result_json = json.dumps(data, indent=2, ensure_ascii=False)

            return {
                "operation": "replace",
                "json_path": json_path,
                "success": True,
                "old_text": old_text,
                "new_text": new_text,
                "original_value": original_value,
                "result_data": result_json
            }

        except (KeyError, IndexError, TypeError) as e:
            return {
                "operation": "replace",
                "json_path": json_path,
                "success": False,
                "error": str(e),
                "result_data": input_data
            }

    @staticmethod
    def _delete_json_key(input_data: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Delete a key or element by JSON path."""
        json_path = kwargs.get("json_path")

        if not json_path:
            raise ValueError("json_path 参数是必需的")

        data = json.loads(input_data)

        # Parse the path
        path_parts = json_path.replace('$.', '').split('.')

        try:
            # Navigate to the parent node
            current = data
            for part in path_parts[:-1]:
                if '[' in part and ']' in part:
                    key, index_str = part.split('[')
                    index = int(index_str.rstrip(']'))
                    if key:
                        current = current[key]
                    current = current[index]
                else:
                    current = current[part]

            # Delete the target key or element
            last_part = path_parts[-1]
            deleted_value = None

            if '[' in last_part and ']' in last_part:
                # Array operation
                key, index_str = last_part.split('[')
                index = int(index_str.rstrip(']'))
                if key:
                    deleted_value = current[key].pop(index)
                else:
                    deleted_value = current.pop(index)
            else:
                # Object operation
                deleted_value = current.pop(last_part)

            result_json = json.dumps(data, indent=2, ensure_ascii=False)

            return {
                "operation": "delete",
                "json_path": json_path,
                "success": True,
                "deleted_value": deleted_value,
                "result_data": result_json
            }

        except (KeyError, IndexError, TypeError) as e:
            return {
                "operation": "delete",
                "json_path": json_path,
                "success": False,
                "error": str(e),
                "result_data": input_data
            }

    @staticmethod
    def _parse_json_value(input_data: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Parse and return a JSON value by path."""
        json_path = kwargs.get("json_path")

        if not json_path:
            raise ValueError("json_path 参数是必需的")

        data = json.loads(input_data)

        # The JSONPath root selector returns the entire parsed value.
        path_parts = [] if json_path == '$' else json_path.replace('$.', '').split('.')

        try:
            # Navigate to the target value
            current = data
            for part in path_parts:
                if '[' in part and ']' in part:
                    # Array index
                    key, index_str = part.split('[')
                    index = int(index_str.rstrip(']'))
                    if key:
                        current = current[key]
                    current = current[index]
                else:
                    current = current[part]

            return {
                "operation": "parse",
                "json_path": json_path,
                "success": True,
                "value": current,
                "value_type": type(current).__name__,
                "value_json": json.dumps(current, indent=2, ensure_ascii=False) if isinstance(current, (dict, list)) else str(current),
                "result_data": json.dumps(current, indent=2, ensure_ascii=False) if isinstance(current, (dict, list)) else str(current)
            }

        except (KeyError, IndexError, TypeError) as e:
            return {
                "operation": "parse",
                "json_path": json_path,
                "success": False,
                "error": f"JSON 路径解析失败：{json_path}，原因：{e}",
                "value": None,
                "result_data": None
            }

    def _analyze_json_structure(self, data: Any, depth: int = 0) -> Dict[str, Any]:
        """Analyze the JSON structure."""
        if isinstance(data, dict):
            return {
                "type": "object",
                "keys": len(data),
                "depth": depth,
                "children": {k: self._analyze_json_structure(v, depth + 1) for k, v in data.items()}
            }
        elif isinstance(data, list):
            return {
                "type": "array",
                "length": len(data),
                "depth": depth,
                "item_types": list(set(type(item).__name__ for item in data))
            }
        else:
            return {
                "type": type(data).__name__,
                "depth": depth,
                "value": str(data)[:100] + "..." if len(str(data)) > 100 else str(data)
            }
