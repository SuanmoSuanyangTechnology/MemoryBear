"""仅导出独立构造的业务摘要，不把请求对象、解析产物或异常交给 SDK。"""

from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

from error_core.codes import BizCode, coerce_code

from .. import __version__

MODEL_PATTERN = re.compile(
    r"(?i)(?!.*(?:://|(?:sk|pk)[-_]|bearer|secret|token|password|api_key))"
    r"(?!.*/(?:[^/]+/))[\w][\w./:-]{0,99}"
)


OUTCOMES = {
    "submitted": "已提交",
    "reused": "已复用已有内容",
    "planned": "主题规划完成",
    "unknown": "投递待确认",
    "success": "成功",
    "source_done": "来源处理完成",
    "saved": "保存完成",
    "generated": "生成完成",
    "published": "已发布",
    "failure": "失败",
    "partial_failure": "部分失败",
    "retry": "等待重试",
    "skipped": "已跳过",
    "coalesced": "复用已有任务",
    "aborted": "已取消",
    "superseded": "已被新轮次替换",
    "revoked": "已撤销",
}
_OPERATIONS = {"upload": "上传", "reparse": "重新解析", "switch": "切换向量模型"}
_FORMATS = frozenset(
    "pdf doc docx ppt pptx md markdown txt html htm csv xls xlsx json jsonl ldjson "
    "jpeg jpg png gif webp mp3 wav mp4 mov".split()
)
# 值为整数或布尔值。字符串必须来自固定词表，禁止任意业务文本混入。
_NUMERIC = frozenset(
    "轮次 尝试次数 批量条数 预计字节数 实际字节数 是否为空 估算页数 页数上限 超出上限 "
    "启用向量索引 启用多模态 需要索引 启用父子分块 目标长度 重叠长度 分块数 父分块数 子分块数 "
    "待写入数 已保存数 生成问答数 有效行数 无效行数 参与来源数 来源版本 主题数 生成页数 "
    "参与分块数 批量规划 确认数 失败数 重试数 跳过数 文本条数 向量数 向量维度 消息数 "
    "输入字符数 输出字符数 "
    "音轨数 音频数 使用备用模型 图片数 流式 输入Token 输出Token 返回长度 上游状态码 "
    "可重试 问题数上限 上游尝试次数 "
    "已截断 共享调用".split()
)
_CODES = re.compile(r"(?:KB|WIKI|MODEL)_[A-Z0-9_]{1,68}")
_ID = re.compile(r"(?:[a-f0-9]{16,32}|[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12})", re.I)
_VERSION = re.compile(
    r"(?:[a-f0-9]{7,40}|v?\d+\.\d+\.\d+(?:[-+.][\w.-]{1,24})?|dev-\d{10,12}-[a-f0-9]{6,12})"
)
_WORKER = re.compile(r"(?:mem-knowledge|worker-knowledgebase-[a-z-]+)-[a-z0-9]{6,12}-[a-z0-9]{5}")
_REASONS = {
    "stop": "正常结束",
    "length": "达到长度上限",
    "content_filter": "内容过滤",
    "tool_calls": "工具调用",
    "end_turn": "正常结束",
    "max_tokens": "达到长度上限",
}
_SENSITIVE = re.compile(
    r"(?i)https?[:：]|www\.|data:|://|@|[\\/]|[?&]\w+=|(?:sk|pk)[-_]|bearer|password|"
    r"authorization|(?:api|access)[_ -]?key|secret|cookie|token|密钥|密码|口令|签名|"
    r"身份证|手机号|住址|邮箱|\d{4,}|[a-z0-9_=-]{22,}"
)


def process_identity() -> dict:
    host = socket.gethostname()
    version = next(
        (
            v
            for k in (
                "GIT_COMMIT",
                "BUILD_VERSION",
                "LANGFUSE_RELEASE",
                "APP_VERSION",
                "RELEASE_VERSION",
            )
            if (v := os.getenv(k, "")) and _VERSION.fullmatch(v)
        ),
        None,
    )
    return {
        "worker": host if _WORKER.fullmatch(host) else sha256(host.encode()).hexdigest()[:12],
        "pid": os.getpid(),
        "service_version": __version__,
        **({"build": version} if version else {}),
    }


