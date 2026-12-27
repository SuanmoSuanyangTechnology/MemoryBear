"""Consume committed user-field work with leased claims and atomic results."""

# 任务编排：领取单用户回填任务，校验范围、提取历史记忆、加锁写回画像并处理结果或重试。

import logging
from time import monotonic

from src.application.field_backfill import BINDING_TIMEOUT_SECONDS
from src.application.ports.field_backfill import (
    BackfillClaim,
    BackfillPublisher,
    BackfillSession,
    BackfillTask,
    Baseline,
    CheckScope,
    ExecutionState,
    ExtractFacts,
    WorkspaceSource,
)
from src.application.ports.shared.lock import MetadataMigrationLock

logger = logging.getLogger(__name__)
ATTEMPT_SECONDS = 120


class FieldBackfillWorker:
    def __init__(
        self,
        session: BackfillSession,
        state: ExecutionState,
        publisher: BackfillPublisher,
        check_scope: CheckScope,
        extract: ExtractFacts,
        write_lock: MetadataMigrationLock,
    ) -> None:
        self._check_scope = check_scope
        self._extract_facts = extract
        self._session = session
        self._state = state
        self._publisher = publisher
        self._write_lock = write_lock

    def execute(self, run_id: str, user: str, token: str) -> str:
        # 队列消息仅携带轮次、用户和令牌。重复或迟到的消息在访问业务库前退出。
        task = self._state.task(run_id)
        if task is None:
            return "SKIPPED"
        item = self._state.claim(run_id, user=user, token=token)
        if item is None:
            return "SKIPPED"
        facts, baseline = item.facts, item.baseline
        outcome, reason = None, None
        try:
            deadline = monotonic() + ATTEMPT_SECONDS
            if facts is None and item.operation != "remove":
                with self._session() as repo:
                    source = repo.source(task.tenant_id, task.workspace_id)
                    reason = _source_failure(source)
                    if reason is None and item.operation == "update" and baseline is None:
                        baseline = repo.baseline(task, item.end_user_id)
                if reason is None:
                    facts = self._extract(task, item, deadline)
            if reason is None:
                if monotonic() >= deadline:
                    raise TimeoutError("backfill attempt expired")
                outcome, reason = self._finish(task, item, user, token, facts, baseline)
        except Exception as exc:
            logger.warning(
                "Ontology backfill attempt failed task=%s error=%s",
                run_id,
                type(exc).__name__,
            )
            reason = "execution_failed"
        if outcome is None and reason is None:
            return "SKIPPED"
        retry = (
            outcome is None
            and item.attempts < self._state.max_attempts
            and reason in {"execution_failed", "source_unavailable"}
        )
        changed = self._state.finish(
            run_id,
            user=user,
            token=token,
            retry=retry,
            result=outcome or "failed",
            reason=reason,
        )
        if changed and not retry:
            try:
                self._state.request_dispatch(self._publisher)
            except Exception as exc:
                logger.warning("Backfill dispatch wakeup deferred (%s)", type(exc).__name__)
        if not changed:
            return "SKIPPED"
        if retry:
            return "RETRY"
        return {"completed": "SUCCESS", "skipped": "SKIPPED"}.get(outcome, "FAILED")

    def _extract(
        self, task: BackfillTask, item: BackfillClaim, deadline: float
    ) -> list[str] | None:
        scope = self._check_scope(task.tenant_id, task.workspace_id, task.task_id, item.end_user_id)
        if scope.pending or not scope.active or not scope.matches:
            return None
        with self._session() as repo:
            llm_id, embedding_id = repo.resolve_models(task)
        # 关闭 PG 事务后再访问 Neo4j 和模型服务，避免长时间占用连接与锁。
        return self._extract_facts(task, item.end_user_id, llm_id, embedding_id, deadline)

    def _finish(
        self,
        task: BackfillTask,
        item: BackfillClaim,
        user: str,
        token: str,
        facts: list[str] | None,
        baseline: Baseline | None,
    ) -> tuple[str | None, str | None]:
        if not self._write_lock.acquire(user, token):
            # Keep ownership contention retryable under the existing task policy.
            return None, "execution_failed"
        try:
            with self._session() as repo:
                # 与配置保存使用同一组工作空间锁。写回前重新核对来源、用户及规则。
                repo.lock_workspace(task.workspace_id, exclusive=False)
                source = repo.source(task.tenant_id, task.workspace_id)
                source_failure = _source_failure(source)
                if source_failure:
                    return None, source_failure
                if not repo.user_is_active(task, item.end_user_id):
                    return "skipped", "scope_or_rule_changed"
                repo.lock_apps(task, item.end_user_id)
                scope = self._check_scope(
                    task.tenant_id, task.workspace_id, task.task_id, item.end_user_id
                )
                if scope.pending:
                    self._state.defer_item(
                        task.task_id, user=user, token=token, timeout=BINDING_TIMEOUT_SECONDS
                    )
                    return None, None
                # 删除只要求旧键仍不存在；新增、修改还要求用户当前仍关联该场景。
                if not scope.matches or (item.operation != "remove" and not scope.active):
                    return "skipped", "scope_or_rule_changed"
                if facts is None and item.operation != "remove":
                    return None, "execution_failed"
                facts = facts or []
                # 先保存抽取结果与原画像基线。PG 写回失败后可直接重试合并。
                authorized = self._state.authorize_write(
                    task.task_id, user=user, token=token, facts=facts, baseline=baseline
                )
                if not authorized:
                    return None, None
                self._write_lock.ensure_valid()
                repo.write(task, item, facts, baseline or {})
                self._write_lock.ensure_valid()
        finally:
            self._write_lock.release(user, token)
        return "completed", None


def _source_failure(source: WorkspaceSource | None) -> str | None:
    if source is None or source.storage_type not in {"neo4j", "rag"}:
        return "source_unavailable"
    if source.storage_type != "neo4j":
        return "unsupported_storage"
    return None
