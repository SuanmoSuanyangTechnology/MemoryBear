"""在独立短事务内为本次执行续租，最长不超过该任务的执行预算。"""

import logging
import threading
import time
from contextlib import contextmanager

from ...repositories.wiki.claims import RENEW_SECONDS
from .runtime import transaction

logger = logging.getLogger(__name__)


@contextmanager
def heartbeat(runtime, renew, identity, max_seconds):
    if not identity:
        raise ValueError("Wiki 续租身份不能为空")
    target = identity[0] if isinstance(identity, list) else identity
    expected = len(identity) if isinstance(identity, list) else 1
    labels = " ".join(
        f"{key}={target[key]}" for key in ("kb_id", "batch_id", "page_id", "attempt_id")
        if key in target
    )
    stop = threading.Event()
    until = time.monotonic() + max_seconds

    def run():
        while not stop.wait(RENEW_SECONDS):
            if time.monotonic() >= until:
                return
            try:
                # 结算或取消可能短暂持锁，本轮跳过的行下一轮仍需复查。
                affected = transaction(runtime, renew, identity)
                level = logging.INFO if affected != expected else logging.DEBUG
                logger.log(level, "Wiki 续租 %s affected=%s total=%d", labels, affected, expected)
            except Exception:
                # 短暂 DB 错误允许在有效期内重试。最终写入仍在锁内检查身份和期限。
                logger.exception("Wiki 执行续租失败 %s", labels)

    worker = threading.Thread(target=run, name="wiki-db-lease", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=2)
        if worker.is_alive():
            logger.warning("Wiki 续租线程仍在完成数据库调用 %s", labels)
