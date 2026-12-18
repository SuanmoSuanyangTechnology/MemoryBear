"""发版冻结窗口内逐库预检、恢复比对、定向清理、回填与复核。"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import uuid
from collections import Counter
from contextlib import contextmanager
from itertools import batched
from pathlib import Path

from sqlalchemy import or_, select, text

from ..models.owned import FILE_ROLE_SOURCE, Chunk, Document, File
from ..models.owned.chunk_jobs import KNN_BUSY
from ..rag.vdb.snapshot import iter_snapshot, require_complete, search_with_vectors
from ..rag.vdb.vector_store import collection_name_for_knowledge
from ..repositories.chunks import PARENT_CHILD_TYPES
from ..tasks.state import get_parse_task
from . import chunk_audit as audit
from . import chunk_backfill as bf
from .chunk_indexing import _checked_bulk
from .chunk_residuals import _owner, _snapshot

logger = logging.getLogger(__name__)


def _require(ok, reason):
    if not ok:
        raise bf.StopLibrary(reason)


@contextmanager
def _restore(client, index, row, checkpoint):
    """只恢复当前指定的物理索引，不继承别名。仅回收本次成功创建的临时副本。"""
    backup = row["backup"]
    repository, snapshot = backup["repository"], backup["snapshot"]
    name = f"restore_chunk_{uuid.uuid4().hex}_{index}"
    _require(not client.indices.exists(index=name), "restore_name_in_use")
    row["restore_index"] = name
    checkpoint(row)
    result = client.options(request_timeout=3600).snapshot.restore(
        repository=repository,
        snapshot=snapshot,
        indices=[index],
        include_global_state=False,
        include_aliases=False,
        ignore_unavailable=False,
        partial=False,
        rename_pattern="(.+)",
        rename_replacement=name,
        wait_for_completion=True,
        index_settings={"index.number_of_replicas": 0, "index.blocks.write": True},
    )
    info = result["snapshot"]
    _require(info["shards"]["failed"] == 0 and info["indices"] == [name], "restore_incomplete")
    copy_id = bf.index_uuid(client, name)
    _require(copy_id and copy_id != row["index_uuid"], "restore_identity_invalid")
    try:
        _require(
            backup["uuid"] == _snapshot(client, repository, snapshot, index), "snapshot_replaced"
        )
        yield name
    finally:
        _require(bf.index_uuid(client, name) == copy_id, "restore_identity_changed")
        result = client.indices.delete(index=name)
        _require(result.get("acknowledged"), "restore_cleanup_unconfirmed")
        row["restore_removed"] = True


def _residuals(spool):
    rows = spool.execute("""
        SELECT r.doc,r.chunk,r.id,r.reason,s.seq,s.term,c.parent,k.keep_id,
               w.owner,w.file,w.current_file
        FROM residual r JOIN snapshot s ON s.id=r.id
        LEFT JOIN legacy_child c ON r.doc=c.doc AND r.chunk=c.chunk
        LEFT JOIN keeper k ON r.id=k.id
        LEFT JOIN old_binding w ON r.id=w.id ORDER BY r.id
    """)
    return [
        {
            "doc": doc, "chunk": chunk, "id": key, "reason": reason, "seq": seq, "term": term,
            **({"parent_id": parent} if reason.startswith("orphan_child") else {}),
            **({"keep_id": keeper} if keeper is not None else {}),
            **({"owner_knowledge_id": owner, "file_id": file} if owner is not None else {}),
            **({"current_file_id": current} if current != file else {}),
        }
        for doc, chunk, key, reason, seq, term, parent, keeper, owner, file, current in rows
    ]


def _check_wrong_library(db, kb_id, rows):
    # 本库锁与文档戳不覆盖外库文档，清理前及每个批次都要单独复核。
    bindings = {
        (uuid.UUID(r["doc"]), uuid.UUID(r["owner_knowledge_id"]), uuid.UUID(r["file_id"]))
        for r in rows if r["reason"] in {"wrong_library", "wrong_library_unit"}
    }
    for page in batched(bindings, 500):
        ids = {doc for doc, _, _ in page}
        current = db.execute(
            select(Document.id, Document.kb_id, Document.file_id).where(
                Document.id.in_(ids),
                Document.kb_id != kb_id,
                Document.active_batch_id.is_(None),
                Document.chunks_delete_requested_at.is_(None),
                Document.run != 1,
            )
        )
        _require(set(current.tuples()) == set(page), "cross_library_owner_changed")
        _require(
            not db.scalar(
                select(Chunk.chunk_id).where(
                    Chunk.knowledge_id == kb_id, Chunk.document_id.in_(ids)
                ).limit(1)
            ),
            "cross_library_pg_conflict",
        )


def _check_replaced_files(db, kb_id, by_id, rows):
    """仅接受旧原件可定位、当前文件登记缺失、文档未产出新块的历史换绑。"""
    bindings = {
        (r["doc"], uuid.UUID(r["file_id"]), uuid.UUID(r["current_file_id"]))
        for r in rows if r["reason"] in {"replaced_file", "replaced_file_unit"}
    }
    for page in batched(bindings, 500):
        previous = {old for _, old, _ in page}
        current = {new for _, _, new in page}
        for doc_id, old, new in page:
            doc = by_id.get(doc_id)
            _require(
                doc and doc.kb_id == kb_id and doc.file_id == new and new != old
                and not doc.chunk_num and not doc.chunks_initialized,
                "file_binding_changed",
            )
        sources = db.scalars(
            select(File.id).where(
                File.id.in_(previous), File.kb_id == kb_id, File.file_role == FILE_ROLE_SOURCE
            )
        )
        _require(set(sources) == previous, "old_file_unverified")
        _require(not db.scalar(select(File.id).where(File.id.in_(current)).limit(1)),
                 "current_file_exists")
        docs = [uuid.UUID(d) for d, _, _ in page]
        _require(not db.scalar(select(Chunk.chunk_id).where(Chunk.document_id.in_(docs)).limit(1)),
                 "replacement_pg_conflict")


def _unchanged_owners(db, kb_id, docs, rows):
    _check_wrong_library(db, kb_id, rows)
    missing = {uuid.UUID(r["doc"]) for r in rows if r["reason"] == "missing_document"}
    if missing:
        _require(
            not db.scalar(select(Document.id).where(Document.id.in_(missing)).limit(1)),
            "owner_recreated",
        )
        _require(
            not db.scalar(select(Chunk.chunk_id).where(Chunk.document_id.in_(missing)).limit(1)),
            "chunk_recreated",
        )
    by_id = {str(doc.id): doc for doc in docs}
    _check_replaced_files(db, kb_id, by_id, rows)
    parents, chunks = set(), set()
    for r in rows:
        if r["reason"] in {"missing_document", "duplicate"} or "owner_knowledge_id" in r:
            continue
        doc = by_id.get(r["doc"])
        _require(doc and doc.parent_child_mode, "document_mode_changed")
        chunks.add((doc.id, r["chunk"]))
        if "parent_id" in r:
            parents.add((doc.id, r["parent_id"]))
    # 已有业务写入不可被历史清理覆盖。
    existing = bf._pg_chunk_keys(db, parents | chunks)
    _require(not parents.intersection(existing), "parent_recreated")
    _require(not chunks.intersection(existing), "live_pg_chunk")


def _copy_values(client, index, ids, *, doc_values=False):
    # 旧索引可能从 _source 中排除向量。额外读取字段，并核实所有有向量的记录都可比较。
    request = dict(
        index=index, query={"ids": {"values": ids}}, size=len(ids),
        source=True, track_total_hits=True, seq_no_primary_term=True,
        allow_partial_search_results=False,
        aggregations={"vectors": {"filter": {"exists": {"field": "vector"}}}},
    )
    if doc_values:
        result = search_with_vectors(client, **request)
    else:
        result = client.search(fields=["vector"], **request)
    require_complete(result, "duplicate_check")
    hits = result["hits"]["hits"]
    _require(len(hits) == result["hits"]["total"]["value"] == len(ids), "duplicate_missing")
    values = {}
    for hit in hits:
        source = hit["_source"]
        vector = hit.get("fields", {}).get("vector", source.get("vector"))
        if isinstance(vector, list) and len(vector) == 1 and isinstance(vector[0], list):
            vector = vector[0]
        values[hit["_id"]] = (source, vector, hit["_seq_no"], hit["_primary_term"])
    _require(set(values) == set(ids), "duplicate_identity_changed")
    if sum(bool(v[1]) for v in values.values()) != result["aggregations"]["vectors"]["doc_count"]:
        # ES 8.x 在 _source 排除向量时，fields 可能漏掉实际存在的 dense_vector。
        _require(not doc_values, "vector_unavailable")
        return _copy_values(client, index, ids, doc_values=True)
    return values


def _check_duplicates(client, index, page, restored=None):
    copies = [r for r in page if r["reason"] == "duplicate"]
    if not copies:
        return
    ids = sorted({key for r in copies for key in (r["id"], r["keep_id"])})
    live = _copy_values(client, index, ids)
    backup = _copy_values(client, restored, ids) if restored else None
    for r in copies:
        victim, keep = r["id"], r["keep_id"]
        _require(victim != keep and live[victim][2:] == (r["seq"], r["term"]), "duplicate_changed")
        _require(live[victim][:2] == live[keep][:2], "duplicate_content_or_vector_conflict")
        if backup is not None:
            _require(
                live[victim][:2] == backup[victim][:2] == backup[keep][:2],
                "duplicate_backup_conflict",
            )


def _checked_deletes(client, kb_id, index, restored, page):
    _check_duplicates(client, index, page, restored)
    ids = [r["id"] for r in page]
    current = client.mget(index=index, ids=ids)["docs"]
    recovered = client.mget(index=restored, ids=ids)["docs"]
    ops = []
    for r, live, backup in zip(page, current, recovered, strict=True):
        _require(
            live.get("found")
            and backup.get("found")
            and live["_id"] == r["id"]
            and backup["_id"] == r["id"]
            and live["_index"] == index
            and backup["_index"] == restored,
            "restore_missing_record",
        )
        source = live["_source"]
        _require(
            source == backup["_source"]
            and live["_seq_no"] == r["seq"]
            and live["_primary_term"] == r["term"],
            "residual_changed",
        )
        _require(str(_owner(source, kb_id)) == r["doc"], "residual_owner_changed")
        if "owner_knowledge_id" in r:
            meta = source["metadata"]
            replaced = r["reason"] in {"replaced_file", "replaced_file_unit"}
            _require(
                (r["owner_knowledge_id"] == str(kb_id)) == replaced
                and str(bf._identity(meta.get("file_id"), "file_id")) == r["file_id"]
                and bf._source_key(source, meta) == r["chunk"]
                and not source.get("content_revision"),
                "binding_record_changed",
            )
        if r["reason"] in {"non_hierarchical", "non_hierarchical_unit"}:
            meta = source["metadata"]
            _require(
                bf._source_key(source, meta) == r["chunk"]
                and source.get("chunk_type", meta.get("chunk_type")) not in PARENT_CHILD_TYPES
                and not source.get("content_revision"),
                "protected_hierarchy",
            )
        if r["reason"] in {"orphan_child", "orphan_child_unit"}:
            meta = source["metadata"]
            is_unit = r["reason"] == "orphan_child_unit"
            _require(
                bf._source_key(source, meta) == r["chunk"]
                and not source.get("content_revision")
                and (source.get("unit_kind") in {"image", "text"}) == is_unit
                and source.get("chunk_type", meta.get("chunk_type")) == "child"
                and source.get("parent_id", meta.get("parent_id")) == r["parent_id"]
                and all(
                    record.get("chunk_type", "child") == "child"
                    and record.get("parent_id", r["parent_id"]) == r["parent_id"]
                    for record in (source, meta)
                )
                and source.get("return_chunk_id", r["parent_id"]) == r["parent_id"],
                "orphan_child_changed",
            )
        ops.append(
            {
                "delete": {
                    "_index": index,
                    "_id": r["id"],
                    "if_seq_no": r["seq"],
                    "if_primary_term": r["term"],
                }
            }
        )
    return ops


def _scope_guard(db, kb_id, index, stamp, *, lock):
    target, current, docs, job = bf._scope(db, kb_id, lock=lock)
    _require(target == index and current == stamp, "scope_changed")
    issue = audit.processing(db, kb_id, frozen_legacy=True)
    if issue:
        raise bf.StopLibrary(issue, "retryable" if issue != "projection_failed" else "blocked")
    return docs, job


def _cleanup_pages(entries):
    # 重复副本须在保留行仍存在时复核。若该块同时缺父块，其余副本最后清理。
    def order(row):
        if row["reason"] == "duplicate":
            return 0
        return 1 if row["reason"].endswith("_unit") else 2

    for phase in range(3):
        yield from batched((r for r in entries if order(r) == phase), 100)


def _qa_changes(client, kb_id, index, spool, item, restored=None):
    """检查同一问答的正文和检索单元。返回去掉失效引用后的完整 ES 数据。"""
    ids = [*item["units"], item["es_id"]]
    current = _copy_values(client, index, ids)
    backup = _copy_values(client, restored, ids) if restored else None
    changes = []
    for key in ids:
        source, vector, seq, term = current[key]
        meta = source["metadata"]
        _require(
            str(_owner(source, kb_id)) == item["document_id"]
            and bf._source_key(source, meta) == item["chunk_id"]
            and not source.get("content_revision")
            and not key.startswith(("pg1:p:", "pg1:u:"))
            and source.get("chunk_type", meta.get("chunk_type")) == "qa",
            "qa_identity_changed",
        )
        refs = {obj.get("source_chunk_id") for obj in (source, meta)} - {None, ""}
        if not refs and key != item["es_id"]:
            continue  # 单元本来没有来源，或上次中断前已处理。
        _require(refs == {item["source_chunk_id"]}, "qa_source_changed")
        version = spool.execute("SELECT seq,term FROM snapshot WHERE id=?", (key,)).fetchone()
        _require(version == (seq, term), "qa_version_changed")
        if backup is not None:
            _require(current[key][:2] == backup[key][:2], "qa_backup_changed")
        updated = {**source, "metadata": dict(meta)}
        updated.pop("source_chunk_id", None)
        updated["metadata"].pop("source_chunk_id", None)
        # 部分旧索引从 _source 排除了向量。重写原物理 ID 时必须显式带回原向量。
        if vector is not None:
            updated["vector"] = vector
        changes.append((key, updated, vector, seq, term))
    return changes


def _detach_qa(rt, kb_id, row, spool, restored, checkpoint):
    client = rt.elasticsearch.sync_client()
    index = row["index"]
    for item in row["standalone_qa"]:
        with rt.database.sync_session() as db:
            _scope_guard(db, kb_id, index, row["pg_stamp"], lock=False)
            ref = (uuid.UUID(item["document_id"]), item["source_chunk_id"])
            _require(db.get(Chunk, ref) is None, "qa_source_recreated")
        _require(bf.index_uuid(client, index) == row["index_uuid"], "index_changed")
        for key, updated, vector, seq, term in _qa_changes(
            client, kb_id, index, spool, item, restored
        ):
            row["pending_qa"] = key
            checkpoint(row)
            result = client.index(
                index=index, id=key, document=updated, if_seq_no=seq,
                if_primary_term=term, refresh="wait_for",
            )
            require_complete(result, "standalone_qa")
            actual, saved_vector, new_seq, new_term = _copy_values(client, index, [key])[key]
            _require(
                result["result"] == "updated" and result["_id"] == key
                and (new_seq, new_term) == (result["_seq_no"], result["_primary_term"])
                and saved_vector == vector
                and {k: v for k, v in actual.items() if k != "vector"}
                == {k: v for k, v in updated.items() if k != "vector"},
                "qa_rewrite_unconfirmed",
            )
            spool.execute(
                "UPDATE snapshot SET seq=?,term=? WHERE id=?", (new_seq, new_term, key)
            )
            del row["pending_qa"]
        row["converted"] += 1


def _clean(rt, kb_id, row, spool, emit, checkpoint):
    entries = row["cleanup"]
    client = rt.elasticsearch.sync_client()
    index = row["index"]
    with _restore(client, index, row, checkpoint) as restored:
        # 全清单内容和归属无误才开始删除。每批继续核对版本，防止误删新写。
        for page in batched(entries, 100):
            _checked_deletes(client, kb_id, index, restored, page)
        for item in row["standalone_qa"]:
            _qa_changes(client, kb_id, index, spool, item, restored)
        if row["standalone_qa"] or any(
            r["reason"] in {"orphan_child", "duplicate"} for r in entries
        ):
            # 快照恢复期间可能重新出现父块，删除前再对一次全量 ID 与版本。
            _recheck_snapshot(client, index, spool, row, before=True)
        # 先撤下检索单元，最后删逻辑记录。批量部分失败后仍可按逻辑记录重新识别剩余单元。
        for page in _cleanup_pages(entries):
            with rt.database.sync_session() as db:
                docs, _ = _scope_guard(db, kb_id, index, row["pg_stamp"], lock=False)
                _unchanged_owners(db, kb_id, docs, page)
            _require(bf.index_uuid(client, index) == row["index_uuid"], "index_changed")
            ops = _checked_deletes(client, kb_id, index, restored, page)
            # 回执里的 pending_delete 表示已准备发送、结果待确认。断线后按 ID 重扫。
            row["pending_delete"] = [r["id"] for r in page]
            checkpoint(row)
            _checked_bulk(client, ops, deleting=True)
            row["deleted"] += len(ops)
            del row["pending_delete"]
            emit(
                {"type": "cleanup_progress", "knowledge_id": str(kb_id), "deleted": row["deleted"]}
            )
        _detach_qa(rt, kb_id, row, spool, restored, checkpoint)


def _recheck_snapshot(client, index, spool, row, *, before=False):
    # 重开 PIT 对照所有保留记录和版本，防止把过期的源快照写回 PG。
    if not before:
        spool.execute("DELETE FROM snapshot WHERE id IN (SELECT id FROM residual)")
    expected = bf._snapshot_digest(spool)
    spool.execute("DELETE FROM snapshot")
    for h in iter_snapshot(client, index):
        spool.execute(
            "INSERT INTO snapshot VALUES (?,?,?)", (h["_id"], h["_seq_no"], h["_primary_term"])
        )
    reason = "pre_cleanup_snapshot_changed" if before else "post_cleanup_snapshot_changed"
    _require(expected == bf._snapshot_digest(spool), reason)
    if not before:
        row["verified_snapshot"] = expected


def _classify(db, spool, docs, *, legacy, verify, row):
    """已确认例外逐文档登记。不能用空值覆盖历史计数或把待确认的 QA 部分写入。"""
    writes, blockers, details = [], [], []
    held = {d for (d,) in spool.execute("SELECT doc FROM deferred")}
    for doc in docs:
        did = str(doc.id)
        if did in held:
            details.append(
                {
                    "document_id": did,
                    "state": "qa_review",
                    "reason": "conflicting_qa_fields",
                    "recorded": doc.chunk_num,
                    "counted": None,
                }
            )
            continue
        has_source = spool.execute("SELECT 1 FROM logical WHERE doc=? LIMIT 1", (did,)).fetchone()
        if not has_source and not db.scalar(
            select(Chunk.chunk_id).where(Chunk.document_id == doc.id).limit(1)
        ):
            details.append(
                {
                    "document_id": did,
                    "state": "kept_empty",
                    "recorded": doc.chunk_num,
                    "counted": 0,
                    "reason": "no_source_records" if row.get("index_uuid") else "no_source_index",
                }
            )
            continue
        active = (
            not legacy
            or db.scalar(
                select(Chunk.chunk_id)
                .where(
                    Chunk.document_id == doc.id,
                    or_(Chunk.deleted, Chunk.revision > 0, Chunk.batch_id.is_not(None)),
                )
                .limit(1)
            )
            is not None
        )
        check = audit.inspect_document(
            db,
            spool,
            doc,
            projection=active or doc.chunks_initialized,
            verify=verify,
            legacy_index=legacy,
            confirm_empty=False,
            release=True,
        )
        if not active and doc.chunks_initialized and check.details["missing"]:
            # 初始化标记不能代替对账。仅历史源、无线上修订时才允许补入缺失行。
            check = audit.inspect_document(
                db,
                spool,
                doc,
                projection=False,
                verify=verify,
                legacy_index=legacy,
                confirm_empty=False,
                release=True,
            )
        info = check.details
        if not check.valid:
            blockers.append(did)
        elif check.write and not active:
            writes.append(doc)
        if info["count_mismatch"] or not check.valid:
            details.append(
                {
                    "document_id": did,
                    "state": "count_preserved" if check.valid else "blocked",
                    "recorded": info["recorded"],
                    "counted": info["counted"],
                    "reason": (
                        "invalid_document"
                        if not check.valid
                        else "parent_and_child_counts"
                        if doc.parent_child_mode
                        else "not_ready"
                        if doc.run != 0 or doc.progress != 1
                        else "recorded_vs_counted"
                    ),
                    "issues": info["issues"],
                    **{
                        k: len(info[k])
                        for k in (
                            "missing",
                            "extra",
                            "different",
                            "bad_references",
                            "pending",
                            "protected",
                        )
                    },
                }
            )
    row["review"] = details
    row["documents"] = len(docs)
    row["outcomes"] = dict(Counter(d["state"] for d in details))
    _require(not blockers, "document_check_failed")
    return writes


def _library(rt, kb_id, row, spool, *, repository, snapshot, dry_run, emit, checkpoint):
    def record_source(item):
        # 正常缺省值、已确认清理项另有统计。其余问题须能从回执定位到具体源记录。
        if item["type"] in {"edited_qa", "standalone_qa"}:
            row.setdefault(item["type"], []).append(item)
        elif item["type"] not in {
            "default_fields", "deleted_document_residual", "non_hierarchical"
        }:
            row.setdefault("source_issues", []).append(item)
        emit(item)

    row.update(standalone_qa=[], converted=0)
    with rt.database.sync_session() as db:
        index, stamp, docs, _ = bf._scope(db, kb_id)
        row.update(index=index, pg_stamp=stamp, documents=len(docs))
        legacy = index == collection_name_for_knowledge(kb_id)
        docs, job = _scope_guard(db, kb_id, index, stamp, lock=False)
        mutation_busy = job is not None and job.status in ("pending", *KNN_BUSY)
        running = [d.id for d in docs if d.run == 1]
    for did in running:
        _require(not get_parse_task(rt.redis.sync_client(), did), "parse_lease_active")
    client = rt.elasticsearch.sync_client()
    index_id = row["index_uuid"] = bf.index_uuid(client, index)
    if index_id is None:
        _require(not client.indices.exists(index=index), "index_unresolved")
    else:
        ok = bf._read_index(rt, spool, kb_id, record_source, index, False, release=True)
        _require(ok, "invalid_snapshot")
    row["snapshot"] = bf._snapshot_digest(spool)
    row["source"] = spool.execute("SELECT count(*) FROM logical").fetchone()[0]
    row["cleanup"] = _residuals(spool)
    row["cleanup_planned"] = len(row["cleanup"])
    for page in batched(row["cleanup"], 100):
        _check_duplicates(client, index, page)
    with rt.database.sync_session() as db:
        docs, _ = _scope_guard(db, kb_id, index, stamp, lock=False)
        _unchanged_owners(db, kb_id, docs, row["cleanup"])
        writes = _classify(db, spool, docs, legacy=legacy, verify=False, row=row)
        row["planned"] = len(writes)
        if writes:
            row["write_documents"] = [str(d.id) for d in writes]
    for item in row["standalone_qa"]:
        _qa_changes(client, kb_id, index, spool, item)
    changing = bool(writes or row["cleanup"] or row["standalone_qa"])
    if mutation_busy and changing:
        raise bf.StopLibrary("index_build_busy", "retryable")
    if changing and (not dry_run or repository or snapshot):
        _require(repository and snapshot, "backup_required")
        try:
            backup_id = _snapshot(client, repository, snapshot, index)
        except ValueError as exc:
            raise bf.StopLibrary("snapshot_not_covered") from exc
        row["backup"] = {
            "repository": repository,
            "snapshot": snapshot,
            "uuid": backup_id,
        }
    if dry_run:
        return "planned" if changing else "verified"
    if row["cleanup"] or row["standalone_qa"]:
        _clean(rt, kb_id, row, spool, emit, checkpoint)
    if changing:
        _recheck_snapshot(client, index, spool, row)
    _require(index_id == bf.index_uuid(client, index), "index_changed")
    if writes:
        for did in running:
            _require(not get_parse_task(rt.redis.sync_client(), did), "parse_lease_active")
        checkpoint(row)
        with rt.database.sync_session() as db, db.begin():
            db.execute(text("SET LOCAL lock_timeout = '3s'"))
            docs, _ = _scope_guard(db, kb_id, index, stamp, lock=True)
            writes = _classify(db, spool, docs, legacy=legacy, verify=False, row=row)
            _require([str(d.id) for d in writes] == row["write_documents"], "write_scope_changed")
            before = {d.id: (d.chunk_num, d.run, d.progress, d.status) for d in docs}
            inserted = sum(audit.write_document(db, spool, doc) for doc in writes)
            db.expire_all()
            docs = audit.documents(db, kb_id, lock=True)
            _require(
                before == {d.id: (d.chunk_num, d.run, d.progress, d.status) for d in docs},
                "document_state_changed",
            )
            remaining = _classify(db, spool, docs, legacy=legacy, verify=True, row=row)
            _require(not remaining, "post_write_difference")
        row["inserted"] = inserted
    return "verified"


def run_migration(rt, kb_id, emit, *, report_path, repository=None, snapshot=None, dry_run=False):
    """按已冻结的发布范围执行。清理仅在已验证的备份覆盖下进行。"""
    receipt = {
        "format": 1,
        "action": "migrate",
        "dry_run": dry_run,
        "environment": bf._environment(rt),
        "libraries": [],
        "orphan_indexes": [],
    }

    def event(item):
        if item.get("type") == "orphan_index":
            receipt["orphan_indexes"].append(item["index"])
        emit(item)

    # 多库回执可能包含数十万条清理记录。中间批次只追加进度，不反复重写全部清单。
    journal = report_path.with_name(report_path.name + ".journal")
    started = set()

    def checkpoint(current):
        key = current["knowledge_id"]
        if "status" in current:
            phase, item = "result", current
        elif key not in started:
            phase, item = "begin", current
            started.add(key)
        else:
            phase = "progress"
            item = {
                name: current[name]
                for name in ("knowledge_id", "restore_removed", "deleted", "pending_delete",
                             "verified_snapshot", "pending_qa", "converted")
                if name in current
            }
        with journal.open("a", encoding="utf-8") as f:
            entry = {"phase": phase, "record": item}
            json.dump({**entry, "sha256": audit.fingerprint(entry)}, f, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())

    def save():
        libraries = receipt["libraries"]
        receipt["summary"] = dict(Counter(v["status"] for v in libraries))
        receipt["total"] = {
            k: sum(v.get(k, 0) for v in libraries)
            for k in ("documents", "planned", "inserted", "cleanup_planned", "deleted", "converted")
        }
        receipt["decisions"] = dict(
            Counter(doc["state"] for lib in libraries for doc in lib.get("review", []))
        )
        receipt["complete"] = len(libraries) == receipt["library_count"]
        receipt["needs_review"] = not receipt["complete"] or any(
            v["status"] in bf.BAD_STATES or v.get("outcomes", {}).get("qa_review")
            for v in libraries
        )
        with tempfile.NamedTemporaryFile(
            mode="w", dir=report_path.parent, encoding="utf-8", delete=False
        ) as f:
            json.dump({**receipt, "sha256": audit.fingerprint(receipt)}, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        Path(f.name).replace(report_path)

    targets = bf._targets(rt, kb_id, None, event)
    receipt["library_count"] = len(targets)
    # 并发误用同一路径时，只允许取得该文件的一次执行写入回执。
    report_path.touch(mode=0o600, exist_ok=False)
    journal.touch(mode=0o600, exist_ok=False)
    receipt["journal"] = journal.name
    save()
    for key in targets:
        row = {"knowledge_id": str(key), "inserted": 0, "deleted": 0}
        try:
            with tempfile.TemporaryDirectory(prefix="chunk-migrate-") as tmp:
                with sqlite3.connect(Path(tmp) / "source.db") as spool:
                    bf._prepare_spool(spool)
                    row["status"] = _library(
                        rt,
                        key,
                        row,
                        spool,
                        repository=repository,
                        snapshot=snapshot,
                        dry_run=dry_run,
                        emit=event,
                        checkpoint=checkpoint,
                    )
            if row["status"] == "verified" and row.get("review"):
                row["status"] = "review" if row["outcomes"].get("qa_review") else "preserved"
        except bf.StopLibrary as exc:
            row.update(status=exc.status, reason=str(exc))
        except Exception as exc:
            logger.error("迁移执行异常 knowledge_id=%s type=%s", key, type(exc).__name__)
            row.update(status="failed", reason=type(exc).__name__)
        receipt["libraries"].append(row)
        checkpoint(row)
        event({"type": "library_result", **row})
    del receipt["journal"]
    save()
    journal.unlink()
    event(
        {
            "type": "migration_result",
            "libraries": len(targets),
            "summary": receipt["summary"],
            "orphan_indexes": len(receipt["orphan_indexes"]),
            "decisions": receipt["decisions"],
            "total": receipt["total"],
            "needs_review": receipt["needs_review"],
        }
    )
    return int(any(row["status"] in bf.BAD_STATES for row in receipt["libraries"]))
