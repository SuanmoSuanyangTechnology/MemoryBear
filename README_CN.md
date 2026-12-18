<img width="2346" height="1310" alt="MemoryBear Hero Banner" src="https://github.com/user-attachments/assets/77f3e31a-3a20-4f17-8d2d-d88d85acf19e" />

<div align="center">

# MemoryBear — 让 AI 拥有如同人类一样的记忆

**新一代 AI 记忆管理系统 · 感知 · 提炼 · 关联 · 遗忘**

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12+-green?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-teal?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Neo4j](https://img.shields.io/badge/Neo4j-5.13+-blue?logo=neo4j&logoColor=white)](https://neo4j.com/)
[![Gitee Sync](https://img.shields.io/github/actions/workflow/status/SuanmoSuanyangTechnology/MemoryBear/sync-to-gitee.yml?label=Gitee%20Sync&logo=gitee&logoColor=white)](https://github.com/SuanmoSuanyangTechnology/MemoryBear/actions/workflows/sync-to-gitee.yml)

中文 | [English](./README.md)

[快速开始](#快速开始) · [安装教程](#安装教程) · [核心特性](#核心特性) · [架构总览](#架构总览) · [实验室指标](#实验室指标) · [论文](#论文)

</div>

---

## 项目简介

MemoryBear 是红熊 AI 自主研发的新一代 AI 记忆系统，核心突破在于跳出传统知识"静态存储"的局限，以生物大脑认知机制为原型，构建了具备**感知 → 提炼 → 关联 → 遗忘**全生命周期的智能知识处理体系。

与传统记忆管理工具将知识视为"待检索的静态数据"不同，MemoryBear 通过复刻大脑海马体的记忆编码、新皮层的知识固化及突触修剪的遗忘机制，让知识具备动态演化的"生命特征"，将 AI 与用户的交互关系从**被动查询**升级为**主动辅助认知**。

## 论文

| 论文 | 描述 |
|------|------|
| 📄 [Memory Bear AI: A Breakthrough from Memory to Cognition](https://memorybear.ai/pdf/memoryBear) | MemoryBear 核心技术报告 |
| 📄 [Memory Bear AI Memory Science Engine for Multimodal Affective Intelligence](https://arxiv.org/abs/2603.22306) | 多模态情感智能记忆科学引擎技术报告 |
| 📄 [A-MBER: Affective Memory Benchmark for Emotion Recognition](https://arxiv.org/abs/2604.07017) | 情感记忆基准测试集 |
| 📄 [GAPMem: Boundary-First Graph-Constrained Preference Memory Formation for Personalized LLM Agents](https://arxiv.org/abs/2612.05422) | 基于图约束的偏好记忆构建与检索 |
| 📄 [Setting, Topic, Target, and Goal: Modeling Contextual Applicability for Preference Memory Retrieval in LLM Agents](https://arxiv.org/abs/2612.10557) | 判断历史偏好何时适用于当前语境的框架 |
## 为什么需要 MemoryBear

### 单模型的知识遗忘

- **上下文窗口限制**：主流大模型上下文窗口通常为 8k–32k tokens，长对话中早期信息会被"挤出"，导致后续回复脱离历史语境
- **静态知识库割裂**：训练数据是静态快照，无法实时吸收用户对话中的个性化信息（偏好、历史记录等）
- **注意力近因效应**：Transformer 自注意力对长距离依赖的捕捉能力随序列长度下降，过度关注最新输入而忽略早期关键信息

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

<img width="2294" height="1154" alt="MemoryBear Core Features" src="https://github.com/user-attachments/assets/e90153d3-378f-47e8-a367-622121621566" />

### 记忆萃取引擎

从非结构化对话和文档中进行**语义级解析**，精准提取：

- **陈述句核心信息**：剥离冗余修饰，保留"主体-行为-对象"核心逻辑
- **三元组数据**：自动抽取实体关系（如 `MemoryBear → 核心功能 → 知识萃取`），为图谱存储提供基础数据单元
- **时序信息锚定**：自动提取并标记时间戳，支持时间维度的知识追溯
- **智能摘要生成**：支持自定义摘要长度（50–500 字）与侧重点，10 页技术文档 3 秒内生成精简摘要

### 图谱存储（Neo4j）

采用**图数据库优先**架构，对接 Neo4j，突破传统关系型数据库"关联弱、查询繁"的局限：

- 支持百万级知识实体及千万级关联关系
- 涵盖上下位、因果、时序、逻辑等 12 种核心关系类型
- 萃取的三元组直接同步至 Neo4j，自动构建初始知识图谱
- 支持图谱可视化交互，实现"机器构建 + 人工优化"协同管理

### 混合搜索

**关键词检索 + 语义向量检索**双引擎融合：

- 关键词检索基于 Elasticsearch，毫秒级精准定位结构化信息
- 语义向量检索通过 BERT 模型编码，识别同义词、近义词及隐含意图
- 先语义扩大候选范围，再关键词精准筛选，检索准确率达 **92%**，较单一方式提升 **35%**

### 记忆遗忘引擎

灵感源于生物大脑**突触修剪**机制，通过"记忆强度 + 时效"双维度模型实现知识动态衰减：

- 每条知识分配初始记忆强度，结合调用频率和关联活跃度实时更新
- 知识强度低于阈值后进入**休眠 → 衰减 → 清除**三阶段流程
- 系统冗余知识占比控制在 **8%** 以内，较无遗忘机制系统降低 **60%** 以上

### 自我反思引擎

每日定时触发自动反思流程，模拟人类"复盘总结"认知行为：

- **一致性校验**：检测关联知识间的逻辑冲突，标记可疑知识推送人工审核
- **价值评估**：统计调用频次和关联贡献度，高价值知识强化，低价值知识加速衰减
- **关联优化**：基于近期检索行为调整知识间关联权重，强化高频关联路径

### FastAPI 服务层

统一服务架构，暴露两套 API：

| API 类型 | 路径前缀 | 认证方式 | 用途 |
|----------|----------|----------|------|
| 管理端 API | `/api` | JWT | 系统配置、权限管理、日志查询 |
| 服务端 API | `/v1` | API Key | 知识萃取、图谱操作、搜索查询、遗忘控制 |

- 平均响应延迟低于 **50ms**，单实例支撑 **1000 QPS** 并发
- 自动生成 Swagger 文档，支持 Docker 容器化部署
- 兼容企业级微服务体系，可对接 CRM、OA、研发管理等业务系统

---

## 架构总览

<img src="https://github.com/user-attachments/assets/2424784c-0b9d-4560-94a9-36cb1f98d889" alt="MemoryBear System Architecture" width="100%"/>

**Celery 多队列异步架构（docker-compose 共 7 类 Worker）：**

| 队列 | Worker 类型 | 并发 | 用途 |
|------|-------------|------|------|
| `memory_tasks` | threads | 100 | 记忆读写（asyncio 友好） |
| `memory_fast_tasks` | threads | 32 | 高频快速写入 + RAG 记忆索引写入（独立队列，避免互相阻塞） |
| `document_tasks` | prefork | 4 | 文档解析（CPU 密集） |
| `periodic_tasks` | prefork | 2 | 定时任务、反思引擎、各类扫描器 |
| `workflow_trigger_tasks` | prefork | 2 | 工作流定时触发 |
| `subscription_state_tasks` | prefork | 4 | 订阅状态变更（企业版） |
| `subscription_email_tasks` | prefork | 4 | 订阅到期提醒邮件（企业版） |

另有 `graphrag_tasks`、`reflection_tasks`、`memory_heavy_tasks` 等任务队列（GraphRAG 构建、二层反思/去重、遗忘与洞察生成等重计算任务），配合独立任务调度器 `celery_task_scheduler` 与 Celery Beat 协同工作。

---

## 实验室指标

> **评测适用版本**：以下成绩来自 MemoryBear 内部完整版本，包含部分尚未随开源版发布的算法与功能。

我们在两项广泛使用的长期记忆基准上评估 MemoryBear：**LongMemEval**（ICLR 2025）和 **LoCoMo**（ACL 2024）。评估指标包括 **LLM-as-a-Judge 准确率（J）**和 **Token 级 F1 分数（F1）**，数值越高表示性能越好。

MemoryBear 在两项基准中均取得领先的综合表现：LongMemEval 的 LLM Judge 准确率达到 **95.00%**，LoCoMo 的 LLM Judge 准确率达到 **91.54%**、Token-F1 达到 **67.49**。MemoryBear 尤其在单跳检索、多跳推理、时序推理、知识更新和对抗性问题等任务上展现出突出的长期记忆能力。

<img width="2256" height="1500" alt="MemoryBear 长期记忆基准测试结果：LoCoMo Overall Judge 91.54%，Overall F1 67.49" src="./assets/benchmark-assets/memorybear-benchmark-cn.png" />

> **LoCoMo 综合指标**：Overall Judge 为 **91.54%**，Overall F1 为 **67.49**。
>
> **评测口径**：MemoryBear 覆盖了 **446 道对抗性问题**并取得 **94.39%** 准确率；其他基线系统仅覆盖 1,540 道非对抗性问题，因此其综合成绩按四类非对抗性问题计算。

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

### Docker Compose 一键启动（推荐）

**前提条件**：已安装 [Docker Desktop](https://www.docker.com/products/docker-desktop/)。

```bash
# 1. 克隆项目
git clone https://github.com/SuanmoSuanyangTechnology/MemoryBear.git
cd MemoryBear/api

# 2. 启动基础服务（PostgreSQL / Neo4j / Redis / Elasticsearch）
# 请先通过 Docker Desktop 拉取并启动以下镜像（详见安装教程 3.2 节）

# 3. 配置环境变量
cp env.example .env
# 编辑 .env，填写数据库连接信息和 LLM API Key

# 4. 初始化数据库
pip install uv && uv sync
alembic upgrade head

# 5. 启动 API + Celery Workers + Beat 调度器
docker-compose up -d

# 6. 初始化系统，获取超级管理员账号
curl -X POST http://127.0.0.1:8002/api/setup
```

> **注意**：`docker-compose.yml` 包含 API 服务、Celery Workers、任务调度器（`celery_task_scheduler`）和沙箱（sandbox）服务，基础服务（PostgreSQL、Neo4j、Redis、Elasticsearch）需要单独启动。
>
> **端口说明**：Docker Compose 部署默认端口为 `8002`，手动启动默认端口为 `8000`。下文安装教程以手动启动（`8000`）为例。

服务启动后访问：
- API 文档：http://localhost:8002/docs
- 管理后台：http://localhost:5175（启动前端后）

**默认管理员账号：**
- 账号：`admin@example.com`
- 密码：`admin_password`

### 手动启动

> 以下为精简命令，详细步骤请参考 [安装教程](#安装教程)。

```bash
# 后端
cd api
pip install uv && uv sync
alembic upgrade head
uv run -m app.main

# 前端（新终端）
cd web
npm install && npm run dev
```

---

## 安装教程

### 一、环境要求

| 组件 | 版本要求 | 用途 |
|------|----------|------|
| Python | 3.12（不支持 3.13+） | 后端运行环境 |
| Node.js | 20.19+ 或 22.12+ | 前端运行环境 |
| PostgreSQL | 13+ | 主数据库 |
| Neo4j | 4.4+ | 知识图谱存储 |
| Redis | 6.0+ | 缓存与消息队列 |
| Elasticsearch | 8.x | 混合搜索引擎 |

### 二、项目获取

```bash
git clone https://github.com/SuanmoSuanyangTechnology/MemoryBear.git
```

<img src="https://github.com/SuanmoSuanyangTechnology/MemoryBear/releases/download/assets-v1.0/assets__directory-structure.svg" alt="Directory Structure" width="100%"/>

### 三、后端 API 服务启动

#### 3.1 安装 Python 依赖

```bash
# 安装依赖管理工具 uv
pip install uv

# 切换到 API 目录
cd api

# 安装依赖
uv sync

# 激活虚拟环境
# Windows (PowerShell，在 api 目录下)
.venv\Scripts\Activate.ps1
# Windows (cmd，在 api 目录下)
.venv\Scripts\activate.bat
# macOS / Linux
source .venv/bin/activate
```

#### 3.2 安装基础服务（Docker 镜像）

使用 Docker Desktop 安装所需镜像：[下载 Docker Desktop](https://www.docker.com/products/docker-desktop/)

**PostgreSQL**

拉取镜像：search → select → pull

<img width="1280" height="731" alt="PostgreSQL Pull" src="https://github.com/user-attachments/assets/96272efe-50ca-4a32-9686-5f23bc3f6c93" />

创建容器：

<img width="1280" height="731" alt="PostgreSQL Container" src="https://github.com/user-attachments/assets/074ea9da-9a3d-401b-b14b-89b81e05487e" />

<img width="1280" height="731" alt="PostgreSQL Running" src="https://github.com/user-attachments/assets/a14744cd-9350-4a2f-87dd-6105b072487d" />

**Neo4j**

拉取镜像方式同上。创建容器时需映射两个关键端口，并设置初始密码：
- `7474`：Neo4j Browser
- `7687`：Bolt 协议

> **重要**：必须同时添加环境变量 `NEO4J_PLUGINS=["apoc"]` 安装 APOC 插件（后端图引擎硬依赖，官方镜像默认不带）。若通过 Docker Desktop 图形界面配置不便，可直接用命令行创建容器：
>
> ```bash
> docker run -d --name memorybear-neo4j \
>   -p 7474:7474 -p 7687:7687 \
>   -e NEO4J_AUTH=neo4j/<初始密码，至少 8 位> \
>   -e NEO4J_PLUGINS='["apoc"]' \
>   neo4j:5
> ```

<img width="1280" height="731" alt="Neo4j Container" src="https://github.com/user-attachments/assets/881dca96-aec0-4d43-82d0-bb0402eadaf8" />

<img width="1280" height="731" alt="Neo4j Running" src="https://github.com/user-attachments/assets/87423c90-22e8-44a9-a00a-df5d4dce4909" />

**Redis**：同上步骤拉取并创建容器。

**Elasticsearch**

拉取 Elasticsearch 8.x 镜像并创建容器，映射端口 `9200`（HTTP API）和 `9300`（集群通信）。首次启动建议关闭安全认证以简化配置：

```bash
docker run -d --name elasticsearch \
  -p 9200:9200 -p 9300:9300 \
  -e "discovery.type=single-node" \
  -e "xpack.security.enabled=false" \
  elasticsearch:8.15.0
```

安装与 Elasticsearch 版本一致的 [IK Analysis](https://github.com/infinilabs/analysis-ik)
插件，以便 MemoryBear 的全文检索使用 `ik_max_word` 分词器。

```bash
docker exec elasticsearch bin/elasticsearch-plugin install --batch \
  https://get.infini.cloud/elasticsearch/analysis-ik/8.15.0
docker restart elasticsearch
```

Elasticsearch 恢复后，验证 `ik_max_word` 能否对文本分词。响应中的 `tokens` 数组应非空。

```bash
curl -fsS http://localhost:9200/_analyze \
  -H 'Content-Type: application/json' \
  -d '{"analyzer":"ik_max_word","text":"数据库备份"}'
```

更换 Elasticsearch 版本时，请使用对应版本的插件。使用原始镜像重新创建容器后，
请在执行检索前重新安装插件。

#### 3.3 配置环境变量

```bash
cp env.example .env
```

编辑 `.env` 填写以下核心配置：

```bash
# Neo4j 图数据库
NEO4J_URI=bolt://localhost:7687
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=your-password

# PostgreSQL 数据库
DB_HOST=127.0.0.1
DB_PORT=5432
DB_USER=postgres
DB_PASSWORD=your-password
DB_NAME=redbear-mem

# 首次启动设为 true，自动迁移数据库
DB_AUTO_UPGRADE=true

# Redis
REDIS_HOST=127.0.0.1
REDIS_PORT=6379
REDIS_DB=1
REDIS_PASSWORD=

# Celery
REDIS_DB_CELERY_BROKER=1
REDIS_DB_CELERY_BACKEND=2

# Elasticsearch
ELASTICSEARCH_HOST=127.0.0.1
ELASTICSEARCH_PORT=9200

# JWT 密钥（必填）。用 `openssl rand -hex 32` 为每个部署生成唯一值后填入。
# 为空、使用公开占位值或不足 32 字节时，API 将拒绝启动。
SECRET_KEY=
```

#### 3.4 初始化 PostgreSQL 数据库

数据库连接由 `.env` 中的 `DB_*` 环境变量自动读取（`migrations/env.py` 动态生成连接串），无需修改 `alembic.ini`。

执行迁移，创建完整表结构：

```bash
alembic upgrade head
```

> **提示**：`.env` 中 `DB_AUTO_UPGRADE=true` 时，API 服务启动时会自动执行 `alembic upgrade head`。
> 迁移脚本位于 `api/migrations/versions/` 目录，执行前请确认该目录下存在迁移文件。

<img width="1076" height="341" alt="Alembic Migration" src="https://github.com/user-attachments/assets/6970a8e6-712b-4f49-937a-f5870a2d1a2a" />

<img width="1280" height="680" alt="Database Tables" src="https://github.com/user-attachments/assets/8bbec421-de0c-472b-a7ce-8b89cc1e2efd" />

#### 3.5 启动 API 服务

```bash
uv run -m app.main
```

访问 API 文档：http://localhost:8000/docs

<img width="1280" height="675" alt="API Docs" src="https://github.com/user-attachments/assets/6d1c71b7-9ee8-4f80-9bed-19c410d6e85f" />

#### 3.6 启动 Celery Worker（可选，用于异步任务）

```bash
# 记忆任务 Worker（线程池，支持高并发 asyncio）
celery -A app.celery_worker.celery_app worker -E --loglevel=info --pool=threads --concurrency=100 --queues=memory_tasks -n memory_worker@%h

# 快速写入 Worker（线程池，独立队列，避免与普通写入互相阻塞；同时消费 memory_rag_tasks）
celery -A app.celery_worker.celery_app worker -E --loglevel=info --pool=threads --concurrency=32 --queues=memory_fast_tasks,memory_rag_tasks -n memory_fast_worker@%h

# 文档解析 Worker（进程池，CPU 密集型）
celery -A app.celery_worker.celery_app worker -E --loglevel=info --pool=prefork --concurrency=4 --queues=document_tasks --max-tasks-per-child=100 -n document_worker@%h

# 定时任务 Worker（反思引擎、各类扫描器）
celery -A app.celery_worker.celery_app worker -E --loglevel=info --pool=prefork --concurrency=2 --queues=periodic_tasks --max-tasks-per-child=50 -n periodic_worker@%h

# 工作流触发 Worker
celery -A app.celery_worker.celery_app worker -E --loglevel=info --pool=prefork --concurrency=2 --queues=workflow_trigger_tasks --max-tasks-per-child=50 -n workflow_trigger_worker@%h

# Beat 调度器
celery -A app.celery_worker.celery_app beat --loglevel=info

# 任务调度器服务（任务入队限流与准入控制）
python -m app.celery_task_scheduler
```

> **提示**：以上为核心 Worker，完整部署（含 GraphRAG、订阅/通知等企业版队列 Worker）推荐直接使用 `docker-compose up -d`。

### 四、前端 Web 应用启动

#### 4.1 安装依赖

```bash
cd web
npm install
```

> **注意**：企业内网环境需执行 `npm run install:private` 安装私有组件 `@redbear/memory-brick`（开发环境使用 `npm run install:private:dev`）；外网环境该脚本会自动检测并跳过，不影响启动。

#### 4.2 修改 API 代理配置

编辑 `web/vite.config.ts`，将 `/api` 代理的 `target` 指向后端 API 服务（前端 dev server 默认端口为 `5175`）：

```typescript
proxy: {
  '/api': {
    target: 'http://127.0.0.1:8000',  // 后端 API 地址，按实际部署地址修改
    changeOrigin: true,
  },
}
```

#### 4.3 启动前端服务

```bash
npm run dev
```

<img width="935" height="311" alt="Frontend Start" src="https://github.com/user-attachments/assets/9f339423-19e5-4ba6-bfb5-c03e0953fded" />

<img width="1280" height="652" alt="Frontend UI" src="https://github.com/user-attachments/assets/542dbee3-8cd4-4b16-a8e5-36f8d6153820" />

### 五、初始化系统

```bash
# 初始化数据库，获取超级管理员账号
curl -X POST http://127.0.0.1:8000/api/setup
```

**超级管理员账号：**
- 账号：`admin@example.com`
- 密码：`admin_password`

### 六、完整启动流程

```
Step 1  克隆项目
Step 2  启动基础服务（PostgreSQL / Neo4j / Redis / Elasticsearch）
Step 3  配置 .env 环境变量
Step 4  执行 alembic upgrade head 初始化数据库
Step 5  uv run -m app.main 启动后端 API
Step 6  npm run dev 启动前端
Step 7  curl -X POST http://127.0.0.1:8000/api/setup 初始化系统
Step 8  使用管理员账号登录前端页面
```

---

## FAQ

### 开源版和企业版有什么区别？

MemoryBear 开源版面向开发者和开源社区，提供基础记忆管理、知识萃取和记忆检索能力，支持自主部署和二次开发。企业版提供更完整的算法与产品功能，并针对企业业务场景进行优化。不同版本的功能范围和实现存在差异，具体以对应版本的发布说明及产品文档为准。

### 公开的 Benchmark 成绩对应哪个版本？

当前公布的 LongMemEval 和 LoCoMo 成绩来自 MemoryBear 内部完整版本，其中包含部分尚未随开源版发布的算法与功能。开源版的实测结果取决于具体版本、模型配置和运行环境。评测方法和复现范围请参阅 [MemoryBearBenchmark FAQ](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark/blob/main/README.zh-CN.md#faq)。

### 为什么写入记忆后暂时无法检索到对应内容？

在采用 Neo4j 图存储的工作空间中，符合记忆条件的用户消息会派发两条独立的异步链路。**快写（Fast Write）** 对消息进行轻量清洗和向量化，优先形成可检索的对话记忆（`Dialogue`）。常规写入负责更完整的记忆萃取和知识关联，完成后可接管同一对话节点。写入接口返回的 `task_ids` 对应常规写入任务。快写及索引更新的完成状态需独立确认。

如果新写入的内容暂时无法检索，建议按以下顺序排查：

1. 确认消息角色为 `user`，写入和检索使用同一 `end_user_id`，并检查适用的记忆开关。RAG 存储不走上述快写链路。
2. 检查容器和队列。在 `api/` 目录执行 `docker compose ps worker-memory-fast celery-task-scheduler`，确认快写 Worker 和调度器正常运行。执行 `docker compose logs --tail=100 worker-memory-fast` 查看 Worker 是否已连接 Broker、是否消费 `memory_fast_tasks` 队列及快写任务执行情况。
3. 检查 Redis 服务是否正常，确认 API、任务调度器及快写 Worker 均能连接 Redis，使用部署配置连接 Redis 执行 `PING`，预期返回 `PONG`。核对各服务的 Redis 地址、端口、认证信息及对应的 `REDIS_DB`、`REDIS_DB_CELERY_BROKER` 和 `REDIS_DB_CELERY_BACKEND` 配置。若设置了 `CELERY_BROKER_URL`，应确认任务生产端和消费端使用同一 Broker。
4. 检查 Embedding 模型配置，确认 Neo4j 中 `Dialogue` 节点已落库及其 `write_mode`。若检索使用 Elasticsearch，还需检查存储 outbox 的索引投影任务（由 `memory-jobs` 负责的版本中，检查 `memory_projection_tasks` 队列）。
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
| 异步任务 | Celery（多队列：memory / document / periodic / graphrag 等） |
| 主数据库 | PostgreSQL 13+ |
| 图数据库 | Neo4j 5.13+（推荐 5.26 LTS，需安装 APOC 插件） |
| 搜索引擎 | Elasticsearch 8.x（关键词 + 语义向量混合） |
| 缓存/队列 | Redis 6.0+ |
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

感谢以下社区贡献者，点击头像即可访问 GitHub 主页。

<p>
  <a href="https://github.com/dlwlgnsrhy"><img src="./assets/contributors/dlwlgnsrhy.png" width="64" height="64" alt="@dlwlgnsrhy" title="@dlwlgnsrhy" /></a>
  <a href="https://github.com/h55n"><img src="./assets/contributors/h55n.png" width="64" height="64" alt="@h55n" title="@h55n" /></a>
  <a href="https://github.com/kbkb628"><img src="./assets/contributors/kbkb628.png" width="64" height="64" alt="@kbkb628" title="@kbkb628" /></a>
  <a href="https://github.com/octo-patch"><img src="./assets/contributors/octo-patch.png" width="64" height="64" alt="@octo-patch" title="@octo-patch" /></a>
  <a href="https://github.com/lpisu98"><img src="./assets/contributors/lpisu98.png" width="64" height="64" alt="@lpisu98" title="@lpisu98" /></a>
</p>

- **问题反馈**：请提交 [Issue](https://github.com/SuanmoSuanyangTechnology/MemoryBear/issues)
- **贡献代码**：请阅读 [贡献指南](CONTRIBUTING.md)，提交 [Pull Request](https://github.com/SuanmoSuanyangTechnology/MemoryBear/pulls) 前请先创建功能分支并遵循 Conventional Commits 格式
- **社区讨论**：[GitHub Discussions](https://github.com/SuanmoSuanyangTechnology/MemoryBear/discussions)
- **微信社群**：扫描下方二维码加入微信交流群

![WeChat QR](https://github.com/user-attachments/assets/8c81885c-4134-40d5-96e2-7f78cc082dc6)

- **Star 历史**：

[![Star History Chart](https://star-history.dera.page/svg?repos=SuanmoSuanyangTechnology/MemoryBear&type=Date)](https://star-history.dera.page/#SuanmoSuanyangTechnology/MemoryBear&type=Date)

- **联系我们**：jiezhimin@redbearai.com
