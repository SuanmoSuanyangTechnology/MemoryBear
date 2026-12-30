# memory-jobs 队列说明

本文说明 memory-jobs 当前拥有的 Celery 队列、每个队列承载的任务，以及部署要求。

队列名与「任务名 → 队列」的路由表**不在本服务硬编码**，而是来自共享契约
`task-bridge-sdk[mem-router]` 的 `task_bridge.mem_router`
（`TaskName` / `QueueName` / `TASK_ROUTES`）。memory-profile 与 API 用同一份契约投递，
改一边不改另一边会在测试里直接失败。

本服务同步代码中的相关位置：

| 内容 | 位置 |
|------|------|
| 队列枚举 `QueueName`、任务枚举 `TaskName`、`TASK_ROUTES` | `packages/task-bridge-sdk/src/task_bridge/mem_router.py` |
| 入站任务清单（任务名 → handler） | `memory-jobs/src/interfaces/tasks/registry.py` |
| Celery 应用的队列声明、优先级、路由 | `memory-jobs/src/celery_app.py` |
| beat 定时条目（唯一登记处） | `memory-jobs/src/interfaces/tasks/schedules.py` |
| k8s 部署清单（每个队列一个 Deployment） | `memory-jobs/deploy/k8s/worker.yaml` |

---

## 1. 总览

| 队列 | 作用 | 部署 worker（k8s） | 池 / 并发 |
|------|------|--------------------|-----------|
| `memory_jobs_tasks` | 默认工作队列：生成、工作空间扇出、周期扫描、GDS 计算、场景社区增量计算、元数据迁移扫描 | `memory-jobs-worker` | threads / 100 |
| `memory_admission_tasks` | 调度准入：唤醒工作单元、发布下一步工作、收尾 attempt、恢复扫描 | `memory-jobs-admission` | threads / 32 |
| `memory_projection_tasks` | storage-outbox 投影与保留期清理（Neo4j → Elasticsearch） | `memory-jobs-projection` | threads / 8 |
| `memory_sweep_tasks` | 轻量派发扫描：兜底写入扫描、GDS scan、场景社区 scan | `memory-jobs-sweep` | threads / 2 |
| `memory_graph_tasks` | 图写入：消息 → 图谱抽取（LLM 萃取、嵌入、Neo4j 提交） | `memory-jobs-graph` | threads / 32 |
| `metadata_migration_tasks` | 元数据迁移的实际执行单元（仅 `metadata_migration.do`） | 需单独部署（清单未包含） | threads |

设计原则：**每个队列按职责拆开，各自的 worker 独立部署**，避免周期扫描或协调单元排在他们服务的任务后面。
同一镜像可启动多个 worker，每个 worker 通过 `--queues=<queue>` 只消费一个队列。

---

## 2. 按队列展开

### 2.1 `memory_jobs_tasks` —— 默认工作队列

本服务的默认队列（`JOBS_TASK_DEFAULT_QUEUE`，默认值 `QueueName.MEMORY_JOBS`）。
凡是路由表里没有特殊归属的任务都落在这里，也是 beat 条目的默认队列。

承载的任务：

| 任务名 | 作用 |
|--------|------|
| `memory_jobs.health.ping` | 冒烟/探针任务：在 worker 进程内探测各依赖，不访问 DB/LLM |
| `memory_jobs.prediction_report.render_pdf` | 预测报告按需渲染并上传，结果仅含文件 ID 和任务 ID。与 memory-enterprise 共用 broker 和结果后端。先更新本队列全部 worker，再更新生产者 |
| `memory_jobs.profile_cache.generate` | 单用户的洞察 + 摘要缓存生成（用户可能同步等待，投递方用 `INTERACTIVE` 优先级） |
| `memory_jobs.profile_cache.generate_workspace` | 把一个工作空间扇出成多个 `profile_cache.generate` 单元（只做枚举与派发） |
| `memory_jobs.profile_cache.scan` | 周期扫描过期缓存并派发刷新单元（夜间 beat） |
| `memory_jobs.interest_distribution.generate` | 单用户兴趣分布生成（有总预算，失败降级为空结果） |
| `memory_jobs.interest_distribution.init_for_users` | dashboard 预热：为列表中尚无缓存的用户各排一个生成单元 |
| `memory_jobs.memory_increment.write_total` | `POST /api/dashboard/total_memory` 触发，统计单个工作空间的记忆总量并追加到 `memory_increments` |
| `memory_jobs.emotion_stats.sync_for_user` | 按北京日期同步单用户最近 24 或 48 小时的完整日情绪明细，写入 PG `dialogue_emotion_raw` |
| `memory_jobs.gds_topology.compute` | 单用户的 GDS 拓扑计算 |
| `memory_jobs.dashboard.rag_profile_generate` | dashboard 的 RAG 画像生成 |
| `memory_jobs.emotion.suggestions_generate` | 情绪建议生成 |
| `memory_jobs.forgetting.trigger` | 遗忘触发（记忆遗忘流程） |
| `memory_jobs.working_memory.detail_generate` | 工作记忆的对话详情生成 |
| `memory_jobs.scene_community.incremental` | 场景社区增量计算 |
| `memory_jobs.metadata_migration.scan` | 元数据迁移扫描（真正执行单元 `do` 在专用队列） |
| `memory_jobs.reembed.run_job` | 存量向量重算驱动：自检、维度探测、枚举 end_user 并扇出 |
| `memory_jobs.reembed.end_user` | 单个 end_user 的存量向量重算（图侧或 RAG 侧） |
| `memory_jobs.expired_end_user.delete` | 软删单个过期临时终端身份，由 `expired_end_user.scan` 派发 |
| `memory_jobs.draft_data.clean` | 清理单个草稿终端用户：先软删 PG，再删 Neo4j 节点并写 outbox delete，由 `draft_data.scan` 派发 |