def identifier(value: Any) -> str | None:
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def span_id(trace_id: str, kind: str) -> str:
    """由本轮随机 Trace ID 确定汇总节点，历史登记节点仍沿用原 ID。"""
    digest = sha256(f"knowledge:{kind}:{trace_id}".encode()).hexdigest()
    return digest[:16] if int(digest[:16], 16) else "0000000000000001"


def file_type(name: str) -> str:
    suffix = name.rpartition(".")[-1].lower() if isinstance(name, str) else ""
    return suffix.upper() if suffix in _FORMATS else "其他"


def mode_for(settings, kb_id=None) -> str:
    mode = settings.kb_langfuse_io_mode
    if mode == "preview":
        # 只允许明确指定的开发或测试库，跨文档后处理不传库标识。
        if (
            kb_id
            and str(kb_id) == settings.kb_langfuse_preview_kb_id
            and settings.kb_langfuse_environment in {"dev", "development", "test", "local"}
        ):
            return "preview"
        return "summary"
    return "summary" if mode == "summary" else "off"


_FAILURES = {
    "KB_RETRIEVAL_MODEL_NOT_FOUND": "模型不存在或不可访问",
    "KB_RETRIEVAL_MODEL_INACTIVE": "模型未启用",
    "KB_DOC_PAGE_LIMIT_EXCEEDED": "文档页数超限",
    "KB_INDEX_WRITE_FAILED": "索引写入失败",
    "KB_MODEL_UNAVAILABLE": "模型服务不可用",
    "KB_WIKI_MODEL_TIMEOUT": "模型调用超时",
    "WIKI_MODEL_TIMEOUT": "模型调用超时",
    "KB_TASK_DISPATCH_FAILED": "任务派发失败",
    "KB_MODEL_RESULT_INVALID": "模型返回格式异常",
}


def _causes(exc: BaseException | None):
    """诊断只读取固定字段，限制跨 Wiki、模型适配层的异常链深度。"""
    for _ in range(6):
        if not exc:
            break
        yield exc
        exc = exc.__cause__ or exc.__context__


def _remote_code(exc: BaseException) -> int | None:
    value = getattr(exc, "remote_code", getattr(exc, "code", None))
    if isinstance(value, str) and len(value) > 80:
        return None
    code = coerce_code(value)
    return code if code is not None and 0 < code <= 999999 else None


def failure_category(error: BaseException | None, fallback: str | None = None) -> str:
    """只识别固定类别，不上报错误正文、请求、响应或地址。"""
    category = _FAILURES.get(fallback)
    for exc in _causes(error):
        name = type(exc).__name__
        if isinstance(exc, socket.gaierror):
            return "域名解析失败"
        if name == "ModelConfigNotFoundError":
            return "模型不存在或不可访问"
        if name in {"ModelConfigInactiveError", "ModelConfigDeprecatedError"}:
            return "模型未启用或已下线"
        if name in {"ModelInvokeFailedError", "RemoteInvokeFailedError"}:
            # 跨进程后通常只剩供应商的诊断字符串。没有 DNS 证据时保留连接失败分类。
            detail = getattr(exc, "message", None)
            if isinstance(detail, str):
                text = detail[:2048].lower()
                if any(key in text for key in (
                    "name or service not known", "temporary failure in name resolution",
                    "nodename nor servname provided", "getaddrinfo failed",
                )):
                    return "域名解析失败"
                if any(key in text for key in (
                    "connection error", "connecterror", "connection refused", "connection reset",
                )):
                    category = "上游连接失败"
        if isinstance(exc, TimeoutError) or type(exc).__name__ in {
            "RemoteInvokeIdleTimeoutError",
            "ModelInvokeTimeoutError",
            "ConnectTimeout",
            "ReadTimeout",
            "WriteTimeout",
        }:
            return "超时"
        if isinstance(exc, ConnectionError):
            return "连接失败"
        status = getattr(exc, "http_status", None) or getattr(exc, "status_code", None)
        code = _remote_code(exc)
        if code == BizCode.MODEL_NOT_FOUND:
            return "模型不存在"
        if status == 402 or code in {BizCode.QUOTA_EXCEEDED, BizCode.API_KEY_QUOTA_EXCEEDED}:
            return "额度不足"
        if status == 429 or code in {
            BizCode.RATE_LIMITED, BizCode.API_KEY_RATE_LIMIT_EXCEEDED, BizCode.RATE_LIMIT_EXCEEDED,
        }:
            return "限流"
        if status in {401, 403} or code == BizCode.FORBIDDEN:
            return "鉴权失败"
        if status in {408, 504}:
            return "超时"
        if status in {502, 503} or code == BizCode.SERVICE_UNAVAILABLE:
            category = category or "服务不可用"
        if code == BizCode.UPSTREAM_UNKNOWN:
            category = category or "上游调用异常"
        key = getattr(exc, "code", None)
        if isinstance(key, str) and key in _FAILURES:
            category = category or _FAILURES[key]
    return category or "执行异常"


