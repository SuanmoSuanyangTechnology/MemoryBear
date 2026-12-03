# Minimal Memory API example: write, then read

Write one memory for an end user, then ask a question that recalls it. Every
call goes to the Service API under `/v1`, which authenticates with an API key.
The endpoints are defined in
[`api/app/controllers/service/memory_api_controller.py`](../api/app/controllers/service/memory_api_controller.py).

## Before you start

- A running MemoryBear instance, including the Celery memory workers. Docker
  Compose starts them for you. For a manual start, see
  [Installation 3.6](../README.md#36-start-celery-workers-optional-for-async-tasks).
- An API key with the `memory` scope, created in the workspace you want to use.

Set these once in your shell:

```bash
export BASE_URL="http://localhost:8002"   # 8000 for a manual start
export API_KEY="<your-api-key>"
```

The key can be sent as `Authorization: Bearer $API_KEY` (used below) or as
`X-API-Key: $API_KEY`.

## 1. Get an end user id

Memories belong to an end user. Create one from your own user identifier
(`other_id`). Calling this again with the same `other_id` returns the same end
user, so it is safe to repeat.

```bash
curl -s -X POST "$BASE_URL/v1/end_user/create" \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"other_id": "demo-user-001", "other_name": "Demo User"}'
```

Copy `data.id` from the response:

```bash
export END_USER_ID="<data.id from the response>"
```

## 2. Write a memory

```bash
curl -s -X POST "$BASE_URL/v1/memory/write" \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "end_user_id": "'"$END_USER_ID"'",
    "messages": [
      {"role": "user", "content": "I prefer unsweetened black tea."}
    ]
  }'
```

This call is **asynchronous**. It queues the extraction on a background worker
and returns straight away, so a success here means "queued", not "stored". A
queued write has `code` `0` and the Celery task ids in `data.task_ids`:

```json
{
  "code": 0,
  "msg": "已提交 1 个写入任务",
  "data": {"task_ids": ["<task-id>"]},
  "error": "",
  "time": 1700000000000
}
```

Workspaces that use RAG storage write synchronously instead, and return
`"msg": "RAG 写入完成"` without task ids.

Give the worker a few seconds to finish before reading. Extraction calls your
configured LLM, so the time depends on the model.

## 3. Read it back

```bash
curl -s -X POST "$BASE_URL/v1/memory/read/sync" \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "end_user_id": "'"$END_USER_ID"'",
    "message": "What tea do I like?",
    "search_switch": "1"
  }'
```

`search_switch` picks the retrieval strategy: `"0"` deep, `"1"` normal,
`"2"` quick. The answer is in `data.answer`, and the memories it was built from
are in `data.intermediate_outputs`:

```json
{
  "code": 0,
  "msg": "...",
  "data": {
    "answer": "...",
    "intermediate_outputs": [...]
  },
  "error": "",
  "time": 1700000000000
}
```

If `intermediate_outputs` is empty, the write has probably not finished yet.
Wait a little longer and read again.

A non-zero `code` means the call failed, and `msg` and `error` say why. The
most common causes are a key without the `memory` scope, or an `END_USER_ID`
from a different workspace than the key.
