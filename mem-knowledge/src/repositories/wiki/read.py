"""Consistent, scoped Wiki projections without exposing execution records."""

from __future__ import annotations

from collections import Counter, defaultdict

from sqlalchemy import String, Text, and_, cast, exists, func, literal, or_, select, union
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ...models.owned import (
    Document,
    Knowledge,
    WikiDocumentState,
    WikiFolder,
    WikiPage,
    WikiPageLink,
    WikiPageSource,
)
from ...models.references import Workspace
from ...rag.wiki.config import UNAVAILABLE_PAGE_CONTENT, WikiError
from ...rag.wiki.pipeline import readable_markdown, reduce_input
from ...utils.datetime_utils import to_timestamp_ms
from .common import as_uuid

EMPTY_PAGE_SUMMARY = "（空页面）"
EMPTY_PAGE_NOTICE = "该页面的来源文档已移除。"

PAGE_COLUMNS = (
    WikiPage.id,
    WikiPage.title,
    WikiPage.summary,
    WikiPage.page_type,
    WikiPage.folder_id,
    WikiPage.version,
    WikiPage.updated_at,
    # 列表和目录只投影通过来源校验的已发布版本。
    literal("ready").label("status"),
)


def published_source(source, published_sources=WikiPage.published_sources):
    """只关联正文实际使用的素材，未参与生成的旧任务不影响发布结果。"""
    return published_sources.contains(func.jsonb_build_array(func.jsonb_build_object(
        "document_id", cast(source.document_id, String),
        "version", source.document_wiki_version,
        "content_hash", source.content_hash,
    )))


def _page_conditions(scope, page_types=()):
    conditions = [getattr(WikiPage, key) == as_uuid(value) for key, value in scope.items()]
    # 新增来源正在处理或更新失败时，旧版正文仍在原行。仅允许下方全部
    # 已发布来源校验通过的版本参与读取，不能把未发布的新来源算入关联。
    conditions.append(or_(
        WikiPage.status == "ready",
        and_(
            WikiPage.status.in_(("updating", "failed")),
            WikiPage.version > 0,
            WikiPage.content != UNAVAILABLE_PAGE_CONTENT,
            func.length(func.trim(WikiPage.content)) > 0,
        ),
    ))
    if page_types:
        conditions.append(WikiPage.page_type.in_(page_types))
    return conditions


def _source_checks():
    """只统计发布快照中匹配的素材。未发布的新素材不影响旧页的可读性。"""
    source = WikiPageSource
    invalid = or_(
        Document.status != 1,
        Document.chunks_delete_requested_at.is_not(None),
        Document.kb_id != WikiPage.kb_id,
        WikiDocumentState.kb_id != WikiPage.kb_id,
        WikiDocumentState.workspace_id != WikiPage.workspace_id,
        WikiDocumentState.tenant_id != WikiPage.tenant_id,
        WikiDocumentState.operation == "retract",
        WikiDocumentState.source_ready.is_(False),
        WikiDocumentState.requested_version != source.document_wiki_version,
        WikiDocumentState.mapped_version != source.document_wiki_version,
    )
    return and_(
        func.count() == func.jsonb_array_length(WikiPage.published_sources),
        func.bool_or(invalid).is_not(True),
    )


def _join_source_state(statement):
    return (
        statement.join(Document, Document.id == WikiPageSource.document_id)
        .join(WikiDocumentState, WikiDocumentState.document_id == WikiPageSource.document_id)
    )


def _visible_pages(scope, page_types=()):
    # 一个页面至少有一条已发布素材，且所有发布来源均存在、版本一致、文档有效。
    # 先聚合窄列，避免逐页三次相关子查询及在全库排序时搬运正文。
    return (
        _join_source_state(
            select(WikiPage.id, WikiPage.folder_id, WikiPage.page_type)
            .select_from(WikiPage)
            .join(WikiPageSource, _published_document_source(WikiPageSource))
        )
        .where(*_page_conditions(scope, page_types))
        .group_by(WikiPage.id)
        .having(_source_checks())
    )


def scoped_pages(scope, page_types=()):
    """详情和少量已知页面只核对本页，复用批量查询的发布校验。"""
    sources = (
        _join_source_state(select(1).select_from(WikiPageSource))
        .where(_published_document_source(WikiPageSource))
        .correlate(WikiPage)
        .having(func.count() > 0, _source_checks())
    )
    return and_(*_page_conditions(scope, page_types), sources.exists())


def _published_document_source(source):
    return and_(
        source.page_id == WikiPage.id,
        source.kb_id == WikiPage.kb_id,
        source.workspace_id == WikiPage.workspace_id,
        source.tenant_id == WikiPage.tenant_id,
        published_source(source),
    )


