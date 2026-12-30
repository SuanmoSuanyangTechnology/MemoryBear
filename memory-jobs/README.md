# memory-jobs

MemoryBear 的 **Celery 任务执行服务**。与 `api`、`memory-profile` 同级独立部署，负责消费
Celery 队列、执行后台任务（周期性扫描、记忆写入/遗忘/反思、文档解析等）。

服务提供 Celery 应用、同步基础设施客户端、任务基类、健康检查、Docker/k8s 骨架。
业务代码按 DDD 分层：领域规则在 `src/domain/`（工作空间、用户目录、洞察/摘要、
兴趣分布），用例与端口在 `src/application/`，持久化/Neo4j/缓存/锁/提示词/投递适配器在
`src/infrastructure/`（投递适配器是 `src/infrastructure/publishing.py`）。
`src/interfaces/tasks/` 只放执行器适配层：`registry.py` 是入站任务的唯一清单（线上任务名 +
handler 工厂），`celery_adapter.py` 把清单渲染成 Celery 任务（资源档位、确认/结果策略、
attempt token 注入），`serialization.py` 是任务返回值的唯一序列化点，`schedules.py` 统一
登记 beat 条目，不在别处写排期。任务业务逻辑在 `src/application/jobs/`：每个 handler 校验
payload、调用用例、返回应用层结果对象（如 `ProfileCacheResult`）并决定失败语义；它不
import Celery、不认识 `self.request`，也不决定响应键名，因此更换执行器只需重写
`interfaces/tasks/` 下的适配器，handler 原样复用。

---

## 为什么全部使用同步客户端

Celery 的 prefork/pool 与 asyncio 事件循环天然冲突：worker 进程 fork 后继承的是父进程的
半初始化 loop，任何跨进程复用的 async 连接都会表现为 `Event loop is closed`、
`attached to a different loop` 或连接池脏连接。本服务因此**只使用同步驱动**：

| 依赖 | 客户端 | 模块 |
|------|--------|------|
| PostgreSQL | SQLAlchemy 2 + psycopg 3（sync） | `src/infrastructure/postgres.py` |
| Redis | `redis.Redis`（sync） | `src/infrastructure/redis.py` |
| Elasticsearch | `elasticsearch.Elasticsearch`（sync） | `src/infrastructure/elasticsearch.py` |
| Neo4j | `neo4j.GraphDatabase.driver`（sync） | `src/infrastructure/neo4j.py` |

所有客户端都是线程安全的，因此 `--pool=threads` 与 `--pool=prefork` 都可以直接使用；
默认 Worker 使用 `--pool=threads --concurrency=100`，各队列沿用已有的进程池配置。
`scripts/check_sync_only.py` 会在 CI 中拦截 async 驱动和跨服务 import。

唯一例外是快写情绪分支：它复用 `redbear_model` 的异步分类器，从而与 API 共用同一份
GPUStack / LLM 兜底预算与失败语义。每次分类在 worker 线程内用 `asyncio.run` 新建事件循环
并随即关闭，HTTP 客户端也在同一次调用内创建，不跨线程、不跨进程复用连接，因此不会出现
上表要避免的 `Event loop is closed` / `attached to a different loop`。

## 目录结构

```
memory-jobs/
├── src/
│   ├── bootstrap.py            # .env 合并与 settings 单例（cwd 无关）
│   ├── config.py               # JobsSettings（pydantic-settings）
│   ├── celery_app.py           # Celery 应用、队列/超时/信号
│   ├── entry.py                # CLI 入口：src.entry:celery_app
│   ├── runtime.py              # 进程级基础设施组合（懒连接）
│   ├── healthcheck.py          # 容器探针：python -m src.healthcheck
│   ├── common/                 # 日志、任务上下文
│   ├── prompts/                # 提示词模板（Jinja2）；由 PromptCatalog 适配器包装
│   ├── domain/                 # DDD 领域层：聚合、值对象、领域服务、策略（仅标准库）
│   ├── application/            # 应用层：用例、端口、DTO、提示词输入投影、jobs（入站 handler）
│   ├── infrastructure/         # 同步客户端 + 适配器（persistence/lock/cache/llm/prompts/publishing）
│   ├── models/                 # 宿主表的 SQLAlchemy 映射（只允许适配器引用）
│   ├── interfaces/             # 接口层：执行器适配器与健康探针
│   │   └── tasks/              #   只做执行器绑定：名字、资源档位、ack/结果策略、attempt token
│   │       ├── __init__.py     #   注册入口：加载适配器 + 路由 + beat 渲染
│   │       ├── registry.py     #   JOBS：线上任务名 -> handler 工厂（唯一清单）
│   │       ├── celery_adapter.py #  JOBS -> shared_task（遍历注册表）
│   │       ├── serialization.py  #  结果对象 -> 响应字典（含 task_id 前的所有键）
│   │       ├── base.py         #   JobTask：重试与确认策略（不含客户端访问器）
│   │       └── schedules.py    #   定时任务（beat）唯一登记处
│   └── composition/            # 组合根：runtime -> 共享服务 -> 每域自行装配适配器
│       ├── container.py        #   Container：按注册表构建并暴露各域 facade
│       ├── registry.py         #   MODULES：任务域注册表（名字 + 装配函数）
│       ├── shared.py           #   SharedDependencies：仅跨域共享的服务
│       ├── profile_cache.py    #   ProfileCacheWiring + build_profile_cache_wiring
│       └── interest.py         #   InterestWiring + build_interest_wiring
├── tests/
├── scripts/check_sync_only.py
├── deploy/k8s/                 # worker / beat 部署清单
├── Dockerfile
└── .env.example
```

