<img width="2346" height="1310" alt="MemoryBear Hero Banner" src="https://github.com/user-attachments/assets/2c0a3f72-1a14-4017-93c8-a7f490d545b6" />

<div align="center">

# MemoryBear — Empowering AI with Human-Like Memory

**Next-Generation AI Memory Management System · Perceive · Extract · Associate · Forget**

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12-green?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.119.0-teal?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Neo4j](https://img.shields.io/badge/Neo4j-5.26-blue?logo=neo4j&logoColor=white)](https://neo4j.com/)
[![Gitee Sync](https://img.shields.io/github/actions/workflow/status/SuanmoSuanyangTechnology/MemoryBear/sync-to-gitee.yml?label=Gitee%20Sync&logo=gitee&logoColor=white)](https://github.com/SuanmoSuanyangTechnology/MemoryBear/actions/workflows/sync-to-gitee.yml)

[中文](./README_CN.md) | English

[Quick Start](#quick-start) · [Installation](#installation) · [Core Features](#core-features) · [Architecture](#architecture) · [Benchmarks](#benchmarks) · [Papers](#papers)

</div>

---

## Overview

MemoryBear is an AI memory system developed by RedBear AI. With the Community Edition, applications can write conversations through the API and retrieve relevant history in later interactions. Each workspace can select graph or RAG storage and configure its models and retrieval settings.

## Papers

These papers describe related research. See [Core Features](#core-features) for the open-source implementation and [Benchmarks](#benchmarks) for the evaluated version.

| Paper | Description |
|-------|-------------|
| 📄 [Memory Bear AI: A Breakthrough from Memory to Cognition](https://memorybear.ai/pdf/memoryBear) | MemoryBear core technical report |
| 📄 [Memory Bear AI Memory Science Engine for Multimodal Affective Intelligence](https://arxiv.org/abs/2603.22306) | Technical report on multimodal affective intelligence memory engine |
| 📄 [A-MBER: Affective Memory Benchmark for Emotion Recognition](https://arxiv.org/abs/2604.07017) | Affective memory benchmark dataset |
| 📄 [GAPMem: Boundary-First Graph-Constrained Preference Memory Formation for Personalized LLM Agents](https://arxiv.org/abs/2612.05422) | Graph-constrained formation and retrieval of preference memories |
| 📄 [Setting, Topic, Target, and Goal: Modeling Contextual Applicability for Preference Memory Retrieval in LLM Agents](https://arxiv.org/abs/2612.10557) | A framework for deciding when remembered preferences apply |

## Why MemoryBear

### Knowledge Forgetting in Single Models

- **Context limits**: Long conversations can exceed the model’s context window. Retrieval can bring relevant earlier details back into the conversation.
- **Static knowledge gap**: Training data is a static snapshot — it cannot absorb personalized information (preferences, history) from live interactions
- **Missed details**: A model may overlook earlier details even when they are still in the context window.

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

![MemoryBear Community Edition engines for memory extraction, retrieval, forgetting, emotion and self-reflection](./assets/readme/memorybear-engines-en.png)

The Community Edition includes five memory engines. Each memory database has separate settings for extraction, retrieval, forgetting, emotion analysis and self-reflection.

### Memory Extraction Engine

The engine extracts statements, entities, relationships and time references from conversations. For example, from “Last September, I moved from Shanghai to Hangzhou,” it can identify when the move happened, where it started and where it ended.

In Neo4j workspaces, Fast Write can save the conversation first. Regular writes link extracted facts to the original messages. RAG workspaces use a separate indexing pipeline to store messages.

### Memory Retrieval Engine

Users can search the original text by keyword or retrieve memories by meaning. For example, they can search for “Shanghai” or ask “Which city did I live in before moving to Hangzhou?”

[Hybrid search](./memory-profile/src/core/adapters/retrieval/search.py) runs full-text and vector searches in parallel, combines the results and applies deduplication and reranking according to the configuration. It can use full-text search alone while the vector index is being rebuilt.

### Forgetting Engine

The engine manages the size of long-term memory through node merging and quotas. It uses ACT-R activation, time since last access and graph relationships to select statement–entity pairs for consolidation into summaries. When the active node count exceeds the quota, a background task calculates a retention target from the configured forgetting ratio and soft-deletes candidates in batches.

### Emotion Engine

The engine records the emotion expressed in a message and its intensity alongside the conversation. This lets applications review how the user’s feelings about an event changed over time. When emotion analysis is enabled, Fast Write can reuse an existing classification or call the configured emotion model. If neither yields a valid result, the emotion fields stay empty.

### Self-Reflection Engine

The engine periodically reviews stored memories, identifies duplicate entities, merges scattered descriptions and revisits statements with previously ambiguous references. Recent writes, the last review time and the configured interval determine when it reviews each user’s memories.

### FastAPI Interfaces

| Prefix | Typical authentication | Purpose |
|---|---|---|
| `/api` | User JWT | Workspace, model and system management. Setup and login have separate rules |
| `/v1` | API key | Memory writes, retrieval, configuration and knowledge base operations, subject to endpoint scopes |

The API also serves interactive documentation at `/docs`, health probes under `/health` and MCP at `/v1/mcp`.

---

## Architecture

| Component | Role in memory operations |
|---|---|
| [web](./web/) | Management console. Its development server proxies `/api` requests to the backend |
| [api](./api/) | Exposes HTTP endpoints, checks identity and workspace access, dispatches writes and forwards reads |
| [model-service](./model-service/) | Manages models and channel credentials and handles inference requests |
| [memory-profile](./memory-profile/) | Handles synchronous memory reads and user profiles |
| [memory-jobs](./memory-jobs/) | Updates search indexes, generates profile caches and runs background scans |
| [packages](./packages/) | Shared dependencies for models, storage, error handling and task routing |

**Writes** enter through `POST /v1/memory/write`. The scheduler controls admission to the queue. API workers process messages according to the workspace storage type. For graph memory searched through Elasticsearch, `memory-jobs` processes pending storage outbox records to update the index.

**Reads** enter through `POST /v1/memory/read/sync`. The API verifies the key and forwards the request to `memory-profile`, which retrieves results using the workspace settings.

The repository also includes [knowledge](./mem-knowledge/), [file](./file-service/), [application](./application-service/), [identity](./identity-service/), [gateway](./gateway-service/) and [sandbox](./sandbox-service/) services. The local example below covers text memory. Features such as file uploads require the corresponding services, addresses and credentials.

### Celery Tasks

| Process | Queues | Main tasks |
|---|---|---|
| API worker | `memory_tasks` | Regular memory reads and writes |
| API worker | `memory_fast_tasks`, `memory_rag_tasks` | Graph Fast Write and RAG indexing |
| API worker | `periodic_tasks`, `reflection_tasks`, `memory_heavy_tasks` | Scheduled scans, reflection and forgetting |
| API worker | `document_tasks`, `graphrag_tasks`, `workflow_trigger_tasks` | Document parsing, GraphRAG builds and workflow triggers |
| Jobs worker | `memory_projection_tasks` | Storage outbox projection and cleanup |
| Jobs worker | `memory_jobs_tasks`, `memory_sweep_tasks`, `memory_admission_tasks` | Cache refreshes for memory insights and user summaries, background scans and task admission |

By default, the Beat instance for `memory-jobs` schedules `profile-cache-scan`. Jobs workers check for stale memory insights and user summaries and refresh their caches. The API still registers the scan and refresh tasks, but API Beat no longer schedules this scan.

The API and Jobs have separate schedules. Run one Beat instance per schedule. `app.celery_task_scheduler` controls admission for API tasks. See the [API routes and schedules](./api/app/celery_app.py), [Jobs schedules](./memory-jobs/src/interfaces/tasks/schedules.py) and [shared queue definitions](./packages/task-bridge-sdk/src/task_bridge/mem_router.py).

---

## Benchmarks

> **Evaluated version:** The results below were obtained using a full internal version of MemoryBear that includes algorithms and features not yet released in the open-source edition.

We evaluate MemoryBear on two widely used long-term memory benchmarks: **LongMemEval** (ICLR 2025) and **LoCoMo** (ACL 2024). Evaluation metrics include **LLM-as-a-Judge accuracy (J)** and **token-level F1 (F1)** — higher values indicate better performance.

The internal version scored **95.00%** LLM-judge accuracy on LongMemEval and **91.54%** LLM-judge accuracy with **67.49** token-F1 on LoCoMo.

<img width="2256" height="1500" alt="MemoryBear Long-Term Memory Benchmark Results: LoCoMo Overall Judge 91.54% and Overall F1 67.49" src="./assets/benchmark-assets/memorybear-benchmark-en.png" />

> **LoCoMo overall metrics**: Overall Judge is **91.54%**, and Overall F1 is **67.49**.
>
> **Evaluation scope**: MemoryBear is evaluated on **446 adversarial questions**, achieving **94.39%** accuracy. The other baselines cover 1,540 non-adversarial questions, so their overall scores are calculated over the four non-adversarial categories. On that same 1,540-question subset, MemoryBear’s published per-category results yield **90.71%** LLM-judge accuracy (1,397/1,540) and **59.69** scored F1. The 1,986-question overall score is not a like-for-like comparison against 1,540-question baselines.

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

For local development, run the infrastructure in Docker and the Python services and frontend on the host. This example uses a fresh clone and a dedicated test database on one machine. If you already have a checkout, go to [Installation](#installation).

```bash
git clone https://github.com/SuanmoSuanyangTechnology/MemoryBear.git
cd MemoryBear
```

1. Install Python 3.12, uv, Node.js, Docker and OpenSSL. Start PostgreSQL, Neo4j, Redis and Elasticsearch with the plugins described below.
2. Configure the four backend directories, migrate the database and start the model service, Profile and API.
3. Start the scheduler, workers and Beat. Initialize the administrator. Point the frontend `/api` proxy at `http://127.0.0.1:8000` before starting the web app.
4. Configure workspace models and verify an asynchronous write followed by a read.

### Docker Compose limitations

The current [Compose file](./api/docker-compose.yml) documents the API port mapping (`8002:8000`) and some worker settings. It cannot start a complete deployment on its own.

- `worker-workflow-trigger` depends on an undefined `redis` service. Even with external Redis running and `api/.env` in place, `(cd api && docker compose config --services)` reports `undefined service "redis"`.
- Compose references `redbear-mem-open:latest` and `redbear_sandbox:latest` without build steps. The [API Dockerfile](./api/Dockerfile) requires additional InfiniFlow, NLTK, Tika and tiktoken assets. Its copy rules and build context also omit the local `task-bridge-sdk` dependency.
- The file omits the separate model, Profile and Jobs services and consumers for GraphRAG, reflection and heavy tasks.
- Community Edition deployments can skip `worker-subscription-state` and `worker-subscription-email`. Both workers depend on the Enterprise Edition subscription module.

---

## Installation

Run the Bash commands from the repository root containing `api/`, `packages/` and `web/`. Parentheses keep directory changes local to each command.

### 1. Prerequisites

Use Python 3.12 (`>=3.12,<3.13`) with uv, and Node.js 20.19+ or 22.12+ with npm. Keep `packages/` in place because the services install shared dependencies by relative path.

```bash
for service in api model-service memory-profile memory-jobs; do
  (cd "$service" && uv sync) || break
done
```

### 2. Start infrastructure

These examples bind to loopback. Use unauthenticated Redis and Elasticsearch only for isolated development. Skip containers you already run and use their connection settings. Set `PG_PASSWORD` and `GRAPH_PASSWORD` for PostgreSQL and Neo4j. The example generates random hex values to avoid special characters in connection strings. Keep this terminal open until you finish step 3.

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

Neo4j uses vector indexes and APOC. Once Elasticsearch is reachable, install the matching [IK Analysis](https://github.com/infinilabs/analysis-ik) plugin and restart the container. Reinstall it if you recreate the container from the stock image.

```bash
docker exec elasticsearch bin/elasticsearch-plugin install --batch \
  https://get.infini.cloud/elasticsearch/analysis-ik/8.15.0
docker restart elasticsearch
```

After the restart, verify that the response contains a nonempty `tokens` array.

```bash
curl -fsS http://127.0.0.1:9200/_analyze \
  -H 'Content-Type: application/json' \
  -d '{"analyzer":"ik_max_word","text":"数据库备份"}'
```

### 3. Configure the services

Copy the templates only on first setup. Keep existing `.env` files. The two OpenSSL commands generate the JWT signing secret and model credential encryption key, respectively. Store them separately and keep them out of Git.

```bash
test -f api/.env || cp api/env.example api/.env
for service in model-service memory-profile memory-jobs; do
  test -f "$service/.env" || cp "$service/.env.example" "$service/.env"
done
openssl rand -hex 32
openssl rand -base64 32
```

Update or add these entries in `api/.env`. Replace each angle-bracket placeholder with its value. Use the database passwords from the shell variables in step 2 and choose your own administrator password. Startup rejects an empty `SECRET_KEY`, a known public placeholder or a value shorter than 32 bytes. Set `SMTP_PORT` even if email is disabled. Empty integer fields such as timeouts, retry counts and ports cause configuration errors.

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

`MEMORY_PROFILE_BASE_URL` must be an HTTP(S) origin with only the scheme, host and optional port. Profile uses `8083` here to avoid a collision with the model service on `8080`. Include the HTTP scheme for this Elasticsearch setup because the API assumes HTTPS when it is missing.

| Service template | Changes in the corresponding `.env` |
|---|---|
| [model-service](./model-service/.env.example) | Match the API’s `DB_*`, Redis settings and `MODEL_CREDENTIALS_KEY`. Set `LOAD_MODEL=true` to seed predefined models on first startup |
| [memory-profile](./memory-profile/.env.example) | Set `PROFILE_PORT=8083` and `REDIS_URL=redis://127.0.0.1:6379/1`. Add `TASK_BRIDGE_BROKER_URL=redis://127.0.0.1:6379/3` and `TASK_BRIDGE_RESULT_BACKEND=redis://127.0.0.1:6379/4` |
| [memory-jobs](./memory-jobs/.env.example) | Match the API’s `REDIS_*` settings and keep `JOBS_OUTBOX_PROJECTION_ENABLED=true` |

Both Profile and Jobs use `DATABASE_HOST`, `DATABASE_PORT`, `DATABASE_USER`, `DATABASE_PASSWORD` and `DB_NAME` in their templates. Point them at the same database as the API. Match `NEO4J_*`, `ELASTICSEARCH_*` and `MODEL_SERVICE_BASE_URL` across these services. Clear the Elasticsearch username and password in each template for the unauthenticated local example.

### 4. Migrate and start HTTP services

Confirm that the target is a dedicated local test database. Run the migrations in order and stop on failure. The model tables depend on the `tenants` table created by the API migrations. The two migration chains use separate version tables. This example disables automatic API migrations.

```bash
(cd api && uv run --env-file .env alembic upgrade head)
(cd model-service && uv run --env-file .env alembic upgrade head)
```

Run each long-running command in a separate terminal from the repository root. Start the model service and Profile before the API.

```bash
(cd model-service && uv run --env-file .env uvicorn src.main:app --host 127.0.0.1 --port 8080)
(cd memory-profile && uv run --env-file .env uvicorn src.entry:app --host 127.0.0.1 --port 8083)
(cd api && uv run --env-file .env uvicorn app.main:app --host 127.0.0.1 --port 8000)
```

Check each service separately. The API readiness probe checks PostgreSQL, Redis, Neo4j, Elasticsearch and the message broker. Step 7 checks asynchronous writes and retrieval.

```bash
curl -fsS http://127.0.0.1:8080/internal/v1/health/ready
curl -fsS http://127.0.0.1:8083/internal/v1/health/ready
curl -fsS http://127.0.0.1:8000/health/ready
```

### 5. Start background processing

Start the API scheduler and write workers. Regular writes, Fast Write and RAG indexing all require workers. Concurrency values here are examples for local development.

```bash
(cd api && uv run --env-file .env python -m app.celery_task_scheduler)
(cd api && uv run --env-file .env celery -A app.celery_worker.celery_app worker -l INFO -P threads -c 4 -Q memory_tasks -n memory@%h)
(cd api && uv run --env-file .env celery -A app.celery_worker.celery_app worker -l INFO -P threads -c 4 -Q memory_fast_tasks,memory_rag_tasks -n fast@%h)
```

Start the Jobs workers for projection, general tasks and scans, then start Jobs Beat. When searching graph memory through Elasticsearch, check that the projection worker consumes `memory_projection_tasks`.

```bash
(cd memory-jobs && uv run --env-file .env celery -A src.entry:celery_app worker -l INFO -P threads -c 4 -Q memory_projection_tasks -n projection@%h)
(cd memory-jobs && uv run --env-file .env celery -A src.entry:celery_app worker -l INFO -P threads -c 4 -Q memory_jobs_tasks -n jobs@%h)
(cd memory-jobs && uv run --env-file .env celery -A src.entry:celery_app worker -l INFO -P threads -c 4 -Q memory_sweep_tasks,memory_admission_tasks -n sweep@%h)
(cd memory-jobs && uv run --env-file .env celery -A src.entry:celery_app beat -l INFO --schedule=/tmp/memorybear-jobs-beat)
```

For periodic reflection, forgetting or workflow triggers, start the API workers and API Beat below. The last command handles document parsing and GraphRAG. The local example groups some queues together. Split them as needed for your workload.

```bash
(cd api && uv run --env-file .env celery -A app.celery_worker.celery_app worker -l INFO -P prefork -c 2 -Q periodic_tasks,workflow_trigger_tasks -n periodic@%h)
(cd api && uv run --env-file .env celery -A app.celery_worker.celery_app worker -l INFO -P prefork -c 2 -Q reflection_tasks,memory_heavy_tasks -n heavy@%h)
(cd api && uv run --env-file .env celery -A app.celery_worker.celery_app beat -l INFO --schedule=/tmp/memorybear-api-beat)
(cd api && uv run --env-file .env celery -A app.celery_worker.celery_app worker -l INFO -P prefork -c 2 -Q document_tasks,graphrag_tasks -n document@%h)
```

### 6. Initialize the administrator and start the frontend

Before first setup, set your own `FIRST_SUPERUSER_EMAIL` and `FIRST_SUPERUSER_PASSWORD` in `api/.env`. Restart the API after changes. The endpoint returns the creation status only and skips creation if a superuser already exists.

```bash
curl -fsS -X POST http://127.0.0.1:8000/api/setup
```

Edit [web/vite.config.ts](./web/vite.config.ts). In the existing `/api` proxy, change `target` from the frontend’s own `http://localhost:5175` to `http://127.0.0.1:8000`. Keep the remaining options.

```bash
(cd web && npm install && npm run dev)
```

Sign in to the [management console](http://127.0.0.1:5175) with the configured credentials. Browse the [API documentation](http://127.0.0.1:8000/docs) for available endpoints.

### 7. Verify memory writes and retrieval

Use a test workspace with Neo4j storage. Configure a working model channel, LLM, embedding model and default memory configuration. Set the shell variable `API_KEY` to a workspace key with the `memory` scope. Create or retrieve a test user.

```bash
curl -fsS http://127.0.0.1:8000/v1/end_user/create \
  -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' \
  -d '{"other_id":"readme-demo"}'
```

Set `END_USER_ID` to the UUID in `data.id` and use it to write a user message.

```bash
curl -fsS http://127.0.0.1:8000/v1/memory/write \
  -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' \
  -d '{"end_user_id":"'"$END_USER_ID"'","messages":[{"role":"user","content":"My favorite tea is Longjing."}]}'
```

Check that `data.task_ids` is nonempty. Follow the worker logs until writing and index projection complete. Query the same user and check for a successful response with a memory about Longjing in `data.intermediate_outputs`. If the first read misses, check the asynchronous tasks in the FAQ before retrying the read.

```bash
curl -fsS http://127.0.0.1:8000/v1/memory/read/sync \
  -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' \
  -d '{"end_user_id":"'"$END_USER_ID"'","message":"Longjing","search_switch":"5"}'
```

This request uses full-text search only. Set `search_switch` to `"2"` to check hybrid retrieval and inspect the embedding logs to confirm that the vector search succeeded.

---

## FAQ

### How do the Community and Enterprise editions differ?

The Community Edition is open source, supports self-hosting and customization, and includes the five memory engines described in [Core Features](#core-features). The Enterprise Edition adds features for enterprise deployments. See the release notes for the specific version you use.

### Which version produced the published benchmark results?

The published LongMemEval and LoCoMo results were obtained using a full internal version of MemoryBear that includes algorithms and features not released in the Community Edition. This repository is available under the [Apache-2.0 license](LICENSE); it does not include every Enterprise Edition extension or internal research capability. It is not a claim that the Community Edition reproduces the internal scores. Results depend on the exact version, models, configuration, and runtime environment. See the [evaluation setup](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark/blob/main/docs/results.md).

### What can be independently reproduced from the published benchmark artifacts?

The [evaluation pipeline](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark/blob/main/docs/pipeline.md) has four stages: ingestion, retrieval, answer generation, and scoring. The one-command replay scripts consume the released per-question retrieved contexts and independently rerun **answer generation and scoring**. They do not rerun memory ingestion, consolidation, or retrieval. The benchmark repository also documents service-dependent scripts for the earlier stages, but reproducing the reported internal-run pipeline requires access to the corresponding service and configuration. Ingestion manifests are not included; a third-party end-to-end replication of the reported internal version is not established by the released artifacts.

The [per-question artifacts](https://huggingface.co/datasets/redbearai/MemoryBear_eval_result) enable inspection of the actual contexts, answers, judgments and aggregate scores. To validate memory-system performance end to end, a separate run must start with an empty store, ingest the original timestamped conversations, wait for writing/indexing, retrieve each question and independently score the answers, with the version, model, parameters and timing recorded.

### Are the LoCoMo comparisons on equal terms?

Not across the headline overall numbers. The internal MemoryBear run covers all 1,986 questions, including 446 adversarial questions; the listed baselines cover only the 1,540 non-adversarial questions. On those same four categories, MemoryBear's published [metrics](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark/blob/main/results/locomo/memorybear/memorybear_locomo_metrics.json) give 90.71% judge accuracy (1,397/1,540) and 59.69 scored F1, rather than 91.54% and 67.49. Even this subset comparison requires aligned question IDs, corrected reference answers, reader and judge models, retrieval budgets and scoring rules.

The repository currently includes LoCoMo artifacts for [MemoryBear](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark/tree/main/results/locomo/memorybear), [Mem0](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark/tree/main/results/locomo/mem0), and [MemOS](https://github.com/SuanmoSuanyangTechnology/MemoryBearBenchmark/tree/main/results/locomo/memos), not per-question artifacts for every reported baseline. Letta and a full-context reader baseline are not included in the published comparison. These are limitations of the current evidence, not grounds for claiming superiority over untested systems or settings. We welcome matched evaluations with these baselines.

### Do GitHub stars or Issues measure actual adoption?

Stars, public Issues and Discussions describe different forms of public engagement; none measures active installations, paying customers, or the geographic reach of the community. A small Issue count is not evidence of broad production adoption or absence of defects. We welcome independent reproduction reports, bug reports, use cases and constructive criticism through [Issues](https://github.com/SuanmoSuanyangTechnology/MemoryBear/issues) and [Discussions](https://github.com/SuanmoSuanyangTechnology/MemoryBear/discussions).

### How should security reports and fixes be evaluated?

Security findings should be evaluated against an affected version and configuration, not dismissed because the code is open source. For example, [@28Hus](https://github.com/28Hus) reported an unsafe default signing-key configuration in [#2760](https://github.com/SuanmoSuanyangTechnology/MemoryBear/issues/2760). The startup validation fix was merged in [#2926](https://github.com/SuanmoSuanyangTechnology/MemoryBear/pull/2926) and acknowledged in [v0.5.8](https://github.com/SuanmoSuanyangTechnology/MemoryBear/releases/tag/v0.5.8). A merged fix does not prove that every installation has been upgraded or that other authorization and dependency risks have been resolved. Consult the [security policy](SECURITY.md), published [security advisories](https://github.com/SuanmoSuanyangTechnology/MemoryBear/security/advisories), and version-specific release notes; report new suspected vulnerabilities privately.

### Do benchmark scores or marketing figures establish guaranteed recall accuracy or paid-enterprise adoption?

No. A 100% score on an individual benchmark category is not a guarantee of perfect recall on every workload. Benchmark metrics are scoped to datasets, versions, and evaluation settings. Commercial figures should separately define paying organizations, individual subscriptions and accounts, their measurement period, and how duplicates are handled. This README does not provide an audited customer count and benchmark scores must not be used as a substitute for verified customer adoption or production reliability.

### Why might newly written memories take time to become searchable?

In workspaces using Neo4j graph storage, eligible user messages are dispatched to two independent asynchronous workflows. **Fast Write** performs lightweight text cleaning and embedding to create a searchable conversation memory (`Dialogue`). The regular write pipeline performs more comprehensive memory extraction and knowledge association and can take over the same dialogue node once complete. The `task_ids` returned by the write API refer to regular write tasks. Check Fast Write and index update completion independently.

If a newly written memory is temporarily unavailable in search, check the following:

1. Make sure the message role is `user`, writing and retrieval use the same `end_user_id`, and any applicable memory settings are enabled. RAG storage does not use this Fast Write workflow.
2. Check API scheduler and worker logs. Confirm that `app.celery_task_scheduler` is running, the regular and Fast Write workers consume `memory_tasks` and `memory_fast_tasks` respectively, and the tasks for this message completed.
3. Check Redis health and connectivity from the API, scheduler, and Fast Write worker. A `PING` using the deployment connection settings should return `PONG`. Verify the services' Redis host, port, authentication, and corresponding `REDIS_DB`, `REDIS_DB_CELERY_BROKER`, and `REDIS_DB_CELERY_BACKEND` settings. If `CELERY_BROKER_URL` is set, ensure the task producer and consumer use the same broker.
4. Check the embedding model and the Neo4j `Dialogue` node, including its `write_mode`. For Elasticsearch, check Jobs Beat, the `memory_projection_tasks` worker and the storage outbox for pending or failed records.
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
| Async Tasks | Celery (multi-queue: memory_tasks / memory_projection_tasks / memory_jobs_tasks, etc.) |
| Primary Database | PostgreSQL (example uses 16) |
| Graph Database | Neo4j (local example uses 5.26 with APOC) |
| Search Engine | Elasticsearch 8.x (keyword + semantic vector hybrid) |
| Cache / Queue | Redis (example uses 7) |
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
  <a href="https://github.com/28Hus">
    <img src="./assets/contributors/28Hus.png" width="59" height="59" align="bottom" alt="@28Hus" title="@28Hus" />
  </a>
</p>

**Special thanks to our community contributors:** [@dlwlgnsrhy](https://github.com/dlwlgnsrhy) · [@h55n](https://github.com/h55n) · [@kbkb628](https://github.com/kbkb628) · [@octo-patch](https://github.com/octo-patch) · [@lpisu98](https://github.com/lpisu98) · [@28Hus](https://github.com/28Hus)

- **Bug Reports & Feature Requests**: [GitHub Issues](https://github.com/SuanmoSuanyangTechnology/MemoryBear/issues)
- **Contribute**: Please read our Contributing Guide ([English](CONTRIBUTING_EN.md) | [中文](CONTRIBUTING.md)). Submit [Pull Requests](https://github.com/SuanmoSuanyangTechnology/MemoryBear/pulls) on a feature branch following Conventional Commits format
- **Discussions**: [GitHub Discussions](https://github.com/SuanmoSuanyangTechnology/MemoryBear/discussions)
- **WeChat Community**: Scan the QR code below to join our WeChat group

![WeChat QR](https://github.com/user-attachments/assets/8c81885c-4134-40d5-96e2-7f78cc082dc6)

- **Star History**:

[![Star History Chart](https://star-history.dera.page/svg?repos=SuanmoSuanyangTechnology/MemoryBear&type=Date)](https://star-history.dera.page/#SuanmoSuanyangTechnology/MemoryBear&type=Date)

- **Contact**: jiezhimin@redbearai.com