def _readable_knowledge(scope):
    return (
        select(Knowledge)
        .join(Workspace, Workspace.id == Knowledge.workspace_id)
        .where(
            Knowledge.id == as_uuid(scope["kb_id"]),
            Knowledge.type.is_distinct_from("QA"),
            Knowledge.workspace_id == as_uuid(scope["workspace_id"]),
            Workspace.tenant_id == as_uuid(scope["tenant_id"]),
            Knowledge.status != 2,
        )
    )


async def count_pages_by_document(db: AsyncSession, scope, document_ids):
    if not document_ids:
        return {}
    source = aliased(WikiPageSource)
    # 只处理当前文档页涉及的 Wiki 页面，但可见性必须校验该页的全部来源。
    candidates = select(source.page_id).where(
        source.kb_id == as_uuid(scope["kb_id"]), source.document_id.in_(document_ids)
    )
    visible = _visible_pages(scope).where(WikiPage.id.in_(candidates)).subquery()
    rows = await db.execute(
        select(source.document_id, func.count())
        .select_from(WikiPage)
        .join(visible, visible.c.id == WikiPage.id)
        .join(source, _published_document_source(source))
        .where(source.document_id.in_(document_ids), _readable_knowledge(scope).exists())
        .group_by(source.document_id)
    )
    return dict(rows.tuples().all())


def begin_read(session, scope, *, repeatable_read=True):
    # Both graph endpoints and page/source reads use one consistent short snapshot.
    if repeatable_read:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    knowledge = session.scalar(_readable_knowledge(scope))
    if knowledge is None:
        raise WikiError("WIKI_NOT_FOUND", retryable=False)
    return knowledge


def _folders(session, scope):
    return {
        folder.id: folder
        for folder in session.scalars(
            select(WikiFolder).where(
                *(getattr(WikiFolder, key) == as_uuid(value) for key, value in scope.items())
            )
        )
    }


def folder_path(folder_id, folders):
    result, seen = [], set()
    while folder_id in folders and folder_id not in seen:
        seen.add(folder_id)
        folder = folders[folder_id]
        result.append({"id": str(folder.id), "name": folder.name})
        folder_id = folder.parent_id
    return result[::-1]


def page_data(row, folders):
    return {
        "id": str(row.id),
        "page_id": str(row.id),
        "title": row.title,
        "summary": EMPTY_PAGE_SUMMARY if row.status == "unavailable" else row.summary,
        "type": row.page_type,
        "version": row.version,
        "folder_id": str(row.folder_id) if row.folder_id else None,
        "folder_path": folder_path(row.folder_id, folders),
        "updated_at_ms": to_timestamp_ms(row.updated_at),
        "status": row.status,
    }


def _order_pages_by_folder_path(statement, scope, folder_id):
    folder_scope = [getattr(WikiFolder, key) == as_uuid(value) for key, value in scope.items()]
    folder_key = cast(WikiFolder.id, Text)
    folder_paths = (
        select(WikiFolder.id, folder_key.label("path"))
        .where(*folder_scope, WikiFolder.parent_id.is_(None))
        .cte("wiki_folder_paths", recursive=True)
    )
    folder_paths = folder_paths.union_all(
        select(WikiFolder.id, folder_paths.c.path.concat("/").concat(folder_key))
        .join(folder_paths, WikiFolder.parent_id == folder_paths.c.id)
        .where(*folder_scope)
    )
    # C 排序中 '/' 小于 '~'，子目录排在本层直属文章前，根目录文章最后。
    page_path = func.coalesce(folder_paths.c.path, "").concat("~")
    return statement.outerjoin(folder_paths, folder_id == folder_paths.c.id).order_by(
        page_path.collate("C")
    )


def _id_array(window):
    # ARRAY(SELECT ... ORDER BY ... LIMIT ...) 保留分页顺序，只传回有界的 ID。
    return func.array(window.scalar_subquery())


def _load_page_rows(session, ids):
    if not ids:
        return []
    rows = session.execute(select(*PAGE_COLUMNS).where(WikiPage.id.in_(ids)))
    by_id = {row.id: row for row in rows}
    return [by_id[key] for key in ids]


