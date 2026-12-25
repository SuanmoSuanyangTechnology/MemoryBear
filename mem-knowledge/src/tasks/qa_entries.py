"""复用 qa_import 消费者。主进程只扫描待办，子进程负责模型和索引调用。"""

import logging
import threading

from ..application.runtime import ProcessRuntime, get_worker_runtime
from ..repositories.qa_jobs import due
from .celery_app import QA_TASK, celery_app
from .dispatch import TaskDispatcher
from .observability import (
    BusinessOutcome,
    StructuredLogSink,
    observe_task,
    task_context_from_current_task,
)

logger = logging.getLogger(__name__)


@celery_app.task(name="mem_knowledge.tasks.qa_entries", ignore_result=True)
def run_qa_job(job_id):
    from ..services.qa.worker import execute

    runtime = get_worker_runtime()
    context = task_context_from_current_task(role="qa_import_worker")
    with observe_task(
        context,
        sinks=[StructuredLogSink()],
        heartbeat_seconds=runtime.settings.kb_task_heartbeat_seconds,
    ) as run:
        state = runtime.run_async(lambda: execute(runtime, job_id))
        run.finish(
            {
                "succeeded": BusinessOutcome.SUCCESS,
                "failed": BusinessOutcome.FAILURE,
                "partially_succeeded": BusinessOutcome.PARTIAL_FAILURE,
                "pending": BusinessOutcome.RETRY,
            }.get(state, BusinessOutcome.SKIPPED)
        )


def dispatch_ready(runtime):
    with runtime.database.sync_session() as db:
        jobs = due(db)
        db.commit()
    if not jobs:
        return
    dispatcher = TaskDispatcher(runtime=runtime)
    for job_id in jobs:
        try:
            dispatcher.send_sync(QA_TASK, args=[str(job_id)], queue="qa_import")
        except Exception:
            logger.exception("问答任务投递失败，等待再次投递 job_id=%s", job_id)


class QASweeper:
    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = None

    def start(self, settings):
        if settings.kb_process_role != "qa_import_worker" or (
            self.thread and self.thread.is_alive()
        ):
            return
        self.stop_event.clear()
        self.thread = threading.Thread(
            target=self._run, args=(settings,), daemon=True, name="qa-recovery"
        )
        self.thread.start()

    def _run(self, settings):
        runtime = ProcessRuntime(settings)
        try:
            while not self.stop_event.is_set():
                try:
                    dispatch_ready(runtime)
                except Exception:
                    logger.exception("问答任务扫描失败，下轮重试")
                self.stop_event.wait(2)
        finally:
            runtime.close_sync()

    def stop(self, *, wait=False):
        self.stop_event.set()
        if wait and self.thread:
            self.thread.join(timeout=2)