## 快速开始

```bash
cd memory-jobs
uv sync
cp .env.example .env        # 或直接复用仓库根目录 .env 中的共享基础设施配置
```

启动默认工作队列 worker（线程池）：

```bash
uv run celery -A src.entry:celery_app worker \
  --pool=threads --concurrency=100 \
  --queues=memory_jobs_tasks \
  --hostname=memory-jobs@%h
```

`--concurrency` 是线程数，镜像默认 100，可按部署资源调整。
各队列沿用已有的池类型与并发配置。threads 池中的实际等待受下游客户端的
连接与请求超时控制，Celery 的 `time_limit` / `soft_time_limit` 在 threads 池中不生效。

启动周期性调度（**全局单副本**）：

```bash
uv run celery -A src.entry:celery_app beat --schedule=/tmp/celerybeat-schedule
```

冒烟测试：在任意 worker 队列上调用内置任务。

```bash
uv run celery -A src.entry:celery_app call memory_jobs.health.ping
# 或本地直接执行（不需要 broker）：
uv run python -c "from src.interfaces.tasks.celery_adapter import TASKS; print(TASKS['memory_jobs.health.ping'].apply().get())"
```

依赖探针（容器 liveness/readiness 使用）：

```bash
uv run python -m src.healthcheck
# postgres=up redis=up elasticsearch=up neo4j=up
```

## 队列

本服务拥有多个队列，按职责分开部署，避免周期扫描或协调单元排在它们服务的任务后面：

| 队列 | 用途 | 建议池 |
|------|------|--------|
| `memory_jobs_tasks` | 默认工作队列（生成 / 工作空间派发 / 周期扫描 / GDS 计算 / 场景社区增量计算） | threads |
| `memory_jobs_fast_tasks` | 快速写入：1 条 user message → 1 个 Dialogue 节点；RAG 索引写入：1 条消息 → 1 个 ES 文档（均由 memory-profile 投递） | threads |
| `memory_admission_tasks` | 调度准入：唤醒单元、发布工作单元、收尾 attempt | threads（高并发） |
| `memory_projection_tasks` | storage-outbox 投影 / 清理 | threads（小并发） |
| `memory_sweep_tasks` | 周期扫描与派发（兜底写入、GDS scan、场景社区 scan、场景摘要静默扫描） | prefork（并发 2） |
| `memory_graph_tasks` | 图写入：消息 → 图谱抽取（LLM 萃取、嵌入、Neo4j 提交） | threads（并发 32） |
| `metadata_migration_tasks` | 元数据迁移执行 | threads |
| `prompt_workbench_tasks` | 企业版 prompt-workbench 执行 | threads（独立池） |

任务名、队列名与 `task name -> queue` 表不在这里硬编码，而是来自共享契约
`task-bridge-sdk[mem-router]` 的 `task_bridge.mem_router`（`TaskName` /
`QueueName` / `TASK_ROUTES`）：memory-jobs 用它注册任务和渲染 `task_routes`，
memory-profile 用同一份表投递，改一边不改另一边会在测试里直接失败。

**部署要求**：每个队列都需要自己的 worker，通过 `--queues=<queue>` 指定（同一镜像可
启动多个 Deployment）。带 `x-max-priority` 的队列必须由消费它的 worker 声明；新增队列
而没有任何 worker 消费时，被路由到它的消息只会在 broker 里堆积。

下表其余队列名与 `api/app/celery_app.py` 保持一致，仅作为 API 的队列名镜像保留
（仅在本文记录），本服务不再向它们投递：

| 队列 | 用途 | 建议池 |
|------|------|--------|
| `memory_tasks` | 常规记忆读写（IO 密集） | threads |
| `memory_fast_tasks` | API 旧版快速写入队列（仅镜像保留；本服务的快速写入已迁到 `memory_jobs_fast_tasks`） | threads |
| `memory_heavy_tasks` | 生成类（LLM 等待）/ 重任务 | threads（等待）或 prefork（CPU 密集） |
| `memory_projection` | outbox 投影 | threads |
| `document_tasks` | 文档解析 | prefork |
| `graphrag_tasks` | GraphRAG 构建 | prefork |
| `periodic_tasks` | 扫描器/定时派发 | prefork（低并发） |
| `reflection_tasks` | 反思执行 | prefork |
| `workflow_trigger_tasks` | 工作流触发 | prefork |

