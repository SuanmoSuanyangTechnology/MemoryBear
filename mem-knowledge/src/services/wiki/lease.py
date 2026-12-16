"""复用 Redis 可续租锁，协调 Map 批次、页面 Reduce 与知识库目录规划。"""

import logging
import threading
import uuid
from contextlib import contextmanager

from ...rag.wiki.config import WikiDeferred
from ...rag.wiki.diagnostics import diagnostic_json, exception_details

logger = logging.getLogger(__name__)
LEASE_TTL_SECONDS = 120
LEASE_RENEW_SECONDS = 30
LEASE_WAIT_SECONDS = 1


def page_lease_key(kb_id, page_id):
    return f"wiki:reduce:{kb_id}:{page_id}"


def page_lease(redis, kb_id, page_id):
    return _lease(redis, page_lease_key(kb_id, page_id), "WIKI_PAGE_BUSY", kb_id, page_id)


def taxonomy_lease(redis, kb_id, *, wait_seconds=LEASE_WAIT_SECONDS):
    return _lease(
        redis, f"wiki:taxonomy:{kb_id}", "WIKI_TAXONOMY_BUSY", kb_id, wait_seconds=wait_seconds,
    )


def map_lease_key(kb_id, document_id, requested_version):
    kb_id, document_id = uuid.UUID(str(kb_id)), uuid.UUID(str(document_id))
    return f"wiki:map:{kb_id}:{document_id}:{int(requested_version)}"


def map_lease(redis, kb_id, document_id, requested_version):
    key = map_lease_key(kb_id, document_id, requested_version)
    return _lease(
        redis, key, "WIKI_MAP_BUSY", str(kb_id),
        document_id=str(document_id), requested_version=requested_version,
    )


def _batch_key(kb_id, slot):
    return f"wiki:map_batch:{kb_id}:{slot}"


def batch_slot_available(redis, kb_id, max_workers):
    """仅供巡检跳过已满的库。实际并发仍由 map_batch_lease 原子控制。"""
    kb_id = str(uuid.UUID(str(kb_id)))
    # 同一轮只往返 Redis 一次。非事务管道允许不同槽位对应不同的集群分片。
    with redis.pipeline(transaction=False) as pipe:
        for slot in range(max_workers):
            pipe.exists(_batch_key(kb_id, slot))
        return not all(pipe.execute())


@contextmanager
def map_batch_lease(redis, kb_id, max_workers):
    """跨进程和 Pod 限制同库 Map 并发。满额时由已领取的批次接续。"""
    kb_id = str(uuid.UUID(str(kb_id)))
    for slot in range(max_workers):
        with _lease(
            redis, _batch_key(kb_id, slot), None, kb_id, wait_seconds=0
        ) as ensure_owned:
            if ensure_owned is not None:
                yield ensure_owned
                return
    yield None


@contextmanager
def _lease(
    redis, key, busy_code, kb_id, page_id=None, *, document_id=None, requested_version=None,
    wait_seconds=LEASE_WAIT_SECONDS,
):
    lock = redis.lock(
        key,
        timeout=LEASE_TTL_SECONDS,
        blocking_timeout=wait_seconds,
        thread_local=False,
    )
    try:
        acquired = lock.acquire()
    except Exception as exc:
        raise WikiDeferred("WIKI_REDIS_UNAVAILABLE") from exc
    if not acquired:
        if busy_code is None:
            yield None
            return
        raise WikiDeferred(busy_code, diagnostics={
            "knowledge_id": str(kb_id), "page_id": str(page_id) if page_id else None,
            "document_id": document_id, "requested_version": requested_version,
            "stage": "map_lock" if document_id else (
                "taxonomy_lock" if page_id is None else "reduce_lock"
            ),
            "error_message": "其他任务仍持有 Wiki 执行租约，当前任务稍后重试",
        })
    stop, lost = threading.Event(), threading.Event()
    renewal_failure = {}

    def renew():
        while not stop.wait(LEASE_RENEW_SECONDS):
            try:
                if not lock.extend(LEASE_TTL_SECONDS, replace_ttl=True):
                    renewal_failure.update(error_message="Redis 未确认 Wiki 租约续期成功")
                    lost.set()
                    return
            except Exception as exc:
                # 跨线程只传递诊断快照，保留续期失败的上游原因。
                detail = exception_details(exc)
                renewal_failure.update(error_message=detail["error_message"], renewal_error=detail)
                lost.set()
                return

    def ensure_owned():
        try:
            owned = lock.owned()
        except Exception as exc:
            raise WikiDeferred("WIKI_LEASE_UNKNOWN") from exc
        if lost.is_set() or not owned:
            raise WikiDeferred("WIKI_LEASE_LOST", diagnostics={
                **renewal_failure, "stage": "lease_renew" if lost.is_set() else "lease_check",
                "knowledge_id": str(kb_id), "page_id": str(page_id),
                "document_id": document_id, "requested_version": requested_version,
            })

    worker = threading.Thread(target=renew, name="wiki-lease", daemon=True)
    worker.start()
    try:
        yield ensure_owned
    finally:
        stop.set()
        worker.join(timeout=5)
        try:
            lock.release()
        except Exception as exc:
            # 已提交的结果保持不变，释放失败只记录完整原因。
            logger.warning(
                "Wiki 租约释放失败 knowledge_id=%s page_id=%s document_id=%s 失败详情=%s",
                kb_id, page_id, document_id, diagnostic_json(exception_details(exc)),
            )
