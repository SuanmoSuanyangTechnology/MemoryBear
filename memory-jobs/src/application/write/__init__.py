"""Write capability group.

Ported so far:

* fast path — one user message becomes one ``:Dialogue`` node (clean ->
  embedding -> MERGE), plus the scene-boundary and emotion side-effects the
  API's fast task performs around it;
* RAG path — one message becomes one idempotent Elasticsearch document
  (owner redirect -> embedding -> index upsert).

The normal graph chain still runs in the API.
"""