同一镜像可启动多个 worker，每个只消费一个队列（通过 `--queues` 指定）。默认队列由
`JOBS_TASK_DEFAULT_QUEUE` 控制，默认值取自共享契约里的
`QueueName.MEMORY_JOBS`。

扫描任务由消费 `memory_sweep_tasks` 的独立 worker 执行，沿用原 API
`periodic_tasks` 的 prefork 池、并发 2、每个子进程最多执行 50 个任务的配置：

```bash
uv run celery -A src.entry:celery_app worker \
  --loglevel=INFO --pool=prefork --concurrency=2 --max-tasks-per-child=50 \
  --queues=memory_sweep_tasks --hostname=memory-sweep@%h
```

消费该 sweep 队列的所有 worker 均按此配置启动，保持扫描任务的进程级超时能力。

快速写入需要部署消费 `memory_jobs_fast_tasks` 的 worker；它和 `memory_jobs_tasks`
分开部署，避免单条消息的 I/O 单元排在图谱抽取/LLM 任务后面：

```bash
uv run celery -A src.entry:celery_app worker \
  --loglevel=INFO --pool=threads --concurrency=100 \
  --queues=memory_jobs_fast_tasks --hostname=memory-fast@%h
```

图写入（`memory_jobs.write.graph`）单独占用 `memory_graph_tasks`，与生成类任务和快速写入
分开部署，避免 LLM 萃取/Neo4j 提交阻塞用户同步等待的任务：

```bash
uv run celery -A src.entry:celery_app worker \
  --loglevel=INFO --pool=threads --concurrency=32 \
  --queues=memory_graph_tasks --hostname=memory-graph@%h
```

## 任务优先级

本服务跑在 RabbitMQ（AMQP）上：优先级就是消息的 `priority` 属性，**数字越大越紧急**
（`kombu/entity.py`：`0 to broker configured max priority, where higher is better`），
而且只有当队列声明时带了 `x-max-priority` 才生效——没有这个参数的 RabbitMQ 队列会忽略
消息的 priority 字段（同文件：`queues without a max priority set will ignore the
priority field`）。该参数由 Celery 的 `task_queue_max_priority` 写出，本服务用
`JOBS_TASK_QUEUE_MAX_PRIORITY` 配置；级别本身定义在共享契约
`task_bridge.mem_router`（`TaskPriority` / `MAX_PRIORITY`）。

| 级别 | 值 | 用于 |
|------|----|------|
| `INTERACTIVE` | 9 | 用户在同步等待：单用户缓存生成、兴趣分布（memory-profile 投递） |
| `NORMAL` | 5 | 内部默认值；工作空间扇出的每用户单元、dashboard 预热派发 |
| `BACKGROUND` | 0 | beat 定时扫描及其派发的单元 |

约定：

- **声明参数三端一致**：`memory_jobs_tasks` 由 worker 首次声明时带
  `x-max-priority=9`；memory-profile（task-bridge producer）与 API（dashboard 派发时
  显式 `declare=[Queue(..., {"x-max-priority": 9})]`）必须以同样参数声明。参数不同会被
  RabbitMQ 以 `PRECONDITION_FAILED` 拒绝，完全不带参数则优先级被静默忽略。
- **队列需要重建一次**：`x-max-priority` 只能在声明时指定。升级到本版本前先删除已存在
  的 `memory_jobs_tasks`（确认无在途消息），再滚动 worker，否则 worker 首次声明就会
  406；之后才发布 memory-profile / API。
- 派发点必须显式传 `priority`（`dispatch_generate(..., priority=...)`、
  `PeriodicTask(priority=...)`）；漏传时由 `task_default_priority` 落到 `NORMAL`。
- 优先级只决定**取消息的顺序**，不抢占正在执行的任务。已预取（reserved）的消息留在
  进程里，后到的高优先级消息插不到它们前面，所以预取窗口就是优先级响应的下限：
  `prefetch_count = --concurrency × JOBS_WORKER_PREFETCH_MULTIPLIER`
  （`celery/worker/components.py` 的 `Consumer.create`），当前 100 × 1 = 100 条。
  multiplier=1 已是最小可用值，设 0 会让 kombu 的 `QoS.can_consume` 直接放行
  （`not pcount` 短路），等于取消上限；要缩小预取窗口只能调低 `--concurrency`。
