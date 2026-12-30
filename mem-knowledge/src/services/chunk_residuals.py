"""冻结窗口内单独备份与清理已删文档残留。仅接受本次清单中逐条复核过的物理 ID。"""

from __future__ import annotations

import argparse
import hashlib
import json
import uuid
from itertools import batched
from pathlib import Path

from sqlalchemy import select

from ..application.runtime import get_worker_runtime
from ..models.owned import Document, Knowledge
from ..rag.vdb.snapshot import iter_snapshot
from ..rag.vdb.vector_store import collection_name_for_knowledge
from .chunk_audit import eligible
from .chunk_backfill import _identity
from .chunk_indexing import _checked_bulk


def _scope(runtime, kb_id):
    with runtime.database.sync_session() as db:
        kb = db.get(Knowledge, kb_id)
        if not eligible(kb):
            raise ValueError("只能处理启用的非目录知识库")
        index = kb.chunk_index_name or collection_name_for_knowledge(kb_id)
    client = runtime.elasticsearch.sync_client()
    resolved = client.indices.get_settings(index=index, name="index.uuid")
    if len(resolved) != 1 or index not in resolved:
        raise ValueError("请核实单一物理索引")
    settings = runtime.settings
    identity = f"{settings.db_host}:{settings.db_port}/{settings.db_name}"
    return {
        "knowledge_id": str(kb_id),
        "pg": hashlib.sha256(identity.encode()).hexdigest(),
        "cluster": client.info()["cluster_uuid"],
        "index": index,
        "index_uuid": resolved[index]["settings"]["index"]["uuid"],
    }


def _snapshot(client, repository, snapshot, index):
    snapshots = client.snapshot.get(repository=repository, snapshot=snapshot)["snapshots"]
    if (len(snapshots) != 1 or snapshots[0]["snapshot"] != snapshot
            or snapshots[0]["state"] != "SUCCESS" or index not in snapshots[0]["indices"]
            or snapshots[0]["shards"]["failed"] != 0):
        raise ValueError("快照未成功覆盖本次索引")
    return snapshots[0]["uuid"]


def _owner(source, kb_id):
    metadata = source.get("metadata")
    if not isinstance(metadata, dict) or source.get("projection_deleted") is True:
        raise ValueError("缺少来源信息或属于删除保护标记")
    if _identity(metadata.get("knowledge_id"), "knowledge_id") != kb_id:
        raise ValueError("知识库归属不符")
    return _identity(metadata.get("document_id"), "document_id")


def _existing(runtime, ids):
    with runtime.database.sync_session() as db:
        return set(db.scalars(select(Document.id).where(Document.id.in_(ids))))


def backup(runtime, kb_id, repository, snapshot, manifest):
    if manifest.exists():
        raise FileExistsError("请指定新清单路径")
    scope = _scope(runtime, kb_id)
    index = scope["index"]
    client = runtime.elasticsearch.sync_client()
    records = []
    for page in batched(iter_snapshot(client, index), 500):
        candidates = []
        for hit in page:
            source = hit["_source"]
            if source.get("projection_deleted") is not True:
                candidates.append((_owner(source, kb_id), hit))
        existing = _existing(runtime, {doc for doc, _ in candidates})
        records.extend({
            "document_id": str(doc), "id": hit["_id"],
            "seq_no": hit["_seq_no"], "primary_term": hit["_primary_term"],
        } for doc, hit in candidates if doc not in existing)
    client.options(request_timeout=3600).snapshot.create(
        repository=repository, snapshot=snapshot, indices=[index],
        include_global_state=False, partial=False, wait_for_completion=True,
    )
    receipt = {
        "scope": scope, "repository": repository, "snapshot": snapshot,
        "snapshot_uuid": _snapshot(client, repository, snapshot, index), "records": records,
    }
    raw = json.dumps(receipt, sort_keys=True, indent=2).encode()
    with manifest.open("xb") as file:
        file.write(raw)
    return {"sha256": hashlib.sha256(raw).hexdigest(), "candidates": len(records)}


