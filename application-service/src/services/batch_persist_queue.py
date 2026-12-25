"""Asynchronous batch persist queue.

Single asyncio.Queue consumer that collects ``PersistTask`` entries after
streaming completes and flushes them to the database in batches.
Message-persistence tasks within a batch are merged into a single multi-row
INSERT plus atomic conversation counter UPDATEs.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid as uuid_module
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, ClassVar

from sqlalchemy import (
    select as sa_select,
    insert as sa_insert,
    update as sa_update,
    case as sa_case,
    func as sa_func,
    text as sa_text,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError

from ..config import current_settings
from ..db import get_async_db_context
from ..utils.datetime_utils import utcnow_naive
from ..utils.text_sanitize import sanitize_text

logger = logging.getLogger(__name__)


def _get_async_pool_status_safe() -> dict | None:
    try:
        from ..db import get_async_pool_status
        return get_async_pool_status()
    except Exception:
        return None


def _fmt_pool(status: dict | None) -> str:
    if not status:
        return "N/A"
    return (
        f"checkout={status.get('checked_out')}/{status.get('pool_size')}"
        f" overflow={status.get('overflow')}"
        f" usage={status.get('usage_percent')}%"
    )


# ---------------------------------------------------------------------------
# PersistTask
# ---------------------------------------------------------------------------

@dataclass
class PersistTask:
    """Immutable description of a single persistence operation."""

    task_type: str
    """One of: save_messages, save_agent_execution, save_node_executions,
    link_agent_execution_message, after_turn, save_failed_message."""

    args: dict[str, Any]
    """Keyword arguments for the handler that executes this task."""

    created_at: float = field(default_factory=time.time)


# ---------------------------------------------------------------------------
# BatchPersistQueue (singleton)
# ---------------------------------------------------------------------------

class BatchPersistQueue:
    """Singleton async batch writer for persistence.

    Usage::

        # Startup (in FastAPI lifespan)
        await BatchPersistQueue.start()

        # Enqueue (in controller event_generator after streaming)
        await BatchPersistQueue.enqueue(PersistTask(
            task_type="save_messages",
            args={"ctx": ctx, "result": result, ...},
        ))

        # Shutdown (in FastAPI lifespan)
        await BatchPersistQueue.stop()
    """

    _instance: ClassVar[BatchPersistQueue | None] = None

    def __init__(self) -> None:
        self._queue: asyncio.Queue[PersistTask | None] = asyncio.Queue(
            maxsize=current_settings().batch_persist_queue_size
        )
        self._consumer_task: asyncio.Task[Any] | None = None
        self._running = False

    # -- singleton access -------------------------------------------------------

    @classmethod
    def _get(cls) -> BatchPersistQueue:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    # -- public API -------------------------------------------------------------

    @classmethod
    async def start(cls) -> None:
        inst = cls._get()
        if inst._running:
            return
        inst._running = True
        inst._consumer_task = asyncio.create_task(inst._consumer())
        logger.info("BatchPersistQueue consumer started")

    @classmethod
    async def enqueue(cls, task: PersistTask) -> None:
        """Non-blocking enqueue with degradation to sync write on full queue."""
        inst = cls._get()
        if not inst._running:
            logger.warning("BatchPersistQueue not running, falling back to sync write")
            await inst._sync_write(task)
            return
        try:
            inst._queue.put_nowait(task)
        except asyncio.QueueFull:
            timeout_ms = current_settings().batch_persist_put_timeout_ms
            try:
                await asyncio.wait_for(inst._queue.put(task), timeout=timeout_ms / 1000)
            except asyncio.TimeoutError:
                logger.warning(
                    "BatchPersistQueue full after %sms, degrading to sync write",
                    timeout_ms,
                )
                await inst._sync_write(task)

    @classmethod
    async def flush(cls) -> None:
        """Drain remaining tasks from the queue (used during shutdown)."""
        inst = cls._get()
        tasks: list[PersistTask] = []
        while not inst._queue.empty():
            try:
                tasks.append(inst._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        if tasks:
            logger.info("Flushing %d remaining persist tasks", len(tasks))
            await inst._batch_write(tasks)

    @classmethod
    async def stop(cls) -> None:
        """Graceful shutdown: drain queue, stop consumer."""
        inst = cls._get()
        if not inst._running:
            return
        inst._running = False
        await inst._queue.put(None)  # sentinel
        if inst._consumer_task:
            try:
                await asyncio.wait_for(inst._consumer_task, timeout=30)
            except asyncio.TimeoutError:
                logger.error("BatchPersistQueue consumer did not stop within 30s")
                inst._consumer_task.cancel()
        logger.info("BatchPersistQueue consumer stopped")

    # -- consumer ---------------------------------------------------------------

    async def _consumer(self) -> None:
        """Background coroutine that collects tasks in batches and writes to DB."""
        max_batch = current_settings().batch_persist_max_batch
        max_wait = current_settings().batch_persist_max_wait_ms / 1000

        while self._running:
            batch: list[PersistTask] = []
            try:
                # Wait for first task
                first = await asyncio.wait_for(self._queue.get(), timeout=max_wait)
            except asyncio.TimeoutError:
                continue

            if first is None:  # sentinel
                break

            batch.append(first)

            # Collect remaining tasks up to max_batch
            deadline = time.time() + max_wait
            while len(batch) < max_batch and time.time() < deadline:
                try:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        break
                    task = await asyncio.wait_for(self._queue.get(), timeout=min(remaining, 0.05))
                    if task is None:  # sentinel
                        self._running = False
                        break
                    batch.append(task)
                except asyncio.TimeoutError:
                    break

            if batch:
                await self._batch_write(batch)

        # Final drain
        await self._drain_remaining()

    async def _drain_remaining(self) -> None:
        tasks: list[PersistTask] = []
        while not self._queue.empty():
            try:
                task = self._queue.get_nowait()
                if task is not None:
                    tasks.append(task)
            except asyncio.QueueEmpty:
                break
        if tasks:
            await self._batch_write(tasks)

    # -- batch write ------------------------------------------------------------

    async def _batch_write(self, batch: list[PersistTask]) -> None:
        """Write a batch of tasks, committing messages before anything else.

        Message-persistence tasks (save_messages / save_failed_message) are
        merged into one multi-row INSERT plus atomic conversation counter
        UPDATEs, which raise row locks on ``conversations``. That commit must
        happen before the other handlers run: it releases the row locks early
        (other writers wait on them, e.g. the memory dispatcher's cursor
        advance) and isolates the message batch from a handler that closes or
        fails its own session. Every other task then gets its own session and
        commit so one bad handler cannot affect the rest.
        """
        if not batch:
            return

        t0 = time.time()
        msg_tasks = [t for t in batch if t.task_type in ("save_messages", "save_failed_message")]
        other_tasks = [t for t in batch if t not in msg_tasks]

        pool_status_before = _get_async_pool_status_safe()

        try:
            if msg_tasks:
                async with get_async_db_context() as db:
                    await _bulk_persist_messages(db, msg_tasks)
                    await db.commit()

            for task in other_tasks:
                try:
                    async with get_async_db_context() as db:
                        await self._execute_task(db, task)
                        await db.commit()
                except Exception:
                    logger.exception(
                        "Failed to execute persist task %s (args keys: %s)",
                        task.task_type,
                        list(task.args.keys()),
                    )

            elapsed_ms = (time.time() - t0) * 1000
            pool_status_after = _get_async_pool_status_safe()
            logger.info(
                "[TIMING] batch_persist flush: batch=%d msg=%d other=%d elapsed=%.1fms "
                "pool_before=%s pool_after=%s queue_depth=%d",
                len(batch), len(msg_tasks), len(other_tasks), elapsed_ms,
                _fmt_pool(pool_status_before), _fmt_pool(pool_status_after),
                self._queue.qsize(),
            )
        except Exception:
            elapsed_ms = (time.time() - t0) * 1000
            logger.exception(
                "[TIMING] batch_persist FAILED: batch=%d msg=%d elapsed=%.1fms queue_depth=%d",
                len(batch), len(msg_tasks), elapsed_ms, self._queue.qsize(),
            )

    async def _sync_write(self, task: PersistTask) -> None:
        """Synchronous (immediate) write fallback for a single task."""
        try:
            async with get_async_db_context() as db:
                if task.task_type in ("save_messages", "save_failed_message"):
                    await _bulk_persist_messages(db, [task])
                else:
                    await self._execute_task(db, task)
                await db.commit()
        except Exception:
            logger.exception("Sync persist failed for task %s", task.task_type)

    # -- task handlers ----------------------------------------------------------

    async def _execute_task(self, db: Any, task: PersistTask) -> None:
        """Dispatch a single task to its handler."""
        handler = _TASK_HANDLERS.get(task.task_type)
        if handler is None:
            logger.warning("Unknown persist task type: %s", task.task_type)
            return
        await handler(db, **task.args)


# ---------------------------------------------------------------------------
# Bulk message persistence
# ---------------------------------------------------------------------------


def _row(
    msg_id: uuid_module.UUID,
    conversation_id: uuid_module.UUID,
    role: str,
    content: str,
    meta_data: dict[str, Any] | None = None,
    status: str = "completed",
    parent_message_id: uuid_module.UUID | None = None,
    *,
    created_at: datetime | None = None,
    is_current: bool = True,
) -> dict[str, Any]:
    return {
        "id": msg_id,
        "conversation_id": conversation_id,
        "role": role,
        "content": content,
        "meta_data": meta_data or {},
        "status": status,
        "parent_message_id": parent_message_id,
        "created_at": created_at if created_at is not None else utcnow_naive(),
        "is_current": is_current,
    }


async def _bulk_persist_messages(
    db: Any,
    msg_tasks: list[PersistTask],
) -> None:
    """Persist all messages from *msg_tasks* via a single multi-row INSERT
    followed by atomic ``message_count`` UPDATEs per conversation.

    Idempotent on ``messages.id``: the INSERT uses ``ON CONFLICT DO NOTHING``
    and rows are deduplicated within the batch, so re-enqueued/replayed tasks
    (same user_message_id/message_id) neither raise ``UniqueViolationError``
    nor roll back the whole batch. ``message_count`` is incremented only for
    rows actually inserted (via ``RETURNING id``).
    """
    from ..models.conversation_model import Message, Conversation
    from ..repositories.conversation_repository import select_first_log_user_message
    from .chat_context import StreamResult

    rows: list[dict[str, Any]] = []
    row_conv: dict[uuid_module.UUID, uuid_module.UUID] = {}

    def _add_row(row: dict[str, Any], conv_id: uuid_module.UUID) -> None:
        rows.append(row)
        mid = row["id"]
        if isinstance(mid, str):
            mid = uuid_module.UUID(mid)
        row_conv[mid] = conv_id

    for task in msg_tasks:
        args = task.args
        result: StreamResult | None = args.get("result")

        conv_id = args.get("conversation_id_override") or args.get("conversation_id")
        if conv_id is None:
            continue
        if isinstance(conv_id, str):
            conv_id = uuid_module.UUID(conv_id)

        # --- save_failed_message ---
        if task.task_type == "save_failed_message":
            user_msg_id = args.get("user_message_id", uuid_module.uuid4())
            msg_id = args.get("message_id", uuid_module.uuid4())
            user_content = args.get("user_message_content") or ""
            user_meta = {"files": args.get("files_meta", [])}
            if args.get("history_files"):
                user_meta["history_files"] = args["history_files"]
            error_meta = {"error": args.get("error_detail", "")}
            log_only = args.get("log_only", False)
            if log_only:
                user_meta["log_only"] = True
                error_meta.update(
                    log_only=True, error_code=args["error_code"], trace_id=args.get("trace_id")
                )
            _add_row(_row(
                user_msg_id, conv_id, "user", user_content, user_meta,
                created_at=args.get("started_at"), is_current=not log_only,
            ), conv_id)
            _add_row(_row(
                msg_id, conv_id, "assistant",
                args.get("error_message", "An error occurred during generation."), error_meta,
                status="failed", parent_message_id=user_msg_id if log_only else None,
                created_at=args.get("finished_at"), is_current=not log_only,
            ), conv_id)
            continue

        # --- save_messages ---
        user_msg_id = args.get("user_message_id_override") or (
            result.user_message_id if result else uuid_module.uuid4())
        msg_id = args.get("message_id_override") or (
            result.message_id if result else uuid_module.uuid4())

        # opening statement row must exist before the user row (created_at ordering),
        # and the first-turn user row must point at it as parent — same as Agent apps
        # (agent path creates the conversation + opening first, then the user message
        # takes the last is_current assistant as parent). This lets _load_branch_chain
        # walk up and include the opening, so the version-switch endpoint returns it too.
        opening_row_id = None
        if args.get("is_new_conversation") and args.get("opening_statement"):
            opening_row_id = args.get("opening_message_id")
            if opening_row_id:
                _opening_sq = args.get("opening_suggested_questions")
                _opening_row = _row(opening_row_id, conv_id, "assistant", args["opening_statement"],
                                    {"suggested_questions": _opening_sq} if _opening_sq else None)
                _add_row(_opening_row, conv_id)

        # user message
        if args.get("user_meta_override"):
            user_meta = dict(args["user_meta_override"])
        else:
            files_meta = args.get("files_meta", [])
            if result and getattr(result, 'files_meta', None):
                files_meta = result.files_meta
            user_meta = {"files": files_meta}
            if result and getattr(result, 'history_files', None):
                user_meta["history_files"] = result.history_files

        # Variables supplied for this turn are persisted on the user row so a cluster
        # regeneration can read them back instead of asking the user to re-enter
        # required variables; omit the key entirely when absent.
        if args.get("variables_meta"):
            user_meta["variables"] = args["variables_meta"]

        # First-turn user has no preceding assistant to attach to: fall back to the
        # opening row written in this batch.
        user_parent_id = args.get("user_parent_message_id") or opening_row_id
        user_content = args.get("user_message_content", "") or ""

        _add_row(_row(user_msg_id, conv_id, "user",
                      user_content, user_meta,
                      parent_message_id=user_parent_id), conv_id)

        # assistant message meta
        if args.get("meta_override"):
            assistant_meta = dict(args["meta_override"])
        elif result and result.assistant_meta:
            assistant_meta = dict(result.assistant_meta)
        else:
            assistant_meta = {
                "usage": {"prompt_tokens": 0, "completion_tokens": 0,
                          "total_tokens": result.total_tokens if result else 0},
            }

        if result:
            for src, dst in (("suggested_questions", "suggested_questions"),
                             ("citations", "citations"),
                             ("audio_url", "audio_url"),
                             ("audio_status", "audio_status"),
                             ("full_reasoning", "reasoning_content")):
                val = getattr(result, src, None)
                if val:
                    assistant_meta.setdefault(dst, val)
            api_key_model_name = args.get("api_key_model_name")
            if api_key_model_name:
                assistant_meta.setdefault("model", api_key_model_name)

        assistant_content = args.get("content_override") or (
            result.full_content if result else "")
        _add_row(_row(msg_id, conv_id, "assistant", assistant_content, assistant_meta,
                      status=args.get("assistant_status", "completed"),
                      parent_message_id=user_msg_id), conv_id)

    # --- dedupe rows within the batch (same task enqueued twice, or success +
    # failed tasks sharing one message pair) ---
    seen_ids: set[uuid_module.UUID] = set()
    unique_rows: list[dict[str, Any]] = []
    for r in rows:
        mid = r["id"]
        if isinstance(mid, str):
            mid = uuid_module.UUID(mid)
        if mid in seen_ids:
            continue
        seen_ids.add(mid)
        unique_rows.append(r)
    if len(unique_rows) < len(rows):
        logger.warning(
            "batch_persist: dropped %d duplicate message rows within one batch",
            len(rows) - len(unique_rows),
        )

    # The clock can return the same time for several rows in one flush.
    # Keep construction order within each conversation, including the opening.
    last_created_at_by_conversation = {}
    for row in unique_rows:
        conversation_id = row["conversation_id"]
        previous = last_created_at_by_conversation.get(conversation_id)
        if previous is not None and row["created_at"] <= previous:
            row["created_at"] = previous + timedelta(milliseconds=1)
        last_created_at_by_conversation[conversation_id] = row["created_at"]

    # --- single idempotent multi-row INSERT for all messages ---
    inserted_ids: set[uuid_module.UUID] = set()
    if unique_rows:
        result = await db.execute(
            pg_insert(Message)
            .values(unique_rows)
            .on_conflict_do_nothing(index_elements=["id"])
            .returning(Message.id)
        )
        inserted_ids = {row[0] for row in result.all()}
        if len(inserted_ids) < len(unique_rows):
            logger.warning(
                "batch_persist: %d/%d message rows skipped due to existing ids (idempotent skip)",
                len(unique_rows) - len(inserted_ids), len(unique_rows),
            )

    # --- atomic UPDATE per conversation, counting only actually inserted rows ---
    actual_deltas: dict[uuid_module.UUID, int] = defaultdict(int)
    for mid in inserted_ids:
        actual_deltas[row_conv[mid]] += 1

    content = sa_func.regexp_replace(Message.content, "^[[:space:]]+|[[:space:]]+$", "", "g")
    title = sa_func.concat(
        sa_func.left(content, 50),
        sa_case((sa_func.length(content) > 50, "..."), else_=""),
    )
    for conv_id, delta in actual_deltas.items():
        first_title = select_first_log_user_message(conv_id).with_only_columns(title).scalar_subquery()
        values: dict[str, Any] = {
            "message_count": Conversation.message_count + delta,
            "title": sa_case(
                (
                    (Conversation.message_count <= 1)
                    | Conversation.title.is_(None)
                    | Conversation.title.in_(("", "New Conversation")),
                    sa_func.coalesce(first_title, Conversation.title),
                ),
                else_=Conversation.title,
            ),
        }
        await db.execute(
            sa_update(Conversation).where(Conversation.id == conv_id).values(**values)
        )


async def persist_failed_chat_turn(
    *,
    conversation_id: uuid_module.UUID,
    user_message_id: uuid_module.UUID,
    message_id: uuid_module.UUID,
    message: str,
    error_code: int,
    error_message: str,
    trace_id: str | None,
    started_at: datetime,
    execution_id: uuid_module.UUID | None,
    files_meta: list | None = None,
    history_files: dict | None = None,
) -> None:
    """Commit a failed turn for log readers before the non-streaming request returns."""
    error_message = sanitize_text(error_message)
    args: dict[str, Any] = {
        "conversation_id": conversation_id,
        "user_message_id": user_message_id,
        "message_id": message_id,
        "user_message_content": sanitize_text(message),
        "files_meta": files_meta or [],
        "error_message": error_message,
        "error_detail": error_message,
        "error_code": error_code,
        "trace_id": trace_id,
        "started_at": started_at,
        "finished_at": utcnow_naive(),
        "log_only": True,
    }
    if history_files:
        args["history_files"] = history_files
    task = PersistTask(task_type="save_failed_message", args=args)
    async with get_async_db_context() as db:
        await _bulk_persist_messages(db, [task])
        await db.commit()
        if execution_id is not None:
            await _handle_link_agent_execution_message(
                db, execution_id=execution_id, message_id=message_id,
            )
            await db.commit()


def _to_uuid(value: Any) -> uuid_module.UUID | None:
    """Coerce a str or UUID to UUID, returning None if falsy."""
    if not value:
        return None
    return uuid_module.UUID(value) if isinstance(value, str) else value


async def _handle_save_agent_execution(
    db: Any,
    **kwargs: Any,
) -> None:
    """Persist agent execution record after messages are committed."""
    from ..models.agent_execution_model import AgentExecution
    from ..utils.datetime_utils import parse_timestamp_to_utc_naive, utcnow_naive

    execution = AgentExecution(
        app_id=_to_uuid(kwargs["app_id"]),
        conversation_id=_to_uuid(kwargs["conversation_id"]),
        message_id=_to_uuid(kwargs.get("message_id")),
        agent_config_id=_to_uuid(kwargs.get("agent_config_id")),
        release_id=_to_uuid(kwargs.get("release_id")),
        triggered_by=None,
        steps=kwargs.get("steps", []),
        status=kwargs.get("status", "completed"),
        started_at=parse_timestamp_to_utc_naive(kwargs["started_at_ts"]),
        completed_at=utcnow_naive(),
        elapsed_time=kwargs.get("elapsed_time"),
        token_usage=kwargs.get("token_usage"),
        error_message=kwargs.get("error_message"),
        meta_data=kwargs.get("meta_data", {}),
    )
    db.add(execution)


async def _handle_after_turn(
    db: Any,
    **kwargs: Any,
) -> None:
    """Run context engine after-turn processing."""
    try:
        from .context_engine_manager import ContextEngineManager

        manager = ContextEngineManager(db)
        await manager.after_app_turn(
            features=kwargs.get("features_config", {}),
            conversation_id=kwargs.get("conversation_id"),
            current_provider=kwargs.get("api_key_provider"),
            tenant_id=kwargs.get("tenant_id"),
            workspace_id=kwargs.get("workspace_id"),
            # Clusters pass "cluster"; Agent apps pass nothing = default "conversation"
            # (behavior unchanged)
            scope_key=kwargs.get("scope_key") or "conversation",
            model_config_id=kwargs.get("model_config_id"),
        )
    except Exception:
        logger.exception("after_turn failed for conversation %s", kwargs.get("conversation_id"))


async def _handle_save_node_executions(
    db: Any,
    execution_id: str,
    items: list[dict[str, Any]],
    **kwargs: Any,
) -> None:
    """Batch persist workflow node execution records.

    Retention policy: this table only keeps the most recent execution per
    ``app_id + workflow_config_id``. Historical node detail stays available via
    ``workflow_executions.output_data["node_outputs"]``.
    """
    from ..models.workflow_model import WorkflowNodeExecution
    from ..repositories.workflow_repository import NODE_EXECUTION_RETENTION_SQL

    if not items:
        return
    await db.execute(
        sa_text("DELETE FROM workflow_node_executions WHERE execution_id = :eid"),
        {"eid": execution_id},
    )
    await db.execute(sa_insert(WorkflowNodeExecution).values(items))

    settings = current_settings()
    if not settings.workflow_node_execution_retention_enabled:
        return
    # Roll back only cleanup if it hits the maintenance time budget.
    statement_timeout = settings.application_service_db_statement_timeout_ms
    timeout_ms = min(500, statement_timeout)
    try:
        async with db.begin_nested():
            await db.execute(sa_text(f"SET LOCAL statement_timeout = '{timeout_ms}ms'"))
            result = await db.execute(
                sa_text(NODE_EXECUTION_RETENTION_SQL), {"eid": str(execution_id)}
            )
            await db.execute(sa_text(f"SET LOCAL statement_timeout = '{statement_timeout}ms'"))
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) not in {"55P03", "57014"}:
            raise
        logger.info("Deferred node execution retention (execution_id=%s)", execution_id)
        return
    if result.rowcount:
        logger.debug(
            "node execution retention removed %s stale rows (execution_id=%s)",
            result.rowcount,
            execution_id,
        )


async def _handle_link_agent_execution_message(
    db: Any,
    **kwargs: Any,
) -> None:
    """Link an existing agent_execution to the assistant message that was just persisted.

    The primary execution record of a multi-agent cluster must be created during
    streaming (sub-agent records need it as the parent_execution_id foreign key),
    while that round's assistant message is not yet persisted -- writing message_id
    when creating the record would violate the FK directly. It is therefore
    backfilled after the messages registered by this task have been persisted.

    Idempotent: only records whose message_id is still null are updated, so repeated
    delivery has no side effects.
    """
    execution_id = _to_uuid(kwargs.get("execution_id"))
    message_id = _to_uuid(kwargs.get("message_id"))
    if execution_id is None or message_id is None:
        return

    from ..models.agent_execution_model import AgentExecution

    result = await db.execute(
        sa_select(AgentExecution).where(AgentExecution.id == execution_id)
    )
    record = result.scalars().first()
    if record is None:
        return
    if record.message_id is None:
        record.message_id = message_id
        db.add(record)


_TASK_HANDLERS: dict[str, Any] = {
    "save_agent_execution": _handle_save_agent_execution,
    "save_node_executions": _handle_save_node_executions,
    "link_agent_execution_message": _handle_link_agent_execution_message,
    "after_turn": _handle_after_turn,
}