- **Redis broker 的差异**：Redis 没有 priority 字段，kombu 为 `priority_steps` 的每个
  bucket 建一个 list 并按升序 BRPOP，**数字小者先消费**，与 AMQP 相反。
  `priority_steps` 与 `visibility_timeout` 只在 Redis broker 下由 `src/celery_app.py`
  注入（`_broker_transport_options`）；把 broker 换回 Redis 时数值映射必须同时翻转。

## 新增任务

1. 业务规则放在 `src/domain/<context>/`（聚合、值对象、领域服务、策略），用例放在
   `src/application/<context>/`（事务边界、端口、DTO）；适配器的装配在 `src/composition/`：
   新任务域加一个 wiring 模块（`profile_cache.py` 那样），在其中实现
   `build_<domain>_wiring(runtime, shared)` 自行装配本域适配器，然后在
   `src/composition/registry.py` 的 `MODULES` 里注册一行——`Container` 本身不需要改。
   只有**多个域都会用**的服务才放进 `SharedDependencies`；单域适配器既不要放共享层，也
   不要放别的域的 wiring。任务只能调用 `get_container().<domain>`，CI 的
   `scripts/check_import_boundaries.py` 会拦截直接拿适配器的写法；它的 facade 白名单从
   `MODULES` 解析，不需要第二份清单。
2. 任务本身写成 `src/application/jobs/` 下的 handler：只做 payload 校验、调用用例、返回
   应用层结果对象与失败语义，不 import Celery、不碰 `self.request`，也不拼响应字典。
   执行策略用语义化的 `JobSpec` 声明（资源档位、是否可重试、确认/结果），不写具体秒数：

```python
from src.application.ports.jobs import JobSpec, ResourceClass


class WriteMemoryJob:
    spec = JobSpec(resource_class=ResourceClass.BULK)

    def __init__(self, use_case: WriteMemoryUseCase) -> None:
        self._use_case = use_case

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> WriteMemoryReport:
        ...
        return self._use_case.execute(command)
```

   返回值由 `src/interfaces/tasks/serialization.py` 转成响应（并追加 `task_id`）。新增
   结果类型时，要在该文件的 `_SERIALIZERS` 里加一条映射；未登记的类型会直接抛
   `TypeError`，而不是悄悄返回一个形状不同的 payload。

3. 在 `src/interfaces/tasks/registry.py` 的 `JOBS` 里加一行（线上任务名取自
   `task_bridge.mem_router.TaskName`，handler 从组合根惰性构造）：

```python
JobRegistration(
    name=TaskName.MEMORY_WRITE.value,
    spec=WriteMemoryJob.spec,
    build=lambda: WriteMemoryJob(get_container().memory_write.generate()),
)
```

`celery_adapter.py` 会自动把它注册成 Celery 任务（名字、资源档位、确认/结果策略、
attempt token 都由此而来），不需要再写 `@shared_task`，也不需要在别处登记模块；路由来自
`task_bridge` 的 `TASK_ROUTES`，所以新任务名要同时在 `task_bridge` 里声明。

4. 需要周期性执行时，**只改** `src/interfaces/tasks/schedules.py`：在 `periodic_tasks()` 中
   追加一条 `PeriodicTask`，`BEAT_SCHEDULE` 由它统一渲染：

```python
PeriodicTask(
    key="memory-write-scan",              # 全局唯一，即 beat 条目名
    task="memory_jobs.memory.write_scan",
    schedule=60.0,                        # 秒级间隔用 float；cron 用 crontab(...)，UTC
    enabled=settings.memory_write_scan_enabled,  # 开关绑定 JobsSettings 字段
    expires=55,                           # 扫描类任务：错过的这一轮不必补跑
    priority=TaskPriority.BACKGROUND,     # 扫描让位于用户触发的任务
)
```

登记约定：`key` 全局唯一；`enabled` 绑定 settings 开关而不是写死 `True`；
`queue` 默认就是本服务自己的队列，不需要单独指定。

约定：

- **同步到底**：任务函数、仓储、模型调用链中不得出现 `async def` / `await`。
- **不 import `api` / `app`**：两个服务独立部署，共享代码应下沉到 `packages/`。
- **幂等**：`acks_late` + 重试意味着任务可能被执行多次。
- **事务**：事务边界在用例的 Unit of Work 里，handler 与 executor 适配器都不手动 `commit()`。
- **重试**：`JobTask` 只对 `OperationalError`（连接类故障）自动重试，且只有 `spec.retryable`
  的任务会消耗重试预算；业务失败由 handler 自行判断。
- 参数与返回值必须是 JSON 可序列化类型（`task_serializer=json`）。

## 基础设施生命周期

- **懒连接**：`JobsRuntime` 在首次使用时才创建引擎/客户端，import 与构造阶段不建立连接。
- **fork 安全**：`worker_process_init` 信号在子进程中调用 `runtime.reset_after_fork()`，
  丢弃父进程继承的连接（SQLAlchemy 使用 `dispose(close=False)`），随后子进程按需重建。
