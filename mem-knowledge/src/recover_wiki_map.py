"""定向恢复没有 PG 租期的旧 Map。默认预览，不接受全库操作。"""

import argparse
import hashlib
import json
import sys
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from uuid import UUID

from elasticsearch import ApiError, TransportError
from pydantic import ValidationError
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from .application.bootstrap import get_settings
from .application.runtime import ProcessRuntime
from .errors import KnowledgeError
from .integrations.model.usage_context import bind_usage_context
from .rag.retrieval.async_elasticsearch import ElasticsearchResponseError
from .rag.wiki.config import WikiError, fingerprint
from .rag.wiki.input import segment_sources
from .repositories.wiki.claims import batch_prefix
from .repositories.wiki.repair import (
    RepairManifest,
    chunk_signature,
    claim_legacy,
    inspect_manifest,
    verify_pages,
)
from .services.wiki import batch, execution, lease
from .services.wiki.runtime import transaction


def _select(manifest, document_id, batch_id):
    if document_id and batch_id:
        raise ValueError("只能指定一篇文档或一个旧批次")
    items = [
        item
        for item in manifest.documents
        if (not document_id or item.document_id == document_id)
        and (not batch_id or item.batch_id == batch_id)
    ]
    if not items:
        raise ValueError("目标不在清单中")
    return sorted(items, key=lambda item: item.document_id)


def _available(runtime, manifest, items, entries):
    """预览只读 Redis。执行时还需真正取得租约并在 PG 锁内复查。"""
    ready = []
    for item, entry in zip(items, entries, strict=True):
        if entry["result"] != "eligible":
            continue
        try:
            key = lease.map_lease_key(manifest.kb_id, item.document_id, item.requested_version)
            if runtime.redis.sync_client().exists(key):
                entry["result"] = "owner_active"
            else:
                ready.append(item)
        except RedisError:
            entry["result"] = "owner_unknown"
    return ready


def _limit(settings, available, entries):
    sizes = {e["document_id"]: e.get("chunks") or 0 for e in entries}
    return batch_prefix(
        ((item, sizes[str(item.document_id)]) for item in available),
        settings.kb_wiki_batch_size,
        settings.kb_wiki_batch_max_chunks,
    )


def _source_proof(runtime, kb_id, document_id, context):
    # 不在 PG 事务中访问 ES，不刷新索引，也不将分块或提示词写进命令输出。
    try:
        sources = runtime.run_async(
            lambda: execution.read_sources(
                runtime,
                str(kb_id),
                str(document_id),
                expect_index=True,
                refresh=False,
            )
        )
        if not sources:
            return {"result": "source_unavailable"}
        if fingerprint({"title": context["title"], "sources": sources}) != context["input_hash"]:
            return {"result": "source_changed"}
        _, catalog, _ = segment_sources(sources, runtime.settings, context)
    except (WikiError, OSError, ApiError, TransportError, ElasticsearchResponseError) as exc:
        code = exc.code if isinstance(exc, WikiError) else type(exc).__name__
        return {"result": "source_unavailable", "error_code": code}
    signatures = {key: chunk_signature(chunk) for key, chunk in catalog.items()}
    return {
        "version": context["version"],
        "input_hash": context["input_hash"],
        "catalog": signatures,
        "occurrences": Counter(signatures.values()),
    }


def _apply(runtime, manifest, items):
    kb_id = str(manifest.kb_id)
    settings = runtime.settings
    client = runtime.redis.sync_client()
    with lease.map_batch_lease(client, kb_id, settings.kb_wiki_batch_max_workers_per_kb) as slot:
        if slot is None:
            raise WikiError("WIKI_REPAIR_NO_SLOT")
        with ExitStack() as leases:
            guards = [
                leases.enter_context(
                    lease.map_lease(client, kb_id, item.document_id, item.requested_version)
                )
                for item in items
            ]
            for guard in guards:
                guard()
            slot()
            docs = transaction(runtime, claim_legacy, manifest, items, settings)
        # 旧身份已经失效。正常执行入口重新获取文档租约，退出时只由巡检接续未提交的工作。
        with bind_usage_context("kb", kb_id):
            result = batch.process_claimed(runtime, kb_id, docs, slot)
    return {"batch_id": docs[0]["batch_id"], "map": result}


