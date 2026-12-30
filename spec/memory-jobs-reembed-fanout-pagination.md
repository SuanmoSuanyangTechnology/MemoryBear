# memory-jobs 重嵌入扇出分页化设计

## 背景

`ReembedService.run_job` 的扇出目前把工作空间内所有活跃 end_user 一次性物化到内存：

- `PostgresReembedJobStore.start_job_running` 用 `.all()` 读出全部活跃 end_user id；
- `inventory_end_users` 基于整份 id 列表聚合，结果累积成覆盖全部用户的 `counts` / `node_counts` dict；
- `ensure_job_users` 用整份 `node_counts` 拼多值 INSERT（已按 1000 行分批）；
- `claimable_end_users` 用 `.all()` 取出全部待派发用户并逐个 publish。

上述结构均为 O(工作空间 end_user 数)。用户规模达到百万级时，字符串列表、dict、tuple 等同时驻留会产生数百 MB 级内存峰值，存在 OOM 风险。原 65535 参数报错只是暴露了这一全量物化链路，分批 INSERT 只限制了单条 SQL 的参数数量，没有限制驱动进程的总内存。

## 目标

- 扇出过程中任意时刻常驻内存只与页大小相关，不随工作空间 end_user 总数线性增长。
- 保持既有语义：任务 `pending/running -> running` 的原子转换、`started_at` 不覆盖、按用户行的幂等写入（`ON CONFLICT DO NOTHING`）、心跳续期与失败清理、计数刷新、待派发用户的逐个 publish、返回结果字段。
- 分批写入仍须远低于 PostgreSQL 单条语句 65535 个绑定参数的上限。

## 非目标

- 不改变 API 侧 `memory_reembed_service` / `memory_reembed_orchestrator` 的扇出实现。
- 不改变 per-end_user 重建流程、`claim_end_user` / `start_job_user` 等 CAS 状态机。
- 不改变 jobs / job_users 表结构与索引。

## 设计

### 1. 端口（`src/application/ports/reembed.py`）

新增模块常量 `REEMBED_FANOUT_PAGE_SIZE = INVENTORY_CHUNK_SIZE`（5000），作为活跃用户读取页与待派发用户读取页的默认上限；与 Neo4j/ES inventory 内部 chunk 大小保持一致。

`ReembedJobStore` 协议调整：

- `start_job_running(job_id) -> bool`：只负责在单个事务内将活跃任务置为 `running`（`started_at` 使用 `coalesce` 保留首次值），返回是否成功转换；不再读取用户。
- `active_end_user_page(workspace_id, *, after_end_user_id, limit) -> list[str]`：按 `end_users.id` 升序 keyset 分页读取活跃 end_user id。`after_end_user_id` 为空表示第一页；游标无效时抛 `ValueError`，避免静默重扫。
- `ensure_job_users(job_id, node_counts) -> int`：语义收敛为“写入一页 job_user 行并返回实际插入行数”，内部仍按 1000 行拆批；不再在此方法内刷新任务计数。
- `claimable_end_users_page(job_id, *, max_attempts, stale_before, after_end_user_id, limit) -> list[str]`：按 `end_user_id` 升序 keyset 分页读取待派发用户（pending、未耗尽次数的 failed、超过 stale 时间的 running），替代无上限的 `claimable_end_users`。

### 2. 仓储（`src/infrastructure/persistence/postgres/reembed_repository.py`）

- `active_end_user_page`：`SELECT id FROM end_users WHERE workspace_id = :w AND is_active ORDER BY id LIMIT :limit`；非首页附加 `id > :cursor`（字符串游标经 `_as_uuid` 还原为 UUID 比较）。查询使用独立短事务，不持有长游标。
- `claimable_end_users_page`：在既有 where 条件基础上附加 `end_user_id > :cursor`，`ORDER BY end_user_id ASC LIMIT :limit`，使用独立短事务。
- `start_job_running`：删除原先的 `select(EndUser.id)...all()`，只保留任务状态 update，返回 `rowcount > 0`。
- `ensure_job_users`：保留已有的 `_ENSURE_JOB_USERS_BATCH_SIZE = 1000` 分批保护和 `ON CONFLICT (job_id, end_user_id) DO NOTHING`，去掉方法内的计数查询与 `memory_reembed_jobs` 更新，返回值改为累计 `rowcount`。

### 3. 服务扇出（`src/application/reembed/service.py`）

`run_job` 的扇出改为三段流水线，均在现有 `claim_job` 归属与心跳/清理框架内：