特点：

- 声明时带 `x-max-priority=9`，是优先级真正生效的队列：用户的同步请求用 `INTERACTIVE(9)`，
  内部批量用 `NORMAL(5)`，周期扫描用 `BACKGROUND(0)`。

`memory_jobs_fast_tasks` 承载同一批 I/O 密集型单消息单元：`write.fast`（1 条消息 →
1 个 Dialogue 节点）和 `write.rag`（1 条消息 → 1 个 ES 文档）。两者都由
memory-profile 投递。

图写 `write.graph` 已拆到专属的 `memory_graph_tasks`（见 2.6），不再与生成类任务共用
线程池。

- 队列内包含 LLM 等待型任务（缓存/兴趣/画像生成），所以默认 worker 用线程池
  `--pool=threads --concurrency=100`，让等待模型的时间可以重叠。

### 2.2 `memory_admission_tasks` —— 调度准入队列

承载 `task_bridge.mem_admission` 准入层的协调单元。这些单元只做「唤醒 / 发布 / 收尾」，
本身不跑重活，因此必须排在它们所准入的工作**前面**，不能与工作队列共用一个线程池。

| 任务名 | 作用 |
|--------|------|
| `memory_jobs.admission.dispatch` | 推进一个已准入单元一步：生产者唤醒（带 `unit_key`）或前一 attempt 完成（带 `task_id`）时发布下一步工作 |
| `memory_jobs.admission.recover` | 周期恢复扫描：过期死亡 attempt、唤醒「有排队工作但空闲」的单元 |

特点：

- `admission.dispatch` 是至少一次语义（可能重复到达，也可能不到），用例幂等，恢复扫描兜底。
- `admission.recover` 是 beat 条目，路由到本队列，优先级 `BACKGROUND`。
- 单元都是短 Redis/Celery 调用，部署并发 32，资源占用小。

### 2.3 `memory_projection_tasks` —— storage-outbox 投影队列

负责 storage-outbox 的消费与清理。每条事件要回读 Neo4j、写 Elasticsearch，
所以给它独立的少量线程，既不让投影突发抢走面向用户的写入线程，也不让记忆任务积压拖慢 outbox 排空。

| 任务名 | 作用 |
|--------|------|
| `memory_jobs.outbox.projection` | beat 每几秒一次：租约一批 outbox 事件并投影到 Elasticsearch |
| `memory_jobs.outbox.cleanup` | 每日保留期清理：删除已处理/已失败且超过保留窗口的 outbox 行 |

特点：

- 投影不靠 worker 重试：重试预算记在 outbox 行上（原地三次），租约由 PostgreSQL 保证多实例不重复投影。
- 两个条目共用 `JOBS_OUTBOX_PROJECTION_ENABLED` 开关：只开一个会导致表无限增长或删掉别的服务还依赖的行。
- 部署建议 8 线程：单批本身串行，beat 频率已限制供给量。

### 2.4 `memory_sweep_tasks` —— 轻量派发扫描队列

这里的周期任务**只枚举状态并派发其它单元**，不跑 LLM，也不直接执行重活。
独立小 worker（2 线程）保证扫描节奏不受 LLM 工作队列积压影响，扫描也不会占用用户写入的线程。

