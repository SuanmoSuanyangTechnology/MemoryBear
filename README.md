<img width="2346" height="1310" alt="MemoryBear Hero Banner" src="https://github.com/user-attachments/assets/2c0a3f72-1a14-4017-93c8-a7f490d545b6" />

<div align="center">

# MemoryBear — Empowering AI with Human-Like Memory

<!-- webhook test: v0.3.10 release notification -->

**Next-Generation AI Memory Management System · Perceive · Extract · Associate · Forget**

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12+-green?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-teal?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Neo4j](https://img.shields.io/badge/Neo4j-5.13+-blue?logo=neo4j&logoColor=white)](https://neo4j.com/)
[![Gitee Sync](https://img.shields.io/github/actions/workflow/status/SuanmoSuanyangTechnology/MemoryBear/sync-to-gitee.yml?label=Gitee%20Sync&logo=gitee&logoColor=white)](https://github.com/SuanmoSuanyangTechnology/MemoryBear/actions/workflows/sync-to-gitee.yml)

[中文](./README_CN.md) | English

[Quick Start](#quick-start) · [Installation](#installation) · [Core Features](#core-features) · [Architecture](#architecture) · [Benchmarks](#benchmarks) · [Papers](#papers)

</div>

---

## Overview

MemoryBear is a next-generation AI memory system developed by RedBear AI. Its core breakthrough lies in moving beyond the limitations of traditional "static knowledge storage". Inspired by the cognitive mechanisms of biological brains, MemoryBear builds an intelligent knowledge-processing framework that spans the full lifecycle of **perception → extraction → association → forgetting**.

Unlike traditional memory tools that treat knowledge as static data to be retrieved, MemoryBear emulates the hippocampus's memory encoding, the neocortex's knowledge consolidation, and synaptic pruning-based forgetting — enabling knowledge to dynamically evolve with life-like properties. This shifts the relationship between AI and users from **passive lookup** to **proactive cognitive assistance**.

## Papers

| Paper | Description |
|-------|-------------|
| 📄 [Memory Bear AI: A Breakthrough from Memory to Cognition](https://memorybear.ai/pdf/memoryBear) | MemoryBear core technical report |
| 📄 [Memory Bear AI Memory Science Engine for Multimodal Affective Intelligence](https://arxiv.org/abs/2603.22306) | Technical report on multimodal affective intelligence memory engine |
| 📄 [A-MBER: Affective Memory Benchmark for Emotion Recognition](https://arxiv.org/abs/2604.07017) | Affective memory benchmark dataset |
| 📄 [GAPMem: Boundary-First Graph-Constrained Preference Memory Formation for Personalized LLM Agents](https://arxiv.org/abs/2612.05422) | Graph-constrained formation and retrieval of preference memories |
| 📄 [Setting, Topic, Target, and Goal: Modeling Contextual Applicability for Preference Memory Retrieval in LLM Agents](https://arxiv.org/abs/2612.10557) | A framework for deciding when remembered preferences apply |

## Why MemoryBear

### Knowledge Forgetting in Single Models

- **Context window limits**: Mainstream LLMs have 8k–32k token windows. In long conversations, early messages are pushed out, causing responses to lose historical context
- **Static knowledge gap**: Training data is a static snapshot — it cannot absorb personalized information (preferences, history) from live interactions
- **Recency bias**: Transformer self-attention weakens on long-range dependencies, overweighting recent input and ignoring earlier critical information

### Memory Gaps in Multi-Agent Collaboration

- **Data silos**: Different agents (consulting, after-sales, recommendation) maintain isolated memories, forcing users to repeat information
- **Inconsistent dialogue state**: When switching agents, user intent and history labels are not fully passed along, causing service discontinuities
- **Decision conflicts**: Agents with partial memory can produce contradictory responses (e.g., recommending products a user is allergic to)

### Semantic Ambiguity in Reasoning

- Domain jargon, colloquial expressions, and context-dependent references are not accurately encoded, leading to semantic drift in memory interpretation
- Cross-language memory associations fail in multilingual or dialect-rich scenarios

<img width="2294" height="1154" alt="Why MemoryBear" src="https://github.com/user-attachments/assets/5e4192d8-ab76-402a-9e80-50d6ede147b9" />

---

## Core Features

<img width="2294" height="1154" alt="MemoryBear Core Features" src="https://github.com/user-attachments/assets/5ae1e2bf-24be-4487-9065-7209f2a57f65" />

### Memory Extraction Engine

Performs **semantic-level parsing** of unstructured conversations and documents to extract:

- **Core declarative information**: Strips redundant modifiers, preserving subject-action-object logic
- **Structured triples**: Automatically extracts entity relationships (e.g., `MemoryBear → core function → knowledge extraction`) as atomic units for graph storage
- **Temporal anchoring**: Automatically extracts and tags timestamps, enabling time-based knowledge tracing
- **Intelligent summarization**: Customizable length (50–500 words) and focus; generates concise summaries of 10-page documents in under 3 seconds

### Graph Storage (Neo4j)

**Graph-first architecture** integrated with Neo4j, overcoming the weak relational modeling of traditional databases:

- Supports millions of entities and tens of millions of relational edges
- Covers 12 core relationship types: hierarchical, causal, temporal, logical, and more
- Extracted triples sync directly to Neo4j, automatically building the initial knowledge graph
- Interactive graph visualization with "machine-generated + human-optimized" collaborative management

### Hybrid Search

**Keyword retrieval + semantic vector retrieval** dual-engine fusion:

- Keyword search powered by Elasticsearch for millisecond-level exact matching of structured information
- Semantic vector search via BERT embeddings, recognizing synonyms, near-synonyms, and implicit intent
- Semantic retrieval expands the candidate space; keyword retrieval then performs precise filtering
- Retrieval accuracy reaches **92%**, improving **35%** over single-mode retrieval

### Memory Forgetting Engine

Inspired by the brain's **synaptic pruning** mechanism, using a dual-dimension model of memory strength and time decay:

- Each knowledge item is assigned an initial memory strength, updated dynamically by usage frequency and association activity
- When strength falls below threshold, knowledge enters a **dormancy → decay → clearance** three-stage lifecycle
- Redundant knowledge maintained below **8%**, reducing waste by over **60%** compared to systems without forgetting

### Self-Reflection Engine

Scheduled daily reflection process, mimicking human review and retrospection:

- **Consistency checks**: Detects logical conflicts across related knowledge, flags suspicious records for human review
- **Value assessment**: Evaluates invocation frequency and association contribution; reinforces high-value knowledge, accelerates decay of low-value knowledge
- **Association optimization**: Adjusts relationship weights based on recent usage, strengthening high-frequency association paths

### FastAPI Service Layer

Unified service architecture exposing two API surfaces:

| API Type | Path Prefix | Auth | Purpose |
|----------|-------------|------|---------|
| Management API | `/api` | JWT | System config, permissions, log queries |
| Service API | `/v1` | API Key | Knowledge extraction, graph ops, search, forgetting control |

- Average response latency below **50ms**, single instance sustaining **1000 QPS**
- Auto-generated Swagger documentation
- Docker-ready, compatible with enterprise microservice ecosystems (CRM, OA, R&D management)

---

## Architecture

<img src="https://github.com/user-attachments/assets/61a442b8-19d6-423b-918f-9932f3d26447" alt="MemoryBear System Architecture" width="100%"/>

**Celery Multi-Queue Async Architecture (7 worker types in docker-compose):**

| Queue | Worker Type | Concurrency | Purpose |
|-------|-------------|-------------|---------|
| `memory_tasks` | threads | 100 | Memory read/write (asyncio-friendly) |
| `memory_fast_tasks` | threads | 32 | High-frequency fast writes + RAG memory index writes (dedicated queue to avoid mutual blocking) |
| `document_tasks` | prefork | 4 | Document parsing (CPU-bound) |
| `periodic_tasks` | prefork | 2 | Scheduled tasks, reflection engine, various scanners |
| `workflow_trigger_tasks` | prefork | 2 | Workflow scheduled triggers |
| `subscription_state_tasks` | prefork | 4 | Subscription state transitions (Enterprise) |
| `subscription_email_tasks` | prefork | 4 | Subscription expiry reminder emails (Enterprise) |

Additional task queues such as `graphrag_tasks`, `reflection_tasks`, and `memory_heavy_tasks` (GraphRAG construction, second-layer reflection/deduplication, forgetting and insight generation, and other heavy-compute tasks) work together with the standalone task scheduler `celery_task_scheduler` and Celery Beat.

---

## Benchmarks

> **Evaluated version:** The results below were obtained using a full internal version of MemoryBear that includes algorithms and features not yet released in the open-source edition.

We evaluate MemoryBear on two widely used long-term memory benchmarks: **LongMemEval** (ICLR 2025) and **LoCoMo** (ACL 2024). Evaluation metrics include **LLM-as-a-Judge accuracy (J)** and **token-level F1 (F1)** — higher values indicate better performance.

MemoryBear achieves state-of-the-art overall performance on both benchmarks, reaching **95.00%** LLM-judge accuracy on LongMemEval and **91.54%** LLM-judge accuracy with **67.49** token-F1 on LoCoMo. It demonstrates particularly strong long-term memory capabilities in single-hop retrieval, multi-hop reasoning, temporal reasoning, knowledge updates, and adversarial robustness.

<img width="2256" height="1500" alt="MemoryBear Long-Term Memory Benchmark Results: LoCoMo Overall Judge 91.54% and Overall F1 67.49" src="./assets/benchmark-assets/memorybear-benchmark-en.png" />

> **LoCoMo overall metrics**: Overall Judge is **91.54%**, and Overall F1 is **67.49**.
>
> **Evaluation scope**: MemoryBear is evaluated on **446 adversarial questions**, achieving **94.39%** accuracy. The other baselines cover 1,540 non-adversarial questions, so their overall scores are calculated over the four non-adversarial categories.

### Evaluation Setup and Reproduction

| Item | LongMemEval | LoCoMo |
|---|---|---|
| Dataset size | 500 questions | 1,986 questions across 10 conversations |
| Reader model | `qwen3.7-plus` | `qwen3.7-plus` |
| Judge model | `qwen3.7-plus` | `qwen3.7-plus` |
| Temperature | 0 | 0 |
| Primary metric | LLM-judge accuracy | LLM-judge accuracy |
| Additional metric | — | Token-level F1 |
| Memory retrieval | Memory Search API | Two-speaker memory retrieval with reranking |

For LoCoMo, MemoryBear queries both speakers' memory stores, retrieves the top 50 candidates from each store, reranks them to the top 10 with `gte-rerank-v2`, and merges the results. Per-question retrieved memories, generated answers, LLM-judge decisions, and aggregate metrics are available in [MemoryBear Evaluation Results](https://huggingface.co/datasets/redbearai/MemoryBear_eval_result). Evaluation code and reproduction instructions are available in [MemoryBear Memory Benchmarks](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark).

> **Data note**: The original LoCoMo dataset contains several mislabeled golden answers. The results above use corrected golden answers. LLM judges are not perfectly deterministic; even at temperature 0, a small number of borderline decisions may vary slightly between reproduction runs.

---

## Quick Start

### Docker Compose (Recommended)

**Prerequisites**: [Docker Desktop](https://www.docker.com/products/docker-desktop/) installed.

```bash
# 1. Clone the repository
git clone https://github.com/SuanmoSuanyangTechnology/MemoryBear.git
cd MemoryBear/api

# 2. Start base services (PostgreSQL / Neo4j / Redis / Elasticsearch)
# Pull and start these images via Docker Desktop first (see Installation section 3.2)

# 3. Configure environment variables
cp env.example .env
# Edit .env with your database connections and LLM API keys

# 4. Initialize the database
pip install uv && uv sync
alembic upgrade head

# 5. Start API + Celery Workers + Beat scheduler
docker-compose up -d

# 6. Initialize the system and get the admin account
curl -X POST http://127.0.0.1:8002/api/setup
```

> **Note**: `docker-compose.yml` includes the API service, Celery Workers, the standalone task scheduler (`celery_task_scheduler`), and the sandbox service. Base services (PostgreSQL, Neo4j, Redis, Elasticsearch) must be started separately.
>
> **Port info**: Docker Compose defaults to port `8002`; manual startup defaults to port `8000`. The installation guide below uses manual startup (`8000`) as the example.

After startup:
- API docs: http://localhost:8002/docs
- Frontend: http://localhost:5175 (after starting the web app)

**Default admin credentials:**
- Account: `admin@example.com`
- Password: `admin_password`

### Manual Start

> Quick commands below — see [Installation](#installation) for detailed steps.

```bash
# Backend
cd api
pip install uv && uv sync
alembic upgrade head
uv run -m app.main

# Frontend (new terminal)
cd web
npm install && npm run dev
```

---

## Installation

### 1. Environment Requirements

| Component | Version | Purpose |
|-----------|---------|---------|
| Python | 3.12 (3.13+ not supported) | Backend runtime |
| Node.js | 20.19+ or 22.12+ | Frontend runtime |
| PostgreSQL | 13+ | Primary database |
| Neo4j | 4.4+ | Knowledge graph storage |
| Redis | 6.0+ | Cache and message queue |
| Elasticsearch | 8.x | Hybrid search engine |

### 2. Get the Project

```bash
git clone https://github.com/SuanmoSuanyangTechnology/MemoryBear.git
```

<img src="https://github.com/SuanmoSuanyangTechnology/MemoryBear/releases/download/assets-v1.0/assets__directory-structure.svg" alt="Directory Structure" width="100%"/>

### 3. Backend API Service

#### 3.1 Install Python Dependencies

```bash
# Install uv package manager
pip install uv

# Switch to the API directory
cd api

# Install dependencies
uv sync

# Activate virtual environment
# Windows (PowerShell, inside /api)
.venv\Scripts\Activate.ps1
# Windows (cmd, inside /api)
.venv\Scripts\activate.bat
# macOS / Linux
source .venv/bin/activate
```

#### 3.2 Install Base Services (Docker Images)

Download [Docker Desktop](https://www.docker.com/products/docker-desktop/) and pull the required images.

**PostgreSQL** — search → select → pull

<img width="1280" height="731" alt="PostgreSQL Pull" src="https://github.com/user-attachments/assets/96272efe-50ca-4a32-9686-5f23bc3f6c93" />

<img width="1280" height="731" alt="PostgreSQL Container" src="https://github.com/user-attachments/assets/074ea9da-9a3d-401b-b14b-89b81e05487e" />

<img width="1280" height="731" alt="PostgreSQL Running" src="https://github.com/user-attachments/assets/a14744cd-9350-4a2f-87dd-6105b072487d" />

**Neo4j** — pull the same way. When creating the container, map two required ports and set an initial password:
- `7474`: Neo4j Browser
- `7687`: Bolt protocol

> **Important**: You must also add the environment variable `NEO4J_PLUGINS=["apoc"]` to install the APOC plugin (a hard dependency of the backend graph engine; not included in the official image by default). If configuring this via the Docker Desktop GUI is inconvenient, create the container from the command line instead:
>
> ```bash
> docker run -d --name memorybear-neo4j \
>   -p 7474:7474 -p 7687:7687 \
>   -e NEO4J_AUTH=neo4j/<initial password, at least 8 chars> \
>   -e NEO4J_PLUGINS='["apoc"]' \
>   neo4j:5
> ```

<img width="1280" height="731" alt="Neo4j Container" src="https://github.com/user-attachments/assets/881dca96-aec0-4d43-82d0-bb0402eadaf8" />

<img width="1280" height="731" alt="Neo4j Running" src="https://github.com/user-attachments/assets/87423c90-22e8-44a9-a00a-df5d4dce4909" />

**Redis** — same steps as above.

**Elasticsearch**

Pull the Elasticsearch 8.x image and create a container, mapping ports `9200` (HTTP API) and `9300` (cluster communication). For initial setup, disable security to simplify configuration:

```bash
docker run -d --name elasticsearch \
  -p 9200:9200 -p 9300:9300 \
  -e "discovery.type=single-node" \
  -e "xpack.security.enabled=false" \
  elasticsearch:8.15.0
```

Install the matching [IK Analysis](https://github.com/infinilabs/analysis-ik) plugin
so Elasticsearch can run MemoryBear's full-text queries with `ik_max_word`.

```bash
docker exec elasticsearch bin/elasticsearch-plugin install --batch \
  https://get.infini.cloud/elasticsearch/analysis-ik/8.15.0
docker restart elasticsearch
```

Once Elasticsearch is back up, verify that it can analyze text with `ik_max_word`.
The response should contain a non-empty `tokens` array.

```bash
curl -fsS http://localhost:9200/_analyze \
  -H 'Content-Type: application/json' \
  -d '{"analyzer":"ik_max_word","text":"数据库备份"}'
```

Use the matching plugin version when changing Elasticsearch versions. If you recreate
the container from the stock image, reinstall the plugin before running searches.

#### 3.3 Configure Environment Variables

```bash
cp env.example .env
```

Fill in the core configuration in `.env`:

```bash
# Neo4j Graph Database
NEO4J_URI=bolt://localhost:7687
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=your-password

# PostgreSQL Database
DB_HOST=127.0.0.1
DB_PORT=5432
DB_USER=postgres
DB_PASSWORD=your-password
DB_NAME=redbear-mem

# Set to true on first startup to auto-migrate the database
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

# JWT Secret Key (required). Generate a unique value for this deployment
# with `openssl rand -hex 32` and paste it below. The API refuses to start
# if it is empty, a published placeholder, or shorter than 32 bytes.
SECRET_KEY=
```

#### 3.4 Initialize the PostgreSQL Database

The database connection is read automatically from the `DB_*` environment variables in `.env` (`migrations/env.py` builds the connection string dynamically) — no need to modify `alembic.ini`.

Apply all migrations to create the full schema:

```bash
alembic upgrade head
```

> **Tip**: When `DB_AUTO_UPGRADE=true` is set in `.env`, the API service automatically runs `alembic upgrade head` on startup.
> Migration scripts are located in `api/migrations/versions/` — make sure that directory contains migration files before running the command.

<img width="1076" height="341" alt="Alembic Migration" src="https://github.com/user-attachments/assets/6970a8e6-712b-4f49-937a-f5870a2d1a2a" />

<img width="1280" height="680" alt="Database Tables" src="https://github.com/user-attachments/assets/8bbec421-de0c-472b-a7ce-8b89cc1e2efd" />

#### 3.5 Start the API Service

```bash
uv run -m app.main
```

Access API documentation at http://localhost:8000/docs

<img width="1280" height="675" alt="API Docs" src="https://github.com/user-attachments/assets/6d1c71b7-9ee8-4f80-9bed-19c410d6e85f" />

#### 3.6 Start Celery Workers (Optional, for async tasks)

```bash
# Memory worker (thread pool, asyncio-friendly, high concurrency)
celery -A app.celery_worker.celery_app worker -E --loglevel=info --pool=threads --concurrency=100 --queues=memory_tasks -n memory_worker@%h

# Fast-write worker (thread pool, dedicated queue to avoid blocking normal writes; also consumes memory_rag_tasks)
celery -A app.celery_worker.celery_app worker -E --loglevel=info --pool=threads --concurrency=32 --queues=memory_fast_tasks,memory_rag_tasks -n memory_fast_worker@%h

# Document parsing worker (prefork, CPU-bound)
celery -A app.celery_worker.celery_app worker -E --loglevel=info --pool=prefork --concurrency=4 --queues=document_tasks --max-tasks-per-child=100 -n document_worker@%h

# Periodic tasks worker (reflection engine, various scanners)
celery -A app.celery_worker.celery_app worker -E --loglevel=info --pool=prefork --concurrency=2 --queues=periodic_tasks --max-tasks-per-child=50 -n periodic_worker@%h

# Workflow trigger worker
celery -A app.celery_worker.celery_app worker -E --loglevel=info --pool=prefork --concurrency=2 --queues=workflow_trigger_tasks --max-tasks-per-child=50 -n workflow_trigger_worker@%h

# Beat scheduler
celery -A app.celery_worker.celery_app beat --loglevel=info

# Task scheduler service (enqueue rate limiting and admission control)
python -m app.celery_task_scheduler
```

> **Tip**: The above are the core workers. For a full deployment (including GraphRAG, subscription/notification, and other Enterprise-edition queue workers), `docker-compose up -d` is recommended.

### 4. Frontend Web Application

#### 4.1 Install Dependencies

```bash
cd web
npm install
```

> **Note**: In a corporate intranet, run `npm run install:private` to install the private component `@redbear/memory-brick` (use `npm run install:private:dev` in development). On the public internet, the script auto-detects the environment and skips silently, without affecting startup.

#### 4.2 Update API Proxy Configuration

Edit `web/vite.config.ts` and point the `/api` proxy `target` to the backend API service (the frontend dev server runs on port `5175` by default):

```typescript
proxy: {
  '/api': {
    target: 'http://127.0.0.1:8000',  // Backend API address — change to your actual deployment address
    changeOrigin: true,
  },
}
```

#### 4.3 Start the Frontend Service

```bash
npm run dev
```

<img width="935" height="311" alt="Frontend Start" src="https://github.com/user-attachments/assets/9f339423-19e5-4ba6-bfb5-c03e0953fded" />

<img width="1280" height="652" alt="Frontend UI" src="https://github.com/user-attachments/assets/542dbee3-8cd4-4b16-a8e5-36f8d6153820" />

### 5. Initialize the System

```bash
# Initialize the database and obtain the super admin account
curl -X POST http://127.0.0.1:8000/api/setup
```

**Super admin credentials:**
- Account: `admin@example.com`
- Password: `admin_password`

### 6. Full Startup Checklist

```
Step 1  Clone the repository
Step 2  Start base services (PostgreSQL / Neo4j / Redis / Elasticsearch)
Step 3  Configure .env environment variables
Step 4  Run alembic upgrade head to initialize the database
Step 5  uv run -m app.main to start the backend API
Step 6  npm run dev to start the frontend
Step 7  curl -X POST http://127.0.0.1:8000/api/setup to initialize the system
Step 8  Log in to the frontend with the admin account
```

---

## FAQ

### How do the open-source and Enterprise editions differ?

The open-source edition of MemoryBear provides core memory management, knowledge extraction, and memory retrieval for developers and the open-source community, with support for self-hosting and customization. The Enterprise edition offers a broader set of algorithms and product features, with optimizations for enterprise use cases. Feature availability and implementation vary by edition and release; see the corresponding release notes and product documentation.

### Which version produced the published benchmark results?

The published LongMemEval and LoCoMo results were obtained using a full internal version of MemoryBear that includes algorithms and features not yet released in the open-source edition. Results from an open-source deployment depend on its version, model configuration, and runtime environment. See the [MemoryBearBenchmark FAQ](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark#faq) for evaluation and reproduction details.

### Why might newly written memories take time to become searchable?

In workspaces using Neo4j graph storage, eligible user messages are dispatched to two independent asynchronous workflows. **Fast Write** performs lightweight text cleaning and embedding to create a searchable conversation memory (`Dialogue`). The regular write pipeline performs more comprehensive memory extraction and knowledge association and can take over the same dialogue node once complete. The `task_ids` returned by the write API refer to regular write tasks. Check Fast Write and index update completion independently.

If a newly written memory is temporarily unavailable in search, check the following:

1. Make sure the message role is `user`, writing and retrieval use the same `end_user_id`, and any applicable memory settings are enabled. RAG storage does not use this Fast Write workflow.
2. Check the containers and queue. Run `docker compose ps worker-memory-fast celery-task-scheduler` in the `api/` directory to verify that the Fast Write worker and scheduler are running. Use `docker compose logs --tail=100 worker-memory-fast` to check the worker's broker connection, subscription to the `memory_fast_tasks` queue, and Fast Write task execution.
3. Check Redis health and connectivity from the API, scheduler, and Fast Write worker. A `PING` using the deployment connection settings should return `PONG`. Verify the services' Redis host, port, authentication, and corresponding `REDIS_DB`, `REDIS_DB_CELERY_BROKER`, and `REDIS_DB_CELERY_BACKEND` settings. If `CELERY_BROKER_URL` is set, ensure the task producer and consumer use the same broker.
4. Check the embedding model configuration, confirm the `Dialogue` node was stored in Neo4j, and check its `write_mode`. If retrieval uses Elasticsearch, also check the storage outbox index projection tasks (the `memory_projection_tasks` queue in releases where `memory-jobs` handles projection).
5. Call `POST /v1/memory/read/sync` with `search_switch="5"` (Express keyword search) to check keywords from the original text, or `search_switch="2"` (Quick hybrid search), and inspect the returned `intermediate_outputs`. Once the regular write pipeline takes over, the `Dialogue` has `write_mode="normal"`. At that point, assess the retrieved structured memories as well.

### Why can historical memories remain after a knowledge update?

Long-term memory should support both current facts and historical recall. For example, after someone moves to a new city, their previous place of residence may remain relevant. When evaluating knowledge updates, test current-fact retrieval, historical recall, and whether the final answer matches the requested time frame.

### Why might forgetting leave memories unchanged after a trigger?

Forgetting workflows have different trigger conditions. Manual node merging selects candidates based on activation values, time since last access, and relationships. Background quota-based forgetting runs when the active memory count exceeds the trigger threshold and uses a separate target count to determine how much to clear. Check the endpoint, threshold, forgetting configuration, and background task status when testing.

### How should I evaluate API performance?

Response time depends on the version, hardware, dataset size, retrieval mode, concurrency, and external model calls. Measure LLM-assisted question answering, memory-only retrieval, and complete HTTP request latency separately. Report average latency, P50, P95, and QPS under comparable workloads.

---

## Tech Stack

| Layer | Technology |
|-------|------------|
| Backend Framework | FastAPI + Uvicorn |
| Async Tasks | Celery (multi-queue: memory / document / periodic / graphrag, etc.) |
| Primary Database | PostgreSQL 13+ |
| Graph Database | Neo4j 5.13+ (5.26 LTS recommended, APOC plugin required) |
| Search Engine | Elasticsearch 8.x (keyword + semantic vector hybrid) |
| Cache / Queue | Redis 6.0+ |
| ORM | SQLAlchemy 2.0 + Alembic |
| LLM Integration | LangChain / OpenAI / DashScope / AWS Bedrock |
| MCP Integration | fastmcp + langchain-mcp-adapters |
| Frontend Framework | React 18 + TypeScript + Vite (rolldown-vite) |
| UI Components | Ant Design 5.x |
| Graph Visualization | AntV X6 + ECharts + D3.js |
| Package Manager | uv (backend) / npm (frontend) |

---

## License

This project is licensed under the [Apache License 2.0](LICENSE).

---

## Community & Support

### 🤝 Contributors

Thanks to everyone who contributes to MemoryBear! We welcome contributions through [GitHub Issues](https://github.com/SuanmoSuanyangTechnology/MemoryBear/issues) and pull requests.

<p>
  <a href="https://github.com/SuanmoSuanyangTechnology/MemoryBear/graphs/contributors">
    <img src="https://contrib.rocks/image?repo=SuanmoSuanyangTechnology/MemoryBear" width="744" alt="MemoryBear contributors" />
  </a>
  <a href="https://github.com/lpisu98">
    <img src="./assets/contributors/lpisu98.png" width="59" height="59" align="bottom" alt="@lpisu98" title="@lpisu98" />
  </a>
</p>

**Special thanks to our community contributors:** [@dlwlgnsrhy](https://github.com/dlwlgnsrhy) · [@h55n](https://github.com/h55n) · [@kbkb628](https://github.com/kbkb628) · [@octo-patch](https://github.com/octo-patch) · [@lpisu98](https://github.com/lpisu98)

- **Bug Reports & Feature Requests**: [GitHub Issues](https://github.com/SuanmoSuanyangTechnology/MemoryBear/issues)
- **Contribute**: Please read our [Contributing Guide](CONTRIBUTING.md). Submit [Pull Requests](https://github.com/SuanmoSuanyangTechnology/MemoryBear/pulls) on a feature branch following Conventional Commits format
- **Discussions**: [GitHub Discussions](https://github.com/SuanmoSuanyangTechnology/MemoryBear/discussions)
- **WeChat Community**: Scan the QR code below to join our WeChat group

![WeChat QR](https://github.com/user-attachments/assets/8c81885c-4134-40d5-96e2-7f78cc082dc6)

- **Star History**:

[![Star History Chart](https://star-history.dera.page/svg?repos=SuanmoSuanyangTechnology/MemoryBear&type=Date)](https://star-history.dera.page/#SuanmoSuanyangTechnology/MemoryBear&type=Date)

- **Contact**: jiezhimin@redbearai.com