1. **启动**：调用 `start_job_running(job_id)`。返回 `False` 表示任务已不在活跃状态（快照之后被其他 worker 收尾或删除）：记录跳过日志并直接返回 `SKIPPED`（`reason=job_not_active`），不读取用户页、不刷新计数、不执行终止收尾；也不清理 job 级心跳键（该方法不校验 owner，可能属于正在收尾的其他 worker）。
2. **分页 inventory + 写入**：以 `after_end_user_id=None` 开始循环：
   - 读取一页活跃用户；空页结束，满页继续，短页结束。
   - 每页在读取活跃用户之前与调用 inventory 之前各续期一次 `state.touch_job_heartbeat(job_id)`，避免首页查询或慢 inventory 期间被 reconciler 误判。
   - 对该页调用对应存储（RAG 用 `rag_store`，图存储用 `node_store`）的 `inventory_end_users(page)`，过滤出 `total > 0` 的 `page_counts`，随即释放原始 `counts`。
   - 若 `page_counts` 非空，调用 `ensure_job_users(job_id, page_counts)` 写入该页；`with_nodes` 累计的是扫描到的“有节点用户数”（不取 INSERT 返回值：重派发时行已存在导致插入数为 0，但这些用户仍需要派发），同时用于日志与返回结果；`active_end_users` 用于日志。
   - 循环变量只保留当前页与游标，不保留历史页。
3. **计数、派发与收尾**：
   - 全量扫描结束后 `touch_job_heartbeat` 并调用一次 `refresh_job_counters`（整个扇出只做一次聚合查询），读取实际 job_user 行数 `total_rows`。
   - 仅当 `with_nodes == 0` 且 `total_rows == 0`（本次未写入任何行且库中也没有历史行）：清理心跳、`_finalize_job_if_complete(allow_empty=True)`，返回 `NOTHING_TO_DO`。
   - 若 `with_nodes == 0` 但 `total_rows > 0`（此前部分失败的扇出或派发失败遗留了待处理行）：不提前返回，继续执行 `fail_stale_job_users` 与派发流程，返回 `total_end_users=total_rows`；否则这些历史行永远不会被派发，作业无法收敛。
   - 否则（`with_nodes > 0`）继续执行 `fail_stale_job_users`。
   - 按 `claimable_end_users_page` 逐页读取并逐个 `publish_reembed_end_user`；每页读取前续期心跳；累计尝试派发数 `dispatched` 与失败数 `failed_dispatches`；每页结束即释放该页列表。游标推进后，发布失败或后续处理失败（attempts 未耗尽）的行不在本轮 fan-out 内重试，由 reconciler 兜底。
   - 存在派发失败时保持原行为：记录错误并 `clear_job_heartbeat`，让 reconciler 重新扫描。
   - 返回 `DISPATCHED`、`total_end_users=with_nodes`、`dispatched=尝试派发总数`。

启动成功后的第 2、3 段包裹在 try/except 中：任何异常记录 `fan-out failed`、清理心跳并向上抛出，最终 `finally` 释放 job claim。

### 4. 一致性与失败恢复

- 每页 `ensure_job_users` 是独立事务；若中途失败，已写入的 job_user 行保留且任务仍为 `running`，心跳清理后 reconciler 会重新派发 `run_job`，再次分页时依赖唯一约束 `ON CONFLICT DO NOTHING` 幂等补齐剩余行并统一刷新计数。
- 分页读取使用 keyset 游标，不依赖 OFFSET；扫描期间新增/停用用户可能导致名单与起始快照略有差异，但不会重复或遗漏已扫描区间内的活跃用户；最终任务以 `memory_reembed_job_users` 行为权威状态。
- 派发页按 `end_user_id` 稳定排序；某行在扫描期间状态变化而不满足条件时会被跳过，后续由 reconciler 兜底，与原先一次性快照后再派发的语义一致。

### 5. 内存上界

任一时刻驻留的数据为：一页活跃用户 id（≤ `REEMBED_FANOUT_PAGE_SIZE`）、该页 `counts` 与 `page_counts` 两个小 dict、`ensure_job_users` 内部 ≤1000 行批次、一页待派发 id；与工作空间 end_user 总数无关。

## 测试

在 `memory-jobs/tests/test_reembed_fanout.py` 使用内存 fake 覆盖：

- 多页活跃用户时按游标逐页 inventory、按页写入、原始 counts 过滤、每页恰好写入一次、`refresh_job_counters` 只调用一次；
- 最终 `claimable_end_users_page` 多页派发、逐用户 publish、返回计数正确；
- 全部页无节点时走 `NOTHING_TO_DO` 且不派发；
- 本次扫描无节点但库中已有可认领行时，仍逐页派发已有行并返回 `DISPATCHED`；
- 派发失败时清理心跳并仍继续派发其余用户；
- `start_job_running` 返回 `False` 时提前返回 `SKIPPED`，不读取用户页、不刷新计数且不执行收尾；
- 派发失败项不会在同一次游标遍历中重试，留给 reconciler 兜底。
