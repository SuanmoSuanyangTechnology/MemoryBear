# memory-profile

Independent, internal-only service hosting Memory domain modules. Routes are composed in `src/modules/__init__.py`; that module is the authoritative endpoint inventory, and the API-key reachable subset is mirrored by `src/external_api_contract.json`. This README deliberately does not enumerate endpoints or per-domain behavior, because more domains migrate in over time.

## Boundary and ownership

- Read modules keep HTTP adaptation in `modules`, business reads in `services`, SQL in `repositories`, and response fields/enums in `schemas`. Strict reads reuse `EndUserService.require_in_workspace`; SQL composes the shared predicates in `repositories/end_user.py`. Combined display reads check the user once before loading each source. Cached implicit profile sections remain extensible JSON; display records and perceptual envelopes use explicit models. Preference date comparisons use UTC for both numeric and ISO timestamps, and engine presentation is checked against the API's current ten event types in both languages.
- This service accesses shared PostgreSQL tables through mappings declared in `src/models/references/`, plus Neo4j, Redis, and Elasticsearch. It does not import `api` or `app` code.
- Reads are the default: the repositories listed in `scripts/check_import_boundaries.py` are `select`-only, and the AST check enforces it. It is a per-repository convention, not a connection-level read-only setting.
- Writes live in repositories. `src/repositories/memory_config_mutation.py` owns memory-config changes; `src/repositories/memory_storage.py` owns memory deletion, audit and Outbox writes plus user state/count updates. Cached text generation remains delegated to memory-jobs.
- LLM and embedding calls go to the model service over its invoke face, which resolves credentials, channels, and failover from a `model_configs` row and its tenant. Dedicated classifier/pruning endpoints in the extraction engine, Scene continuity and emotion reply classifiers use their configured URLs and credentials directly. Credentials are never logged or echoed in error bodies.
- PostgreSQL, Neo4j, Redis, Elasticsearch, and the model-service client each have a dedicated lifecycle manager under `src/infrastructure/`; `src/runtime.py` only composes, probes, and closes them. The model service is not part of readiness: only generation endpoints need it.
- `src/common/redis_cache.py` provides shared JSON helpers, zset JSON reads, exact/prefix/pattern invalidation, and the async `@redis_cache` cache-aside decorator. It reuses the existing `ProfileRuntime.redis` provider and does not add cache state to runtime.
- `src/services/` holds the cross-module services other modules call; their repositories live under `src/repositories/`. `EndUserService` owns the end-user rules: is this end user addressable from the caller's workspace? It exposes `exists_in_workspace()` for a strict one-lookup membership answer (no merge branch, no payload columns), `resolve_in_workspace()` for the merge-aware identity used by profile, summary and graph endpoints, and `active_end_user_ids()` for the batch target set; both require the user and the workspace to be active and collapse malformed/foreign/missing ids to `False`/`None`. `ModelConfigService` owns model resolution for every workspace slot (`llm`, `embedding`, `rerank`, `vision`, `audio`, `video`): workspace → active `memory_config` → preset/slot column → `model_configs` tenant/active check, with typed calls (`chat_model_for_workspace`, `embed_texts_for_workspace`, `rerank_for_workspace`) and `WorkspaceModelMemo` making the LLM a once-per-request lookup shared by every user in a batch. `WorkspaceService` owns the one workspace row (`row()`): identity, active/storage flags and all six model columns, so validation and model resolution read it once per request. Profile, interest distribution, graph and cache generation all go through these services, so neither the workspace boundary nor the model choice can drift between endpoints. The boundary predicates and the narrow-read template live in `src/repositories/end_user.py` (`active_user_in_workspace`, `active_users_in_workspace`, `scoped_end_user_select`, `active_workspace_exists`); the access repository, the profile reads and the generation writes all compose them instead of repeating the conditions.

Decorator usage:

```python
from src.common.redis_cache import invalidate_cache, redis_cache

@redis_cache(
    ttl=300,
    prefix="memory_summary",
    skip_args=["self"],
    id_arg="end_user_id",
    return_type=SummarySchema,
)
async def load_summary(self, end_user_id: UUID) -> SummarySchema:
    ...
```

The decorator normalizes positional/keyword arguments, uses one in-flight task per key, restores Pydantic/UUID results when `return_type` is set, and falls back to the wrapped function when Redis is unavailable or cached JSON is invalid. Invalidation matches the API helper:

```python
await invalidate_cache(key="cache:memory_summary:...")
await invalidate_cache(prefix=f"memory_summary:{end_user_id}")
await invalidate_cache(pattern="cache:memory_summary:*")
```