def _diagnostics(exc: BaseException | None, code: str | None) -> dict:
    values = {"错误分类": failure_category(exc, code)}
    for cause in _causes(exc):
        status = getattr(cause, "http_status", None) or getattr(cause, "status_code", None)
        if type(status) is int and 400 <= status <= 599:
            values.setdefault("上游状态码", status)
        retry = getattr(cause, "retryable", None)
        if isinstance(retry, bool):
            values.setdefault("可重试", retry)
        if type(cause).__name__ in {"ModelInvokeFailedError", "RemoteInvokeFailedError"}:
            remote = _remote_code(cause)
            if remote is not None:
                values.setdefault("上游错误码", remote)
            attempts = getattr(cause, "attempts", None)
            if type(attempts) is int and 0 < attempts < 10000:
                values.setdefault("上游尝试次数", attempts)
        ref = identifier(getattr(cause, "trace_id", None)) or identifier(
            getattr(cause, "request_id", None)
        )
        if ref:
            values.setdefault("上游请求标识", ref)
    return values


@dataclass
class Summary:
    """数值和固定枚举是默认边界，预览必须显式指定单个已授权的测试库。"""

    mode: str
    inputs: dict = field(default_factory=dict)
    outputs: dict = field(default_factory=dict)
    result: str = "success"
    code: str | None = None

    def annotate(self, *, result=None, code=None, inputs=None, outputs=None, exc=None):
        if result in OUTCOMES:
            self.result = result
        if isinstance(code, str) and _CODES.fullmatch(code):
            self.code = code
        if self.mode == "off":
            return
        if exc is not None:
            self.outputs.update(_diagnostics(exc, self.code))
        elif self.code in _FAILURES and result in ("partial_failure", "failure", "retry"):
            self.outputs.setdefault("错误分类", _FAILURES[self.code])
        for data, values in ((self.inputs, inputs), (self.outputs, outputs)):
            for key, v in (values or {}).items():
                if key in _NUMERIC and type(v) in (bool, int) and 0 <= v < 2**53:
                    data[key] = v
                elif key == "文件类型" and isinstance(v, str):
                    data[key] = file_type(v)
                elif key == "操作" and v in _OPERATIONS:
                    data[key] = _OPERATIONS[v]
                elif key == "模型" and isinstance(v, str):
                    # 仅接受通过上报与回查共同校验的模型标识。
                    if MODEL_PATTERN.fullmatch(v):
                        data[key] = v
                elif key == "结束原因" and isinstance(v, str) and v in _REASONS:
                    data[key] = _REASONS[v]
                elif key == "预览" and self.mode == "preview" and isinstance(v, str):
                    sample = v[:256]
                    if len(sample) > 8 and not _SENSITIVE.search(sample):
                        prefix = " ".join(sample.split())[: min(120, len(sample) // 2)]
                        if prefix:
                            data[key] = prefix + "…"
                            data["已截断"] = True

    def fields(self) -> dict:
        fields = {}
        if self.result in ("failure", "partial_failure"):
            fields["level"] = "ERROR"
        elif self.result in ("unknown", "retry"):
            fields["level"] = "WARNING"
        if self.code:
            fields["status_message"] = self.code
        if self.mode != "off":
            fields["input"] = self.inputs
            fields["output"] = {"结果": OUTCOMES[self.result], **self.outputs}
            if self.code:
                fields["output"]["错误码"] = self.code
        return fields