def _validate_page(runtime, kb_id, index, restored, page):
    client = runtime.elasticsearch.sync_client()
    ids = [item["id"] for item in page]
    if _existing(runtime, {uuid.UUID(item["document_id"]) for item in page}):
        raise ValueError("清单中的文档已有归属")
    current = client.mget(index=index, ids=ids)["docs"]
    recovered = client.mget(index=restored, ids=ids)["docs"]
    deletes = []
    for entry, hit, saved in zip(page, current, recovered, strict=True):
        if (not saved.get("found") or saved["_id"] != entry["id"]
                or str(_owner(saved["_source"], kb_id)) != entry["document_id"]):
            raise ValueError("恢复抽检失败")
        if hit.get("found") is False and "error" not in hit:
            continue  # 同一份清单断点重试
        if (hit["_id"] != entry["id"] or hit["_seq_no"] != entry["seq_no"]
                or hit["_primary_term"] != entry["primary_term"]
                or hit["_source"] != saved["_source"]):
            raise ValueError("残留的版本或正文已变化，停止清理")
        deletes.append({"delete": {
            "_index": index, "_id": hit["_id"], "if_seq_no": hit["_seq_no"],
            "if_primary_term": hit["_primary_term"],
        }})
    return deletes


def review(runtime, kb_id, manifest, restored, *, confirm=None):
    raw = manifest.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if confirm is not None and digest != confirm:
        raise ValueError("清单摘要不符")
    receipt = json.loads(raw)
    scope = _scope(runtime, kb_id)
    if scope != receipt["scope"]:
        raise ValueError("PG、ES 或索引身份与备份不一致")
    client = runtime.elasticsearch.sync_client()
    index = scope["index"]
    if receipt["snapshot_uuid"] != _snapshot(
        client, receipt["repository"], receipt["snapshot"], index
    ):
        raise ValueError("备份身份已变化")
    if not restored.startswith("restore_") or restored == index:
        raise ValueError("请指定独立的 restore_ 前缀恢复索引")
    copies = client.indices.get_settings(index=restored, name="index.uuid")
    if len(copies) != 1 or restored not in copies:
        raise ValueError("未找到唯一恢复索引")
    # 全清单检查通过才开始，执行前每页再检查 PG 归属及主分片序号。
    records = receipt["records"]
    count = sum(len(_validate_page(runtime, kb_id, index, restored, page))
                for page in batched(records, 100))
    if confirm is not None:
        for page in batched(records, 100):
            if _scope(runtime, kb_id) != scope:
                raise ValueError("清理期间知识库或活动索引已变化")
            ops = _validate_page(runtime, kb_id, index, restored, page)
            _checked_bulk(client, ops, deleting=True)
    return {"sha256": digest, "matched": count, "deleted": count if confirm else 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("backup", "review", "cleanup"))
    parser.add_argument("--knowledge-id", type=uuid.UUID, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--repository")
    parser.add_argument("--snapshot")
    parser.add_argument("--restored-index")
    parser.add_argument("--confirm-sha256")
    args = parser.parse_args()
    runtime = get_worker_runtime()
    try:
        if args.mode == "backup":
            if not (args.repository and args.snapshot):
                parser.error("备份需指定快照仓库和新快照名")
            result = backup(
                runtime, args.knowledge_id, args.repository, args.snapshot, args.manifest
            )
        else:
            if not args.restored_index or (args.mode == "cleanup" and not args.confirm_sha256):
                parser.error("复核需恢复索引，清理还需明确确认清单 SHA256")
            result = review(
                runtime, args.knowledge_id, args.manifest, args.restored_index,
                confirm=args.confirm_sha256 if args.mode == "cleanup" else None,
            )
        print(json.dumps(result))
    finally:
        runtime.close_sync()


if __name__ == "__main__":
    main()