Exact invalidation uses `DEL`; prefix/pattern invalidation uses cursor-based `SCAN` and batched `UNLINK`.
- `auth-sdk` is consumed from the repository-local `../packages/auth-sdk` path without a version constraint, so service builds always use the current monorepo SDK source.
- The API service remains the owner of shared PostgreSQL tables. `memory-profile` owns and migrates only models registered under `src/models/owned/`; shared mappings under `src/models/references/` are never migration targets.
- Direct mode trusts internal identity headers and therefore requires network-level isolation. Every non-public Memory request requires a complete generic identity principal (`x-user-id` or `x-api-key-id`, plus `x-tenant-id` / `x-workspace-id`), and user-scoped operations verify the active workspace owner.

## Localization

Response text — module messages, enum display names, and error envelopes —
is translated by `src/i18n` from the JSON catalogs under
`src/locales/<locale>/`. `LanguageMiddleware` resolves the request language
once, in this order: `X-Language-Type`, `Accept-Language`, then
`I18N_DEFAULT_LANGUAGE` (default `zh`; the chosen locale is echoed as
`Content-Language`).

`zh` output stays byte-identical to the legacy API contract. Error text is
raised as translation keys (`LocalizedProfileError`) and rendered once by the
global exception handler; empty-state payloads carry a `message_key` that the
handler renders, so those messages stay language-neutral in the cache. Any
module that caches translated display text must include the language in its
cache key. To add a language, add a directory under
`src/locales` with the same namespaces and list it in
`I18N_SUPPORTED_LANGUAGES`.

## Authentication

`MEMORY_AUTH_MODE=direct` is the community default. It accepts only a complete, UUID-valid generic identity injected by the API or Gateway; deploy this mode behind a NetworkPolicy/security group that blocks all other callers. Health endpoints are public.

`MEMORY_AUTH_MODE=gateway` loads `enterprise_ext.memory.MemoryGatewayAuth`. Missing enterprise code or missing JWKS configuration fails startup instead of downgrading to direct. Bearer JWT claims are authoritative for actor, tenant, workspace, and credential type; API-key tokens must include the `memory` scope. The enterprise extension retains a transitional channel for the existing API direct proxy only when no Bearer is supplied and all trusted headers are present; an invalid Bearer never falls back.

Authentication failures use the normal `{code,msg,data,error,time}` envelope and include `X-Trace-Id`. `MEMORY_AUTH_KILL_SWITCH_FILE` only disables gateway verification during a controlled rollback; identity headers remain mandatory because modules cannot execute without workspace context.

Domain modules never read `request.state`. Handlers and routes take the caller from `src.middleware.identity.require_memory_context`, which returns `src.middleware.auth.MemoryPrincipal`; `request.state.memory_context` stays an internal detail of the middleware layer, so a new Memory module adds routes without importing another domain's dependencies.

## External API contract

Routes reachable through the API-key face (`ex_api`) carry `@external_api` from
`src/common/external_api.py`. The decorator is metadata only — it sets one
attribute and returns the function unchanged, so it adds no request-time cost.
Health routes are unauthenticated but are not part of the API-key contract, so
they are not marked.

Their HTTP contract is snapshotted in `src/external_api_contract.json` and
compared once while the application is built. The snapshot is read from
FastAPI's resolved route analysis, not re-derived from the signature, so it
records:

- where each parameter lives — query, path, header, cookie, form, file, or body;
  entries are keyed by `location:name`, so the same name exposed as both a query
  parameter and a header is kept separately. A genuine same-slot collision
  (route and dependency both exposing `query:limit`) keeps every entry as
  `query:limit@endpoint` and `query:limit@<dependency>` — each additional source
  gets its own qualified key — instead of dropping one;
- the default FastAPI actually uses, including a signature default overriding
  `Annotated[..., Query(...)]`; `default_factory` is captured by a code-structure
  digest that ignores filenames and line numbers (never called — non-deterministic
  factories would churn the snapshot), so host, CI, and image agree; set and
  frozenset defaults are sorted before serialisation, so hash randomisation
  cannot reorder them;
- validation constraints from both `Query`/`Body` and `Annotated[..., Field(...)]`;
- parameters contributed by `Depends(...)` dependencies, which FastAPI exposes
  to callers and documents in OpenAPI;
- request-body models field by field (nested models, PEP 695 aliases, unions of
  models, and dataclasses included), plus wire-relevant `model_config`
  (`extra`, `strict`, `populate_by_name`, `from_attributes`) and field
  `validation_alias` / `serialization_alias`;
- the response model and its payload fields — nested models, `list[Model]`,
  `dict[str, Model]` values, and every member of a union response (each shape
  keeps its own field tree) — plus the status code and declared responses. The
  payload models live in `src/modules/analytics/schemas.py`, are declared as the
  routes' `response_model`, and are validated by FastAPI on every response, so
  changing a payload key is both caught at runtime and reported as drift.

