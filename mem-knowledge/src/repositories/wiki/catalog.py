"""仅在持有知识库锁的登记事务内使用的页面身份索引。"""

import logging
from collections import defaultdict
from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from ...models.owned import WikiFolder, WikiPage
from ...rag.wiki.config import WikiDeferred, fingerprint, normalize_name
from ...rag.wiki.identity import normalize_topic_name, same_name_target, topic_identity, topic_names
from .common import as_uuid

logger = logging.getLogger(__name__)


def page_identity(row) -> dict:
    return {
        "page_id": str(row.id), "name": row.title, "kind": row.page_type,
        "canonical_key": row.canonical_key, "scope": row.topic_scope,
        "aliases": row.aliases, "semantic_type": row.semantic_type,
        "folder_id": str(row.folder_id) if row.folder_id else None,
    }


def directory_revision(identities: list[dict], folders: Iterable[WikiFolder]) -> str:
    """与规划快照共用同一版本算法，忽略正文、发布状态和摘要页。"""
    return fingerprint({
        "pages": identities,
        "folders": [[str(f.id), str(f.parent_id), f.name] for f in folders],
    })


class PageCatalog:
    def __init__(self, session: Session, kb_id: UUID):
        self.kb_id = kb_id
        self.by_id: dict[UUID, WikiPage] = {}
        self.by_key: dict[str, WikiPage] = {}
        self.by_title: dict[tuple[str, str], list[WikiPage]] = defaultdict(list)
        self.by_alias: dict[tuple[str, str, str], list[WikiPage]] = defaultdict(list)
        for page in session.scalars(
            select(WikiPage).where(WikiPage.kb_id == kb_id, WikiPage.page_type != "summary")
            .options(load_only(
                WikiPage.id, WikiPage.page_type, WikiPage.title,
                WikiPage.canonical_key, WikiPage.topic_scope, WikiPage.aliases,
                WikiPage.semantic_type, WikiPage.folder_id,
            )).order_by(WikiPage.id)
        ):
            self.add(page)
        self.folders = {
            (f.parent_id, f.normalized_name): f
            for f in session.scalars(select(WikiFolder).where(WikiFolder.kb_id == kb_id))
        }

    def add(self, page: WikiPage) -> None:
        self.by_id[page.id] = page
        self.by_key[page.canonical_key] = page
        identity = topic_identity(page.page_type, page.title)
        self.by_title[identity].append(page)
        scope = normalize_name(page.topic_scope)
        # 存量 normalized_name 按旧规则写入，索引统一从原始标题和别名重建。
        for alias in {identity[1], *(normalize_topic_name(v) for v in page.aliases)}:
            self.by_alias[page.page_type, scope, alias].append(page)

    def revision(self) -> str:
        # 新建页面和补齐目录也要计入下一段的预期版本，顺序与 PG 的 UUID 排序相同。
        return directory_revision(
            [page_identity(self.by_id[key]) for key in sorted(self.by_id)],
            sorted(self.folders.values(), key=lambda f: f.id),
        )

    def match(self, candidate: dict, document_id: UUID) -> WikiPage | None:
        kind = candidate["kind"]
        if candidate.get("existing_page_id"):
            page = self.by_id.get(as_uuid(candidate["existing_page_id"]))
            if page is None or (not candidate.get("correct_type") and page.page_type != kind):
                raise WikiDeferred("WIKI_IDENTITY_CHANGED")
            return page
        if candidate.get("disambiguated"):
            return None
        semantic = candidate.get("semantic_type")

        def compatible(page: WikiPage) -> bool:
            return not semantic or page.semantic_type in (None, semantic)

        identity = topic_identity(kind, candidate["name"])
        # 保留同名历史页的旧键消歧及歧义报错，不能用字典覆盖同名页。
        target = same_name_target(
            candidate, [page_identity(p) for p in self.by_title.get(identity, ()) if compatible(p)],
            kb_id=str(self.kb_id), document_id=str(document_id),
        )
        if target:
            logger.info(
                "Wiki 主题复用 knowledge_id=%s document_id=%s page_id=%s identity=%s",
                self.kb_id, document_id, target["page_id"], identity,
            )
            return self.by_id[as_uuid(target["page_id"])]
        scope = normalize_name(candidate["scope"])
        names = topic_names(candidate)
        matches = {
            p.id: p for name in names
            for p in self.by_alias.get((kind, scope, name), ()) if compatible(p)
        }
        return next(iter(matches.values())) if len(matches) == 1 else None
