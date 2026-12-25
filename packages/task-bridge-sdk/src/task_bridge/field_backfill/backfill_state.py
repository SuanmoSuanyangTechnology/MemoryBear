"""Redis transactions for backfill admission, dispatch and worker leases."""

# 配置保存、周期派发和多个记忆 Worker 共享同一份回填状态，无需在 PG 新建任务表。
# 保存时 prepare 占位，提交后 activate。派发器 reserve 预占名额，Worker 依次
# claim、write、finish。每次状态变化都由 BackfillRound 计算，再由这里提交到 Redis。
#
# 固定前缀 ontology:backfill: 下，run 和 summary 按 task_id 保存，item 还带用户 ID。
# field、active、recent、profiles 按租户和工作空间隔离。due 是全局派发时间表，
# slots 同时维护全局和空间两级在途额度。不同部署需要隔离业务 Redis。

# Redis 状态存储和协议实现

import json
import random
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

from redis.exceptions import RedisError, WatchError

from task_bridge.field_backfill.backfill_round import BackfillRound

BACKFILL_PREFIX = "ontology:backfill:"
PAGE_SIZE = 200  # 每页扫描的候选用户上限，实际派发量还受批次、队列和在途额度限制。
LEASE_SECONDS = 150  # 预占、领取和写回授权时分别设置租约，超期后旧令牌失效。
MAX_ATTEMPTS = 3  # 扫描、消息投递和用户执行分别计次，包含首次尝试。
RETENTION = 3600  # 用户项和轮次分别从各自结束时起保留一小时。


def _summary(run):
    # 任务列表只需要状态、计数及标识等字段。排除当前用户页、抽取规则和应用列表，
    # 减少批量查询时 Redis 向服务传输的数据量。
    return {k: v for k, v in run.items() if k not in {"page", "target_rule_json", "app_ids"}}


def _time(pipe):
    # 所有进程使用同一个 Redis 时钟判断到期时间，避免不同机器的时钟偏差影响租约。
    seconds, micros = pipe.time()
    return seconds + micros / 1_000_000


class BackfillUnavailable(Exception):
    """Redis could not verify or commit a state transition."""


class BackfillConflict(Exception):
    def __init__(self, message, *, data=None):
        super().__init__(message)
        self.data = data


