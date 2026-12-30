"""在 Wiki Worker 主进程中找回到期工作，独立于执行池。巡检不运行模型。"""

import logging
import threading
import time

from ...application.runtime import ProcessRuntime
from ...rag.wiki.config import WikiSuperseded
from ...repositories.wiki import claims, deliveries
from .delivery import send_page
from .runtime import transaction
from .wakeup import wake_batch

logger = logging.getLogger(__name__)
SCAN_SECONDS = 30
SCAN_LIMIT = 100


def sweep_map(runtime, after=None, *, stop=None):
    settings = runtime.settings
    if not settings.wiki_scan_kbs:
        return None
    expired, ready = transaction(runtime, claims.due_work, settings, after, SCAN_LIMIT)
    cursor = ready[-1] if len(ready) == SCAN_LIMIT else None
    if settings.kb_wiki_recovery_mode == "observe":
        logger.info("Wiki Map 只读巡检 expired=%d pending_kbs=%d", len(expired), len(ready))
        return cursor
    # 每个超期轮次独立提交；后面的异常不能回滚已恢复的文档。
    wake = {str(key) for key in ready}
    for doc in expired:
        if stop is not None and stop.is_set():
            break
        try:
            retry = transaction(runtime, claims.expire, doc, settings)
            if retry:
                wake.add(str(doc["kb_id"]))
            logger.info(
                "Wiki Map 复核过期任务 document_id=%s batch_id=%s retry=%s",
                doc["document_id"],
                doc["batch_id"],
                retry,
            )
        except WikiSuperseded:
            continue
        except Exception:
            logger.exception("Wiki Map 回收失败 document_id=%s", doc["document_id"])
    for kb_id in sorted(wake):
        if stop is not None and stop.is_set():
            break
        try:
            wake_batch(runtime, kb_id)
        except Exception:
            logger.exception("Wiki Map 巡检唤醒失败 kb_id=%s", kb_id)
    return cursor


def sweep_pages(runtime, *, stop=None):
    settings = runtime.settings
    if not settings.wiki_scan_kbs:
        return
    pending = transaction(runtime, deliveries.due_pages, settings, SCAN_LIMIT)
    if settings.kb_wiki_recovery_mode == "observe":
        logger.info("Wiki 页面只读巡检 pending=%d", len(pending))
        return
    for message, status in pending:
        if stop is not None and stop.is_set():
            break
        try:
            next_message = transaction(runtime, deliveries.recover, message, status, settings)
            if next_message:
                send_page(runtime, next_message)
                logger.info(
                    "Wiki 页面已重新调度 page_id=%s attempt_id=%s",
                    next_message["page_id"],
                    next_message["attempt_id"],
                )
        except WikiSuperseded:
            continue
        except Exception:
            logger.exception("Wiki 页面巡检失败 page_id=%s", message["page_id"])


def _watch(settings, stop):
    # 只在本线程创建和关闭资源，不共享子进程使用的 Session、Redis 连接。
    runtime = None
    after = None
    try:
        while not stop.is_set():
            started = time.monotonic()
            try:
                if runtime is None:
                    runtime = ProcessRuntime(settings)
                if settings.kb_process_role == "wiki_map_worker":
                    after = sweep_map(runtime, after, stop=stop)
                else:
                    sweep_pages(runtime, stop=stop)
            except Exception:
                logger.exception("Wiki 巡检失败，下轮重试 role=%s", settings.kb_process_role)
            stop.wait(max(1, SCAN_SECONDS - (time.monotonic() - started)))
    finally:
        if runtime is not None:
            runtime.close_sync()


class RecoveryLoop:
    def __init__(self):
        self._stop = threading.Event()
        self._thread = None

    def start(self, settings):
        if (
            not settings.wiki_scan_kbs
            or settings.kb_process_role not in {"wiki_map_worker", "wiki_reduce_worker"}
            or (self._thread and self._thread.is_alive())
        ):
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=_watch,
            name="wiki-recovery",
            args=(settings, self._stop),
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, wait=False):
        self._stop.set()
        # 首个停止信号只设置标记，最终退出时才等待独立 runtime 清理。
        if wait and self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