- **关闭**：`worker_process_shutdown` / `worker_shutdown` 关闭全部客户端。
- **事务清理**：`PostgresManager.session()` 成功 commit、异常 rollback，并在 finally 中
  close，避免 `idle in transaction`。
- **Redis visibility timeout（仅 Redis broker）**：自动设置为
  `JOBS_TASK_TIME_LIMIT + 600`，大于硬超时，避免 `acks_late` 下仍在运行的任务被重复投递。

## 配置

完整列表见 `.env.example`。优先级：进程环境变量 > `memory-jobs/.env` > 仓库根 `.env`。

关键点：

- `DATABASE_*` / `REDIS_*` / `ELASTICSEARCH_*` / `NEO4J_*` 与 API 同名，可复用同一份部署配置。
- `DATABASE_URL` 允许是 `postgresql+asyncpg://`，服务会自动改写为 `postgresql+psycopg://`。
- `REDIS_DB_CELERY_BROKER=3`、`REDIS_DB_CELERY_BACKEND=4` 必须与 API 一致。
- 所有 `memory_write:{end_user_id}` 写锁统一使用业务 Redis（`REDIS_DB`），
  与 memory-profile 的删除/归并路径共用同一 keyspace；不要把写锁放到结果后端库。
- 不要设置裸的 `BROKER_URL` / `RESULT_BACKEND`：会被 Celery 的 Click CLI 劫持。
- `JOBS_STARTUP_DEPENDENCY_CHECK=true` 可让 worker 在依赖不可用时启动失败（默认关闭，
  避免瞬时故障导致 worker 无法就绪）。
- `JOBS_HEALTHCHECK_TIMEOUT_SECONDS` 只约束探针请求（默认 3s），不影响任务的正常超时与重试。
- **企业版服务（可选）**：企业版表（本体场景名等）由闭源 `memory-enterprise` 服务持有，
  包含表定义与迁移；本服务只通过 HTTP 读取，不接触企业 schema。
  `MEMORY_ENTERPRISE_BASE_URL` 指向该服务（例：`http://memory-enterprise:8080`），
  `MEMORY_ENTERPRISE_TIMEOUT_SECONDS` 默认 3s。调用携带共享 token
  `MEMORY_INTERNAL_TOKEN`（`X-Internal-Token`），租户通过 `X-Tenant-Id` 传递；
  服务端只返回该租户可见的场景（自有场景 + 系统默认场景）；租户为空的 workspace
  不发起查询。无需 identity ACL 规则。
  - **未配置**（开放版）：与「未装插件的 API」一致，洞察输入里 uuid 场景键视为已删除、整组丢弃。
  - **已配置但不可用**（超时 / 5xx / 坏响应 / 缺少 `MEMORY_INTERNAL_TOKEN`）：不再视为删除——跳过场景名投影，
    **保留存储里的原键**；日志与行为一致（`场景名查询失败/不可用，保留存储原键`）。
  该服务**不参与**依赖探测，挂了只会失去场景名映射，不会让任务失败。
- `JOBS_SCAN_PAGE_SIZE`（默认 500）：周期扫描每次从库里取多少候选。按 `end_user.id`
  keyset 分页，每页一个短读作用域，内存上界是页大小而不是工作空间的用户数；扫描期间
  不持有数据库连接。
- `JOBS_INTEREST_CACHE_EXPIRE_SECONDS`（默认 24h）：预热单元写入兴趣分布缓存的 TTL。
  与 memory-profile 的 `PROFILE_INTEREST_CACHE_EXPIRE_SECONDS` 是同一个键（重启后者的
  环境变量即可同时生效），两个写入方用同一个过期时间。
- `JOBS_RESULT_BACKEND_THREAD_SAFE=true`（默认）：整个进程共用一份 result backend。
  Celery 默认把 backend 放在 `threading.local()` 里，线程池下每个线程都会建一份
  `RedisBackend`，各自带一个 redis 连接池；共享实例只保留一份。该键不在 Celery 的
  默认配置表里，只能通过 `celery_app.conf.update()` 生效。

## 测试与检查

```bash
cd memory-jobs
uv run pytest
uv run ruff check src tests scripts
uv run python scripts/check_sync_only.py
uv run python scripts/check_import_boundaries.py   # 分层依赖规则（domain/application/...）
```

测试按层放在 `tests/{domain,application,infrastructure,interfaces}/`：领域规则不碰数据库，
应用用例用内存 fake，适配器做 SQL/Cypher 形状测试，接口层只测参数解析与 payload。

## Docker / 部署

构建上下文必须是仓库根目录：

```bash
docker build -f memory-jobs/Dockerfile -t harbor.rboa.redbearai.com/rb/memory-jobs:<tag> .
```