class BackfillState:
    # 负责跨进程共享状态。查询任务、发送变更通知和校验字段占位使用同一套键名。
    prefix = BACKFILL_PREFIX
    lease_seconds = LEASE_SECONDS
    max_attempts = MAX_ATTEMPTS

    def __init__(self, redis, settings=None):
        # 两个宿主的客户端都使用 decode_responses=True，避免字段占位比较混用 bytes 和 str。
        self._redis = redis
        self.settings = settings

    @property
    def channel(self):
        return self.prefix + "changed"

    def client(self):
        return self._redis

    def _scope(self, run):
        return f"{self.prefix}{run['tenant_id']}:{run['workspace_id']}"

    def _field(self, run):
        # 同一空间、场景、字段共用一个占位键，值是当前 task_id。字段版本不参与键名，
        # 因此 V1 活跃期间，即使 V2 修改了规则也无法绕过冲突检查。
        return f"{self._scope(run)}:field:{run['scene_type_id']}:{run['field_key']}"

    def _transaction(self, callback, *keys):
        # 例如两个 Worker 都读到完成数为 10，先提交的将其改为 11。另一个因 WATCH
        # 冲突重新读取 11，再计算出 12，防止后一次写入覆盖前一次计数。
        # 回调先读数据，调用 MULTI 后再排入写命令，最后统一 EXEC。回调可能重复执行，
        # 因此 PG 写入和 Celery 投递必须放在回调外。随机退避减少并发重试碰撞。
        try:
            redis = self.client()
            delay = 0.001
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with redis.pipeline() as pipe:
                    try:
                        pipe.watch(*keys)
                        result = callback(pipe)
                        pipe.execute()
                        return result
                    except WatchError:
                        pass
                time.sleep(random.uniform(0, delay))
                delay = min(0.05, delay * 2)
            raise TimeoutError("backfill transaction contention")
        except (RedisError, TimeoutError) as exc:
            raise BackfillUnavailable("字段回填状态暂不可用，请稍后重试") from exc

    def _save(self, pipe, run, *, summary=True, notify=False):
        # 活跃轮次持续保留，只有终态才设置过期时间。纯租约变化只需改 run。
        # 需要刷新页面时，随事务发布租户、空间和场景 ID，SSE 订阅方据此重新查询。
        # 同一轮次的用户共享一个 run 键，单个用户变化也会重新序列化整页。
        # 调大页大小或并发上限前，需评估整页读写成本和 WATCH 冲突重试次数。
        ttl = RETENTION if run.get("finished_at") else None
        rid = run["task_id"]
        pipe.set(self.prefix + "run:" + rid, json.dumps(run), ex=ttl)
        if summary:
            pipe.set(self.prefix + "summary:" + rid, json.dumps(_summary(run)), ex=ttl)
        if notify:
            pipe.publish(
                self.channel,
                json.dumps(
                    [
                        run["tenant_id"],
                        run["workspace_id"],
                        run["scene_type_id"],
                    ]
                ),
            )

    def _membership(self, pipe, run):
        # 同时确认字段仍归该轮次所有、轮次仍在空间活跃集合中。单独存在的历史 run
        # 不能授权迟到的 Worker 写回。两个键也纳入当前事务的并发校验。
        field, active = self._field(run), self._scope(run) + ":active"
        pipe.watch(field, active)
        owner = pipe.get(field)
        return owner == run["task_id"], pipe.sismember(active, run["task_id"])

    def _remove(self, pipe, rid, run, *, owner=False, last=False):
        # 退出调度时仅删除仍归本轮所有的字段占位。最后一轮结束才清理空间共享的
        # 画像指纹，避免影响其他字段。正常终态保留历史，撤销或残缺的轮次则清理记录。
        pipe.zrem(self.prefix + "due", rid)
        if run:
            scope = self._scope(run)
            if owner:
                pipe.delete(self._field(run))
            pipe.srem(scope + ":active", rid)
            if last:
                pipe.unlink(scope + ":profiles")
            if run.get("finished_at"):
                return
            if run.get("page"):
                members = [f"{rid}:{user}" for user in run["page"]]
                pipe.zrem(self.prefix + "slots", *members)
                pipe.zrem(scope + ":slots", *members)
        pipe.delete(self.prefix + "run:" + rid, self.prefix + "summary:" + rid)

    def prepare(self, runs):
        # 在 PG 配置事务提交前，先检查本次保存涉及的所有字段，再一次性登记。
        # 任一字段已有活跃轮次就整批拒绝，避免保存失败后仅部分字段被占用。
        if not runs:
            return
        fields = [self._field(run) for run in runs]
        if len(set(fields)) != len(fields):
            raise BackfillConflict("同一场景字段不能重复登记回填任务")

        def register(pipe):
            stale = []
            for run, value in zip(runs, pipe.mget(fields), strict=True):
                if not value:
                    continue
                rid = value
                key = self.prefix + "run:" + rid
                pipe.watch(key)
                raw = pipe.get(key)
                old = json.loads(raw) if raw else None
                if old and not old.get("finished_at") and (self._membership(pipe, old))[1]:
                    return {"task_id": rid, "scene_type_id": run["scene_type_id"]}
                stale.append((rid, old or {**run, "task_id": rid}))
            now = _time(pipe)
            pipe.multi()
            for rid, old in stale:
                self._remove(pipe, rid, old)
            for run in runs:
                rid = run["task_id"]
                pipe.set(self._field(run), rid)
                pipe.sadd(self._scope(run) + ":active", rid)
                # 正常提交后 activate 会立即安排派发。若进程在提交后中断，
                # 到期时派发器会重新核对 PG 配置，再决定激活或撤销占位。
                pipe.zadd(self.prefix + "due", {rid: now + 10})
                self._save(pipe, run)

        conflict = self._transaction(register, *fields)
        if conflict:
            raise BackfillConflict(
                "场景字段回填任务处理中，请稍后重试",
                data={"conflicts": [conflict]},
            )

    def verify_prepared(self, run_ids):
        # 工作单元在 PG 提交前复查整批占位。此时若 Redis 状态丢失，阻止本次配置提交。
        if not run_ids:
            return
        keys = [self.prefix + "run:" + rid for rid in run_ids]

        def verify(pipe):
            for raw in pipe.mget(keys):
                if not raw:
                    return False
                run = json.loads(raw)
                if run["status"] != "preparing" or not all(self._membership(pipe, run)):
                    return False
            return True

        if not self._transaction(verify, *keys):
            raise BackfillUnavailable("字段回填占位已丢失，请重新保存")

    def get(self, run_id):
        # 派发器和 Worker 读取完整轮次快照。后续修改必须通过 change 重新校验。
        redis = self.client()
        value = redis.get(self.prefix + "run:" + run_id)
        return json.loads(value) if value else None

    def _mutate(self, rid, callback, *, expected_scope=None):
        # 对单个轮次执行前置校验。若 run 丢失，只能借助摘要定位并清理残留索引，
        # 摘要缺少用户页和规则，无法据此恢复执行。旧消息也不能删除新轮次的占位。
        key = self.prefix + "run:" + rid

        def change(pipe):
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
                            pipe.unlink(expected_scope + ":profiles")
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
            if missing or not owner or not member or run.get("finished_at"):
                last = member and pipe.scard(scope + ":active") == 1
                pipe.multi()
                self._remove(pipe, rid, run, owner=owner, last=last)
                return False
            return callback(pipe, run, scope)

        return self._transaction(change, key)

    def release_lock(self, key, token):
        # 派发锁可能已经过期并被另一个进程取得。比较令牌和删除必须放在同一事务中。
        def release(pipe):
            if pipe.get(key) == token:
                pipe.multi()
                pipe.delete(key)
            return True

        return self._transaction(release, key)

    def claim_due(self, token, limit=10, *, with_scores=False):
        # 按 due 的时间分数从早到晚挑选轮次，每次每个空间最多领取一轮。
        # 多看一些候选，减少同一空间的多条记录占满窗口。这里的 limit 按轮次计，
        # 用户数限制在 reserve 中执行。派发器还需要原分数，以便额度不足时恢复顺序。
        redis = self.client()
        due = self.prefix + "due"
        now = _time(redis)
        candidates = redis.zrangebyscore(
            due,
            "-inf",
            now,
            start=0,
            num=limit * 4,
            withscores=True,
        )
        picked, seen = [], set()
        for rid, score in candidates:
            result = self._claim_due(rid, token, score, seen)
            if result:
                workspace, claimed = result
                seen.add(workspace)
                if claimed:
                    picked.append((rid, workspace, score) if with_scores else (rid, workspace))
                    if len(picked) == limit:
                        break
        return picked

    def _claim_due(self, rid, token, score, seen):
        # 使用工作空间级的短租约避免重复派发。领取后暂时推迟到期时间，
        # 即使派发器中断，后续扫描也有机会接手。
        def claim(pipe, run, scope):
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
            now = _time(pipe)
            if pipe.exists(lock):
                pipe.multi()
                pipe.zadd(due, {rid: now + 0.1})
                return None

            # 此处只预查容量。preparing 仍需核对配置提交结果，即使当前没有用户额度。
            # 实际预占时 reserve 会在事务内重新核算全局和本空间可用名额。
            global_slots, local_slots = self.prefix + "slots", scope + ":slots"
            total = pipe.zcount(global_slots, f"({now}", "+inf")
            local = pipe.zcount(local_slots, f"({now}", "+inf")
            full = total >= self.settings.backfill_global_limit
            local_full = local >= self.settings.backfill_workspace_limit
            pipe.multi()
            if (full or local_full) and run["status"] != "preparing":
                if not full:
                    pipe.zadd(due, {rid: now + 1})
                if run.pop("blocked_since", None) is not None:
                    run.pop("blocked_count", None)
                    self._save(pipe, run, summary=False)
                return workspace, False
            pipe.set(lock, token, ex=25)
            pipe.zadd(due, {rid: now + 15})
            return workspace, True

        return self._mutate(rid, claim)

    def change(self, action, run_id, **payload):
        # 状态变更的统一入口。撤销占位和释放派发锁由 Redis 层直接处理，
        # 其余动作交给 BackfillRound 计算，事务成功后才向调用方返回结果。
        if action == "release_dispatch":
            key = self.prefix + "dispatch:" + payload["workspace"]
            return self.release_lock(key, payload["token"])

        def update(pipe, run, scope):
            if action == "abort":
                if run["status"] == "preparing":
                    last = pipe.scard(scope + ":active") == 1
                    pipe.multi()
                    self._remove(pipe, run_id, run, owner=True, last=last)
                return True
            slots = self.prefix + "slots", scope + ":slots"
            if action == "reserve":
                pipe.watch(*slots)
            now = _time(pipe)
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

    def _active_runs(self, scope):
        # 保存前查冲突和页面查进度共用此入口，preparing 阶段也需要阻止重复保存。
        active = scope + ":active"

        def snapshot(pipe):
            ids = list(pipe.smembers(active))
            if not ids:
                return []
            summaries = pipe.mget([self.prefix + "summary:" + rid for rid in ids])
            return list(zip(ids, summaries, strict=True))

        entries = self._transaction(snapshot, active)
        if not entries:
            return []
        # 用流水线批量检查 run 是否存在、due 分数和字段归属。正常查询只读取摘要，
        # 发现缺失或过期索引时才读取完整轮次，重新校验后修复摘要或清理占位。
        redis = self.client()
        records = []
        with redis.pipeline() as pipe:
            for rid, raw in entries:
                row = json.loads(raw) if raw else None
                records.append((rid, row))
                pipe.exists(self.prefix + "run:" + rid)
                pipe.zscore(self.prefix + "due", rid)
                if row:
                    pipe.get(self._field(row))
            checks = iter(pipe.execute())

        def repair(pipe, run, ns):
            pipe.multi()
            row = _summary(run)
            pipe.set(self.prefix + "summary:" + run["task_id"], json.dumps(row))
            pipe.zadd(self.prefix + "due", {run["task_id"]: now}, nx=True)
            return row

        now = _time(redis)
        rows = []
        for rid, row in records:
            exists, due = next(checks), next(checks)
            owner = next(checks) if row else None
            if not row or self._scope(row) != scope or not exists or due is None or owner != rid:
                row = self._mutate(rid, repair, expected_scope=scope)
            if row:
                rows.append(row)
        return rows

    def scoped_runs(self, tenant_id, workspace_id, *, active=False):
        # 冲突检查仅查活跃轮次。任务列表还需从 recent 取未过期的 ID，批量读取摘要。
        # 轮次可能在两次查询之间结束，以 task_id 去重并优先保留较新的终态。
        scope = f"{self.prefix}{tenant_id}:{workspace_id}"
        try:
            runs = self._active_runs(scope)
            if active:
                return runs
            redis = self.client()
            now = _time(redis)
            ids = redis.zrangebyscore(scope + ":recent", f"({now}", "+inf")
            if not ids:
                return runs
            values = redis.mget([self.prefix + "summary:" + value for value in ids])
            indexed = {run["task_id"]: run for run in runs}
            for value in values:
                if value:
                    run = json.loads(value)
                    if self._scope(run) == scope:
                        indexed[run["task_id"]] = run
            return list(indexed.values())
        except (RedisError, TimeoutError) as exc:
            raise BackfillUnavailable("字段回填状态暂不可用，请稍后重试") from exc

    def request_dispatch(self, publisher):
        # 配置提交或用户项结束时请求补派。两秒内的并发请求合并为一次唤醒，
        # 降低 memory_sweep_tasks 队列压力。错过的唤醒由 Celery Beat 周期扫描兜底。
        redis = self.client()
        if redis.set(self.prefix + "dispatch-wakeup", "1", nx=True, ex=2):
            publisher.dispatch_backfill()

    def reserve(self, run_id, *, capacity=None, broker_blocked=False, due_at=None):
        # 派发器传入本次扫描剩余的队列容量。按批次上限截断后交给 change 原子预占，
        # 返回本批可投递的用户 ID 和领取令牌，消息发送由 backfill_dispatch.py 负责。
        batch = self.settings.backfill_dispatch_batch
        messages = self.change(
            "reserve",
            run_id,
            token=uuid4().hex,
            lease=LEASE_SECONDS,
            max_attempts=MAX_ATTEMPTS,
            global_limit=self.settings.backfill_global_limit,
            workspace_limit=self.settings.backfill_workspace_limit,
            batch=batch if capacity is None else min(batch, capacity),
            blocked=broker_blocked,
            due_at=due_at,
            blocked_timeout=self.settings.backfill_blocked_timeout_seconds,
        )
        return messages or []

    @staticmethod
    def summary(run):
        # 将 Redis 中的字符串还原为业务代码使用的 UUID、时间和规则对象。
        # 既能解析查询用的精简摘要，也能解析 Worker 读取的完整 run。
        row = dict(run)
        for key in ("tenant_id", "workspace_id", "scene_type_id"):
            row[key] = UUID(row[key])
        if "target_rule_json" in row:
            row["target_rule"] = json.loads(row["target_rule_json"])
        row["memory_cutoff"] = datetime.fromisoformat(row["memory_cutoff"])
        row["submitted_at"] = datetime.fromisoformat(row["submitted_at"])
        if row.get("finished_at") is not None:
            row["finished_at"] = datetime.fromtimestamp(row["finished_at"], UTC)
        return SimpleNamespace(**row)
