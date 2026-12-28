"""仅允许本服务定义的观测名和标量字段进入管理端，禁止透传 Langfuse 原始数据。"""

import asyncio
import json
import re
from datetime import datetime

import httpx

from ..api.schemas.processing import DocumentTrace, ProcessingObservation
from ..application.config import KnowledgeSettings
from .query import elapsed
from .telemetry import MODEL_PATTERN, OBSERVATION_LABELS, STAGE_LABELS, DocumentTelemetry


def _codes(labels: dict[str, str]) -> dict[str, str]:
    """新中文名称与历史英文编码共用白名单，管理端契约始终返回原编码。"""
    return {name: code for code, label in labels.items() for name in (code, label)}


_OBSERVATION_CODES = _codes(OBSERVATION_LABELS)
_STAGE_CODES = _codes(STAGE_LABELS)
_MAX_ROWS = 100
_MAX_BYTES = 2 * 1024 * 1024


def _integer(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value):
        value = int(value)
    return value if type(value) is int and 0 <= value < 2**53 else None


def _observation(row: dict) -> ProcessingObservation:
    usage = row.get("usageDetails") or row.get("usage") or {}
    metadata = row.get("metadata") or {}
    start = row.get("startTime")
    end = row.get("endTime")
    duration = (
        elapsed(datetime.fromisoformat(start), datetime.fromisoformat(end))
        if start and end
        else None
    )
    name = _OBSERVATION_CODES[row["name"]]
    model = row.get("model")
    stage = metadata.get("stage")
    return ProcessingObservation(
        name=name,
        stage=_STAGE_CODES.get(stage) if isinstance(stage, str) else None,
        attempt=_integer(metadata.get("attempt")),
        model=model if isinstance(model, str) and MODEL_PATTERN.fullmatch(model) else None,
        input_tokens=_integer(usage.get("input")),
        output_tokens=_integer(usage.get("output")),
        duration_ms=duration,
        failed=row.get("level") == "ERROR",
    )


async def _fetch(settings: KnowledgeSettings, trace_id: str) -> dict:
    auth = (
        settings.langfuse_public_key.get_secret_value(),
        settings.langfuse_secret_key.get_secret_value(),
    )
    url = settings.langfuse_host.rstrip("/") + "/api/public/v2/observations"
    params = {"traceId": trace_id, "fields": "core,basic,metadata,model,usage", "limit": _MAX_ROWS}
    async with httpx.AsyncClient(timeout=2, auth=auth, trust_env=False) as client:
        async with client.stream("GET", url, params=params) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > _MAX_BYTES:
                    raise ValueError("调用明细超过读取上限")
                data.extend(chunk)
    return json.loads(data)


async def supplement(
    service: DocumentTelemetry, trace_id: str | None, result: DocumentTrace
) -> None:
    result.observations = []
    if not result.run_id:
        return
    if not service.enabled:
        result.trace_status = "disabled"
        return
    if not trace_id or not re.fullmatch("[0-9a-f]{32}", trace_id):
        result.trace_status = "unrecorded"
        return
    try:
        async with asyncio.timeout(2):
            data = await _fetch(service.settings, trace_id)
        rows = data["data"]
        if not isinstance(rows, list):
            raise ValueError("明细格式错误")
        partial = bool((data.get("meta") or {}).get("cursor"))
        for row in rows:
            if (
                not isinstance(row, dict)
                or row.get("traceId") != trace_id
                or not isinstance(row.get("name"), str)
                or row.get("name") not in _OBSERVATION_CODES
            ):
                continue
            if len(result.observations) >= _MAX_ROWS:
                partial = True
                break
            try:
                result.observations.append(_observation(row))
            except (TypeError, ValueError, AttributeError):
                partial = True
        if result.observations:
            only_dispatch = all(row.name == "document.register" for row in result.observations)
            result.trace_status = (
                "partial" if partial or (only_dispatch and result.started_at) else "available"
            )
        else:
            # 仅短暂的导出延迟允许有限次补查。旧轮次可能已过保留期。
            age = elapsed(
                datetime.fromisoformat(result.ingest_finished_at or result.queued_at),
                datetime.fromisoformat(result.server_time),
            )
            result.trace_status = "syncing" if age is not None and age < 60000 else "partial"
    except Exception:
        result.observations = []
        result.trace_status = "unavailable"
