"""One page of a backfill round. Rebuild from Redis on every optimistic retry."""

# 状态计算：根据当前轮次及用户项的快照计算状态流转、租约和进度变化，不直接访问 Redis。

# 一个 run 表示某个场景字段的一次回填，例如修改“退款原因”后触发的 update。
# 一个 item 表示本轮对一个用户的处理。run 累计跨页进度，page 只保存当前页的用户项。
#
# 轮次通常经历 preparing → pending → running → completed / failed。
# 用户项通常经历 pending → queued → running → terminal，重试时可回到 pending。
# terminal 表示该用户无需再调度，具体结果由 completed、skipped 或 failed 记录。
import json

from src.infrastructure.field_backfill.records import Record


class BackfillRound:
    # 每次由 BackfillState 传入最新的 Redis 快照和时间。这里只在内存中修改 run，
    # 并收集需要释放或续期的名额、用户结果和通知。事务冲突时可丢弃整次计算并重做。
    def __init__(self, run: Record, now: float) -> None:
        self.run = run
        self.now = now
        self.next_dispatch: float | None = None
        self.notify = False
        self.refresh_summary = False
        self.released: set[str] = set()
        self.leases: dict[str, float] = {}
        self.results: dict[str, dict[str, str | None]] = {}

    def _count(self, item: Record, result: str, reason: str | None) -> None:
        # 只在用户项进入终态时累计一次。重试期间保留的抽取结果和画像基线此时可清除，
        # BackfillState 会把每个用户的结果和原因单独写入有过期时间的 item 键。
        self._reset_blockage()
        item["state"] = "terminal"
        item.pop("facts_json", None)
        item.pop("baseline_json", None)
        self.run[result + "_count"] += 1
        self.results[item["user"]] = {"status": result, "reason": reason}
        self.refresh_summary = True
        if result == "failed":
            self.notify = True

    def _advance(self, delay: float = 0) -> None:
        # 当前页仍有等待、排队或执行中的用户时，保留整页供下一次派发检查。
        # 全页结束后清空 page，派发器才会沿游标读下一页。空页也可能只是没有匹配用户。
        run = self.run
        self.next_dispatch = self.now + delay
        if any(item["state"] != "terminal" for item in run["page"].values()):
            return
        run["page"] = {}
        self.refresh_summary = True
        if run["scan_done"]:
            # 扫描结束且本页已处理完才能结束轮次。跳过不算失败，扫描失败等轮次级
            # 错误则即使没有登记任何用户，也必须通过 result_reason 体现。
            failed = run["failed_count"] or run.get("result_reason")
            run["status"] = "failed" if failed else "completed"
            run["finished_at"] = self.now
            self.notify = True

    def _invalidate(self, reason: str) -> None:
        # 存储来源改变或扫描无法继续时，保留已有终态，释放其余用户的名额并停止翻页。
        for item in self.run["page"].values():
            if item["state"] != "terminal":
                self.released.add(item["user"])
                self._count(item, "failed", reason)
        self.run.update(scan_done=True, result_reason=reason)
        self._advance()

    def change(
        self, action: str, args: Record, quota: int = 0
    ) -> bool | str | list[dict[str, str]]:
        # preparing 阶段只允许准备失败的退避处理，不允许派发和执行。
        # 原子核对状态，避免 Enterprise 已激活后，迟到的准备失败误计入正常轮次。
        run = self.run
        if action == "prepare_failed":
            return run["status"] == "preparing" and self._scan(action, args)
        if run["status"] == "preparing":
            return False
        if action == "invalidate":
            self._invalidate(args["reason"])
            return True
        if action in {"page", "scan_failed"}:
            if run["page"] or run["scan_done"]:
                return False
            return self._scan(action, args)
        if action == "reserve":
            return self._reserve(args, quota)
        if action == "finish_dispatch":
            return self._finish_dispatch(args)
        return self._change_item(action, args)

    def _scan(self, action: str, args: Record) -> bool:
        # 派发器在事务外读取 PG。若另一派发器已推进游标，丢弃迟到的查询结果，
        # 避免同一批用户重复登记。扫描结束前，user_count 只表示累计已登记人数。
        run = self.run
        if action == "page":
            if run["cursor"] != args["cursor"]:
                return False
            run["page"] = {
                user: dict(item, state="pending", attempts=0, at=self.now)
                for user, item in args["page"].items()
            }
            run.pop("scan_failures", None)
            # Enterprise 也可能先行激活；首次成功扫描后清除遗留的准备计数。
            run.pop("prepare_failures", None)
            run.update(cursor=args["next_cursor"], scan_done=args["scan_done"])
            run["user_count"] += len(run["page"])
            self.refresh_summary = self.notify = True
        else:
            # 准备校验或读取本页失败时复用指数退避；两阶段分别计数，避免激活后继承失败次数。
            # 默认首次失败等待 5 秒、第二次等待 10 秒，第三次进入失败终态并释放字段。
            counter = "prepare_failures" if action == "prepare_failed" else "scan_failures"
            failures = run[counter] = run.get(counter, 0) + 1
            if failures >= args["max_attempts"]:
                self._invalidate("scan_failed")
            else:
                self.next_dispatch = self.now + 5 * 2 ** (failures - 1)
        return True

    def _reset_blockage(self) -> None:
        # 用户处理有进展或队列恢复后，下一次连续阻塞从头计时。
        self.run.pop("blocked_since", None)
        self.run.pop("blocked_count", None)
        self.run.pop("publish_blocked", None)

    def _blocked_delay(self, timeout: int) -> float | None:
        # 队列深度阻塞和实际发布异常复用同一时间预算、退避及终态释放机制。
        start = self.run.setdefault("blocked_since", self.now)
        remaining = timeout - (self.now - start)
        if remaining <= 0:
            self._invalidate("dispatch_blocked")
            return None
        count = self.run["blocked_count"] = min(5, self.run.get("blocked_count", 0) + 1)
        return min(remaining, 60, 5 * 2 ** (count - 1))

    def _finish_dispatch(self, args: Record) -> bool:
        # 只撤回仍由本批令牌占用的 queued 用户；若消息实际已被领取，不影响正在执行的 Worker。
        changed = False
        if args["published"] and "blocked_since" in self.run:
            self._reset_blockage()
            changed = True
        for message in args["unsent"]:
            item = self.run["page"].get(message["user"])
            if item and item["state"] == "queued" and item.get("token") == message["token"]:
                self.released.add(item["user"])
                item.update(state="pending", at=self.now)
                item.pop("token", None)
                changed = True
        if not changed:
            return False
        if args.get("blocked"):
            pending = any(item["state"] == "pending" for item in self.run["page"].values())
            in_flight = any(
                item["state"] in {"queued", "running"} for item in self.run["page"].values()
            )
            if pending and not in_flight:
                # 深度探测成功不代表发布成功：保留连续发布失败的计时，直到实际恢复。
                self.run["publish_blocked"] = True
                delay = self._blocked_delay(args["blocked_timeout"])
                if delay is not None:
                    self._advance(delay)
                return True
        if args["unsent"]:
            self._advance(5 if args.get("blocked") else 0)
        return True

    def _delivery_failed(self, item: Record, limit: int, reason: str) -> None:
        # 已投递但排队到期仍无人领取才消耗投递次数；明确发布失败由轮次级退避处理。
        # Worker 真正领取后才增加执行次数 attempts。
        failures = item["delivery_failures"] = item.get("delivery_failures", 0) + 1
        if failures >= limit:
            self._count(item, "failed", reason)
        else:
            item.update(state="pending", at=self.now + 5 * 2 ** (failures - 1))

    def _lease(self, item: Record, seconds: int) -> None:
        # queued 和 running 的 at 是租约截止时间，需同步到全局和空间两份 slots。
        # 回到 pending 后，at 改为允许再次派发的最早时间。
        item["at"] = self.now + seconds
        self.leases[item["user"]] = item["at"]

    def _reserve(self, args: Record, quota: int) -> list[dict[str, str]]:
        # 先处理过期租约，再从当前页挑出可投递的用户。若 200 人都待处理且额度为 20，
        # 只将 20 人改为 queued，其余继续等待。Redis 提交成功后派发器才发送消息。
        messages = []
        waiting = in_flight = False
        for item in self.run["page"].values():
            user = item["user"]
            if item["state"] in {"queued", "running"} and item["at"] <= self.now:
                self.released.add(user)
                if item["state"] == "queued":
                    self._delivery_failed(item, args["max_attempts"], "delivery_expired")
                elif item["attempts"] >= args["max_attempts"]:
                    self._count(item, "failed", "lease_expired")
                else:
                    item["state"] = "pending"
            if item["state"] == "pending" and item["at"] <= self.now:
                if quota > 0:
                    # 每次重新派发都换 token，旧消息即使迟到也无法领取或写回。
                    item.update(state="queued", token=args["token"] + ":" + user)
                    self._lease(item, args["lease"])
                    messages.append({"user": user, "token": item["token"]})
                    quota -= 1
                else:
                    waiting = True
            if item["state"] in {"queued", "running"}:
                in_flight = True

        # 只有队列持续阻塞、有用户可派发且没有在途任务时才计时。
        # 正常等待额度或仍有 Worker 在写回时，不能因整个轮次耗时长而判失败。
        # blocked_timeout 默认 30 分钟，期间逐步延长检查间隔，最长每 60 秒检查一次。
        delay = 5
        if args.get("blocked") and waiting and not in_flight:
            blocked_delay = self._blocked_delay(args["blocked_timeout"])
            if blocked_delay is None:
                return []
            delay = blocked_delay
        else:
            if not self.run.get("publish_blocked"):
                self._reset_blockage()
            if waiting and not in_flight:
                delay = 0
        self._advance(delay)
        # 领取时暂时推迟了 due。共享额度被其他空间用完时恢复原排队时间，避免反复排到队尾。
        if delay == 0 and args.get("due_at") is not None:
            self.next_dispatch = float(args["due_at"])
        return messages

    def _change_item(self, action: str, args: Record) -> str | bool:
        # 用户、领取令牌、租约和当前状态必须同时匹配，防止重复消费或旧 Worker 重复计数。
        item = self.run["page"].get(args["user"])
        if not item or item.get("token") != args["token"] or item["at"] <= self.now:
            return False
        expected = "queued" if action == "claim" else "running"
        if item["state"] != expected:
            return False
        if action == "claim":
            # 首个用户被领取时，整轮从等待转为处理中。返回快照供 Worker 复用上次抽取结果。
            item.update(state="running", delivery_failures=0, attempts=item["attempts"] + 1)
            self._lease(item, args["lease"])
            if self.run["status"] == "pending":
                self.run["status"] = "running"
                self.refresh_summary = self.notify = True
            return json.dumps(item)
        if action == "write":
            # PG 写回前再次校验领取，并保存抽取结果与合并前的画像基线。
            # 此处只续租并授权写回，实际写入由 memory-jobs 在画像行锁内完成。
            item["facts_json"] = args["facts_json"]
            if "baseline_json" in args:
                item["baseline_json"] = args["baseline_json"]
            self._lease(item, args["lease"])
            return True

        self.released.add(item["user"])
        if action == "finish":
            # Worker 已判断异常能否重试。可重试时延后派发，否则计入终态并检查能否翻页。
            if args["retry"]:
                item.update(state="pending", at=self.now + 5 * 2 ** (item["attempts"] - 1))
            else:
                self._count(item, args["result"], args.get("reason"))
            self._advance()
        else:
            raise ValueError(f"Unknown backfill action: {action}")
        return True
