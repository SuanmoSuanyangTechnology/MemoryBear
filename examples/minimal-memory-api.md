# Minimal Memory Write & Read Example

A minimal, copy-pasteable walkthrough that writes one preference memory with `POST /v1/memory/write` and reads it back with `POST /v1/memory/read/sync`.

> **Endpoints referenced**
>
> - [`api/app/controllers/service/end_user_api_controller.py`](../api/app/controllers/service/end_user_api_controller.py) — `POST /v1/end_user/create`
> - [`api/app/controllers/service/memory_api_controller.py`](../api/app/controllers/service/memory_api_controller.py) — `POST /v1/memory/write`, `POST /v1/memory/read/sync`

## Prerequisites

- A running MemoryBear instance with a configured workspace (LLM, embedding model, and default memory configuration) and active background workers (see [Installation](../README.md#installation)).
- A workspace API key with the `memory` scope.
- `curl` (and optionally `jq` to inspect JSON output).

Authentication accepts either `X-API-Key: $API_KEY` or `Authorization: Bearer $API_KEY` (see [`api/app/core/api_key_auth.py`](../api/app/core/api_key_auth.py)).

## 1. Set environment variables

```bash
export BASE_URL="http://127.0.0.1:8000"
export API_KEY="<your-workspace-api-key>"
```

## 2. Create (or retrieve) an end user

Both memory endpoints require an `end_user_id` belonging to the API key's workspace. `POST /v1/end_user/create` is idempotent on `other_id`: calling it again with the same value returns the existing user.

```bash
curl -fsS -X POST "$BASE_URL/v1/end_user/create" \
  -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"other_id":"tea-demo-user"}'
```

Illustrative response shape (`CreateEndUserResponse` wrapped in the standard `{code, msg, data, error, time}` envelope):

```json
{
  "code": 0,
  "msg": "End user created successfully",
  "data": {
    "id": "<END_USER_ID>",
    "other_id": "tea-demo-user",
    "other_name": "",
    "workspace_id": "<WORKSPACE_ID>",
    "memory_config_id": "<MEMORY_CONFIG_ID>"
  },
  "error": "",
  "time": 1700000000000
}
```

Save `data.id` to `END_USER_ID`:

```bash
export END_USER_ID="<id-from-response>"
```

## 3. Write a memory (`POST /v1/memory/write`)

```bash
curl -fsS -X POST "$BASE_URL/v1/memory/write" \
  -H "X-API-Key: $API_KEY" \
  -H "X-Language-Type: en" \
  -H "Content-Type: application/json" \
  -d '{
    "end_user_id": "'"$END_USER_ID"'",
    "messages": [
      {
        "role": "user",
        "content": "I prefer unsweetened black tea."
      }
    ]
  }'
```

> **Note — `POST /v1/memory/write` is asynchronous.**
>
> - In Neo4j workspaces (the default), eligible `user` messages are queued for background processing. The response returns immediately with `data.task_ids` (for the regular write pipeline on `memory_tasks`; Fast Write is also dispatched separately on `memory_fast_tasks`). When using Elasticsearch for graph reads, `memory-jobs` also projects pending outbox records on `memory_projection_tasks`.
> - In RAG workspaces, messages are still enqueued asynchronously for RAG indexing (`memory_rag_tasks`), and the endpoint returns `data: {}` without `task_ids`.
> - Wait a moment (and check worker logs if needed) before reading the memory back in step 4.

Illustrative queued response shape (Neo4j workspace):

```json
{
  "code": 0,
  "msg": "已提交 1 个写入任务",
  "data": {
    "task_ids": ["<TASK_ID>"]
  },
  "error": "",
  "time": 1700000001000
}
```

The optional `X-Language-Type` header selects `"en"` or `"zh"` for write processing and defaults to `"zh"` if omitted. Optional request body fields (`conversation_id`, `identity_features`, and per-message `dialog_at` / `files`) are defined in `Write_UserInput` and `WriteMessageItem` in [`api/app/schemas/memory_agent_schema.py`](../api/app/schemas/memory_agent_schema.py).

## 4. Read it back (`POST /v1/memory/read/sync`)

After the background write task has finished, ask a question about the stored preference:

```bash
curl -fsS -X POST "$BASE_URL/v1/memory/read/sync" \
  -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "end_user_id": "'"$END_USER_ID"'",
    "message": "What tea do I like?",
    "search_switch": "1"
  }'
```

Illustrative response shape (single-user mode):

```json
{
  "code": 0,
  "msg": "成功",
  "data": {
    "answer": "You prefer unsweetened black tea.",
    "intermediate_outputs": [
      {
        "source": "Statement",
        "score": 0.92,
        "content": "The user prefers unsweetened black tea.",
        "data": {},
        "query": "What tea do I like?",
        "id": "<NODE_ID>"
      }
    ]
  },
  "error": "",
  "time": 1700000010000
}
```

### `search_switch` values

Defined in `SearchStrategy` ([`memory-profile/src/core/domain/enums.py`](../memory-profile/src/core/domain/enums.py)):

| Value | Name | Notes |
|-------|------|-------|
| `"0"` | `DEEP` | Deeper multi-step retrieval |
| `"1"` | `NORMAL` | Default balanced retrieval used above |
| `"2"` | `QUICK` | Quick hybrid retrieval |
| `"3"` | `RECENT` | Recent conversation memories |
| `"4"` | `META` | User profile metadata |
| `"5"` | `EXPRESS` | Fast full-text keyword search |
| `"6"` | `COMMUNITY` | Community summary retrieval (graph storage) |

Other `ReadSyncInput` options:
- `enable_rerank` (boolean, default `false`): enable reranking during retrieval.
- `end_user_ids` (list of strings, mutually exclusive with `end_user_id`): read multiple users concurrently; `data` becomes a map keyed by each requested `end_user_id`.

## Troubleshooting

If `data.intermediate_outputs` is empty or the answer does not mention black tea right away, see [Why might newly written memories take time to become searchable?](../README.md#why-might-newly-written-memories-take-time-to-become-searchable) in the main README.

## Source references

- Service routes: [`api/app/controllers/service/memory_api_controller.py`](../api/app/controllers/service/memory_api_controller.py), [`api/app/controllers/service/end_user_api_controller.py`](../api/app/controllers/service/end_user_api_controller.py)
- Write handler & dispatch: [`api/app/controllers/memory_controller.py`](../api/app/controllers/memory_controller.py), [`api/app/core/memory/pipelines/dispatcher.py`](../api/app/core/memory/pipelines/dispatcher.py)
- Request schemas: [`api/app/schemas/memory_agent_schema.py`](../api/app/schemas/memory_agent_schema.py), [`api/app/schemas/memory_api_schema.py`](../api/app/schemas/memory_api_schema.py)
- API key auth: [`api/app/core/api_key_auth.py`](../api/app/core/api_key_auth.py)
- Read handler & strategy enum: [`memory-profile/src/modules/memory_read/handler.py`](../memory-profile/src/modules/memory_read/handler.py), [`memory-profile/src/core/domain/enums.py`](../memory-profile/src/core/domain/enums.py)