| 任务名 | 作用 |
|--------|------|
| `memory_jobs.emotion_stats.scan` | 按 `write_time` 扫描 49 小时内活跃用户，派发 `emotion_stats.sync_for_user` |
| `memory_jobs.gds_topology.scan` | 周期扫描需要做 GDS 拓扑计算的用户，派发 `gds_topology.compute` |
| `memory_jobs.scene_community.scan_pending` | 每日扫描待处理的场景社区数据，派发 `scene_community.incremental` |
| `memory_jobs.write.flush_conversation` | 兜底写入扫描：找出滑动窗口未填满的会话，通过 dispatch admission 准入其待写图数据（被准入的单元由 `memory_jobs.write.graph` 在图写入 worker 执行） |
| `memory_jobs.reembed.scan` | 重算对账：终结核验已跑完的 job，并重新派发扇出丢失或 worker 已死的 job |
| `memory_jobs.expired_end_user.scan` | 每日扫描超过空间保留期与宽限期的临时终端身份，派发 `expired_end_user.delete` |
| `memory_jobs.draft_data.scan` | 每日扫描关联宿主用户的活跃草稿终端用户，派发 `draft_data.clean` |

特点：

- 错过的扫描无需要重放：下一次运行会重新枚举同样的状态，因此 beat 条目带 `expires`，
  积压的旧消息可直接丢弃。
- 上述条目都是 `BACKGROUND` 优先级。

### 2.5 `metadata_migration_tasks` —— 元数据迁移执行队列

`TASK_ROUTES` 对 `memory_jobs.metadata_migration.do` 做了显式覆盖，把它单独路由到这个队列；
扫描任务 `metadata_migration.scan` 仍在 `memory_jobs_tasks` 上。

- 迁移按用户逐个执行、耗时长，单独一个队列避免阻塞常规记忆工作。
- 默认 `JOBS_METADATA_MIGRATION_ENABLED=false`；开启前需要部署消费
  `--queues=metadata_migration_tasks` 的 worker（`worker.yaml` 未包含该 Deployment）。
- 没有任何 worker 消费时，被路由到该队列的消息只会在 broker 里堆积。

### 2.6 `memory_graph_tasks` —— 图写入队列

`write.graph`（`memory_jobs.write.graph`）是图写链路最重的单元：LLM 抽取、实体去重、
嵌入与 Neo4j 提交。它单独占用一个队列与 worker，避免与用户同步等待的生成类任务互相抢线程。

| 任务名 | 作用 |
|--------|------|
| `memory_jobs.write.graph` | 一条消息的图写入：抽取 → 去重/嵌入 → Neo4j 提交 → 投影事件 |

- 派生方 memory-profile 通过 dispatch admission 投递，`WriteTaskRule` 显式携带
  `memory_graph_tasks` 队列。
- 优先级走 `NORMAL(5)`；队列同样以 `x-max-priority=9` 声明。
- 未部署消费该队列的 worker 时，消息只会在 broker 中堆积；默认容器 CMD 只消费
  `memory_jobs_tasks`，图写必须单独部署 `--queues=memory_graph_tasks` 的 worker。
- **滚动升级顺序**：旧版 memory-jobs 的 admission worker 不认识 `memory_graph_tasks`，
  派发时会自动声明成不带 `x-max-priority` 的队列，与新版 worker 带优先级的声明冲突
  （`PRECONDITION_FAILED`）。因此先完成 memory-jobs（含图写 worker 与 admission worker）
  的升级，再升级 memory-profile；如果新旧 admission worker 必然重叠，先暂停图写投递。

---

## 3. 任务到队列的完整路由

`TASK_ROUTES` 由 `mem_router._queue_for()` 生成，几组特殊集合决定归属：

```text
memory_admission_tasks   ← admission.dispatch, admission.recover
memory_projection_tasks  ← outbox.projection, outbox.cleanup
memory_sweep_tasks       ← emotion_stats.scan, scene_community.scan_pending, gds_topology.scan, write.flush_conversation, reembed.scan, expired_end_user.scan, draft_data.scan
memory_jobs_fast_tasks   ← write.fast, write.rag
memory_graph_tasks       ← write.graph
metadata_migration_tasks ← metadata_migration.do（显式覆盖）
memory_jobs_tasks        ← 其余全部（默认）
```

注意：共享契约里还声明了 `write.ingest` 与
`reflection.*`（Layer2、dedup、retry、workspace、run）等任务名，但**当前开源分支的
`registry.py` 没有注册这些 handler**。它们按默认规则路由到 `memory_jobs_tasks`；
在 handler 注册之前，生产方不应投递这些任务。

`write.fast`、`write.rag` 与 `write.graph` 已注册：前两者按 `_FAST_TASKS` 路由到
`memory_jobs_fast_tasks`，`write.graph` 按 `_GRAPH_TASKS` 路由到 `memory_graph_tasks`。
图写是整条写入链最重的单元（LLM 萃取），独立队列与 worker 保证它既不阻塞生成类任务，
也不被生成类任务阻塞。

---

## 4. beat 定时条目的队列归属