def list_pages(
    session, scope, *, document_id=None, page_types=(), keyword=None, sort_by="id", page=1,
    pagesize=50, legacy=False,
):
    begin_read(session, scope)
    candidates = _visible_pages(scope, page_types)
    if document_id is not None:
        source = aliased(WikiPageSource)
        candidates = candidates.where(exists(
            select(source.id).where(
                source.document_id == document_id, _published_document_source(source)
            )
        ))
    keyword = (keyword or "").strip()
    if keyword:
        candidates = candidates.where(or_(
            WikiPage.title.icontains(keyword, autoescape=True),
            WikiPage.summary.icontains(keyword, autoescape=True),
            WikiPage.content.icontains(keyword, autoescape=True),
        ))

    # 页码越界时也要返回准确 total。总数和当前页共享一次可见性计算。
    visible = candidates.cte("visible").prefix_with("MATERIALIZED")
    window = select(visible.c.id)
    if sort_by == "folder_path":
        window = _order_pages_by_folder_path(window, scope, visible.c.folder_id)
    window = window.order_by(visible.c.id).offset((page - 1) * pagesize).limit(pagesize)
    total_count = select(func.count()).select_from(visible).scalar_subquery()
    total, page_ids = session.execute(select(total_count, _id_array(window))).one()
    rows = _load_page_rows(session, page_ids or [])
    folders = _folders(session, scope)
    pagination = {
        "page": page,
        "pagesize": pagesize,
        "total": total,
        "hasnext": page * pagesize < total,
    }
    items = [page_data(row, folders) for row in rows]
    if legacy:
        return {"items": items, **pagination, "limit": pagesize}
    return {"items": items, "page": pagination}


def detail(session, scope, page_id):
    begin_read(session, scope)
    conditions = [getattr(WikiPage, key) == as_uuid(value) for key, value in scope.items()]
    page = session.scalar(select(WikiPage).where(*conditions, WikiPage.id == as_uuid(page_id)))
    if page is None:
        raise WikiError("WIKI_NOT_FOUND", retryable=False)
    visible = session.scalar(select(WikiPage.id).where(WikiPage.id == page.id, scoped_pages(scope)))
    result = page_data(page, _folders(session, scope))
    status = "updating" if page.status == "ready" else page.status
    result.update(
        {
            "status": "ready" if visible else status,
            "content": None,
            "summary": "",
            "sources": [],
            "outlinks": [],
            "reason": None if visible else page.error_code,
        }
    )
    published = literal(page.published_sources, type_=JSONB)
    if not visible:
        if page.status == "unavailable":
            result.update(
                content=f"# {page.title}\n\n*{EMPTY_PAGE_NOTICE}*",
                summary=EMPTY_PAGE_SUMMARY,
                reason="WIKI_SOURCE_UNAVAILABLE",
            )
            return result
        blocked = session.execute(
            select(WikiDocumentState.status, WikiDocumentState.error_code)
            .join(WikiPageSource, WikiPageSource.document_id == WikiDocumentState.document_id)
            .where(
                WikiPageSource.page_id == page.id,
                WikiPageSource.kb_id == as_uuid(scope["kb_id"]),
                published_source(WikiPageSource, published),
                WikiDocumentState.status.in_(["failed", "cancelled"]),
                or_(
                    WikiDocumentState.source_ready.is_(False),
                    WikiDocumentState.mapped_version != WikiDocumentState.requested_version,
                    WikiPageSource.document_wiki_version != WikiDocumentState.requested_version,
                ),
            )
            .limit(1)
        ).first()
        if blocked:
            result["status"] = "failed"
            result["reason"] = blocked.error_code or "WIKI_SOURCE_FAILED"
        elif result["reason"] is None:
            result["reason"] = (
                "WIKI_UPDATING" if page.status != "unavailable" else "WIKI_SOURCE_UNAVAILABLE"
            )
        return result
    sources = []
    for source, document in session.execute(
        select(WikiPageSource, Document)
        .join(Document, Document.id == WikiPageSource.document_id)
        .where(
            WikiPageSource.page_id == page.id,
            *(getattr(WikiPageSource, key) == as_uuid(value) for key, value in scope.items()),
            published_source(WikiPageSource, published),
        )
        .order_by(WikiPageSource.document_id)
    ):
        sources.append(
            {
                "document_id": str(document.id),
                "title": document.file_name,
                "version": source.document_wiki_version,
                "facts": source.facts,
                "chunk_refs": source.chunk_refs,
                "source_context": source.source_context,
            }
        )
    catalog, _, _ = reduce_input({"sources": sources})
    valid_ids = select(WikiPage.id).where(scoped_pages(scope))
    outlinks = session.execute(
        select(WikiPage.id, WikiPage.title)
        .join(WikiPageLink, WikiPageLink.target_page_id == WikiPage.id)
        .where(WikiPageLink.source_page_id == page.id, WikiPage.id.in_(valid_ids))
    ).all()
    result.update(
        {
            "content": readable_markdown(page.content, [item["ref"] for item in catalog]),
            "summary": page.summary,
            "sources": catalog,
            "outlinks": [{"page_id": str(row.id), "title": row.title} for row in outlinks],
        }
    )
    return result