- `deploy/k8s/worker.yaml`：worker Deployment，`args` 中按队列切分，可复制多份。
- `deploy/k8s/beat.yaml`：beat Deployment，**replicas 必须为 1**。
- 两者都通过 `envFrom` 注入共享基础设施配置，探针使用 `python -m src.healthcheck`。
- `memory_jobs_tasks` 必须以 `x-max-priority=9` 声明。升级前先删掉旧队列、再按
  worker → memory-profile → API 的顺序发布（见「任务优先级」）。


## GDS 拓扑分数迁移

`memory_jobs.gds_topology.scan` 默认每 60 分钟运行一次，无过期时间、无参数；
`memory_jobs.gds_topology.compute` 由扫描立即逐用户派发。扫描使用
`memory_sweep_tasks`，计算使用 `memory_jobs_tasks`。两者提前确认、零自动重试，
保留 JSON 结果（默认 3600 秒）。
保留扫描 3600/3000 秒、计算 600/540 秒的 Celery 超时配置；threads 池中的实际
等待受下游客户端超时控制。两者消息优先级为原 API 的默认 0，无错峰或延迟。
原环境变量 `GDS_TOPOLOGY_SCAN_INTERVAL_MINUTES`、`GDS_TOPOLOGY_ACTIVE_HOURS`、
`GDS_TOPOLOGY_INFLIGHT_TTL_SEC` 继续生效，默认分别为 60、2、86400，最小值均为 1。
部署已有覆盖值时必须原样传给新 Beat 和 Worker。

扫描按原 PG 条件以 500 个 ID 分页，用 `gds_topology:inflight:{end_user_id}` 去重。
扫描占位、token 读取和最终 Lua 删除使用 runtime 的 `result_backend_redis`，
连接地址取 `resolved_celery_result_backend`。显式配置 `CELERY_RESULT_BACKEND` 时，
GDS 使用该地址；默认由业务 Redis URL 和 `REDIS_DB_CELERY_BACKEND`（默认 DB 4）生成。
该连接参与依赖探测、连接池快照，由 runtime 懒初始化、fork 后重置并关闭。

计算核对 token 后，用业务 Redis（`runtime.redis`，`REDIS_DB`）上的
`memory_write:{end_user_id}` 公平写锁（600 秒租期、30 秒等待、自动续期）保护
Neo4j 建图、算分、清图及 PG Outbox 入队；与 memory-profile 的删除/归并、
memory-jobs 的其他用户写锁共用同一把锁。这与原 API 写锁落在结果后端库不同，
迁移后所有 memory-jobs 的 `memory_write:*` 都统一使用业务 Redis。

三条自动提交 Cypher 与 API 原实现逐字一致。GDS 专用 WRITE session 不传 database，
沿用旧 API 连接账号的默认库；其他任务仍遵守 `NEO4J_DATABASE`。
两服务必须使用相同的 `NEO4J_URI / NEO4J_USERNAME / NEO4J_PASSWORD`。
图快照校验通过才为每个节点登记独立 UUID 的 upsert；PG 失败抛
`OutboxEnqueueError(primary_committed=True)`，携带本批 event_ids 和安全错误原因。
释放用户写锁后才尽力写 MEMORY_VALUE / VALUE_EVALUATED 展示记录，最后按 token
原子释放在途键。ES 继续由既有 Outbox 投影异步更新，排序和遗忘逻辑保持原样。

Celery 扫描入口只接受零个业务参数；计算入口为
`compute(end_user_id, inflight_token=None)`，兼容位置和关键字参数。
缺少必填参数、多余参数、重复传值在调用 handler 前抛 `TypeError`；显式空用户 ID
仍抛 `ValueError("end_user_id is required")`。适配层统一补充结果中缺失的 `task_id`，
扫描及提前跳过的结果也包含本次任务 ID。
图中空串及纯空格 ID 仍参与算分，清图后、Outbox 入队前通过 Pydantic 字段校验抛出
`ValidationError`（`node_id`），不会被包装为 `OutboxEnqueueError`；有内容的 ID 保留首尾空格。

### 切换与回退

1. 先部署含新 task-bridge 契约和两个注册项的 Worker，暂不启动新版 Beat；
   核对结果后端 Redis 地址与 API 在途占位连接指向同一实例和库、业务 Redis 与
   memory-profile/API 写入删除路径的 `memory_write:*` 锁指向同一实例和库，以及
   PG、Neo4j 账号默认库和 GDS 权限。覆盖默认及自定义 Redis 库，并实际验证新旧进程的
   占位去重和用户写锁。
   核对各队列沿用已有的池类型与并发配置，并验证 Redis、PostgreSQL 和 Neo4j
   的连接与请求超时配置。
