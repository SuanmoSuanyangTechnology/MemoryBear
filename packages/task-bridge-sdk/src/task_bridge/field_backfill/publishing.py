"""Both producers use the same memory-jobs queues and keyword-only wire payload."""
# 共享的“投递/唤醒”约定，用于在不同组件之间协调任务调度。

from task_bridge.mem_router import QueueName, TaskName, TaskPriority

DISPATCH = TaskName.FIELD_BACKFILL_DISPATCH.value
EXECUTE = TaskName.FIELD_BACKFILL_EXECUTE.value
SWEEP_QUEUE = QueueName.MEMORY_SWEEP.value
WORK_QUEUE = QueueName.MEMORY_JOBS.value
SWEEP_LIMIT = 20


def broker_depth(app, queue):
    with app.connection_for_write(connect_timeout=2) as connection:
        # Redis 空队列可能没有对应的键，Kombu 会合计所有优先级分桶。
        with connection.channel() as channel:
            passive = connection.transport.driver_type != "redis"
            return channel.queue_declare(queue=queue, passive=passive).message_count


def wake_dispatch(app):
    if broker_depth(app, SWEEP_QUEUE) < SWEEP_LIMIT:
        app.send_task(
            DISPATCH,
            queue=SWEEP_QUEUE,
            priority=int(TaskPriority.BACKGROUND),
            expires=30,
            ignore_result=True,
            retry=False,
        )
