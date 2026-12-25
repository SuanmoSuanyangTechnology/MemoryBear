"""Bounded Redis-driven dispatch in the existing memory-jobs sweep worker."""

import logging
from time import monotonic
from uuid import UUID, uuid4

from src.application.ports.field_backfill import CheckScope

logger = logging.getLogger(__name__)


def dispatch_backfill(state, session, publisher, check_scope: CheckScope):
    # 配置提交、用户项结束和 Beat 的唤醒都进入 memory_sweep_tasks。
    # 一个扫描任务只跑一轮，避免在扫描线程内遍历十万用户或等待模型。
    redis = state.client()
    lock = state.prefix + "producer"
    token = uuid4().hex
    deadline = monotonic() + 20
    if not redis.set(lock, token, nx=True, ex=25):
        return
    claims = []
    try:
        claims = state.claim_due(token, with_scores=True)
        if not claims:
            return
        try:
            # 所有空间共享此轮队列余量。深度查询失败时暂停投递。
            depth = publisher.backfill_depth()
            remaining = max(0, state.settings.backfill_global_limit - depth)
        except Exception as exc:
            logger.warning("Backfill queue probe failed (%s)", type(exc).__name__)
            remaining = 0
        broker_blocked = remaining == 0
        for rid, _, due_at in claims:
            if monotonic() >= deadline:
                break
            try:
                run = state.get(rid)
                if not run:
                    continue
                if run["status"] == "preparing" or not run["page"]:
                    if not _prepare_round(state, session, run, check_scope):
                        continue
                if monotonic() >= deadline or redis.get(lock) != token:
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
                    try:
                        if monotonic() >= deadline:
                            raise TimeoutError("dispatch budget exhausted")
                        publisher.execute_backfill(
                            rid,
                            message["user"],
                            message["token"],
                            dispatch_index=index,
                            expires=state.lease_seconds,
                        )
                    except Exception as exc:
                        # 仅退回仍处于 queued 的令牌，已被消费的消息不会重复投递。
                        logger.warning("Backfill publish deferred (%s)", type(exc).__name__)
                        state.change("release", rid, max_attempts=state.max_attempts, **message)
            except Exception as exc:
                logger.warning(
                    "Backfill dispatch deferred task=%s error=%s", rid, type(exc).__name__
                )
    finally:
        for rid, workspace, _ in claims:
            try:
                state.change("release_dispatch", rid, workspace=workspace, token=token)
            except Exception as exc:
                logger.warning("Backfill dispatch lease will expire (%s)", type(exc).__name__)
        state.release_lock(lock, token)


def _prepare_round(state, session, run, check_scope):
    # 先核对配置是否生效，再判断是否需要加载用户页。已有用户页可以直接交给
    # reserve 检查待派发项和过期租约，无需反复查询 PG。
    run_id = run["task_id"]
    if run["status"] == "preparing":
        # 保存进程可能在 Redis 占位后中断。取得与配置保存相同的工作空间锁后重读，
        # 依据 PG 已提交的字段规则决定激活还是撤销，防止处理尚未生效的配置。
        with session() as repo:
            repo.lock_workspace(UUID(run["workspace_id"]))
            current = state.get(run_id)
            if not current:
                return
            if (
                current["status"] == "preparing"
                and not check_scope(
                    UUID(current["tenant_id"]), UUID(current["workspace_id"]), run_id
                ).matches
            ):
                state.change("abort", run_id)
                return
            if not state.change("activate", run_id):
                return
            run = current
    if not run["page"] and not run["scan_done"]:
        try:
            with session() as repo:
                # 来源不可用或不再是 Neo4j 时作废旧轮次；应用绑定未稳定时延后扫描。
                source = repo.source(UUID(run["tenant_id"]), UUID(run["workspace_id"]))
                if source is None or source.storage_type != "neo4j":
                    state.change("invalidate", run_id, reason="storage_changed")
                    return
                task = state.summary(run)
                repo.lock_apps(task)
                scope = check_scope(task.tenant_id, task.workspace_id, run_id)
                if not scope.matches:
                    state.change("invalidate", run_id, reason="scope_or_rule_changed")
                    return
                if scope.pending:
                    state.change("defer_scan", run_id)
                    return
                # 按用户 ID 游标每次扫描最多 PAGE_SIZE 个候选用户，再筛选关联用户。
                # 即使整页都不匹配，游标也要前进。是否扫完由候选数量决定。
                page, cursor, scan_done = repo.page(run)
        except Exception:
            state.change("scan_failed", run_id, max_attempts=state.max_attempts)
            raise
        state.change(
            "page",
            run_id,
            page=page,
            cursor=run["cursor"],
            next_cursor=cursor,
            scan_done=scan_done,
        )

    return True
