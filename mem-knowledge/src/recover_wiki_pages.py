"""按库盘点历史无租期页面。只有明确指定一个页面并确认旧写入者退出才能接管。"""

import argparse
import json
import sys
from uuid import UUID

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from .application.bootstrap import get_settings
from .application.runtime import ProcessRuntime
from .errors import KnowledgeError
from .rag.wiki.config import WikiError
from .repositories.wiki import legacy_pages
from .services.wiki.delivery import send_page
from .services.wiki.lease import page_lease, page_lease_key
from .services.wiki.runtime import transaction


def run(
    runtime,
    *,
    database,
    tenant_id,
    workspace_id,
    kb_id,
    page_id=None,
    after=None,
    apply=None,
    writers_drained=False,
    restart_exhausted=False,
):
    settings = runtime.settings
    if not database or settings.db_name != database:
        raise WikiError("WIKI_REPAIR_DATABASE_MISMATCH", retryable=False)
    scope = {"tenant_id": tenant_id, "workspace_id": workspace_id, "kb_id": kb_id}
    if apply is None:
        rows = transaction(runtime, legacy_pages.preview, scope, settings, page_id, after)
        for row in rows:
            if row["result"] != "candidate":
                continue
            try:
                if runtime.redis.sync_client().exists(page_lease_key(kb_id, row["page_id"])):
                    row["result"] = "owner_active"
            except RedisError:
                row["result"] = "owner_unknown"
            if row["result"] != "candidate":
                row.pop("apply_digest", None)
        return {"mode": "preview", "pages": rows}
    if not page_id or not writers_drained or after is not None:
        raise WikiError("WIKI_REPAIR_CONFIRM_DRAIN", retryable=False)
    if not settings.wiki_recovery_enabled(kb_id):
        raise WikiError("WIKI_REPAIR_RECOVERY_DISABLED", retryable=False)
    with page_lease(runtime.redis.sync_client(), kb_id, page_id) as ensure:
        ensure()
        message = transaction(
            runtime,
            legacy_pages.takeover,
            scope,
            settings,
            page_id,
            apply,
            restart_exhausted,
        )
    # 先提交新身份，释放页面租约后再发送。中途退出时由已开启的巡检补发。
    send_page(runtime, message)
    return {"mode": "dispatched", **message}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--database", required=True)
    for key in ("tenant", "workspace", "kb"):
        parser.add_argument(f"--{key}-id", type=UUID, required=True)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--page-id", type=UUID, help="仅对这一页操作")
    target.add_argument("--after", type=UUID, help="每页最多 100 条，传入上一页末尾页面 ID")
    parser.add_argument("--apply", metavar="SHA256", help="使用本页预览摘要执行接管")
    parser.add_argument("--writers-drained", action="store_true", help="确认旧写入者已全部退出")
    parser.add_argument(
        "--restart-exhausted", action="store_true", help="允许已耗尽的旧任务另起一轮"
    )
    args = parser.parse_args(argv)
    try:
        runtime = ProcessRuntime(get_settings())
        try:
            result = run(runtime, **vars(args))
        finally:
            runtime.close_sync()
    except (ValueError, OSError, WikiError, KnowledgeError, RedisError, SQLAlchemyError) as exc:
        code = exc.code if isinstance(exc, (WikiError, KnowledgeError)) else type(exc).__name__
        print(json.dumps({"error": code}), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return int(any(r["result"] == "owner_unknown" for r in result.get("pages", [])))


if __name__ == "__main__":
    raise SystemExit(main())
