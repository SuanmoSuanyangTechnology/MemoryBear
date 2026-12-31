"""一次源任务执行内的阶段边界。并发图片只写首次开始和整组结果。"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from threading import Lock

from ..utils.datetime_utils import utcnow_naive
from .state import Attempt, phase
from .telemetry import observe, source_link

logger = logging.getLogger(__name__)
_current: ContextVar[Recorder | None] = ContextVar("document_recorder", default=None)


class Recorder:
    def __init__(self, runtime, attempt: Attempt | None):
        self.runtime = runtime
        self.attempt = attempt
        self._lock = Lock()
        self._media_start: datetime | None = None
        self._media_end: datetime | None = None
        self._media_failed = False
        self._chunking = False

    def _phase(self, code: str, at: datetime, **kwargs) -> None:
        if not self.attempt:
            return
        try:
            with self.runtime.database.sync_session() as db, db.begin():
                phase(db, self.attempt, code, at, **kwargs)
        except Exception as exc:
            # 独立采集故障不会更改解析、提交流程。终态仍在批次原事务中写入。
            logger.warning("阶段时间未记录 stage=%s cause=%s", code, type(exc).__name__)

    def parsed(self) -> None:
        if not self._chunking:
            self._chunking = True
            self._phase("chunking", utcnow_naive())

    def start_media(self, blocking: bool) -> None:
        with self._lock:
            if self._media_start:
                return
            self._media_start = utcnow_naive()
        self._phase("multimodal", self._media_start, blocking=blocking)

    def end_media(self, failed: bool) -> None:
        with self._lock:
            self._media_end = utcnow_naive()
            self._media_failed |= failed

    def flush_media(self) -> None:
        if self._media_start and self._media_end:
            self._phase(
                "multimodal", self._media_start, end=self._media_end, error=self._media_failed
            )
            self._media_start = self._media_end = None


@contextmanager
def recording(runtime, attempt: Attempt | None):
    recorder = Recorder(runtime, attempt)
    token = _current.set(recorder)
    try:
        with observe(source_link(runtime, attempt), "document.process"):
            yield recorder
    finally:
        _current.reset(token)


@contextmanager
def media_call(*, blocking: bool = False):
    recorder = _current.get()
    if not recorder or not recorder.attempt:
        yield
        return
    recorder.start_media(blocking)
    failed = True
    try:
        yield
        failed = False
    finally:
        recorder.end_media(failed)