def _tree_page_node(row, folder_id):
    return {
        "id": str(row.id),
        "node_kind": "page",
        "parent_id": folder_id,
        "title": row.title,
        "summary": row.summary,
        "page_type": row.page_type,
        "version": row.version,
        "status": row.status,
    }


def _next_tree_cursor(items, has_next):
    if not items or not has_next:
        return None
    last = items[-1]
    return ("0:" if last["node_kind"] == "folder" else "1:") + last["id"]


def _tree_cursor_page(session, items, page_query, folder_id, cursor, pagesize):
    """仅保留旧调用的游标语义，不作为新接口的主要分页方式。"""
    items = [item for item in items if "0:" + item["id"] > cursor]
    if cursor.startswith("1:"):
        page_query = page_query.where(WikiPage.id > as_uuid(cursor[2:]))
    items.extend(
        _tree_page_node(row, folder_id)
        for row in session.execute(page_query.order_by(WikiPage.id).limit(pagesize + 1))
    )
    has_next = len(items) > pagesize
    items = items[:pagesize]
    return {
        "parent_id": folder_id,
        "items": items,
        "next_cursor": _next_tree_cursor(items, has_next),
    }


def _count_ancestors(folders, counts, folder, count):
    """直属数量逐层累计，脏数据中的循环父子关系只访问一次。"""
    seen = set()
    while folder in folders and folder not in seen:
        counts[folder] += count
        seen.add(folder)
        folder = folders[folder].parent_id


def tree(
    session, scope, *, folder_id=None, page_types=(), page=1, pagesize=50, cursor=None, legacy=False
):
    begin_read(session, scope)
    parent_id = as_uuid(folder_id) if folder_id else None
    folders = _folders(session, scope)
    if parent_id and parent_id not in folders:
        raise WikiError("WIKI_NOT_FOUND", retryable=False)
    counts = Counter()
    visible = _visible_pages(scope, page_types).subquery()
    direct = session.execute(
        select(visible.c.folder_id, func.count()).group_by(visible.c.folder_id)
    ).all()
    page_count = dict(direct).get(parent_id, 0)
    for folder, count in direct:
        _count_ancestors(folders, counts, folder, count)
    items = [
        {
            "id": str(folder.id),
            "node_kind": "folder",
            "parent_id": folder_id,
            "title": folder.name,
            "has_children": True,
            "page_count": counts[folder.id],
        }
        for folder in folders.values()
        if folder.parent_id == parent_id and counts[folder.id]
    ]
    items.sort(key=lambda item: item["id"])
    page_query = select(*PAGE_COLUMNS).where(
        scoped_pages(scope, page_types), WikiPage.folder_id == parent_id
    )
    if cursor or legacy:
        return _tree_cursor_page(session, items, page_query, folder_id, cursor or "", pagesize)
    folder_count = len(items)
    total = folder_count + page_count
    offset = (page - 1) * pagesize
    items = items[offset : offset + pagesize]
    remaining = pagesize - len(items)
    # 目录和页面共用一个页码，仅查询这一页所需的页面节点。
    if remaining and offset < total:
        rows = session.execute(
            page_query.order_by(WikiPage.id)
            .offset(max(0, offset - folder_count))
            .limit(remaining)
        )
        items.extend(_tree_page_node(row, folder_id) for row in rows)
    has_next = page * pagesize < total
    return {
        "parent_id": folder_id,
        "items": items,
        "page": {
            "page": page,
            "pagesize": pagesize,
            "total": total,
            "hasnext": has_next,
        },
    }


def index(session, scope):
    begin_read(session, scope)
    counts = Counter()
    folder_counts = defaultdict(int)
    folders = _folders(session, scope)
    visible = _visible_pages(scope).subquery()
    for kind, folder, count in session.execute(
        select(visible.c.page_type, visible.c.folder_id, func.count())
        .group_by(visible.c.page_type, visible.c.folder_id)
    ):
        counts[kind] += count
        _count_ancestors(folders, folder_counts, folder, count)
    return {
        "counts": dict(counts),
        "total_pages": sum(counts.values()),
        "folders": [
            {
                "id": str(key),
                "name": folders[key].name,
                "parent_id": str(folders[key].parent_id) if folders[key].parent_id else None,
                "page_count": count,
            }
            for key, count in folder_counts.items()
        ],
    }


