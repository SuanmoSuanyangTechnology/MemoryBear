"""普通分块读写使用 PG，关键词匹配沿用 ES 的搜索排序。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import func, select

from ..application.runtime import ProcessRuntime
from ..models.owned import Document, KnowledgeChunk
from ..rag.models.chunk import DocumentChunk
from ..rag.retrieval.async_elasticsearch import AsyncChunkStore
from ..repositories.chunks import as_chunk, select_chunks
from . import chunk_storage
from .chunk_backfill import ensure_imported


class PostgresChunkReader:
    def __init__(
        self,
        runtime: ProcessRuntime,
        kb_id: uuid.UUID,
        doc_id: uuid.UUID,
        *,
        search: AsyncChunkStore | None = None,
    ) -> None:
        self.runtime = runtime
        self.kb_id = kb_id
        self.doc_id = doc_id
        self.search = search

    def _query(self, chunk_types=None, parent_ids=None):
        stmt = select_chunks(self.kb_id, self.doc_id)
        for field, values in (("chunk_type", chunk_types), ("parent_id", parent_ids)):
            if values is not None:
                stmt = stmt.where(
                    KnowledgeChunk.meta[field].astext.in_(
                        [values] if isinstance(values, str) else values
                    )
                )
        return stmt

    @staticmethod
    def _sort(asc: bool) -> tuple:
        if asc:
            return KnowledgeChunk.sort_id.asc(), KnowledgeChunk.chunk_id.asc()
        return KnowledgeChunk.sort_id.desc(), KnowledgeChunk.chunk_id.desc()

    async def get_by_segment(self, doc_id: str) -> DocumentChunk | None:
        async with self.runtime.database.async_session() as db:
            row = await db.scalar(self._query().where(KnowledgeChunk.chunk_id == doc_id))
            return as_chunk(row) if row is not None else None

    @staticmethod
    def hit_to_chunk(chunk: DocumentChunk) -> DocumentChunk:
        return chunk

    async def _hydrate(self, matches: list[DocumentChunk]) -> list[DocumentChunk]:
        keys = list(dict.fromkeys(chunk.metadata["doc_id"] for chunk in matches))
        if not keys:
            return []
        async with self.runtime.database.async_session() as db:
            rows = await db.scalars(self._query().where(KnowledgeChunk.chunk_id.in_(keys)))
            current = {row.chunk_id: as_chunk(row, listing=True) for row in rows}
        return [current[key] for key in keys if key in current]

    async def search_by_segment(
        self,
        *,
        document_id=None,
        query=None,
        chunk_types=None,
        parent_ids=None,
        pagesize=20,
        page=1,
        asc=True,
    ) -> tuple[int, list[DocumentChunk]]:
        if query:
            if self.search is None:
                raise RuntimeError("关键词分块列表需要搜索索引")
            total, matches = await self.search.search_by_segment(
                document_id=str(self.doc_id),
                query=query,
                chunk_types=chunk_types,
                parent_ids=parent_ids,
                pagesize=pagesize,
                page=page,
                asc=asc,
            )
            return total, await self._hydrate(matches)
        stmt = self._query(chunk_types, parent_ids)
        async with self.runtime.database.async_session() as db:
            total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
            rows = await db.scalars(
                stmt.order_by(*self._sort(asc)).offset((page - 1) * pagesize).limit(pagesize)
            )
            return total or 0, [as_chunk(row, listing=True) for row in rows]

    async def iter_by_segment(
        self,
        *,
        document_id=None,
        query=None,
        chunk_types=None,
        parent_ids=None,
        asc=True,
    ) -> AsyncIterator[DocumentChunk]:
        if query:
            if self.search is None:
                raise RuntimeError("关键词分块列表需要搜索索引")
            matches = []
            async for hit in self.search.iter_by_segment(
                document_id=str(self.doc_id),
                query=query,
                chunk_types=chunk_types,
                parent_ids=parent_ids,
                asc=asc,
            ):
                matches.append(self.search.hit_to_chunk(hit))
                if len(matches) == 500:
                    for chunk in await self._hydrate(matches):
                        yield chunk
                    matches.clear()
            for chunk in await self._hydrate(matches):
                yield chunk
            return
        stmt = self._query(chunk_types, parent_ids).order_by(*self._sort(asc))
        async with self.runtime.database.async_session() as db:
            rows = await db.stream_scalars(stmt)
            async for row in rows:
                yield as_chunk(row, listing=True)


class PostgresChunkWriter(PostgresChunkReader):
    def __init__(
        self,
        runtime: ProcessRuntime,
        kb_id: uuid.UUID,
        doc_id: uuid.UUID,
        *,
        batch: bool,
        versioned_api: bool = False,
    ) -> None:
        super().__init__(runtime, kb_id, doc_id)
        self.batch = batch
        self.versioned_api = versioned_api

    async def _write(
        self,
        kind: str,
        chunks: list[DocumentChunk],
        *,
        meta_patch: dict[str, Any] | None = None,
        refresh: bool = True,
    ) -> None:
        def write() -> None:
            payload = chunk_storage.operation(
                self.kb_id,
                self.doc_id,
                kind,
                chunks,
                meta_patch=meta_patch,
            )
            payload["versioned_api"] = self.versioned_api
            payload["refresh"] = refresh
            chunk_storage.submit(self.runtime, payload, batch=self.batch)

        await asyncio.to_thread(write)

    async def add_chunks(self, chunks: list[DocumentChunk]) -> None:
        await self._write("add", chunks)
        # HTTP 返回已保存的分块顺序。并发追加时顺序由 PG 的文档事务分配。
        stored = await self._hydrate(chunks)
        positions = {chunk.metadata["doc_id"]: chunk.metadata["sort_id"] for chunk in stored}
        for chunk in chunks:
            key = chunk.metadata["doc_id"]
            if key in positions:
                chunk.metadata["sort_id"] = positions[key]

    async def update_chunk(
        self,
        chunk: DocumentChunk,
        *,
        meta_patch: dict[str, Any] | None = None,
    ) -> None:
        await self._write("edit", [chunk], meta_patch=meta_patch)

    async def delete_by_ids(self, ids: list[str], *, refresh: bool = False) -> None:
        chunks = [DocumentChunk(page_content="", metadata={"doc_id": key}) for key in ids]
        await self._write("delete", chunks, refresh=refresh)


async def document_chunks(
    runtime: ProcessRuntime,
    kb_id: uuid.UUID | str,
    doc_id: uuid.UUID | str,
    *,
    enabled: bool = False,
    listing: bool = True,
) -> list[DocumentChunk]:
    kb, doc = uuid.UUID(str(kb_id)), uuid.UUID(str(doc_id))
    await asyncio.to_thread(ensure_imported, runtime, kb, doc)
    stmt = select_chunks(kb, doc).order_by(KnowledgeChunk.sort_id, KnowledgeChunk.chunk_id)
    if enabled:
        stmt = stmt.join(Document, Document.id == KnowledgeChunk.document_id).where(
            Document.status == 1,
            KnowledgeChunk.meta["status"].astext == "1",
            KnowledgeChunk.meta["is_enabled"].astext.is_distinct_from("false"),
        )
    async with runtime.database.async_session() as db:
        return [as_chunk(row, listing=listing) for row in await db.scalars(stmt)]
