<img width="2346" height="1310" alt="MemoryBear Hero Banner" src="https://github.com/user-attachments/assets/77f3e31a-3a20-4f17-8d2d-d88d85acf19e" />

<div align="center">

# MemoryBear — 让 AI 拥有如同人类一样的记忆

**新一代 AI 记忆管理系统 · 感知 · 提炼 · 关联 · 遗忘**

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12-green?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.119.0-teal?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Neo4j](https://img.shields.io/badge/Neo4j-5.26-blue?logo=neo4j&logoColor=white)](https://neo4j.com/)
[![Gitee Sync](https://img.shields.io/github/actions/workflow/status/SuanmoSuanyangTechnology/MemoryBear/sync-to-gitee.yml?label=Gitee%20Sync&logo=gitee&logoColor=white)](https://github.com/SuanmoSuanyangTechnology/MemoryBear/actions/workflows/sync-to-gitee.yml)

中文 | [English](./README.md)

[快速开始](#快速开始) · [安装教程](#安装教程) · [核心特性](#核心特性) · [架构总览](#架构总览) · [实验室指标](#实验室指标) · [论文](#论文)

</div>

---

## 项目简介

MemoryBear 是红熊 AI 开发的 AI 记忆管理系统。使用社区版，应用可以通过 API 写入对话，并在后续交互中检索相关历史信息。工作空间可以选择图记忆或 RAG 存储，并配置模型和检索方式。

## 论文

以下论文介绍相关研究方向。开源版的功能范围见[核心特性](#核心特性)，评测版本见[实验室指标](#实验室指标)。

| 论文 | 描述 |
|------|------|
| 📄 [Memory Bear AI: A Breakthrough from Memory to Cognition](https://memorybear.ai/pdf/memoryBear) | MemoryBear 核心技术报告 |
| 📄 [Memory Bear AI Memory Science Engine for Multimodal Affective Intelligence](https://arxiv.org/abs/2603.22306) | 多模态情感智能记忆科学引擎技术报告 |
| 📄 [A-MBER: Affective Memory Benchmark for Emotion Recognition](https://arxiv.org/abs/2604.07017) | 情感记忆基准测试集 |
| 📄 [GAPMem: Boundary-First Graph-Constrained Preference Memory Formation for Personalized LLM Agents](https://arxiv.org/abs/2612.05422) | 基于图约束的偏好记忆构建与检索 |
| 📄 [Setting, Topic, Target, and Goal: Modeling Contextual Applicability for Preference Memory Retrieval in LLM Agents](https://arxiv.org/abs/2612.10557) | 判断历史偏好何时适用于当前语境的框架 |

## 为什么需要 MemoryBear

### 单模型的知识遗忘

- **上下文窗口限制**：长对话可能超出模型的上下文窗口，早期信息需要通过检索重新引入
- **静态知识库割裂**：训练数据是静态快照，无法实时吸收用户对话中的个性化信息（偏好、历史记录等）
- **长对话中的信息遗漏**：即使历史消息仍在上下文中，模型也可能忽略较早出现的关键细节

### 多 Agent 协作的记忆断层

- **数据孤岛**：不同 Agent（咨询、售后、推荐）各自维护独立记忆，用户需重复提供相同信息
- **对话状态不一致**：Agent 切换时，用户意图、历史问题标签传递不完整，引发服务断层
- **决策冲突**：基于局部记忆的 Agent 可能给出矛盾响应（如推荐用户过敏的产品）

### 语义歧义导致的理解偏差

- 行业术语、口语化表达、上下文指代未被准确编码，导致模型对记忆内容的语义解析失真
- 多语言混用场景中，跨语种记忆关联失效

<img width="2294" height="1154" alt="Why MemoryBear" src="https://github.com/user-attachments/assets/62453bc9-8422-4480-9645-e2abb57f0204" />

---

## 核心特性

![MemoryBear 社区版五大引擎：记忆萃取、记忆检索、遗忘、情感和反思](./assets/readme/memorybear-engines-cn.png)

社区版提供 5 个记忆引擎。你可以在记忆库的配置页分别设置记忆萃取、记忆检索、遗忘、情感和反思。

### 记忆萃取引擎

从对话中提取陈述句、实体、关系和时间信息，把自然语言整理成可追溯的事实。例如，从“去年九月，我从上海搬到了杭州”中，可以识别搬迁时间、出发地和目的地。

在 Neo4j 工作空间中，快写可以先保存原始对话，常规写入再将提取的事实与原文关联起来。RAG 工作空间通过独立的索引流程保存消息。

### 记忆检索引擎

支持按关键词查找原文，也能根据问题的含义检索相关记忆。例如，用户可以直接搜索“上海”，也可以问“搬到杭州之前，我住在哪座城市？”

[混合检索](./memory-profile/src/core/adapters/retrieval/search.py)并行执行全文检索和向量检索，合并两路结果后按配置去重、重排。向量索引重建期间，可退回全文检索。

### 遗忘引擎

通过节点融合和配额管理控制长期记忆的规模。节点融合根据 ACT-R 激活值、未访问时长和关联关系，将符合条件的陈述句与实体合并为摘要，保留关键信息。活跃节点数超过配额时，后台根据遗忘比例计算目标保留数量，分批软删除候选节点。

### 情感引擎

识别用户表达的情绪，将情绪类别和强度与对话内容一起保存，便于回顾用户谈及同一事件时的感受变化。启用情感分析后，快写可复用已有识别结果或调用配置的情绪模型。未获得有效结果时，情绪字段留空。

### 反思引擎

定期回顾已有记忆，识别重复实体、合并分散的描述，并尝试解析先前指代不清的陈述。引擎结合近期写入情况、上次反思时间和配置周期，决定何时为每位用户执行反思。

### FastAPI 服务接口

| 入口 | 常用认证方式 | 用途 |
|---|---|---|
| `/api` | 用户 JWT | 工作空间、模型和系统管理。初始化、登录等接口有独立规则 |
| `/v1` | API Key | 记忆写入、检索、配置和知识库操作，权限由接口所需的 scope 决定 |

API 还提供 `/docs` 接口文档、`/health` 健康检查和 `/v1/mcp` 挂载点。

---

## 架构总览

| 组件 | 在记忆读写中的作用 |
|---|---|
| [web](./web/) | 管理后台，开发服务器通过 `/api` 代理连接后端 |
| [api](./api/) | 对外提供 HTTP 接口，校验身份和工作空间，派发写入任务，转发检索请求 |
| [model-service](./model-service/) | 管理模型和渠道凭证，提供模型调用 |
| [memory-profile](./memory-profile/) | 处理同步记忆检索和用户画像等请求 |
| [memory-jobs](./memory-jobs/) | 执行索引投影、画像缓存生成和后台扫描等任务 |
| [packages](./packages/) | 各服务共享的模型、存储、错误处理和任务路由等依赖 |

**写入请求**从 `POST /v1/memory/write` 进入 API。任务调度器控制入队，API Worker 按工作空间的存储类型处理消息。使用 Elasticsearch 检索图记忆时，`memory-jobs` 根据存储 outbox 中的待处理记录更新索引。

**读取请求**从 `POST /v1/memory/read/sync` 进入 API。API 验证密钥后转发到 `memory-profile`，后者根据工作空间配置检索并返回结果。

仓库还包含 [知识库](./mem-knowledge/)、[文件](./file-service/)、[应用](./application-service/)、[身份](./identity-service/)、[网关](./gateway-service/)和[沙箱](./sandbox-service/)服务。下文以本地文本记忆读写为例。使用文件上传等功能时，另行部署对应服务并配置访问地址与凭证。

### Celery 任务分工

| 进程 | 消费队列 | 主要任务 |
|---|---|---|
| API Worker | `memory_tasks` | 常规记忆读写 |
| API Worker | `memory_fast_tasks`、`memory_rag_tasks` | 图记忆快写、RAG 索引写入 |
| API Worker | `periodic_tasks`、`reflection_tasks`、`memory_heavy_tasks` | 周期扫描、反思和遗忘 |
| API Worker | `document_tasks`、`graphrag_tasks`、`workflow_trigger_tasks` | 文档解析、GraphRAG 构建和工作流触发 |
| Jobs Worker | `memory_projection_tasks` | 存储 outbox 投影和清理 |
| Jobs Worker | `memory_jobs_tasks`、`memory_sweep_tasks`、`memory_admission_tasks` | 刷新记忆洞察和用户摘要缓存、后台扫描、任务准入 |

默认情况下，`memory-jobs` 的 Beat 定时触发 `profile-cache-scan`，由 Jobs Worker 扫描并刷新需要更新的记忆洞察和用户摘要缓存。API 保留扫描和刷新任务的入口，API Beat 不再调度这项扫描。

API 和 Jobs 各有独立的 Beat 排期，每套排期运行一个 Beat 实例。`app.celery_task_scheduler` 负责 API 任务入队控制。详见 [API 路由和排期](./api/app/celery_app.py)、[Jobs 排期](./memory-jobs/src/interfaces/tasks/schedules.py)及[共享队列定义](./packages/task-bridge-sdk/src/task_bridge/mem_router.py)。

---

## 实验室指标

> **评测适用版本**：以下成绩来自 MemoryBear 内部完整版本，包含部分尚未随开源版发布的算法与功能。

我们在两项广泛使用的长期记忆基准上评估 MemoryBear：**LongMemEval**（ICLR 2025）和 **LoCoMo**（ACL 2024）。评估指标包括 **LLM-as-a-Judge 准确率（J）**和 **Token 级 F1 分数（F1）**，数值越高表示性能越好。

内部完整版本在 LongMemEval 上的 LLM Judge 准确率为 **95.00%**，在 LoCoMo 上的 LLM Judge 准确率为 **91.54%**，Token-F1 为 **67.49**。

<img width="2256" height="1500" alt="MemoryBear 长期记忆基准测试结果：LoCoMo Overall Judge 91.54%，Overall F1 67.49" src="./assets/benchmark-assets/memorybear-benchmark-cn.png" />

> **LoCoMo 综合指标**：Overall Judge 为 **91.54%**，Overall F1 为 **67.49**。
>
> **评测口径**：MemoryBear 覆盖了 **446 道对抗性问题**并取得 **94.39%** 准确率；其他基线系统仅覆盖 1,540 道非对抗性问题，因此其综合成绩按四类非对抗性问题计算。按公开分项指标重新汇总，MemoryBear 在同一 1,540 道非对抗题上的 LLM Judge 准确率为 **90.71%**（1,397/1,540），计分 F1 为 **59.69**。1,986 道题的综合成绩不能直接与 1,540 道题的基线成绩作同口径比较。

### 评测配置与复现

| 评测项目 | LongMemEval | LoCoMo |
|---|---|---|
| 数据集规模 | 500 道问题 | 1,986 道问题、10 段长对话 |
| Reader 模型 | `qwen3.7-plus` | `qwen3.7-plus` |
| Judge 模型 | `qwen3.7-plus` | `qwen3.7-plus` |
| Temperature | 0 | 0 |
| 主要指标 | LLM Judge 准确率 | LLM Judge 准确率 |
| 补充指标 | — | Token 级 F1 |
| 记忆检索 | Memory Search API | 双说话人记忆检索与重排序 |

LoCoMo 评测会分别查询对话双方的记忆库，从每个记忆库检索 Top 50 候选，使用 `gte-rerank-v2` 重排至 Top 10 后合并。逐题召回内容、模型回答、LLM Judge 判定和汇总指标已公开在 [MemoryBear Evaluation Results](https://huggingface.co/datasets/redbearai/MemoryBear_eval_result)，评测代码与复现流程见 [MemoryBear Memory Benchmarks](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark)。

> **数据说明**：原始 LoCoMo 数据集中存在部分错误标注的标准答案，以上结果基于修正后的标准答案计算。LLM Judge 并非完全确定，即使 Temperature 为 0，少数边界问题的判定仍可能在不同复现运行中出现小幅变化。

---

## 快速开始

本地开发建议用 Docker 运行基础设施，在宿主机运行 Python 服务和前端。下面以全新克隆、同一台开发机和独立测试库为例。已有仓库可直接从[安装教程](#安装教程)开始。

```bash
git clone https://github.com/SuanmoSuanyangTechnology/MemoryBear.git
cd MemoryBear
```

1. 准备 Python 3.12、uv、Node.js、Docker 和 OpenSSL，启动 PostgreSQL、Neo4j、Redis、Elasticsearch 并安装插件。
2. 配置四个后端目录的环境变量，迁移数据库，启动模型服务、Profile 和 API。
3. 启动任务调度器、Worker 和 Beat，初始化管理员。将前端 `/api` 代理改为 `http://127.0.0.1:8000` 后启动前端。
4. 配置工作空间模型，完成一次异步写入和检索。

### Docker Compose 的适用范围

当前 [Compose 文件](./api/docker-compose.yml)记录了 API 的端口映射（`8002:8000`）和部分 Worker 配置，暂时无法独立启动完整环境。

- `worker-workflow-trigger` 依赖文件中未定义的 `redis` 服务。即使外部 Redis 正在运行，在准备好 `api/.env` 后执行 `(cd api && docker compose config --services)` 仍会报 `undefined service "redis"`。
- Compose 引用 `redbear-mem-open:latest` 和 `redbear_sandbox:latest`，没有构建步骤。[API Dockerfile](./api/Dockerfile) 需要额外准备 InfiniFlow、NLTK、Tika 和 tiktoken 资源，构建上下文还缺少本地依赖 `task-bridge-sdk` 的复制与放行规则。
- 文件没有启动下文的独立模型、Profile 和 Jobs 服务，也没有为 GraphRAG、反思和重计算队列配置消费者。
- 社区版无需启动 `worker-subscription-state` 和 `worker-subscription-email`。这两个 Worker 依赖企业版的订阅任务模块。

---

## 安装教程

所有命令使用 Bash，从包含 `api/`、`packages/` 和 `web/` 的仓库根目录执行。每个括号内的目录切换只在该条命令内生效。

### 1. 环境与依赖

后端要求 Python 3.12（`>=3.12,<3.13`）和 uv，前端使用 Node.js 20.19+ 或 22.12+ 和 npm。保留 `packages/` 目录，各服务通过相对路径安装共享依赖。

```bash
for service in api model-service memory-profile memory-jobs; do
  (cd "$service" && uv sync) || break
done
```

### 2. 启动基础服务

以下示例使用本机回环地址。仅在隔离开发环境中使用无认证的 Redis 和 Elasticsearch。已有服务可跳过对应命令，按实际地址与认证方式配置。下面的命令将 PostgreSQL 和 Neo4j 的密码分别保存到 Shell 变量 `PG_PASSWORD` 和 `GRAPH_PASSWORD`。示例用十六进制随机值，避免连接串中的特殊字符。在填完第 3 节的配置前，请保持当前终端打开。

```bash
PG_PASSWORD=$(openssl rand -hex 24)
GRAPH_PASSWORD=$(openssl rand -hex 24)

docker run -d --name memorybear-postgres -p 127.0.0.1:5432:5432 \
  -e POSTGRES_DB=redbear-mem -e POSTGRES_PASSWORD="$PG_PASSWORD" postgres:16
docker run -d --name memorybear-redis -p 127.0.0.1:6379:6379 redis:7
docker run -d --name memorybear-neo4j \
  -p 127.0.0.1:7474:7474 -p 127.0.0.1:7687:7687 \
  -e NEO4J_AUTH="neo4j/$GRAPH_PASSWORD" -e NEO4J_PLUGINS='["apoc"]' neo4j:5.26
docker run -d --name elasticsearch -p 127.0.0.1:9200:9200 \
  -e discovery.type=single-node -e xpack.security.enabled=false elasticsearch:8.15.0
```

Neo4j 使用向量索引和 APOC。等 Elasticsearch 可访问后，安装与其版本匹配的 [IK Analysis](https://github.com/infinilabs/analysis-ik) 插件并重启容器。重新创建原始镜像容器后需要再次安装。

```bash
docker exec elasticsearch bin/elasticsearch-plugin install --batch \
  https://get.infini.cloud/elasticsearch/analysis-ik/8.15.0
docker restart elasticsearch
```

重启完成后，确认分词结果的 `tokens` 数组非空。

```bash
curl -fsS http://127.0.0.1:9200/_analyze \
  -H 'Content-Type: application/json' \
  -d '{"analyzer":"ik_max_word","text":"数据库备份"}'
```

### 3. 配置环境变量

只在首次配置时复制模板，保留已有的 `.env`。下面两条 OpenSSL 命令依次生成 JWT 签名密钥和模型凭证加密密钥。请分别保存，避免提交到 Git。

```bash
test -f api/.env || cp api/env.example api/.env
for service in model-service memory-profile memory-jobs; do
  test -f "$service/.env" || cp "$service/.env.example" "$service/.env"
done
openssl rand -hex 32
openssl rand -base64 32
```

在 `api/.env` 中更新或添加以下配置。把尖括号占位符替换为实际值，数据库密码取自第 2 节的 Shell 变量，管理员密码由你设置。`SECRET_KEY` 为空、使用公开占位值或不足 32 字节时会拒绝启动。即使不发邮件也要填好 `SMTP_PORT`。超时、重试次数和端口等整数字段留空会导致配置解析失败。

```dotenv
DB_HOST=127.0.0.1
DB_PORT=5432
DB_USER=postgres
DB_PASSWORD=<PG_PASSWORD>
DB_NAME=redbear-mem
DB_AUTO_UPGRADE=false
NEO4J_URI=bolt://127.0.0.1:7687
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=<GRAPH_PASSWORD>
REDIS_HOST=127.0.0.1
REDIS_PORT=6379
REDIS_PASSWORD=
REDIS_DB=1
REDIS_DB_CELERY_BROKER=3
REDIS_DB_CELERY_BACKEND=4
ELASTICSEARCH_HOST=http://127.0.0.1
ELASTICSEARCH_PORT=9200
ELASTICSEARCH_REQUEST_TIMEOUT=120
ELASTICSEARCH_MAX_RETRIES=10
SMTP_PORT=587
MEMORY_READ_BACKEND=ELASTIC
MEMORY_PROFILE_BASE_URL=http://127.0.0.1:8083
MODEL_SERVICE_BASE_URL=http://127.0.0.1:8080
SECRET_KEY=<JWT_SECRET_HEX>
MODEL_CREDENTIALS_KEY=<MODEL_KEY_BASE64>
FIRST_SUPERUSER_EMAIL=admin@example.com
FIRST_SUPERUSER_PASSWORD=<ADMIN_PASSWORD>
```

`MEMORY_PROFILE_BASE_URL` 必须是仅包含协议、主机和可选端口的 HTTP(S) 地址。下表将 Profile 改用 `8083`，避免与模型服务的 `8080` 冲突。Elasticsearch 示例使用 HTTP，省略协议会使 API 尝试 HTTPS。

| 服务模板 | 对应 `.env` 中需要同步或修改的配置 |
|---|---|
| [model-service](./model-service/.env.example) | 与 API 使用相同的 `DB_*`、Redis 连接和 `MODEL_CREDENTIALS_KEY`。首次启动需要预置模型时设置 `LOAD_MODEL=true` |
| [memory-profile](./memory-profile/.env.example) | 设置 `PROFILE_PORT=8083`、`REDIS_URL=redis://127.0.0.1:6379/1`。添加 `TASK_BRIDGE_BROKER_URL=redis://127.0.0.1:6379/3` 和 `TASK_BRIDGE_RESULT_BACKEND=redis://127.0.0.1:6379/4` |
| [memory-jobs](./memory-jobs/.env.example) | 与 API 使用相同的 `REDIS_*`，保持 `JOBS_OUTBOX_PROJECTION_ENABLED=true` |

Profile 与 Jobs 的模板都使用 `DATABASE_HOST`、`DATABASE_PORT`、`DATABASE_USER`、`DATABASE_PASSWORD` 和 `DB_NAME`。将它们指向 API 使用的同一个库，并同步 `NEO4J_*`、`ELASTICSEARCH_*` 和 `MODEL_SERVICE_BASE_URL`。本地无认证的 Elasticsearch 示例中，清空各服务模板的 ES 用户名和密码。

### 4. 迁移并启动 HTTP 服务

先确认目标库是独立的本地测试库。按顺序执行两条迁移命令，第一条成功后再执行第二条。模型表依赖 API 迁移创建的 `tenants` 表，两个迁移链使用独立的版本表。示例已关闭 API 自动迁移。

```bash
(cd api && uv run --env-file .env alembic upgrade head)
(cd model-service && uv run --env-file .env alembic upgrade head)
```

以下每条常驻命令都在单独的终端从仓库根目录执行。先启动模型服务和 Profile，再启动 API。

```bash
(cd model-service && uv run --env-file .env uvicorn src.main:app --host 127.0.0.1 --port 8080)
(cd memory-profile && uv run --env-file .env uvicorn src.entry:app --host 127.0.0.1 --port 8083)
(cd api && uv run --env-file .env uvicorn app.main:app --host 127.0.0.1 --port 8000)
```

分别检查服务就绪状态。API 的 `/health/ready` 检查 PostgreSQL、Redis、Neo4j、Elasticsearch 和消息代理。第 7 节另行验证异步写入和检索。

```bash
curl -fsS http://127.0.0.1:8080/internal/v1/health/ready
curl -fsS http://127.0.0.1:8083/internal/v1/health/ready
curl -fsS http://127.0.0.1:8000/health/ready
```

### 5. 启动异步任务

先启动 API 调度器和写入 Worker。常规写入、快写和 RAG 索引都依赖后台消费。以下并发数仅作本地示例。

```bash
(cd api && uv run --env-file .env python -m app.celery_task_scheduler)
(cd api && uv run --env-file .env celery -A app.celery_worker.celery_app worker -l INFO -P threads -c 4 -Q memory_tasks -n memory@%h)
(cd api && uv run --env-file .env celery -A app.celery_worker.celery_app worker -l INFO -P threads -c 4 -Q memory_fast_tasks,memory_rag_tasks -n fast@%h)
```

启动 Jobs 的索引投影、普通任务和扫描 Worker，再启动 Jobs Beat。使用 Elasticsearch 读图记忆时，重点检查 `memory_projection_tasks` 的消费情况。

```bash
(cd memory-jobs && uv run --env-file .env celery -A src.entry:celery_app worker -l INFO -P threads -c 4 -Q memory_projection_tasks -n projection@%h)
(cd memory-jobs && uv run --env-file .env celery -A src.entry:celery_app worker -l INFO -P threads -c 4 -Q memory_jobs_tasks -n jobs@%h)
(cd memory-jobs && uv run --env-file .env celery -A src.entry:celery_app worker -l INFO -P threads -c 4 -Q memory_sweep_tasks,memory_admission_tasks -n sweep@%h)
(cd memory-jobs && uv run --env-file .env celery -A src.entry:celery_app beat -l INFO --schedule=/tmp/memorybear-jobs-beat)
```

要执行周期反思、遗忘或工作流触发，再启动下面的 API Worker 和 API Beat。最后一条命令用于文档解析和 GraphRAG。示例在本地合并了部分队列，部署时可按负载分开。

```bash
(cd api && uv run --env-file .env celery -A app.celery_worker.celery_app worker -l INFO -P prefork -c 2 -Q periodic_tasks,workflow_trigger_tasks -n periodic@%h)
(cd api && uv run --env-file .env celery -A app.celery_worker.celery_app worker -l INFO -P prefork -c 2 -Q reflection_tasks,memory_heavy_tasks -n heavy@%h)
(cd api && uv run --env-file .env celery -A app.celery_worker.celery_app beat -l INFO --schedule=/tmp/memorybear-api-beat)
(cd api && uv run --env-file .env celery -A app.celery_worker.celery_app worker -l INFO -P prefork -c 2 -Q document_tasks,graphrag_tasks -n document@%h)
```

### 6. 初始化管理员并启动前端

首次初始化前，在 `api/.env` 中设置自己的 `FIRST_SUPERUSER_EMAIL` 和 `FIRST_SUPERUSER_PASSWORD`，如有改动请重启 API。下面的接口只返回创建结果，已有超级管理员时会跳过创建。

```bash
curl -fsS -X POST http://127.0.0.1:8000/api/setup
```

编辑 [web/vite.config.ts](./web/vite.config.ts)，在现有 `/api` 代理中将 `target` 从前端自身的 `http://localhost:5175` 改为 `http://127.0.0.1:8000`。保留其余配置。

```bash
(cd web && npm install && npm run dev)
```

打开 [管理后台](http://127.0.0.1:5175) 并用配置的管理员账号登录。[API 文档](http://127.0.0.1:8000/docs)提供接口列表。

### 7. 验证记忆写入和检索

在测试工作空间选择 Neo4j 存储，配置可用的模型渠道、LLM、Embedding 模型和默认记忆配置。将具有 `memory` 权限的工作空间 API Key 保存到当前终端变量 `API_KEY`。创建或获取测试用户。

```bash
curl -fsS http://127.0.0.1:8000/v1/end_user/create \
  -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' \
  -d '{"other_id":"readme-demo"}'
```

将响应中的 `data.id` 保存为 `END_USER_ID`，使用这个 UUID 写入一条用户消息。

```bash
curl -fsS http://127.0.0.1:8000/v1/memory/write \
  -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' \
  -d '{"end_user_id":"'"$END_USER_ID"'","messages":[{"role":"user","content":"我最喜欢的茶是龙井。"}]}'
```

确认 `data.task_ids` 非空后，检查 Worker 日志，等待写入和索引投影完成。再用同一用户检索，确认响应成功且 `data.intermediate_outputs` 中包含与“龙井”相关的记忆。首次未命中时，先检查下方 FAQ 中的异步任务，再重试读取。

```bash
curl -fsS http://127.0.0.1:8000/v1/memory/read/sync \
  -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' \
  -d '{"end_user_id":"'"$END_USER_ID"'","message":"龙井","search_switch":"5"}'
```

这条请求只做全文检索。将 `search_switch` 改为 `"2"` 可检查混合检索，同时查看 Embedding 调用日志，确认向量检索成功。

---

## FAQ

### 社区版和企业版有什么区别？

MemoryBear 社区版开源，支持自主部署和二次开发，包含[核心特性](#核心特性)中介绍的 5 个记忆引擎。企业版提供面向企业场景的扩展功能，具体范围以对应版本的发布说明为准。

### 公开的 Benchmark 成绩对应哪个版本？

当前公布的 LongMemEval 和 LoCoMo 成绩来自 MemoryBear 内部完整版本，其中包含部分未随社区版发布的算法与功能。本仓库采用 [Apache-2.0 许可证](LICENSE)，不包含全部企业版扩展或内部研究能力。这不代表社区版能够复现内部版本的成绩；实测结果取决于具体版本、模型、配置和运行环境。详见[评测配置及结果](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark/blob/main/docs/results.md)。

### 公开评测材料可以独立复现哪些环节？

[评测流程](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark/blob/main/docs/pipeline.md)分为写入、检索、回答生成和评分四个阶段。一键复现脚本使用公开的逐题检索上下文，独立重跑的是**回答生成和评分**，而不是重新执行记忆写入、整合和检索。仓库也记录了前两个阶段依赖 MemoryBear 服务的脚本，但复现已公布的内部版本完整流程仍需对应服务及配置，写入映射清单尚未公开。现有材料不能证明第三方已完成内部版本的端到端闭环复现。

[逐题评测产物](https://huggingface.co/datasets/redbearai/MemoryBear_eval_result)支持检查检索上下文、回答、判定及汇总成绩。如需独立验证记忆系统本身，应从空记忆库开始，依照原始时间戳写入对话、等待写入及索引完成、逐题检索并独立评分，同时记录版本、模型、参数和耗时。

### LoCoMo 不同系统的对比是否采用相同口径？

综合成绩并非完全同口径。MemoryBear 内部评测覆盖 1,986 道题（含 446 道对抗题）；表中其他基线仅覆盖 1,540 道非对抗题。根据公开[分项指标](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark/blob/main/results/locomo/memorybear/memorybear_locomo_metrics.json)，MemoryBear 在相同四类非对抗题上的 Judge 准确率为 90.71%（1,397/1,540），计分 F1 为 59.69，而非全量的 91.54% 和 67.49。即使采用同一子集，仍需对齐具体题目、修正后的参考答案、Reader/Judge 模型、检索预算和评分规则。

目前仓库提供 [MemoryBear](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark/tree/main/results/locomo/memorybear)、[Mem0](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark/tree/main/results/locomo/mem0) 和 [MemOS](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark/tree/main/results/locomo/memos) 的 LoCoMo 评测产物，并非所有已列基线均有逐题材料。现有对比没有纳入 Letta 和全上下文 Reader 基线。这些属于现阶段评测证据的局限，不能据此宣称优于未测试的系统或配置。欢迎社区在统一口径下补充对比。

### GitHub Star 和公开 Issue 数量能代表实际使用规模吗？

Star、公开 Issue 和 Discussions 反映的是不同类型的公开社区互动，均不直接等于活跃部署数、付费客户数或海外用户规模。Issue 数量较少不代表已得到广泛生产验证，也不意味着没有缺陷。欢迎通过 [Issues](https://github.com/SuanmoSuanyangTechnology/MemoryBear/issues) 和 [Discussions](https://github.com/SuanmoSuanyangTechnology/MemoryBear/discussions) 提交独立复现、问题反馈、使用案例及有依据的批评。

### 如何看待安全研究报告和修复情况？

开源并不意味着没有安全风险，应结合受影响版本及配置判断每一项报告。例如 [@28Hus](https://github.com/28Hus) 在 [#2760](https://github.com/SuanmoSuanyangTechnology/MemoryBear/issues/2760) 中报告默认签名密钥配置的安全风险，启动校验修复已在 [#2926](https://github.com/SuanmoSuanyangTechnology/MemoryBear/pull/2926) 合并，并在 [v0.5.8](https://github.com/SuanmoSuanyangTechnology/MemoryBear/releases/tag/v0.5.8) 发布说明中致谢。修复合并不等于所有部署已升级，也不代表其他权限隔离和依赖风险全部解决。请参考[安全政策](SECURITY.md)、已发布的[安全公告](https://github.com/SuanmoSuanyangTechnology/MemoryBear/security/advisories)及对应版本发布说明；发现新的疑似漏洞请通过私密渠道报告。

### 评测成绩和商业宣传数字能代表百分之百的记忆召回或企业付费规模吗？

不能。某个评测分项达到 100%，不代表所有实际场景的记忆召回都准确。评测指标只适用于特定数据集、版本和运行配置。商业数据也应区分付费企业主体、个人订阅及账号数，明确统计周期和去重口径。本 README 不提供经审计的客户数量，评测成绩也不能代替客户实际采用情况或生产可靠性的证据。

### 为什么写入记忆后暂时无法检索到对应内容？

在采用 Neo4j 图存储的工作空间中，符合记忆条件的用户消息会派发两条独立的异步链路。**快写（Fast Write）** 对消息进行轻量清洗和向量化，优先形成可检索的对话记忆（`Dialogue`）。常规写入负责更完整的记忆萃取和知识关联，完成后可接管同一对话节点。写入接口返回的 `task_ids` 对应常规写入任务。快写及索引更新的完成状态需独立确认。

如果新写入的内容暂时无法检索，建议按以下顺序排查：

1. 确认消息角色为 `user`，写入和检索使用同一 `end_user_id`，并检查适用的记忆开关。RAG 存储不走上述快写链路。
2. 检查 API 任务调度器和 Worker 日志。确认 `app.celery_task_scheduler` 正在运行，常规和快写 Worker 分别消费 `memory_tasks` 和 `memory_fast_tasks`，并检查对应消息的执行结果。
3. 检查 Redis 服务是否正常，确认 API、任务调度器及快写 Worker 均能连接 Redis，使用部署配置连接 Redis 执行 `PING`，预期返回 `PONG`。核对各服务的 Redis 地址、端口、认证信息及对应的 `REDIS_DB`、`REDIS_DB_CELERY_BROKER` 和 `REDIS_DB_CELERY_BACKEND` 配置。若设置了 `CELERY_BROKER_URL`，应确认任务生产端和消费端使用同一 Broker。
4. 检查 Embedding 模型、Neo4j 中的 `Dialogue` 节点及其 `write_mode`。使用 Elasticsearch 时，检查 Jobs Beat、`memory_projection_tasks` Worker 和存储 outbox 中是否有积压或失败的记录。
5. 调用 `POST /v1/memory/read/sync`，使用 `search_switch="5"`（极速关键词检索）验证原文关键词，或使用 `search_switch="2"`（快速混合检索），检查返回的 `intermediate_outputs`。常规写入接管后，`Dialogue` 的 `write_mode` 会变为 `normal`，此时应结合已萃取的结构化记忆判断召回情况。

### 为什么记忆更新后仍可能保留历史记录？

长期记忆需要支持当前事实查询和历史事实追溯。例如在居住地发生变化后，过去的居住经历仍可能有价值。评估记忆更新能力时，建议分别验证当前事实的检索、历史事实的检索，以及最终回答是否符合询问的时间范围。

### 为什么遗忘机制没有立即清理记忆？

不同遗忘路径有各自的触发条件。手动节点融合根据激活值、未访问时间及关联关系筛选候选；后台配额遗忘在活跃记忆数量超过触发阈值时执行清理，目标保留数量用于确定清理目标。测试时请确认所使用的接口、触发阈值、遗忘配置及后台任务执行情况。

### 如何评估 MemoryBear 的接口性能？

接口响应时间受版本、硬件、数据规模、检索模式、并发量及外部模型调用影响。建议分别测量包含大模型生成的问答链路、纯记忆检索和完整 HTTP 请求的耗时，并在相同负载条件下报告平均延迟、P50、P95 和 QPS。

---

## 技术栈

| 层级 | 技术 |
|------|------|
| 后端框架 | FastAPI + Uvicorn |
| 异步任务 | Celery（多队列：memory_tasks / memory_projection_tasks / memory_jobs_tasks 等） |
| 主数据库 | PostgreSQL（示例使用 16） |
| 图数据库 | Neo4j（本地示例使用 5.26 和 APOC 插件） |
| 搜索引擎 | Elasticsearch 8.x（关键词 + 语义向量混合） |
| 缓存/队列 | Redis（示例使用 7） |
| ORM | SQLAlchemy 2.0 + Alembic |
| LLM 集成 | LangChain / OpenAI / DashScope / AWS Bedrock |
| MCP 集成 | fastmcp + langchain-mcp-adapters |
| 前端框架 | React 18 + TypeScript + Vite（rolldown-vite） |
| UI 组件库 | Ant Design 5.x |
| 图可视化 | AntV X6 + ECharts + D3.js |
| 包管理 | uv（后端）/ npm（前端） |

---

## 许可证

本项目采用 [Apache License 2.0](LICENSE) 开源协议。

---

## 致谢与交流

### 🤝 贡献者

感谢所有为 MemoryBear 作出贡献的开发者！欢迎通过 [GitHub Issues](https://github.com/SuanmoSuanyangTechnology/MemoryBear/issues) 和 Pull Request 参与项目建设。

<p>
  <a href="https://github.com/SuanmoSuanyangTechnology/MemoryBear/graphs/contributors">
    <img src="https://contrib.rocks/image?repo=SuanmoSuanyangTechnology/MemoryBear" width="744" alt="MemoryBear contributors" />
  </a>
  <a href="https://github.com/lpisu98">
    <img src="./assets/contributors/lpisu98.png" width="59" height="59" align="bottom" alt="@lpisu98" title="@lpisu98" />
  </a>
  <a href="https://github.com/28Hus">
    <img src="./assets/contributors/28Hus.png" width="59" height="59" align="bottom" alt="@28Hus" title="@28Hus" />
  </a>
</p>

**特别感谢社区贡献者：** [@dlwlgnsrhy](https://github.com/dlwlgnsrhy) · [@h55n](https://github.com/h55n) · [@kbkb628](https://github.com/kbkb628) · [@octo-patch](https://github.com/octo-patch) · [@lpisu98](https://github.com/lpisu98) · [@28Hus](https://github.com/28Hus)

- **问题反馈**：请提交 [Issue](https://github.com/SuanmoSuanyangTechnology/MemoryBear/issues)
- **贡献代码**：请阅读 [贡献指南](CONTRIBUTING.md)，提交 [Pull Request](https://github.com/SuanmoSuanyangTechnology/MemoryBear/pulls) 前请先创建功能分支并遵循 Conventional Commits 格式
- **社区讨论**：[GitHub Discussions](https://github.com/SuanmoSuanyangTechnology/MemoryBear/discussions)
- **微信社群**：扫描下方二维码加入微信交流群

![WeChat QR](https://github.com/user-attachments/assets/8c81885c-4134-40d5-96e2-7f78cc082dc6)

- **Star 历史**：

[![Star History Chart](https://star-history.dera.page/svg?repos=SuanmoSuanyangTechnology/MemoryBear&type=Date)](https://star-history.dera.page/#SuanmoSuanyangTechnology/MemoryBear&type=Date)

- **联系我们**：jiezhimin@redbearai.com
