"""Write capability group.

Only the fast path is ported so far: one user message becomes one ``:Dialogue``
node (clean -> embedding -> MERGE), plus the scene-boundary and emotion
side-effects the API's fast task performs around it. The normal graph chain and
the RAG chain still run in the API.
"""
