"""仅允许本服务定义的观测名和标量字段进入管理端，禁止透传 Langfuse 原始数据。"""

import asyncio
import json
import re
from collections import Counter
from datetime import datetime
from hashlib import sha256

import httpx

from ..api.schemas.processing import DocumentTrace, ProcessingObservation
from ..application.config import KnowledgeSettings
from .query import elapsed
from .summary import MODEL_PATTERN, span_id
from .telemetry import OBSERVATION_LABELS, STAGE_LABELS, DocumentTelemetry, _failure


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
    name = _OBSERVATION_CODES.get(row.get("name"))
    code = metadata.get("node")
    if code is not None:
        if code not in OBSERVATION_LABELS or (name and name != code):
            raise ValueError("观测编码不一致")
        name = code
    if not name:
        raise ValueError("观测名称不在白名单")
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
        failed=row.get("level") == "ERROR"
        or metadata.get("outcome")
        in {
            "failure",
            "partial_failure",
        },
    )


async def _fetch(settings: KnowledgeSettings, trace_id: str) -> dict:
    public = settings.langfuse_read_public_key
    secret = settings.langfuse_read_secret_key
    if public is None and secret is None:
        public, secret = settings.langfuse_public_key, settings.langfuse_secret_key
    if not public or not secret:
        raise ValueError("Langfuse 回查密钥不完整")
    auth = (public.get_secret_value(), secret.get_secret_value())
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


def has_index_failure(settings: KnowledgeSettings, trace_id: str, run_id) -> bool:
    """旧轮次首次补报前查已有失败结论。只在上报线程用只读密钥查询，不取输入输出。"""
    public, secret = settings.langfuse_read_public_key, settings.langfuse_read_secret_key
    if not public or not secret:
        return False
    ref = sha256(str(run_id).encode()).hexdigest()[:20]
    response = httpx.get(
        settings.langfuse_host.rstrip("/") + "/api/public/v2/observations",
        params={
            "traceId": trace_id,
            "name": "本轮结果 · 入库失败",
            "fields": "core,basic,metadata",
            "limit": 10,
        },
        auth=(public.get_secret_value(), secret.get_secret_value()),
        timeout=1,
        trust_env=False,
    )
    response.raise_for_status()
    for row in response.json()["data"]:
        meta = row.get("metadata") or {}
        if (
            row.get("traceId") == trace_id
            and meta.get("node") == "document.outcome"
            and meta.get("run_ref") == ref
            and meta.get("error_code") == "KB_INDEX_WRITE_FAILED"
        ):
            return True
    return False


def _covered(result: DocumentTrace) -> bool:
    """只要求业务事实能证明执行过的环节，绝不以拿到任意一条调用推断完成。"""
    nodes = result.observations
    names = {node.name for node in nodes}
    if sum(node.name == "document.register" for node in nodes) != 1:
        return False
    if result.started_at and "document.process" not in names:
        return False
    for stage in result.stages:
        if stage.status in {"disabled", "pending", "skipped", "not_run", "cancelled"}:
            continue
        if stage.status == "unrecorded":
            return False
        if stage.code == "parse":
            if stage.status == "succeeded" and not names & {"stage.parse", "stage.parse_file"}:
                return False
            if stage.attempt_count > 1 and not any(
                n.name == "document.process" and n.attempt == stage.attempt_count for n in nodes
            ):
                return False
        if stage.code == "chunking" and stage.status == "succeeded":
            if "stage.persist_chunks" not in names:
                return False
        if stage.code == "indexing" and not any(
            n.name == "document.index" and (n.attempt or 1) >= stage.attempt_count for n in nodes
        ):
            return False
        if stage.code == "multimodal" and not names & {
            "model.llm",
            "model.image",
            "model.video",
            "model.asr",
        }:
            return False
        if stage.code == "postprocess":
            for child in stage.children:
                if child.status in {"pending", "skipped", "disabled", "not_run", "cancelled"}:
                    continue
                if child.status == "unrecorded":
                    return False
                if child.code == "wiki" and "wiki.map" not in names:
                    return False
                if child.code == "faq" and "wiki.faq" not in names:
                    return False
    return True


