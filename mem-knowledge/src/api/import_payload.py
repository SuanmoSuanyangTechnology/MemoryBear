"""限制批量导入的 JSON 请求大小，校验结构，不接收原始文件。"""

import asyncio
import json
from typing import TypeVar

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError

from ..errors import KnowledgeError

Payload = TypeVar("Payload", bound=BaseModel)
JSON_ENVELOPE_BYTES = 1024 * 1024


async def read_import_payload[Payload: BaseModel](
    request: Request, max_bytes: int, model: type[Payload]
) -> Payload:
    media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media != "application/json":
        raise KnowledgeError.from_code("KB_QA_IMPORT_FILE_TYPE_UNSUPPORTED", status_code=415)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise KnowledgeError.from_code("KB_HTTP_TOO_LARGE", status_code=413)
        body.extend(chunk)
    try:
        value = await asyncio.to_thread(json.loads, body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise KnowledgeError.from_code("KB_VALIDATION_ERROR", status_code=400) from exc
    try:
        return await asyncio.to_thread(model.model_validate, value)
    except ValidationError as exc:
        raise RequestValidationError(
            exc.errors(include_input=False, include_context=False)
        ) from exc
