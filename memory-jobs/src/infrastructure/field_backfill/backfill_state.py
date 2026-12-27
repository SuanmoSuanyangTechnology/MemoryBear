"""Worker-owned field backfill dispatch, leases and execution state."""

# 与 Enterprise 共用同一份 Redis；
# memory-jobs 负责执行态、租约、重试和终态，必要时对 preparing 轮次做激活/撤销补偿。

# 状态存储：通过 Redis 原子事务管理轮次、任务领取令牌、租约、并发额度、进度和结果通知。

from __future__ import annotations

import json
from collections.abc import Callable
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID, uuid4

from redis import Redis
from redis.client import Pipeline

from src.infrastructure.field_backfill.backfill_round import BackfillRound
from src.infrastructure.field_backfill.records import BackfillClaim, BackfillTask, Record, UserPage

if TYPE_CHECKING:
    from src.application.ports.field_backfill import BackfillPublisher


RETENTION = 3600


def workspace_prefix(prefix: str, tenant_id: UUID | str, workspace_id: UUID | str) -> str:
    return f"{prefix}{tenant_id}:{workspace_id}"


PAGE_SIZE = 200
LEASE_SECONDS = 150
MAX_ATTEMPTS = 3


class DispatchSettings(Protocol):
    backfill_dispatch_batch: int
    backfill_global_limit: int
    backfill_workspace_limit: int
    backfill_blocked_timeout_seconds: int


def redis_time(client: Redis | Pipeline) -> float:
    seconds, micros = client.time()
    return seconds + micros / 1_000_000



