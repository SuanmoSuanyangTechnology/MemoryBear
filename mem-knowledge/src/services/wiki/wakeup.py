"""按知识库合并已确认、尚未开始消费的 Map 唤醒。文档始终由 PG 领取。"""

import logging
import time
from uuid import uuid4

from ...rag.wiki.config import BATCH_TASK, MAP_QUEUE
from .lease import batch_slot_available

logger = logging.getLogger(__name__)

# 发送前先登记身份，避免消费者先启动，生产者才留下一个虚假的在途标记。
_CONFIRM = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('set', KEYS[1], 'sent:' .. ARGV[1], 'EX', ARGV[2])
end
"""
_RELEASE = """
local owner = redis.call('get', KEYS[1])
if owner == ARGV[1] or owner == 'sent:' .. ARGV[1] then
    return redis.call('del', KEYS[1])
end
"""


def _key(runtime, kb_id):
    return f"wiki:map_wake:{runtime.settings.db_name}:{kb_id}"


def consume_wakeup(runtime, kb_id, task_id):
    if not task_id:
        return
    try:
        runtime.redis.sync_client().eval(_RELEASE, 1, _key(runtime, kb_id), str(task_id))
    except Exception:
        # 标记仅用于合并，过期扫描仍会发现遗漏的工作。
        logger.warning("Wiki Map 清理唤醒标记失败 kb_id=%s", kb_id, exc_info=True)


def wake_batch(runtime, kb_id, task_id=None) -> bool:
    """只有本次或先前同库唤醒已经发出才返回 True。满额时保留数据库待办。"""
    from .execution import dispatcher

    token = str(task_id or uuid4())

    def publish():
        dispatcher(runtime).send_sync(
            BATCH_TASK, kwargs={"kb_id": str(kb_id)}, queue=MAP_QUEUE, task_id=token,
        )

    try:
        client = runtime.redis.sync_client()
        available = batch_slot_available(
            client, kb_id, runtime.settings.kb_wiki_batch_max_workers_per_kb
        )
    except Exception:
        logger.warning("Wiki Map 无法确认名额，交给消费者复核 kb_id=%s", kb_id, exc_info=True)
        publish()
        return True
    if not available:
        # 所有模式都避免满额空唤醒。在途批次释放名额后先复查待办。
        return False
    if not runtime.settings.wiki_recovery_enabled(kb_id):
        # 旧消费者不会清除令牌，排空前不合并。
        publish()
        return True

    key = _key(runtime, kb_id)
    reserved_client = None
    try:
        for _ in range(5):
            if client.set(key, token, nx=True, ex=15):
                reserved_client = client
                break
            owner = client.get(key)
            if isinstance(owner, bytes):
                owner = owner.decode("ascii")
            if owner and owner.startswith("sent:"):
                return True
            # 其他生产者正在发消息。未获确认不能把本次文档标为已派发。
            time.sleep(0.02)
        if reserved_client is None:
            # 仍无确认时保留未派发状态，避免所有竞争者一起发送。主动巡检负责补发。
            return False
    except Exception:
        logger.warning("Wiki Map 无法合并唤醒，直接投递 kb_id=%s", kb_id, exc_info=True)
    try:
        publish()
    except Exception:
        if reserved_client is not None:
            consume_wakeup(runtime, kb_id, token)
        raise
    if reserved_client is not None:
        try:
            reserved_client.eval(_CONFIRM, 1, key, token, 120)
        except Exception:
            logger.warning("Wiki Map 消息已发出，更新唤醒标记失败 kb_id=%s", kb_id, exc_info=True)
            consume_wakeup(runtime, kb_id, token)
    return True
