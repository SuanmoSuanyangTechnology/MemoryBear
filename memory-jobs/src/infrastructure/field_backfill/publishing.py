"""Transport adapter for the backfill domain, using the host worker's Celery app."""

# memory-jobs 负责单用户执行投递与后续派发；
# Enterprise 只在配置提交后唤醒 sweep，Beat 启用时补偿漏投。

# 消息投递：沿用 Celery 队列与错峰策略，检查队列余量并发送派发或单用户执行消息。

from celery import Celery, current_app
from task_bridge.mem_router import QueueName, TaskName, TaskPriority

from src.infrastructure.stagger import stagger_delay

DISPATCH = TaskName.FIELD_BACKFILL_DISPATCH.value
EXECUTE = TaskName.FIELD_BACKFILL_EXECUTE.value
SWEEP_QUEUE = QueueName.MEMORY_SWEEP.value
WORK_QUEUE = QueueName.MEMORY_JOBS.value


PROBE_TIMEOUT_SECONDS = 2


def broker_depth(app: Celery, queue: str) -> int:
    # These options only apply to the probe, not to the worker's broker connection.
    with app.connection_for_write(
        connect_timeout=PROBE_TIMEOUT_SECONDS,
        transport_options={
            "socket_connect_timeout": PROBE_TIMEOUT_SECONDS,
            "socket_timeout": PROBE_TIMEOUT_SECONDS,
            "retry_on_timeout": False,
            "max_retries": 0,
        },
    ) as connection:
        connection.ensure_connection(max_retries=0, timeout=PROBE_TIMEOUT_SECONDS)
        # Redis 空队列可能没有对应的键，Kombu 会合计所有优先级分桶。
        with connection.channel() as channel:
            passive = connection.transport.driver_type != "redis"
            return channel.queue_declare(queue=queue, passive=passive).message_count


class JobPublisher:
    def __init__(self, app: Celery | None = None) -> None:
        self.app = app if app is not None else current_app

    def backfill_depth(self) -> int:
        return broker_depth(self.app, WORK_QUEUE)

    def dispatch_backfill(self) -> None:
        if broker_depth(self.app, SWEEP_QUEUE) < 20:
            self.app.send_task(
                DISPATCH, queue=SWEEP_QUEUE, priority=int(TaskPriority.BACKGROUND),
                expires=30, ignore_result=True, retry=False,
            )

    def execute_backfill(
        self, run_id: str, user: str, token: str, *, dispatch_index: int, expires: int
    ) -> None:
        self.app.send_task(
            EXECUTE,
            kwargs={"run_id": run_id, "end_user_id": user, "inflight_token": token},
            countdown=stagger_delay(dispatch_index),
            queue=WORK_QUEUE,
            priority=int(TaskPriority.BACKGROUND),
            expires=expires,
            ignore_result=True,
            retry=False,
        )