def _expand_layer(frontier, selected, edge_condition, node_limit, edge_limit):
    """扩展一跳。先按边的稳定顺序截边，再从新邻居中按 ID 截点。"""
    link = WikiPageLink
    incident = or_(
        link.source_page_id.in_(frontier), link.target_page_id.in_(frontier)
    )
    layer = (
        select(link.source_page_id, link.target_page_id)
        .where(edge_condition, incident)
        .order_by(link.source_page_id, link.target_page_id)
        .limit(edge_limit + 1).cte()
    )
    clipped_edges = select(func.count()).select_from(layer).scalar_subquery() > edge_limit
    edges = (
        select(layer).order_by(layer.c.source_page_id, layer.c.target_page_id)
        .limit(edge_limit).cte()
    )
    ends = union(
        select(edges.c.source_page_id.label("id")), select(edges.c.target_page_id.label("id"))
    ).cte()
    neighbors = select(ends.c.id).where(ends.c.id.not_in(select(selected.c.id))).cte()
    used = select(func.count()).select_from(selected).scalar_subquery()
    capacity = func.greatest(0, node_limit - used)
    clipped_nodes = select(func.count()).select_from(neighbors).scalar_subquery() > capacity
    added = select(neighbors.c.id).order_by(neighbors.c.id).limit(capacity).cte()
    return select(added.c.id), or_(clipped_edges, clipped_nodes)


def _neighborhood(visible, center, edge_condition, depth, node_limit, edge_limit):
    """每一跳只从上一跳新增的节点向外扩展。全部层共享一次可见性计算。"""
    frontier = select(visible.c.id).where(visible.c.id == center)
    selected = frontier.cte()
    clipped = []
    for _ in range(depth):
        frontier, truncated = _expand_layer(
            frontier, selected, edge_condition, node_limit, edge_limit,
        )
        clipped.append(truncated)
        selected = select(selected.c.id).union_all(frontier).cte()
    return select(selected.c.id).order_by(selected.c.id), or_(*clipped)


def graph(
    session,
    scope,
    *,
    mode="overview",
    center_page_id=None,
    page_types=(),
    depth=1,
    node_limit=500,
    edge_limit=2000,
):
    begin_read(session, scope)
    visible = _visible_pages(scope, page_types).cte("visible").prefix_with("MATERIALIZED")
    link = WikiPageLink
    valid = select(visible.c.id)
    scope_filter = link.kb_id == as_uuid(scope["kb_id"])
    both_visible = and_(link.source_page_id.in_(valid), link.target_page_id.in_(valid))
    # FILTER 和逐层筛选的 IS TRUE 让两端做集合成员判断。直接把两个 IN 写在
    # WHERE 顶层时，PG 可能将可见集估成一行，按两份可见集的笛卡尔积探测边。
    total_edges_query = (
        select(func.count().filter(both_visible)).select_from(link).where(scope_filter)
    )
    total_nodes_query = select(func.count()).select_from(visible)
    if mode == "ego":
        selected, clipped = _neighborhood(
            visible, as_uuid(center_page_id), and_(scope_filter, both_visible.is_(True)),
            depth, node_limit, edge_limit,
        )
    else:
        selected = valid.order_by(visible.c.id).limit(node_limit)
        clipped = total_nodes_query.scalar_subquery() > node_limit

    total_nodes, total_edges, ids, truncated = session.execute(select(
        total_nodes_query.scalar_subquery(), total_edges_query.scalar_subquery(),
        _id_array(selected), clipped,
    )).one()
    if mode == "ego" and not ids:
        raise WikiError("WIKI_NOT_FOUND", retryable=False)

    # 本次 REPEATABLE READ 快照已验证选中节点。取子图时无需再次连接来源表。
    rows = session.execute(
        select(WikiPage.id, WikiPage.title, WikiPage.page_type, WikiPage.version)
        .where(WikiPage.id.in_(ids)).order_by(WikiPage.id)
    ).all() if ids else []
    edges = session.execute(
        select(link.source_page_id, link.target_page_id)
        .where(scope_filter, link.source_page_id.in_(ids), link.target_page_id.in_(ids))
        .order_by(link.source_page_id, link.target_page_id)
        .limit(edge_limit + 1)
    ).all() if ids else []
    truncated |= len(edges) > edge_limit
    return {
        "nodes": [
            {"id": str(row.id), "title": row.title, "type": row.page_type, "version": row.version}
            for row in rows
        ],
        "edges": [{"source": str(a), "target": str(b)} for a, b in edges[:edge_limit]],
        "total_nodes": total_nodes,
        "total_edges": total_edges,
        "returned_nodes": len(rows),
        "returned_edges": min(len(edges), edge_limit),
        "truncated": truncated,
        "totals_scope": "knowledge_base",
    }