2. 停止 API Beat 的 `run-gds-topology-score` 投递，随后启动新版 memory-jobs Beat。
   不停止其他周期条目。API 仍保留两个旧 GDS 任务、路由和配置，以接收旧扫描及其派生计算。
3. 按 `app.tasks.scan_gds_topology_score`、`app.tasks.do_gds_topology_score` 检查
   待执行、预取和执行中消息全部收尾；不要清空共享队列或删除用户锁。
   至少确认一次新扫描到 Neo4j、Outbox、ES 和 PG 展示的完整链路后，才考虑另行清理兼容入口。
   本次迁移保留旧 API 任务代码；旧入口的删除不包含在本次变更中。其他 API 队列照常服务。
4. 回退时先确认 API Worker 可以处理两个旧任务名，停止新 GDS Beat 条目，再恢复旧 API 排期；
   新扫描及其派生计算仍由新 Worker 收尾，然后撤新入口。已写分数及 Outbox 保留。
# 场景摘要生成与静默扫描

场景摘要使用 `memory_jobs.scene_summary.generate`，进入 `memory_jobs_tasks`。
fastwrite 的 `CelerySceneSummaryDispatcher`、API 历史 fastwrite 和历史静默扫描
统一向该契约发布新消息。原 API 摘要任务和静默扫描任务实现保留供存量消息消费。

静默扫描使用 `memory_jobs.scene_summary.scan_idle`，由 memory-jobs Beat 每 300 秒
派发至 `memory_sweep_tasks`，消息过期时间保留为 55 秒。切换时停用 API 的旧排期；
`JOBS_SCENE_SUMMARY_SCAN_ENABLED=false` 可关闭新排期，部署过程必须避免两个 Beat 同时扫描。
先发布新消费者，再切换 fastwrite/API 生产者，最后切换 Beat。回滚时仍须排空新队列存量消息。

摘要保留任意 `Exception` 最多 3 次退避重试；扫描不自动重试；两者均执行后确认，
保留 3600/3000 秒硬/软超时配置。静默扫描按上面的 sweep 启动命令使用 prefork，
沿用原 API 周期扫描的进程池配置。摘要工作队列使用 threads，部署时需单独核对其超时行为。
任务执行策略通过通用 `TaskRetryPolicy` 覆盖声明，未覆盖的已有任务策略不变。

摘要按消息携带的配置 ID 直接读取 PostgreSQL，不新增配置缓存；支持旧数字配置 ID。
相对 API 的 300 秒配置缓存，新任务会更快观察配置变更。单条消息内容上限仍由
`MEMORY_MESSAGE_MAX_CONTENT_CHARS` 控制，默认 12000，非正值按 API 规则收敛为 1。
模型使用现有 shared chat/embedding 工厂，并在摘要适配边界保留 API 模型异常词汇和可读错误信息。
异常模块路径随服务改变；Celery 对复杂异常的序列化限制仍需要结合结果后端验收。

Redis 扫描锁与游标复用 `result_backend_redis`，保留原 key、300 秒锁 TTL 和 30 天游标 TTL。
上线前核对它与 API 原连接的 Redis DB 一致。Redis 状态不可用时任务内部降级为有界扫描；
若启用全局启动依赖检查，Redis 不可用也可能先阻止 Worker 启动。
PG 原子领取提交后消息发布前崩溃的窗口，以及摘要重试耗尽后领取标记仍保留的限制均未改变。
执行后确认不能自动回收已提交的领取标记。

摘要的 ELIGIBLE/INACTIVE 数据达到配置阈值后，派发既有社区增量任务；不足阈值的摘要
仍由既有每日社区扫描处理。重复摘要复用图节点并补发 Outbox/社区任务，展示事件仍为 best effort。

## 存量向量重算任务迁移

`memory_jobs.reembed.run_job`（驱动/扇出）与 `memory_jobs.reembed.end_user`
（单用户重算）进入 `memory_jobs_tasks`；`memory_jobs.reembed.scan`（对账，每 5 分钟）
进入 `memory_sweep_tasks`。memory-profile 通过 `task_bridge.mem_router` 投递驱动和
单用户子任务。保留原 API 任务名、任务实现和配置以便回滚；API Beat 的
`scan-reembed-jobs` 条目已停用，避免两边同时扫描。

任务读取 API 拥有的 `memory_reembed_jobs` / `memory_reembed_job_users` 表，沿用原
Redis 协调键（`memory_reembed:{job_id}:claim|heartbeat|user:{id}|cursor:{id}:{label}`）
与分页游标格式；图侧重算写 Neo4j 后补发 storage-outbox upsert 事件，RAG 侧重算直接
批量更新 `rag_memory_current` 的维度后缀向量字段。维度探测、每 end_user 三次重试、
陈旧 running 回收、终态失败/完成原因码与原来一致。