def _waiting(result: DocumentTrace) -> bool:
    # 阶段在运行期间，SDK 可能尚未发送结束事件。结束后最多保留一分钟的同步提示。
    if result.document_status in {"processing", "finalizing"} or (
        result.document_status == "completed"
        and result.postprocess_status in {"pending", "running", "retry_wait"}
    ):
        return True
    times = [result.queued_at, result.ingest_finished_at, *(s.ended_at for s in result.stages)]
    last = max((datetime.fromisoformat(t) for t in times if t), default=None)
    age = elapsed(last, datetime.fromisoformat(result.server_time))
    return age is not None and age < 60_000


def _read_rows(data: dict, trace_id: str, result: DocumentTrace) -> str:
    rows = data["data"]
    if not isinstance(rows, list):
        raise ValueError("明细格式错误")
    partial = bool((data.get("meta") or {}).get("cursor")) or len(rows) > _MAX_ROWS
    run_ref = sha256(str(result.run_id).encode()).hexdigest()[:20]
    root = span_id(trace_id, "run")
    index = span_id(trace_id, "index")
    parents, expected = {}, {}
    missing = False
    for row in rows[:_MAX_ROWS]:
        try:
            if not isinstance(row, dict) or row.get("traceId") != trace_id:
                partial = True
                continue
            metadata = row.get("metadata") or {}
            if metadata.get("run_ref") not in (None, run_ref):
                partial = True
                continue
            uid = row.get("id")
            parent = row.get("parentObservationId")
            code = metadata.get("node")
            # 汇总节点只参与父子关系校验，不对管理端新增调用类型或重复计算用量。
            if code == "document.outcome" and uid != root:
                continue  # 历史结论或本轮后续状态变更
            if code == "document.index.group" and (uid != index or parent != root):
                partial = True
                continue
            internal = code in {"document.outcome", "document.index.group", "index.write"}
            node = None if internal else _observation(row)
            if (uid is not None and not isinstance(uid, str)) or (
                parent is not None and not isinstance(parent, str)
            ):
                partial = True
                continue
            if uid and uid in parents:
                partial = True
                continue
            if not uid or not row.get("endTime"):
                missing = True
            if uid:
                is_register = node and node.name == "document.register"
                if code == "document.outcome":
                    if parent:
                        missing = True
                elif is_register:
                    if parent and parent != root:
                        missing = True
                elif not parent:
                    missing = True
                parents[uid] = parent
                expected[uid] = _integer(metadata.get("child_count")) or 0
            if node:
                result.observations.append(node)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            partial = True
    if partial:
        return "partial"
    children = Counter(parents.values())
    for uid, parent in parents.items():
        if children[uid] < expected[uid] or (parent and parent not in parents):
            missing = True
        seen = {uid}
        while parent and parent in parents:
            if parent in seen:
                return "partial"
            seen.add(parent)
            parent = parents[parent]
    if not missing and _covered(result):
        return "available"
    return "syncing" if _waiting(result) else "partial"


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
        result.trace_status = _read_rows(data, trace_id, result)
    except Exception:
        result.observations = []
        result.trace_status = "unavailable"
        return
    # 与未接入当前跟踪的执行进程混用时，可能只有业务回执。复用本次已鉴权回查，
    # 不二次访问 Langfuse，不补造模型调用，不把 partial 变成 available。
    try:
        notify = service.on_missing_post_result
        if (
            not notify or result.document_status != "completed" or result.revision is None
            or result.postprocess_status not in {"failed", "partial_failed"}
            or _waiting(result) or (data.get("meta") or {}).get("cursor")
            or len(data["data"]) > _MAX_ROWS
        ):
            return
        ref = sha256(str(result.run_id).encode()).hexdigest()[:20]
        nodes = {
            (row.get("metadata") or {}).get("node") for row in data["data"]
            if row.get("traceId") == trace_id and (row.get("metadata") or {}).get("run_ref") == ref
        }
        if "document.register" in nodes and "document.outcome" not in nodes:
            notify(result.run_id, result.revision, trace_id)
    except Exception as exc:
        _failure("核对后处理结论", exc)
