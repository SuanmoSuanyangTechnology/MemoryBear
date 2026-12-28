"""Publish compatible knowledge task messages without registering task bodies."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any

from kombu.exceptions import OperationalError
from observability_core.trace import get_trace_id

from ..application.bootstrap import get_settings
from ..errors import KnowledgeError
from ..processing.telemetry import Parent, finish
from .celery_app import PUBLISHABLE_KNOWLEDGE_TASK_ROUTES, celery_app
from .observability import current_parent_task_id

if TYPE_CHECKING:
    from ..repositories.document import DocumentBatchScope

logger = logging.getLogger(__name__)


class TaskNotPublishedError(KnowledgeError):
    """The producer failed before send_task was called."""

    def __init__(self) -> None:
        super().__init__(code="KB_TASK_DISPATCH_FAILED", http_status_override=503)


class BatchRechunkQAError(TaskNotPublishedError):
    """The selected document changed to QA before batch registration."""


class TaskDispatcher:
    """Validate and publish messages for the existing knowledge workers."""

    def __init__(
        self, application: Any = celery_app, *, runtime: Any = None,
        classify_preparation_errors: bool = False,
        rechunk_scope: DocumentBatchScope | None = None,
    ):
        self._application = application
        self._runtime = runtime
        self._classify_preparation_errors = classify_preparation_errors
        self._rechunk_scope = rechunk_scope

    async def send(
        self,
        name: str,
        *,
        args: Sequence[Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        queue: str | None = None,
        task_id: str | None = None,
        headers: Mapping[str, Any] | None = None,
        connect_before_publish: bool = False,
        reserved_batch: bool = False,
        operation: str | None = None,
        countdown: int | None = None,
        soft_time_limit: int | None = None,
    ) -> str:
        return await asyncio.to_thread(
            self.send_sync,
            name,
            args=args,
            kwargs=kwargs,
            queue=queue,
            task_id=task_id,
            headers=dict(headers) if headers is not None else None,
            connect_before_publish=connect_before_publish,
            reserved_batch=reserved_batch,
            operation=operation,
            countdown=countdown,
            soft_time_limit=soft_time_limit,
        )

    def send_sync(
        self,
        name: str,
        *,
        args: Sequence[Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        queue: str | None = None,
        task_id: str | None = None,
        headers: Mapping[str, Any] | None = None,
        connect_before_publish: bool = False,
        reserved_batch: bool = False,
        operation: str | None = None,
        countdown: int | None = None,
        soft_time_limit: int | None = None,
    ) -> str:
        """Validate and publish a task from a synchronous execution context."""

        expected_queue = PUBLISHABLE_KNOWLEDGE_TASK_ROUTES.get(name)
        if expected_queue is None:
            raise KnowledgeError.from_code(
                "KB_TASK_NAME_CONFIG_INVALID",
                f"Unknown knowledge task: {name}",
            )
        if queue is not None and queue != expected_queue:
            raise KnowledgeError.from_code(
                "KB_TASK_QUEUE_CONFIG_INVALID",
                f"Invalid queue for knowledge task: {name}",
            )
        registered = run = None
        root = parent = None
        if self._runtime is not None and name in {
            "app.core.rag.tasks.parse_document",
            "app.core.rag.tasks.import_qa_chunks",
        }:
            from ..services.chunk_batches import BatchInProgress, batch_identity, register_batch

            document_id = (kwargs or {}).get("document_id")
            if document_id is None and args and len(args) > 1:
                document_id = args[1]
            if document_id is not None:
                task_id = task_id or str(uuid.uuid4())
                try:
                    qa = name.endswith("import_qa_chunks")
                    append = qa and not (kwargs or {}).get("clear_parse_task")
                    mode = "append" if append else "replace"
                    doc_id = uuid.UUID(str(document_id))
                    batch = batch_identity("qa" if qa else "parse", task_id)
                    existing = append and (kwargs or {}).get("file_key") is None
                    if not existing:
                        root = self._runtime.document_telemetry.begin(
                            "document.register",
                            inputs={
                                "操作": operation,
                                "文件类型": args[2] if args and len(args) > 2 else "",
                            },
                        )
                        if root:
                            parent = Parent(root.trace_id, root.id)
                    run, source = register_batch(
                        self._runtime, doc_id, batch, mode, existing_document=existing,
                        reserved=reserved_batch, publishing=True,
                        trace=(parent.trace_id, parent.span_id) if parent else None,
                        rechunk_scope=self._rechunk_scope,
                    )
                    if source is not None:
                        file_key, file_name = source
                        args = [file_key, doc_id, file_name]
                    registered = (doc_id, batch, existing)
                    if root and run:
                        root.correlate(run.run_id, task_id)
                        root.record(inputs={"轮次": run.run_seq})
                        logger.info(
                            "文档追踪关联 run_id=%s task_id=%s trace_id=%s run_ref=%s",
                            run.run_id, task_id, root.trace_id, root.metadata["run_ref"],
                        )
                except BatchInProgress as exc:
                    finish(root, result="unknown" if exc.uncertain else "coalesced")
                    raise
                except KnowledgeError as exc:
                    if reserved_batch and exc.diagnostic == "reparse superseded":
                        finish(root, result="superseded")
                    else:
                        finish(root, failed=True, code=exc.code)
                    raise
                except Exception as exc:
                    finish(root, failed=True, code="KB_TASK_DISPATCH_FAILED", exc=exc)
                    if self._classify_preparation_errors:
                        raise TaskNotPublishedError() from exc
                    raise
        try:
            send_task_kwargs: dict[str, Any] = {
                "args": list(args or ()),
                "kwargs": dict(kwargs or {}),
                "queue": expected_queue,
                "headers": {
                    key: value
                    for key, value in {
                        **(headers or {}),
                        **({"traceparent": parent.header} if parent else {}),
                        "kb_published_at_ms": int(time.time() * 1000),
                        "kb_trace_id": get_trace_id() or None,
                        "kb_parent_task_id": current_parent_task_id(),
                        "kb_source_role": get_settings().kb_process_role,
                    }.items()
                    if value is not None
                },
            }
            if soft_time_limit is not None:
                send_task_kwargs["soft_time_limit"] = soft_time_limit
            if countdown is not None:
                send_task_kwargs["countdown"] = countdown
            if task_id:
                send_task_kwargs["task_id"] = task_id
            with ExitStack() as stack:
                if connect_before_publish:
                    try:
                        producer = stack.enter_context(self._application.producer_or_acquire())
                        producer.connection.ensure_connection(max_retries=0)
                    except (OperationalError, OSError) as exc:
                        raise TaskNotPublishedError() from exc
                    send_task_kwargs["producer"] = producer
                result = self._application.send_task(name, **send_task_kwargs)
                if not getattr(result, "id", None):
                    raise KnowledgeError.from_code("KB_TASK_DISPATCH_CONFIG_INVALID")
        except Exception as exc:
            unpublished = isinstance(exc, TaskNotPublishedError)
            finish(
                root, result="failure" if unpublished else "unknown", exc=exc,
                code="KB_TASK_DISPATCH_FAILED" if unpublished else "KB_TASK_DISPATCH_UNKNOWN",
            )
            if registered is not None:
                from ..services.chunk_batches import dispatch_failed

                doc_id, batch, existing = registered
                try:
                    unpublished = isinstance(exc, TaskNotPublishedError)
                    dispatch_failed(
                        self._runtime, doc_id, batch, unpublished=unpublished,
                        restore_ready=existing,
                        record_code=self._rechunk_scope is not None,
                    )
                except Exception:
                    logger.exception("派发故障登记失败 document_id=%s batch=%s", doc_id, batch)
            if isinstance(exc, KnowledgeError):
                raise
            if isinstance(exc, (TypeError, ValueError)):
                raise KnowledgeError.from_code("KB_TASK_DISPATCH_CONFIG_INVALID") from exc
            raise KnowledgeError.from_code(
                "KB_TASK_DISPATCH_FAILED",
                f"Failed to dispatch knowledge task: {name}",
                http_status_override=503 if isinstance(exc, OperationalError) else 500,
            ) from exc
        if run is not None:
            from ..processing.state import confirm_dispatch

            try:
                with self._runtime.database.sync_session() as db, db.begin():
                    confirm_dispatch(db, run.run_id)
            except Exception as exc:
                # Broker 已确认。不能因状态补写故障清除占用或再发一次消息。
                logger.warning("派发确认未写入 run_id=%s cause=%s", run.run_id, type(exc).__name__)
        finish(root, result="submitted")
        return str(result.id)

    async def revoke(self, task_id: str) -> bool:
        """Best-effort revoke compatible with the legacy delete path."""

        try:
            await asyncio.to_thread(self._application.control.revoke, task_id)
            return True
        except NotImplementedError:
            return False
        except Exception:
            logger.warning("Failed to revoke knowledge task: task_id=%s", task_id)
            return False


__all__ = ["TaskDispatcher", "TaskNotPublishedError"]
