"""Bounded Redis-driven dispatch in the existing memory-jobs sweep worker."""

# 任务编排：扫描待处理轮次，分页筛选关联用户、预占并发额度并派发单用户回填任务。

import logging
from time import monotonic
from uuid import uuid4

from src.application.ports.field_backfill import (
    BackfillPublisher,
    BackfillSession,
    BackfillTask,
    CheckScope,
    DispatchState,
)

logger = logging.getLogger(__name__)


def dispatch_backfill(
    state: DispatchState,
    session: BackfillSession,
    publisher: BackfillPublisher,
    check_scope: CheckScope,
) -> None:
    # 配置提交、用户项结束和 Beat 的唤醒都进入 memory_sweep_tasks。
    # 一个扫描任务只跑一轮，避免在扫描线程内遍历十万用户或等待模型。
    token = uuid4().hex
    deadline = monotonic() + 20
    if not state.acquire_producer(token, seconds=25):
        return
    claims = []
    try:
        claims = state.due_tasks(token)
        if not claims:
            return
        try:
            # 所有空间共享此轮队列余量。深度查询失败时暂停投递。
            depth = publisher.backfill_depth()
            remaining = max(0, state.global_limit - depth)
        except Exception as exc:
            logger.warning("Backfill queue probe failed (%s)", type(exc).__name__)
            remaining = 0
        broker_blocked = remaining == 0
        for rid, _, due_at in claims:
            if monotonic() >= deadline:
                break
            try:
                run = state.task(rid)
                if not run:
                    continue
                if run.status == "preparing" or not run.users:
                    if not _prepare_round(state, session, run, check_scope):
                        continue
                if monotonic() >= deadline or not state.owns_producer(token):
                    break
                # 默认单批和空间在途上限均为 20，全局在途上限为 100。
                # 额度被前面空间分完时保留原排队时间，不累计队列阻塞时长。
                messages = state.reserve(
                    rid,
                    capacity=remaining,
                    broker_blocked=broker_blocked,
                    due_at=due_at,
                )
                remaining -= len(messages)
                # 每轮单空间最多 20 人，沿用宿主错峰策略，最后一人默认延后 95 秒。
                # 按批次重置序号，避免跨空间累计延迟超过 150 秒的排队租约。
                for index, message in enumerate(messages):
                    if monotonic() >= deadline:
                        # 本轮时间预算耗尽不是 Broker 故障，未投递用户直接回到待处理。
                        state.finish_dispatch(
                            rid, messages[index:], published=index > 0, broker_blocked=False
                        )
                        return
                    try:
                        publisher.execute_backfill(
                            rid,
                            message["user"],
                            message["token"],
                            dispatch_index=index,
                            expires=state.lease_seconds,
                        )
                    except Exception as exc:
                        # Broker 故障不消耗用户投递次数：退回失败及尚未投递的令牌，
                        # 停止本轮派发，交给已有队列阻塞退避。已被领取的令牌不撤销。
                        logger.warning("Backfill publish deferred (%s)", type(exc).__name__)
                        try:
                            state.finish_dispatch(
                                rid, messages[index:], published=index > 0, broker_blocked=True
                            )
                        except Exception as release_exc:
                            logger.warning(
                                "Backfill dispatch leases will expire (%s)",
                                type(release_exc).__name__,
                            )
                        return
                if messages:
                    state.finish_dispatch(rid, [], published=True, broker_blocked=False)
            except Exception as exc:
                logger.warning(
                    "Backfill dispatch deferred task=%s error=%s", rid, type(exc).__name__
                )
    finally:
        for _, workspace, _ in claims:
            try:
                state.release_dispatch(workspace, token)
            except Exception as exc:
                logger.warning("Backfill dispatch lease will expire (%s)", type(exc).__name__)
        # Redis 临时不可用时由 Producer 租约自然到期，避免释放异常掩盖本轮原始异常。
        try:
            state.release_producer(token)
        except Exception as exc:
            logger.warning("Backfill producer lease will expire (%s)", type(exc).__name__)


def _prepare_round(
    state: DispatchState, session: BackfillSession, run: BackfillTask, check_scope: CheckScope
) -> bool:
    # 先核对配置是否生效，再判断是否需要加载用户页。已有用户页可以直接交给
    # reserve 检查待派发项和过期租约，无需反复查询 PG。
    run_id = run.task_id
    if run.status == "preparing":
        # 保存进程可能在 Redis 占位后中断。取得与配置保存相同的工作空间锁后重读，
        # 依据 PG 已提交的字段规则决定激活还是撤销，防止处理尚未生效的配置。
        with session() as repo:
            repo.lock_workspace(run.workspace_id)
            current = state.task(run_id)
            if not current:
                return False
            if current.status == "preparing":
                try:
                    scope = check_scope(current.tenant_id, current.workspace_id, run_id)
                except Exception:
                    # 范围接口不可用不等于配置未提交；复用扫描退避策略，有界重试。
                    # 仅在工作空间锁保护下、轮次仍为 preparing 时计数，耗尽后解除字段占位。
                    state.scan_failed(run_id, max_attempts=state.max_attempts, preparing=True)
                    raise
                if not scope.matches:
                    state.abort(run_id)
                    return False
            if not state.activate(run_id):
                return False
            run = current
    if not run.users and not run.scan_done:
        try:
            with session() as repo:
                # 来源不可用或不再是 Neo4j 时作废旧轮次。
                source = repo.source(run.tenant_id, run.workspace_id)
                if source is None or source.storage_type != "neo4j":
                    state.invalidate(run_id, reason="storage_changed")
                    return False
                repo.lock_apps(run)
                scope = check_scope(run.tenant_id, run.workspace_id, run_id)
                if not scope.matches:
                    state.invalidate(run_id, reason="scope_or_rule_changed")
                    return False
                # 按用户 ID 游标每次扫描最多 PAGE_SIZE 个候选用户，再筛选关联用户。
                # 即使整页都不匹配，游标也要前进。是否扫完由候选数量决定。
                page, cursor, scan_done = repo.page(run)
        except Exception:
            state.scan_failed(run_id, max_attempts=state.max_attempts)
            raise
        state.save_page(
            run_id,
            page=page,
            cursor=run.cursor,
            next_cursor=cursor,
            scan_done=scan_done,
        )

    return True