def run(runtime, manifest, *, document_id=None, batch_id=None, apply=None, verify=False):
    settings = runtime.settings
    if settings.db_name != manifest.database:
        raise WikiError("WIKI_REPAIR_DATABASE_MISMATCH", retryable=False)
    if apply is not None and (verify or not (document_id or batch_id)):
        raise ValueError("执行须指定一篇文档或一个旧批次以及预览返回的摘要")
    items = _select(manifest, document_id, batch_id)
    entries, contexts = transaction(
        runtime, inspect_manifest, manifest, items, settings, verify=verify
    )
    result = {
        "operation_id": str(manifest.operation_id),
        "mode": "verify" if verify else "preview",
        "documents": entries,
    }
    if verify:
        proofs = {
            key: _source_proof(runtime, manifest.kb_id, key, context)
            for key, context in contexts.items()
        }
        for item, entry in zip(items, entries, strict=True):
            if entry["result"] == "check_output":
                entry.update(
                    transaction(
                        runtime, verify_pages, manifest, item, contexts[item.document_id], proofs
                    )
                )
        result["counts"] = dict(Counter(e["result"] for e in entries))
        return result
    if not settings.wiki_recovery_enabled(manifest.kb_id):
        raise WikiError("WIKI_REPAIR_RECOVERY_DISABLED", retryable=False)
    available = _available(runtime, manifest, items, entries)
    result["counts"] = dict(Counter(e["result"] for e in entries))
    if not (document_id or batch_id):
        return result
    selected = _limit(settings, available, entries)
    ids = [str(i.document_id) for i in selected]
    result["selected"] = ids
    if not selected:
        if apply is not None:
            result["mode"] = "no_change"
        return result
    # 摘要绑定整个清单和本次实际选择，重复执行不能自动领取同批下一组。
    payload = [manifest.model_dump(mode="json"), str(document_id), str(batch_id), ids]
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    if apply is None:
        result["apply_digest"] = digest
        return result
    if apply != digest:
        raise WikiError("WIKI_REPAIR_PREVIEW_CHANGED", retryable=False)
    result.update(mode="applied", **_apply(runtime, manifest, selected))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--manifest", required=True, type=Path, help="经核实的 JSON 清单")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--document-id", type=UUID, help="只处理此文档")
    scope.add_argument("--batch-id", type=UUID, help="仅从该旧批次选择，不超过一批")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", metavar="SHA256", help="执行本次预览选中的文档")
    mode.add_argument("--verify", action="store_true", help="只读核验进度、发布来源和引用")
    args = vars(parser.parse_args(argv))
    try:
        manifest = RepairManifest.model_validate_json(args.pop("manifest").read_bytes())
        runtime = ProcessRuntime(get_settings())
        try:
            result = run(runtime, manifest, **args)
        finally:
            runtime.close_sync()
    except (
        ValidationError,
        ValueError,
        OSError,
        WikiError,
        KnowledgeError,
        RedisError,
        SQLAlchemyError,
    ) as exc:
        # 失败后重新预览，不凭退出码重试。不要把配置或原始清单输出到控制台。
        code = exc.code if isinstance(exc, (WikiError, KnowledgeError)) else type(exc).__name__
        print(json.dumps({"error": code}), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    if args["verify"]:
        return int(result["counts"].get("verified", 0) != len(result["documents"]))
    outcome = result.get("map", {})
    incomplete = any(outcome.get(key) for key in ("failed", "retry_wait", "skipped"))
    return int(incomplete or bool(result["counts"].get("owner_unknown")))


if __name__ == "__main__":
    raise SystemExit(main())
