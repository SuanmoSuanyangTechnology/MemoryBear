"""批量分块 Kafka 消费与持久化索引补偿。"""

from __future__ import annotations

import logging
import signal
import time
import uuid

from sqlalchemy import select

from ..application.config import KnowledgeSettings
from ..application.runtime import get_worker_runtime
from ..errors import KnowledgeError
from ..models.owned import ChunkWrite
from ..services.chunk_storage import FINISHED, execute, recover_one

logger = logging.getLogger(__name__)


def publish(settings: KnowledgeSettings, op_id: uuid.UUID, doc_id: uuid.UUID) -> None:
    from confluent_kafka import Producer

    if not settings.kb_chunk_kafka_servers:
        raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE", http_status_override=503)
    timeout_s = min(settings.kb_chunk_write_timeout_s, 30)
    producer = Producer(
        {
            "bootstrap.servers": settings.kb_chunk_kafka_servers,
            "enable.idempotence": True,
            "message.timeout.ms": timeout_s * 1000,
        }
    )
    errors = []

    def delivered(error, _message) -> None:
        if error is not None:
            errors.append(error)

    # 指令已保存到 PG。只传操作 ID，重投与大正文都沿用同一个存储入口。
    producer.produce(
        settings.kb_chunk_kafka_topic,
        value=str(op_id).encode(),
        key=str(doc_id).encode(),
        on_delivery=delivered,
    )
    if producer.flush(timeout_s + 1) or errors:
        raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE", http_status_override=503)


def main() -> None:
    from confluent_kafka import Consumer

    runtime = get_worker_runtime()
    settings = runtime.settings
    if settings.kb_chunk_storage_mode == "legacy":
        raise RuntimeError("启动分块补偿前须启用 PG 双写")
    running = True

    def stop(*_args) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    consumer = None
    if settings.kb_chunk_batch_transport == "kafka":
        if not settings.kb_chunk_kafka_servers:
            raise RuntimeError("KB_CHUNK_KAFKA_SERVERS 未配置")
        consumer = Consumer(
            {
                "bootstrap.servers": settings.kb_chunk_kafka_servers,
                "group.id": settings.kb_chunk_kafka_group,
                "enable.auto.commit": False,
                "auto.offset.reset": "earliest",
                "max.poll.interval.ms": 1_800_000,
            }
        )
        consumer.subscribe([settings.kb_chunk_kafka_topic])
    try:
        while running:
            recovered = recover_one(runtime)
            if consumer is None:
                if not recovered:
                    time.sleep(1)
                continue
            message = consumer.poll(1)
            if message is None or message.error():
                continue
            try:
                op_id = uuid.UUID(message.value().decode())
            except (ValueError, AttributeError):
                logger.warning(
                    "无效分块消息 partition=%s offset=%s", message.partition(), message.offset()
                )
                consumer.commit(message=message, asynchronous=False)
                continue
            while running:
                try:
                    execute(runtime, op_id)
                except Exception:
                    with runtime.database.sync_session() as db:
                        status = db.scalar(select(ChunkWrite.status).where(ChunkWrite.id == op_id))
                    if status is not None and status not in FINISHED and status != "indexing":
                        logger.exception("分块消息消费失败 operation_id=%s", op_id)
                        time.sleep(2)
                        continue
                    if status == "indexing":
                        logger.exception("分块索引待补偿 operation_id=%s", op_id)
                consumer.commit(message=message, asynchronous=False)
                break
    finally:
        if consumer is not None:
            consumer.close()
        runtime.close_sync()


if __name__ == "__main__":
    main()