class BackfillState:
    prefix = "ontology:backfill:"


    @property
    def channel(self) -> str:
        return self.prefix + "changed"


    def client(self) -> Redis:
        return self._redis


    def _transaction[T](self, callback: Callable[[Pipeline], T], *keys: str) -> T:
        # redis-py owns WATCH/EXEC and retries. The callback bounds contention
        # and must not perform external writes or send a Celery message.
        deadline = monotonic() + 3

        def bounded(pipe: Pipeline) -> T:
            if monotonic() >= deadline:
                raise TimeoutError("Backfill Redis transaction contention")
            return callback(pipe)

        return self.client().transaction(
            bounded, *keys, value_from_callable=True, watch_delay=0.005
        )


    def _save(
        self, pipe: Pipeline, record: Record, *, summary: bool = True, notify: bool = False
    ) -> None:
        ttl = RETENTION if self._finished(record) else None
        rid = record["task_id"]
        pipe.set(self.prefix + "run:" + rid, json.dumps(record), ex=ttl)
        if summary:
            pipe.set(self.prefix + "summary:" + rid, json.dumps(self._summary(record)), ex=ttl)
        if notify:
            pipe.publish(
                self.channel,
                json.dumps([record["tenant_id"], record["workspace_id"], record["scene_type_id"]]),
            )


    def _membership(self, pipe: Pipeline, record: Record) -> tuple[bool, bool]:
        resource, active = self._field(record), self._scope(record) + ":active"
        pipe.watch(resource, active)
        rid = record["task_id"]
        return pipe.get(resource) == rid, pipe.sismember(active, rid)


    def _remove(
        self, pipe: Pipeline, rid: str, record: Record | None, *,
        owner: bool = False, last: bool = False,
    ) -> None:
        pipe.zrem(self.prefix + "due", rid)
        if record:
            scope = self._scope(record)
            if owner:
                pipe.delete(self._field(record))
            pipe.srem(scope + ":active", rid)
            self._cleanup_related(pipe, rid, record, scope, last=last)
            if self._finished(record):
                return
        pipe.delete(self.prefix + "run:" + rid, self.prefix + "summary:" + rid)


    def get(self, run_id: str) -> Record | None:
        redis = self.client()
        value = redis.get(self.prefix + "run:" + run_id)
        return json.loads(value) if value else None


    def _mutate(
        self,
        rid: str,
        callback: Callable[[Pipeline, Record, str], Any],
        *,
        expected_scope: str | None = None,
    ) -> Any:
        # Repair stale secondary indexes, but never release a resource owned by another record.
        key = self.prefix + "run:" + rid

        def change(pipe: Pipeline) -> Any:
            raw = pipe.get(key)
            if not raw:
                summary = self.prefix + "summary:" + rid
                pipe.watch(summary)
                raw = pipe.get(summary)
                if not raw:
                    if expected_scope:
                        active = expected_scope + ":active"
                        pipe.watch(active)
                        members = pipe.smembers(active)
                    pipe.multi()
                    self._remove(pipe, rid, None)
                    if expected_scope:
                        pipe.srem(active, rid)
                        if members == {rid}:
                            self._cleanup_related(pipe, rid, None, expected_scope, last=True)
                    return False
                run = json.loads(raw)
                missing = True
            else:
                run = json.loads(raw)
                missing = False
            scope = self._scope(run)
            if expected_scope and expected_scope != scope:
                pipe.multi()
                pipe.srem(expected_scope + ":active", rid)
                return False
            owner, member = self._membership(pipe, run)
            if missing or not owner or not member or self._finished(run):
                last = member and pipe.scard(scope + ":active") == 1
                pipe.multi()
                self._remove(pipe, rid, run, owner=owner, last=last)
                return False
            return callback(pipe, run, scope)

        return self._transaction(change, key)


    def _scope(self, record: Record) -> str:
        return workspace_prefix(self.prefix, record["tenant_id"], record["workspace_id"])

    def _field(self, record: Record) -> str:
        return f"{self._scope(record)}:field:{record['scene_type_id']}:{record['field_key']}"


    def _summary(self, record: Record) -> Record:
        return {k: v for k, v in record.items() if k not in {"page", "target_rule_json", "app_ids"}}

    def _finished(self, record: Record) -> bool:
        return bool(record.get("finished_at"))


    def _cleanup_related(
        self, pipe: Pipeline, rid: str, record: Record | None, scope: str | None, *,
        last: bool,
    ) -> None:
        if scope is None:
            return
        if last:
            pipe.unlink(scope + ":profiles")
        if record and not self._finished(record) and record.get("page"):
            members = [f"{rid}:{user}" for user in record["page"]]
            pipe.zrem(self.prefix + "slots", *members)
            pipe.zrem(scope + ":slots", *members)

    def task(self, run_id: str) -> BackfillTask | None:
        record = self.get(run_id)
        return BackfillTask.from_record(record) if record else None


    def abort(self, run_id: str) -> bool:
        def abort(pipe: Pipeline, run: Record, scope: str) -> bool:
            if run["status"] == "preparing":
                last = pipe.scard(scope + ":active") == 1
                pipe.multi()
                self._remove(pipe, run_id, run, owner=True, last=last)
            return True

        return self._mutate(run_id, abort)


    def activate(self, run_id: str) -> bool:
        def activate(pipe: Pipeline, run: Record, scope: str) -> bool:
            if run["status"] == "preparing":
                run["status"] = "pending"
                # 激活成功后清除准备阶段的失败计数，不占用后续用户扫描的重试次数。
                run.pop("prepare_failures", None)
                now = redis_time(pipe)
                pipe.multi()
                pipe.zadd(self.prefix + "due", {run_id: now})
                self._save(pipe, run, notify=True)
            return True

        return self._mutate(run_id, activate)


    def request_dispatch(self, publisher: BackfillPublisher) -> None:
        # 配置提交或用户项结束时请求补派。两秒内的并发请求合并为一次唤醒，
        # 降低 memory_sweep_tasks 队列压力。错过的唤醒由 Celery Beat 周期扫描兜底。
        redis = self.client()
        if redis.set(self.prefix + "dispatch-wakeup", "1", nx=True, ex=2):
            publisher.dispatch_backfill()



    lease_seconds = LEASE_SECONDS
    max_attempts = MAX_ATTEMPTS

    def __init__(self, redis: Redis, settings: DispatchSettings | None = None) -> None:
        self._redis = redis
        self.settings = settings

    @property
    def _limits(self) -> DispatchSettings:
        if self.settings is None:
            raise RuntimeError("Backfill dispatch limits are required")
        return self.settings


    @property
    def global_limit(self) -> int:
        return self._limits.backfill_global_limit


    def acquire_producer(self, token: str, *, seconds: int) -> bool:
        return bool(self.client().set(self.prefix + "producer", token, nx=True, ex=seconds))


    def owns_producer(self, token: str) -> bool:
        return self.client().get(self.prefix + "producer") == token


    def release_producer(self, token: str) -> None:
        self.release_lock(self.prefix + "producer", token)


    def release_dispatch(self, workspace: str, token: str) -> None:
        self.release_lock(self.prefix + "dispatch:" + workspace, token)


    def release_lock(self, key: str, token: str) -> bool:
        # 派发锁可能已经过期并被另一个进程取得。比较令牌和删除必须放在同一事务中。
        def release(pipe: Pipeline) -> bool:
            if pipe.get(key) == token:
                pipe.multi()
                pipe.delete(key)
            return True

        return self._transaction(release, key)


    def claim_due(
        self, token: str, limit: int = 10, *, with_scores: bool = False
    ) -> list[tuple[str, str]] | list[tuple[str, str, float]]:
        claimed = self.due_tasks(token, limit)
        if with_scores:
            return claimed
        return [(rid, workspace) for rid, workspace, _ in claimed]


    def due_tasks(self, token: str, limit: int = 10) -> list[tuple[str, str, float]]:
        # 按 due 的时间分数从早到晚挑选轮次，每次每个空间最多领取一轮。
        # 多看一些候选，减少同一空间的多条记录占满窗口。这里的 limit 按轮次计，
        # 用户数限制在 reserve 中执行。派发器还需要原分数，以便额度不足时恢复顺序。
        redis = self.client()
        due = self.prefix + "due"
        now = redis_time(redis)
        candidates = redis.zrangebyscore(
            due,
            "-inf",
            now,
            start=0,
            num=limit * 4,
            withscores=True,
        )
        picked: list[tuple[str, str, float]] = []
        seen: set[str] = set()
        for rid, score in candidates:
            result = self._claim_due(rid, token, score, seen)
            if result:
                workspace, claimed = result
                if claimed:
                    # 只排除已经领取过的空间；容量受限的普通轮次不能挡住同空间 preparing。
                    seen.add(workspace)
                    picked.append((rid, workspace, score))
                    if len(picked) == limit:
                        break
        return picked


    def _claim_due(
        self, rid: str, token: str, score: float, seen: set[str]
    ) -> tuple[str, bool] | None:
        # 使用工作空间级的短租约避免重复派发。领取后暂时推迟到期时间，
        # 即使派发器中断，后续扫描也有机会接手。
        def claim(pipe: Pipeline, run: Record, scope: str) -> tuple[str, bool] | None:
            workspace = run["workspace_id"]
            if workspace in seen:
                return None
            due = self.prefix + "due"
            lock = self.prefix + "dispatch:" + workspace
            pipe.watch(lock)
            # 监视本空间的派发锁后复查分数，跳过已被重新调度的候选。
            # 不监视整个 due，避免其他空间的每次调度都引发冲突。
            if pipe.zscore(due, rid) != score:
                return None
            now = redis_time(pipe)
            if pipe.exists(lock):
                pipe.multi()
                pipe.zadd(due, {rid: now + 0.1})
                return None

            # 此处只预查容量。preparing 仍需核对配置提交结果，即使当前没有用户额度。
            # 实际预占时 reserve 会在事务内重新核算全局和本空间可用名额。
            global_slots, local_slots = self.prefix + "slots", scope + ":slots"
            total = pipe.zcount(global_slots, f"({now}", "+inf")
            local = pipe.zcount(local_slots, f"({now}", "+inf")
            full = total >= self._limits.backfill_global_limit
            local_full = local >= self._limits.backfill_workspace_limit
            pipe.multi()
            if (full or local_full) and run["status"] != "preparing":
                # 全局或空间名额满时后移普通轮次，避免旧 due 分数长期占满候选窗口。
                # 全局满仅移至当前时间：名额释放后仍可公平竞争，不额外延时。
                # 单空间满沿用原先 1 秒延迟，让 preparing 获得配置复核机会。
                pipe.zadd(due, {rid: now if full else now + 1})
                # 名额不足不能证明发布故障已恢复；实际发送或用户进展才清除该阻塞。
                if not run.get("publish_blocked") and run.pop("blocked_since", None) is not None:
                    run.pop("blocked_count", None)
                    self._save(pipe, run, summary=False)
                return workspace, False
            pipe.set(lock, token, ex=25)
            pipe.zadd(due, {rid: now + 15})
            return workspace, True

        return self._mutate(rid, claim) or None


    def change(self, action: str, run_id: str, **payload: Any) -> Any:
        # Admission transitions are shared; execution policy belongs to this worker.
        if action == "activate":
            return self.activate(run_id)
        if action == "abort":
            return self.abort(run_id)
        if action == "release_dispatch":
            key = self.prefix + "dispatch:" + payload["workspace"]
            return self.release_lock(key, payload["token"])

        def update(pipe: Pipeline, run: Record, scope: str) -> Any:
            slots = self.prefix + "slots", scope + ":slots"
            if action == "reserve":
                pipe.watch(*slots)
            now = redis_time(pipe)
            quota = 0
            if action == "reserve":
                # 只统计租约尚未到期的在途项。批次已受队列剩余容量限制，
                # 再取全局与空间两级剩余额度的最小值，防止并发派发超额。
                quota = min(
                    payload["batch"],
                    payload["global_limit"] - pipe.zcount(slots[0], f"({now}", "+inf"),
                    payload["workspace_limit"] - pipe.zcount(slots[1], f"({now}", "+inf"),
                )
            transition = BackfillRound(run, now)
            result = transition.change(action, payload, quota)
            if result is False:
                return False
            finished = "finished_at" in run
            last = finished and pipe.scard(scope + ":active") == 1
            pipe.multi()
            # 同一用户可能在本次扫描中租约到期又获重新派发，先释放旧名额再写新租约。
            # 用户结果、轮次计数和额度在同一次 EXEC 中生效。
            for key in slots:
                if action == "reserve":
                    pipe.zremrangebyscore(key, "-inf", now)
                if transition.released:
                    pipe.zrem(key, *(f"{run_id}:{user}" for user in transition.released))
                if transition.leases:
                    pipe.zadd(key, {f"{run_id}:{u}": at for u, at in transition.leases.items()})
            for user, terminal in transition.results.items():
                pipe.set(f"{self.prefix}item:{run_id}:{user}", json.dumps(terminal), ex=RETENTION)
            if finished:
                # 终态立即解锁，允许下一版定义提交。recent 按历史记录过期时间索引，
                # 因此上一轮仍能查询一小时，且不会阻止新轮次。
                self._remove(pipe, run_id, run, owner=True, last=last)
                recent = scope + ":recent"
                pipe.zremrangebyscore(recent, "-inf", now)
                pipe.zadd(recent, {run_id: now + RETENTION})
                pipe.expire(recent, RETENTION)
            elif transition.next_dispatch is not None:
                pipe.zadd(self.prefix + "due", {run_id: transition.next_dispatch})
            self._save(
                pipe,
                run,
                summary=transition.refresh_summary,
                notify=transition.notify,
            )
            return result

        return self._mutate(run_id, update)


    def reserve(
        self,
        run_id: str,
        *,
        capacity: int | None = None,
        broker_blocked: bool = False,
        due_at: float | None = None,
    ) -> list[dict[str, str]]:
        # 派发器传入本次扫描剩余的队列容量。按批次上限截断后交给 change 原子预占，
        # 返回本批可投递的用户 ID 和领取令牌，消息发送由 backfill_dispatch.py 负责。
        batch = self._limits.backfill_dispatch_batch
        messages = self.change(
            "reserve",
            run_id,
            token=uuid4().hex,
            lease=LEASE_SECONDS,
            max_attempts=MAX_ATTEMPTS,
            global_limit=self._limits.backfill_global_limit,
            workspace_limit=self._limits.backfill_workspace_limit,
            batch=batch if capacity is None else min(batch, capacity),
            blocked=broker_blocked,
            due_at=due_at,
            blocked_timeout=self._limits.backfill_blocked_timeout_seconds,
        )
        return messages or []


    def invalidate(self, run_id: str, reason: str) -> bool:
        return self.change("invalidate", run_id, reason=reason)


    def scan_failed(
        self, run_id: str, *, max_attempts: int, preparing: bool = False
    ) -> bool:
        action = "prepare_failed" if preparing else "scan_failed"
        return self.change(action, run_id, max_attempts=max_attempts)


    def save_page(
        self, run_id: str, *, page: UserPage, cursor: str, next_cursor: str, scan_done: bool
    ) -> bool:
        return self.change(
            "page", run_id, page=page, cursor=cursor, next_cursor=next_cursor, scan_done=scan_done
        )


    def finish_dispatch(
        self, run_id: str, unsent: list[dict[str, str]], *, published: bool, broker_blocked: bool
    ) -> bool:
        return self.change(
            "finish_dispatch", run_id, unsent=unsent, published=published,
            blocked=broker_blocked, blocked_timeout=self._limits.backfill_blocked_timeout_seconds,
        )


    def claim(self, run_id: str, *, user: str, token: str) -> BackfillClaim | None:
        payload = self.change("claim", run_id, user=user, token=token, lease=self.lease_seconds)
        return BackfillClaim.from_json(user, payload) if payload else None


    def authorize_write(
        self,
        run_id: str,
        *,
        user: str,
        token: str,
        facts: list[str],
        baseline: dict[str, list[str]] | None,
    ) -> bool:
        return self.change(
            "write",
            run_id,
            user=user,
            token=token,
            facts_json=json.dumps(facts, ensure_ascii=False),
            baseline_json=json.dumps(baseline, ensure_ascii=False),
            lease=self.lease_seconds,
        )


    def finish(
        self, run_id: str, *, user: str, token: str, retry: bool, result: str, reason: str | None
    ) -> bool:
        return self.change(
            "finish", run_id, user=user, token=token, retry=retry, result=result, reason=reason
        )