Middleware-enforced identity headers (`x-tenant-id`, `x-workspace-id`,
`x-source`, `x-user-id` / `x-api-key-id`) are global, not per-route, and are
documented under Authentication rather than repeated in every route entry.

Drift logs `external API contract changed: ...` at WARNING level per change. A
missing, unreadable, or structurally invalid snapshot — including one whose
`schema` is absent or differs from the code's `SNAPSHOT_SCHEMA` — fails startup
instead of silently disabling the guard. After intentionally accepting a
contract change, regenerate the snapshot and commit the diff:

```bash
uv run python scripts/update_external_api_contract.py
uv run python scripts/check_external_api_contract.py   # manual check; exit 1 on drift
```

`tests/test_external_api_contract.py` covers the same comparison locally; the
`memory-profile` workflow runs `scripts/check_external_api_contract.py`, so CI
catches a stale snapshot before deployment.

## Internal HTTP contract

Every route answers on one internal prefix, `/internal/v1` — the same single face
`mem-knowledge` and `model-service` expose. Callers map their own path onto it:
the API's proxy rewrites its own `/api` (user JWT) or `/v1` (API key) path, and
the Gateway's `/api|/v1 → /internal/v1` rewrite lands on the same routes. The face
does not survive in the path: the request carries it as `x-source` (which face it
arrived on — `ex_api` or `in_api`).

Health probes are the only identity-free paths and the container HEALTHCHECK
target; they live under `/internal/v1/health/`.

Domain routes are mounted under `/internal/v1/<domain>/...`; workspace-scoped
operations require `x-workspace-id: <uuid>`. The composed router in
`src/modules/__init__.py` is the authoritative inventory of routes; API-key
reachable routes and their parameter contract are mirrored in
`src/external_api_contract.json`. This README does not duplicate that list.