所有 beat 条目登记在 `schedules.py`，`DEFAULT_BEAT_QUEUE = memory_jobs_tasks`，
显式指定队列的条目如下：

| beat key | 任务 | 队列 | 默认节奏 |
|----------|------|------|----------|
| `profile-cache-scan` | `profile_cache.scan` | `memory_jobs_tasks`（默认） | 每日 18:00 UTC |
| `metadata-migration-scan` | `metadata_migration.scan` | `memory_jobs_tasks`（默认） | 每 60 分钟 |
| `scan-emotion-stats` | `emotion_stats.scan` | `memory_sweep_tasks` | 每日 17:00 UTC（北京时间次日 01:00） |
| `run-gds-topology-score` | `gds_topology.scan` | `memory_sweep_tasks` | 每 60 分钟 |
| `scene-community-scan-pending` | `scene_community.scan_pending` | `memory_sweep_tasks` | 每日 20:00 UTC |
| `flush-conversation` | `write.flush_conversation` | `memory_sweep_tasks` | 每 60 秒 |
| `admission-recover` | `admission.recover` | `memory_admission_tasks` | 每 `JOBS_ADMISSION_RECOVER_INTERVAL_SECONDS`（默认 15 秒） |
| `outbox-projection` | `outbox.projection` | `memory_projection_tasks` | 每 `OUTBOX_SCAN_INTERVAL_SECONDS`（默认 5 秒） |
| `outbox-cleanup` | `outbox.cleanup` | `memory_projection_tasks` | 每日 `JOBS_OUTBOX_CLEANUP_HOUR`:00 |
| `scan-reembed-jobs` | `reembed.scan` | `memory_sweep_tasks` | 每 5 分钟 |
| `scan-expired-end-users` | `expired_end_user.scan` | `memory_sweep_tasks` | 每日 `EXPIRED_END_USER_SCAN_HOUR`:`EXPIRED_END_USER_SCAN_MINUTE`（默认 17:00 UTC） |
| `draft-data-clean` | `draft_data.scan` | `memory_sweep_tasks` | 每日 `DRAFT_DATA_CLEAN_HOUR`:00（默认 16:00 UTC） |

beat 只负责发布消息，实际执行由对应队列上的 worker 完成。beat 必须**全局单副本**运行。

---

## 5. 优先级

本服务跑在 RabbitMQ（AMQP）上，优先级是消息的 `priority` 属性，**数字越大越紧急**，
且只有队列声明时带了 `x-max-priority` 才生效。共享契约定义三档：

| 级别 | 值 | 用途 |
|------|----|------|
| `INTERACTIVE` | 9 | 用户同步等待：单用户缓存生成、兴趣分布 |
| `NORMAL` | 5 | 内部默认：工作空间扇出的每用户单元、dashboard 预热 |
| `BACKGROUND` | 0 | beat 周期扫描及其派发的单元 |

约定：

- `memory_jobs_tasks`、`memory_admission_tasks`、`memory_projection_tasks`、
  `memory_sweep_tasks`、`memory_graph_tasks`、`metadata_migration_tasks` 都由本服务以
  `x-max-priority=JOBS_TASK_QUEUE_MAX_PRIORITY`（默认 9）显式声明。
- memory-profile 与 API 在声明同一队列时必须传同样的值，否则 RabbitMQ 以
  `PRECONDITION_FAILED` 拒绝；完全不带参数则优先级被静默忽略。
- 优先级只决定取消息顺序，不抢占正在执行的任务；预取窗口
  （`--concurrency × JOBS_WORKER_PREFETCH_MULTIPLIER`）是响应下限。

---

## 6. 部署要求

1. **每个队列一个 worker**，用 `--queues=<queue>` 指定；`worker.yaml` 提供五个
   （工作 / 准入 / 投影 / 扫描 / 图写），`metadata_migration_tasks` 需另行部署。
2. **带 `x-max-priority` 的队列必须由消费它的 worker 声明**；新增队列却没有 worker 消费时，
   消息只会在 broker 里堆积。
3. `--pool=threads` 下 Celery 的 `time_limit` / `soft_time_limit` 不生效，实际超时由下游客户端控制。
4. 生产方与服务端共用 `task_bridge.mem_router`；改名/改路由必须同时升级两端。

---

## 7. 相关但非本服务消费的队列名

`api/app/celery_app.py` 中还有一组历史队列名（`memory_tasks`、`memory_fast_tasks`、
`memory_heavy_tasks`、`memory_projection`、`document_tasks`、`graphrag_tasks`、
`periodic_tasks`、`reflection_tasks`、`workflow_trigger_tasks`）。
部分任务（如 API 自己的反思任务）在迁移完成前仍由 API worker 执行；
本服务只作为名称镜像记录，**不再向这些队列投递**。迁移完成后以本服务的五个队列为准。
