"""Transport adapter for the backfill domain, using the host worker's Celery app."""

from celery import current_app
from task_bridge.field_backfill.publishing import EXECUTE, WORK_QUEUE, broker_depth, wake_dispatch
from task_bridge.mem_router import TaskPriority

from src.infrastructure.stagger import stagger_delay


class JobPublisher:
    def __init__(self, app=None):
        self.app = app if app is not None else current_app

    def backfill_depth(self):
        return broker_depth(self.app, WORK_QUEUE)

    def dispatch_backfill(self):
        wake_dispatch(self.app)

    def execute_backfill(self, run_id, user, token, *, dispatch_index, expires):
        # NOTE：后续需要考虑派发任务之后可以主动停止任务执行，让用户可以重新修改字段定义后再次派发任务  # noqa: E501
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