Required direct-mode headers are `x-tenant-id`, `x-workspace-id`, `x-source`, and the acting id — whose header the face decides: `ex_api` carries the key that authenticated as `x-api-key-id`, and every other face carries the user as `x-user-id`. Both terminators follow that rule (the Gateway when it terminates an API key, the API's own proxy on its `/v1` route), so an `ex_api` request resolves to one principal whichever hop terminated it, and the acting id is never a key id on one path and a creator's user id on another. The request log records which of the two it got, as `actor_kind` (`apikey` or `actor`), so a key id is never read as an actor. `X-Trace-Id` is optional; all identity IDs must be UUIDs. In gateway mode the actor, tenant, workspace, and authenticated face come from verified token claims (the claim keeps its own `api_key` / absent spelling and is mapped onto `ex_api` / `in_api`); conflicting request headers are ignored.

Emotion reply accepts the Gateway's verified API-key token or the API proxy's
trusted identity headers. Both entry points require the `memory` scope.
Memory-profile uses the authenticated tenant and workspace to look up the
emotion reply policy.
With `MEMORY_ENTERPRISE_BASE_URL` and `MEMORY_INTERNAL_TOKEN` configured,
memory-profile sends the emotion code to memory-enterprise after BERT classification.
memory-enterprise compares the token against its own `MEMORY_INTERNAL_TOKEN` and
reads the tenant from `X-Tenant-Id`; no identity ACL rule is involved.

The legacy response envelope is exactly:

```json
{"code":0,"msg":"OK","data":{},"error":"","time":1710000000000}
```

The field names intentionally remain `msg`, `error`, and millisecond `time`, matching `api/app/core/response_utils.py`. Health responses use their dedicated probe shape.

## Generation endpoints

Generation is a later, explicitly scoped extension over the read service:

- which LLM: end user → workspace → active `memory_config` → effective LLM column
  (default-config workspaces follow the singleton `workspace_default_model_presets`)
  → `model_configs` tenant/active check (`src/services/model_config.py`).
  Only the LLM is validated; generation needs no embedding/rerank model, unlike
  the API's full memory-config load;
- prompts: the generation pipelines run in memory-jobs, so the prompt templates
  live there (`memory-jobs/src/prompts/templates/`); this service sends only the
  task name and its parameters;
- writes: only `end_users.memory_insight*` and `end_users.user_summary*`, with the
  API's optimistic concurrency conditions for insight; for the migrated endpoints
  those writes happen in memory-jobs, so this service no longer writes
  `end_users` at all;
- `interest_distribution` is generated by `memory_jobs.interest_distribution.generate`
  and awaited the same way; the cache stays here. It uses the same Redis key
  (`cache:memory:interest_distribution:by_user:<id>:<lang>`) and payload shape as
  the API, so either implementation can serve a cache entry written by the other.
  The worker only reports `cacheable`; this service owns the key, the TTL and the
  "cache the empty result too" rule;
- `generate_cache` with an `end_user_id` does **not** run the pipeline here: the
  service publishes `memory_jobs.profile_cache.generate` through
  `task-bridge-sdk` (a bare Celery producer — no task registration, no worker)
  and waits on the result backend, then returns the API's response shape. The
  wait is bounded by a fixed 960s budget (above the worker's 900s hard limit).
  Task name, queue and routing table come from `task_bridge.mem_router` (the
  `mem-router` extra of `task-bridge-sdk`) — the same contract memory-jobs
  registers from — and each flow declares its own wait budget next to the submit
  call; none of them is a setting. The adapter itself is generic:
  `TaskBridgeManager.submit(task_name, kwargs=...)` names the task; queue and
  priority default to memory-jobs' queue at the interactive level and can be
  overridden per publish. Broker and result backend default to Redis DB 3/4,
  matching the API and memory-jobs. The task result is the API's
  `data` shape verbatim (`end_user_id` / `insight_success` / `summary_success` /
  `errors`), and this service returns it unchanged. `interest_distribution`
  follows the same pattern with a fixed 120s budget.
- `generate_cache` without an `end_user_id` dispatches
  `memory_jobs.profile_cache.generate_workspace`: the worker enumerates the
  workspace's active users and queues one `memory_jobs.profile_cache.generate`
  unit per user. The response keeps the API's batch shape
  (`total_users` / `successful` / `failed` / `errors`); with the fan-out,
  `successful` counts the units that were queued and `failed` the ones the
  broker refused, while each unit reports its own generation outcome. The wait
  is bounded by a 3600s budget; a normal dispatch answers in seconds, and the
  budget only tolerates a rolling upgrade still running the old serial
  implementation.
- Workspace-level facts — the workspace row and the LLM configuration — are
  resolved lazily by `WorkspaceModelMemo`, once per request for a single user
  and once per unit for a fanned-out batch. A failed resolution is not retried
  inside the same request.
- Deployments that enable `generate_cache` or `interest_distribution` need a
  reachable broker/result backend and a running `memory_jobs_tasks` worker
  (memory-jobs). Without one these endpoints keep the legacy envelope:
  HTTP 200 with `code=10003` (`SERVICE_UNAVAILABLE`) and a localized `msg` —
  the API's `fail()` never changed the HTTP status either.
- The write entry points now publish fast write and the RAG index write to
  `memory_jobs.write.fast` / `memory_jobs.write.rag` on `memory_jobs_fast_tasks`,
  and the graph write to `memory_jobs.write.graph` on its own `memory_graph_tasks`
  queue; deploy memory-jobs workers consuming both queues. Upgrade all
  memory-jobs workers (including the admission worker and the graph worker)
  before rolling this service, so no old admission worker declares
  `memory_graph_tasks` without `x-max-priority`.
- Write submissions use `TaskPriority.INTERACTIVE` (9) for the user-visible fast
  write and `TaskPriority.NORMAL` (5) for graph extraction and RAG indexing.
  The producer declares the target queue with the same `x-max-priority` as the
  worker (all memory-jobs-owned queues use 9), so an interactive request is
  dequeued before memory-jobs' nightly sweep (0) and background sweeps. Task
  name, queue, routing table and the priority levels all come from
  `task_bridge.mem_router`, which memory-jobs configures its worker from.
  Changing one side alone leaves submissions unread, unprioritised, or rejected
  with `PRECONDITION_FAILED`.
- Deployments that enable `generate_cache` must grant `UPDATE` on `end_users`
  to the **memory-jobs** PostgreSQL role (all generation now runs there). This
  service's role also needs `UPDATE` on `end_users` when memory-storage deletion
  is enabled (user status and memory counts).
- The memory-config endpoints need `SELECT/INSERT/UPDATE/DELETE` on
  `memory_config` and `UPDATE` on `workspaces` (for `active_config`). Grant
  them only when those endpoints are served by this deployment.
- Memory-storage deletion also needs `INSERT/SELECT` on
  `memory_storage_outbox_events`, `INSERT` on `memory_forget_log`, Neo4j write
  access and Elasticsearch delete-by-query access to `rag_memory_current`.
  Keep the existing API Outbox consumer running to synchronize graph deletions.
- Implicit profile generation (`POST /api/memory/implicit-memory/generate_profile`)
  remains in the API and is not forwarded to memory-profile. This service retains
  cached implicit profile reads only; it does not generate or persist profiles.
- Trial extraction runs independently under `src/storage_services/extraction_engine`, with
  the API-compatible configured output directory. Configure
  classifier/pruning settings and attachment storage as in `.env.example`.
  Local attachments require the API files to be mounted at the same storage
  path; object storage requires the corresponding bucket access. The API
  forwards trial/chat SSE without buffering. Model-service and intermediary
  timeouts follow the existing client configuration without a per-route override.
- The complete extraction engine keeps `steps`, `knowledge_extraction`,
  `data_preprocessing` and `deduplication` under `src/storage_services/extraction_engine`.
  Engine data structures live directly under `src/schemas/`; runtime
  configuration is defined in `src/schemas/memory_config.py` and assembled
  in `src/services/memory_config/service.py`. Utilities retain their API subdirectories under `src/common/`; shared date helpers
  live in `src/common/datetime_utils.py`. The chunker client lives in
  `src/common/llm_tools/chunker_client.py`; prompt rendering lives under `src/common/prompt/`.
  Prompt templates live in
  `src/prompt/extraction_engine/`; business
  orchestration is `MemoryStorageService._run_pilot_extraction`, with no
  `runner.py` or extraction subpackage under `modules/memory_storage`.
  Statement classification remains in its original extraction step; pruning HTTP
  calls live in `src/services/extract_pruning_client.py`. Attachment backends reuse `packages/storage-core` (`mem-storage-core`).
  `src/infrastructure/attachment_storage.py` only maps service settings and manages
  the shared client lifecycle; no backend implementation is copied locally.
  Chunker defaults live in `storage_services/extraction_engine/data_preprocessing/config_utils.py`;
  extraction enums live in `storage_services/extraction_engine/enums.py`.
- Extraction, attachment storage and trial history configuration is defined in
  `src/config.py` and read through the existing `src/bootstrap.py` loader.
  Environment variable names, defaults, pruning normalization and timeout
  clamping match the API implementation. `MEMORY_OUTPUT_DIR`
  defaults to `logs/memory-output`; output path helpers live in `src/config.py`,
  and trial results remain in that directory as in the API.
- Migrated business, prompt, template and timing logs use
  `src/common/observability/logging.py`, controlled by `PROFILE_LOG_LEVEL` and
  `PROFILE_LOG_FORMAT`. Callers use `get_logger()` directly without file
  handlers; template details use DEBUG.
  No separate prompt/template/timing log files are created. Pilot SSE retains
  `time_log` as null; extraction result files remain unchanged.
- Tabular-input processing uses the API's locked pandas version. Unused ontology-class
  generation and its dedicated validator, schema and prompts are removed. OWL
  import/export and semantic validation are also removed, along with Owlready2
  and RDFLib dependencies. Ontology type merging used by extraction is retained. The Docker builder includes native
  build tools; the runtime includes libmagic for attachment type detection.
  Java is not installed; OWL reasoning is not part of this service.
  Deprecated emotion extraction stays unregistered; the old placeholder
  `data_chunker.py` is replaced by the actual `data_preprocessing/chunker.py`.

## Develop baseline alignment

The task branch is `codex/memory-storage-migration`, based on `origin/develop`
at `8590dd13f`. Its memory-read
core, routes and shared-table columns are retained alongside the seven migrated
interfaces. SSE forwarding reuses the API's existing
`app/integrations/profile/stream.py` and `client.stream`; this migration no longer
extends `client.py` or `proxy.py` for streaming.

Memory node labels reuse `src/storage/enums.py`. Outbox contracts and enqueue
adaptation live in `src/storage/outbox/`; the unchanged graph-deletion helpers
live in `src/storage/custom/end_user_delete.py`. PostgreSQL event persistence and
manual-delete auditing remain in `src/repositories/memory_storage.py`. The former
`src/common/storage_contracts.py` and `src/common/outbox/` are removed. Attachment
backends reuse `packages/storage-core`, a separate concern from the graph/document
storage layer. `src/models/` contains database mappings only.

## Source layout

```text
src/entry.py
  -> src/app.py
  -> src/modules/__init__.py           # 组装所有 domain router；唯一的路由清单
  -> src/modules/<domain>/routes.py    # 只绑定 HTTP 参数
  -> src/modules/<domain>/handler.py   # 翻译 transport 契约与响应信封
  -> src/services/                     # 用例编排 + 纯逻辑/常量 + 跨模块服务（end_user / model_config / workspace_service）
  -> src/repositories/                 # 全部数据访问（含 end_user_scope 边界谓词）
  -> src/schemas/                      # DTO（graph / profile / workspace）
  -> src/storage_services/extraction_engine/  # 萃取算法与步骤，对应 API 引擎主体
  -> src/pipelines/                         # pilot_write_pipeline.py，对应 API 流水线
  -> src/infrastructure/               # 客户端与 producer；task_bridge.py 只投递任务，不注册任务
```

`src/modules/__init__.py` composes every domain router into the single router `src/app.py` mounts, so a new module is registered there and nowhere else. `src/modules/` is transport only: routes bind HTTP parameters, handlers translate transport contracts and response envelopes, and the module's `schemas.py` describes only the HTTP interface's input/output (request/response shapes) — no business logic and no data access. Use-case orchestration and pure logic/constants live in `src/services/`; data access lives in `src/repositories/`; response value objects (DTOs) live in `src/schemas/`. Repositories depend on shared infrastructure managers, and the workspace-boundary predicates live in `src/repositories/end_user.py`. Task-based cache generation remains in memory-jobs; the extraction engine, and its prompts execute locally for the migrated interfaces. The full layering contract and its automated enforcement are documented in `docs/architecture.md`.

API-owned PostgreSQL tables are mapped under `src/models/references/` with a separate `ReadOnlyBase.metadata`, no foreign keys, and no relationships. Profile-owned tables belong under `src/models/owned/`, inherit `ProfileBase`, and are the only tables exposed to Alembic. PostgreSQL read repositories use SQLAlchemy ORM/select expressions only; native `text()` SQL and ORM write methods are rejected by the boundary script. The runtime pool explicitly uses rollback-on-return and invalidates any asyncpg connection still in a transaction at checkin or checkout; Alembic uses a separate short-lived migration engine without pooling.

## Database migrations

Alembic manages only tables registered in `ProfileBase.metadata` and records its independent chain in `alembic_version_profile`. The `include_name` and `include_object` filters prevent shared/API-owned tables from being reflected or emitted as drops during autogenerate. Add each new owned model to `src/models/owned/__init__.py` before generating its revision; never import `ReadOnlyBase` or `src.models.references` from the owned package or migration environment.

Alembic uses `PROFILE_MIGRATION_DATABASE_URL` when supplied, otherwise it derives the same asyncpg URL as the service. Production deployments should inject a dedicated DDL role only into a one-shot migration job. Do not run migrations automatically in every web replica.

```bash
# From memory-profile/
uv run alembic -c alembic.ini current
uv run alembic -c alembic.ini revision --autogenerate -m "add profile table"
uv run alembic -c alembic.ini upgrade head
uv run alembic -c alembic.ini check

# Using the same image as a one-shot deployment job
alembic -c /app/alembic.ini upgrade head
```

The scaffold intentionally contains no empty initial revision. Create the first revision together with the first owned table, review the generated file, and reject it if it references any shared table.

## Global pagination contract

All future paginated modules must use `src/common/pagination.py` and a concrete generic response model rather than defining local page schemas:

```python
PageResponse = ApiResponse[PageData[ItemSchema]]
return PageResponse(
    data=PageData[ItemSchema].create(
        page=page,
        pagesize=pagesize,
        total=total,
        items=items,
    )
)
```

The payload matches the API service exactly:

```json
{"page":{"page":1,"pagesize":20,"total":100,"hasnext":true},"items":[]}
```

`page` starts at 1, `pagesize` and `total` are non-negative, and `hasnext` is constrained to `(page * pagesize) < total`. Empty pages may use `pagesize=0,total=0` for compatibility with existing API behavior.

## Configuration

Configuration is frozen after bootstrap. Paths are derived from the source location, never the current working directory. Precedence is repository `.env`, then `memory-profile/.env`, then process environment. Existing `DATABASE_*`/`POSTGRES_*`, `NEO4J_*`, `REDIS_*`, and `ELASTICSEARCH_*` variables are reused; the model-service invoke face uses `MODEL_SERVICE_*`; service-specific settings use `PROFILE_*`. See `.env.example`.

Quota limits are owned by this service: the community free plan comes from
`QUOTA_MEMORY_ENGINE_QUOTA` / `QUOTA_END_USER_MEMORY_LIMIT` /
`QUOTA_PRE_USER_MEMORY_WRITE_QPS_LIMIT` (same names as the API). When
`MEMORY_ENTERPRISE_BASE_URL` points at the closed-source `memory-enterprise`
service, the effective plan and resource-pack grants are queried over HTTP with
the shared `MEMORY_INTERNAL_TOKEN` (`X-Internal-Token`); the tenant travels in
`X-Tenant-Id`. An unconfigured or unreachable service falls back to the free
plan.

This service must use the same Redis logical DB as the API (the shared
deployment uses `REDIS_DB=3`) so keys written by API workers stay visible.
`REDIS_URL`, when set, takes precedence over
`REDIS_HOST`/`REDIS_PORT`/`REDIS_DB`; keep its path in sync with the API's DB
as well.

## API cutover

The monolith keeps distinct public JWT (`/api`) and API-key (`/v1`) adapters. Their authentication, workspace selection, end-user validation/merge behavior, and request-body semantics are intentionally not collapsed. Migrated endpoints use the API-side `@memory_profile_proxy(...)` decorator and always forward to memory-profile. Configure its address in the API process:

```dotenv
MEMORY_PROFILE_BASE_URL=http://memory-profile:8080
```

Every endpoint carrying `@memory_profile_proxy(...)` uses the remote service; endpoints without it keep their local implementation. The API marks API-key calls `x-source: ex_api` and everything else `in_api`, the same labelling the Gateway applies on the face it terminated credentials on, and it identifies the API-key face by the key itself (`x-api-key-id`) exactly as the Gateway does. The mode is derived from the caller's own path, so it cannot drift from the forwarded path. Transport/protocol failures return `SERVICE_UNAVAILABLE`; there is no switch or local fallback. API readiness also requires memory-profile to be ready.

Display, perceptual and implicit reads retain the original API's filtering,
field coercion, cached JSON values and business error envelopes. Display time
filters accept seconds or milliseconds using the original magnitude rule.
Implicit preference dates retain the original numeric-millisecond conversion
in process-local time; deploy API and profile with the same process timezone.
The read repositories retain workspace isolation. Display requires an active
user in that workspace; perceptual and implicit historical reads do not add
an activity-status requirement. Other modules keep their existing access rules.

Read errors use the existing global `src.i18n` language middleware and exception
handler. Services raise `LocalizedProfileError` with translation keys; display,
perceptual and implicit read messages live in the shared `locales/zh/memory.json`
and `locales/en/memory.json` catalogs. API forwarding failures and API-key
prechecks use the API's existing `app.i18n` translation service. Business codes,
HTTP statuses, data payloads and technical exception details retain their
existing behavior; an intentionally empty cached-profile error stays empty.

## Reflection configuration preview

`GET /api/memory/reflection/run?config_id=...` forwards to
`GET /internal/v1/memory/reflection/run`. This management endpoint is not added
to the API-key contract. The API retains authentication and waits up to 600
seconds for the preview; there is no local fallback or memory-jobs task.

`modules/reflection` adapts HTTP, and `services/memory_config_trial/reflection.py`
owns the preview. It uses packaged sample data and prompts, calls model-service
through `ProfileChatModel`, and never reads or writes live memory in Neo4j.
The read repository scopes configuration access to the active workspace and its
tenant. This endpoint alone retains legacy integer `config_id_old` compatibility;
the existing memory-config endpoints remain UUID-only.

Model selection retains the literal `workspace.llm` value, even when previewing
an inactive configuration. It does not use `reflection_model_id`, the active
config pointer, or a model preset. Missing, inaccessible or disabled models
produce HTTP 500; the legacy code's documented default-model fallback was not
implemented by its invoke client. Detection/resolution failures retain the
legacy HTTP 200 envelope with `data.success=false`; missing or out-of-scope
configurations return HTTP 404. English output now retains `baseline`, nullable
assessment results can be translated safely, and failure duration uses one
monotonic clock.

## Scene community graph

The scene community graph follows the same entry chain as the other analytics
endpoints: `routes.py` → `AnalyticsHandler` → `GraphQueryService`.
Grouping, validation and bounded caching live under
`src/services/scene_community_graph/`; response models live in
`src/schemas/scene_community_graph.py` and Neo4j reads in
`src/repositories/scene_community_graph.py`. User access and merge routing reuse
`EndUserService.resolve_in_workspace()`, exactly as the existing graph endpoints
do. There is no separate scene-specific merge traversal or PostgreSQL repository.
The API provides JWT and API-key forwarding entries; this service owns user
merge resolution, workspace checks, grouping, validation, response statistics,
and the optional Redis cache. It reuses the runtime's pooled clients.

Configure the API's existing memory-profile integration to reach this service.
The scene graph endpoint has no feature switch, graph-type parameter, or
scene-specific environment variables. It reuses the shared `@redis_cache`
decorator with a 60-second TTL. Cache keys include the workspace and resolved
end user; authorization is checked before every cache lookup. Complete-response
limits and read timeouts are service constants.

Scenes are grouped by their stored parent community ID. Missing, invalid, or
unresolved parents appear in one `UNASSIGNED` group with a reason code.
Each group carries `kind` (`COMMUNITY` or `UNASSIGNED`); there is no redundant
`virtual` field. Real community properties contain `topic_name` when its stored
value is non-null, otherwise `topic_scope`, never both. Scene summaries always
retain `topic_scope`, including null when no scope exists.
Successful responses contain `groups` and `statistics`; all non-null timestamps
are integer milliseconds. Empty data is a successful response. Capacity limits
and database failures return error envelopes instead of partial graphs.
Authorization is checked before every cache lookup.
Errors reuse `BizCode`, `LocalizedProfileError`, the `analytics.scene_graph.*`
translation keys in both locale catalogs, and the service's global error handlers.
Unexpected failures use the shared internal-error response. The common cache
decorator restores the validated response model and falls back to Neo4j when
Redis is unavailable or the cached payload is invalid.

## Logging

Logging is configured once by `src/common/observability/logging.py`; `logging.basicConfig()` is not used. Configuration:

```dotenv
PROFILE_LOG_LEVEL=INFO
PROFILE_LOG_FORMAT=text       # text | json
PROFILE_ACCESS_LOG_ENABLED=true
```

Every record receives the current `trace_id` and the emitting process hostname as `instance` (text: `instance=<hostname>`, JSON: `"instance": "<hostname>"`), so log lines from multiple replicas stay distinguishable. JSON logs use stable fields including `timestamp`, `level`, `service`, `instance`, `logger`, `event`, `message`, and `trace_id`; request completion records additionally include method, route template, status, duration, response bytes, completion/outcome, authenticated actor/tenant/workspace/source, and business error codes. The request logger never reads request or response bodies and never logs query strings or headers. Values passed to the logging system, including cache identifiers and exception text, are emitted without redaction.

Middleware execution order is `RequestLogging -> TraceId -> Language -> Metrics -> MemoryAuth -> routing`. Uvicorn access logging is disabled to avoid duplicate request lines; the service middleware owns access completion logs.

Uvicorn runs with `--http zttp --http2`. Port `8080` accepts HTTP/1.1 and cleartext HTTP/2 prior knowledge (h2c); HTTP/1.1 Upgrade-based h2c and HTTP/2 WebSockets are not supported. Production TLS and ALPN negotiation should be terminated by the Gateway or reverse proxy.

## Runtime monitoring

`GET /internal/v1/health/metrics` is an unauthenticated, read-only diagnostic
probe with the same network-isolation assumption as `/health/live` and
`/health/ready`. It returns a dedicated JSON shape (not the standard response
envelope)
and sets `Cache-Control: no-store`. It never pings a dependency; `/health/ready`
remains the connectivity contract.

- `process`: RSS/VMS, peak and baseline RSS, growth since process start, CPU
  time/percent, thread count, and open file descriptors (POSIX) or handles
  (Windows).
- `python`: GC counts and per-generation statistics, `gc.garbage`, Python
  thread count, pending asyncio tasks, and tracemalloc state.
- `http`: per-process request totals, in-flight count, status-class buckets, and
  per-route-template request/error counts with average and maximum latency.
- `dependencies`: in-memory PostgreSQL, Neo4j, Redis, and Elasticsearch pool
  counters (checked-out connections, in-use connections, node liveness).
- `warnings`: stable codes such as `postgres_pool_saturated`,
  `neo4j_pool_saturated`, `redis_pool_saturated`,
  `elasticsearch_no_alive_nodes`, `rss_threshold_exceeded`, and
  `process_metrics_unavailable`. `status` becomes `degraded` when any are
  present; the endpoint still answers `200`.

A `top=0` scrape costs tens of microseconds on the event loop and never touches
the network. `top` (0-50, default 0) adds the largest Python allocation sites.
Taking a snapshot walks every traced block and blocks the event loop (hundreds
of milliseconds on a normal heap), so keep it at 0 during load unless you are
actively investigating; results are memoized for 10 seconds. The always-on
request middleware costs about two microseconds per HTTP request. Allocation
tracing must be enabled at startup:

```dotenv
PROFILE_MEMORY_TRACEMALLOC_ENABLED=true    # restart required; adds overhead
PROFILE_MEMORY_TRACEMALLOC_FRAMES=10
PROFILE_MEMORY_RSS_WARN_BYTES=0            # 0 disables the RSS warning
```

Because the endpoint is public like the other health probes, expose
`/internal/*` only to the cluster network. It returns process, pool, and route
counters, but never configuration, connection strings, SQL, or business data.

## Run and validate

```bash
cd memory-profile
uv sync --frozen
uv run uvicorn src.entry:app --host 0.0.0.0 --port 8080 --http zttp --http2 --no-access-log
uv run ruff check .
uv run python -m compileall -q src scripts migrations
uv run python scripts/check_import_boundaries.py
```

The reflection-log contract tests seed their own throwaway PostgreSQL database
and drop it afterwards. Point them at any database whose role can
`CREATE DATABASE`; they are skipped when the variable is unset:

```bash
PROFILE_TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/postgres \
  uv run pytest tests
```

Build from the repository root so Docker can use the service-specific ignore file:

```bash
docker build -f memory-profile/Dockerfile -t memory-profile:local .
```

The image runs as UID/GID 10001 and exposes port 8080.

The migrated single-source `locales/en/errors.json` and `locales/zh/errors.json`
match the complete API files; existing memory locale extensions are retained.

API-aligned support layout: memory utils keep their `data/`, `validation/`,
`log/`, `prompt/` and `config/` subdirectories under `src/common/`; Redis locking
stays under infrastructure. Emotion buckets live under `src/emotion/`, ontology
merging under `src/services/ontology_services/`, and the ontology registry alongside its merger under `src/services/ontology_services/`. API-owned file metadata mappings
live under `src/models/references/`. Chunking lives under `src/common/llm_tools/`. Multimodal and
permanent-file URL helpers are separate services, as in the API. Existing
`src.common.validation` imports continue to work through its package initializer.