终态通知：未配置 `MEMORY_ENTERPRISE_BASE_URL` 的开源构建只记日志；配置后由
`MemoryEnterpriseReembedAlertReporter` 投递到 memory-enterprise 的
`/internal/v1/notifications/reembed-failure-alerts` 与 `reembed-success-alerts`，
由 memory-enterprise 写入通知中心 Redis 义务并派发
`notification.memory_reembed_{failure,success}.emit`（与 premium reporter 相同的
key、字段与任务名）。

## 过期临时终端身份清理迁移

`memory_jobs.expired_end_user.scan` 接管 API Beat 的 `scan-expired-end-users` 条目，
每日按 `EXPIRED_END_USER_SCAN_HOUR` / `EXPIRED_END_USER_SCAN_MINUTE`（默认 17:00 UTC）
在 `memory_sweep_tasks` 上扫描，并逐用户派发 `memory_jobs.expired_end_user.delete`
到 `memory_jobs_tasks`。`JOBS_EXPIRED_END_USER_SCAN_ENABLED=false` 可关闭新排期。
原 API 任务 `app.tasks.scan_expired_end_users` / `do_soft_delete_end_users`、路由和配置
保留供回滚；API Beat 条目已停用，避免两边同时扫描。

扫描与删除沿用原 PG 条件（`identity_status='temporary'`、`write_time` 超过所在空间
`retention_days`、`grace_period_until` 为空或已过期），判断与删除均使用显式 UTC 的数据库
时钟（`timezone('UTC', now())`）；候选按 `(write_time, id)` keyset 500 条分页查询，不再逐
空间查询或一次载入全部 ID。在途去重键 `soft_delete:inflight:{end_user_id}`（86400 秒）
使用 `result_backend_redis`，与 API 原 `get_sync_redis_client` 的 keyspace 一致（需与 API
的 `REDIS_DB_CELERY_BACKEND` 指向同一实例和库）；用户写锁 `memory_write:{end_user_id}`
（1200 秒租期、60 秒等待、自动续期）使用业务 Redis（`runtime.redis`），与
`MemoryWriteLockFactory`、memory-profile 删除/归并及 API 写入删除控制器共用同一把锁。
删除单元在写锁内确认锁仍有效后，
用单条带完整过期条件的 UPDATE 置 `is_active=false`；写锁超时或失效时任务失败，条件不再
满足或已非活跃时跳过，不改 `identity_status`，也不清理 Neo4j 数据。过时超过 1 小时的定时
扫描消息由 `expires=3600` 丢弃，避免恢复后补跑。

## 草稿终端用户清理迁移

`memory_jobs.draft_data.scan` 接管 API Beat 的 `draft-data-clean` 条目，每日按
`DRAFT_DATA_CLEAN_HOUR`（默认 16:00 UTC）在 `memory_sweep_tasks` 上扫描，并逐用户派发
`memory_jobs.draft_data.clean` 到 `memory_jobs_tasks`。
`JOBS_DRAFT_DATA_CLEAN_ENABLED=false` 可关闭新排期。原 API 任务
`app.tasks.draft_data_clean`、路由和配置保留供回滚；API Beat 条目已停用，避免两边同时
清理。

扫描按 `end_users.id` keyset 500 条分页查询 `is_active=true` 且 `other_id` 匹配
`users.id`（`CAST(users.id AS VARCHAR) = end_users.other_id`）的终端用户。清理单元沿用
原语义：先用带 `is_active=true` 与完整候选条件（`other_id` 非空且仍关联 `users.id`）的
单条 UPDATE 置 `is_active=false`、`memory_count=0`，之后再尽力清理图数据；即使并发清理或
关联变化已让 UPDATE 未命中，仍与 API 一样继续尝试图清理。因此 Neo4j 或 outbox 失败不会
让用户重新变为活跃。图清理在业务 Redis
（`runtime.redis`）的 `memory_write:{end_user_id}` 公平写锁内进行（1200 秒租期、60 秒
等待、自动续期，与 API `get_thread_safe_sync_redis` 同库），无锁或锁失效按失败记录。
清理单元沿用 API 的 `acks_late`，worker 丢失时消息可重新投递。

图清理复用原 API 的批处理与校验：按 `elementId` 每批最多 1000 个节点 `DETACH DELETE`，
事务内校验返回行的 elementId、label 与业务 id 唯一性；每批删除前后、剩余节点校验前及悬空
关系清理前都重新校验写锁仍有效，锁丢失立即中止后续删除与 outbox 入队。可投影节点（单一
受支持记忆标签且
`id` 非空）在批次提交后写入 storage-outbox `delete` 事件；删除结束后复查剩余节点数为 0，
并删除仍携带该 `end_user_id` 的悬挂关系。图清理失败只记录结果，不重试、也不影响已完成的
PG 软删除。
