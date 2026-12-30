"""Async Elasticsearch chunk CRUD copied from the legacy vector service."""

from __future__ import annotations

import logging
import math
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import replace
from typing import Any, Protocol

from elasticsearch.helpers import async_bulk, async_streaming_bulk
from redbear_model import TextEmbeddingContent

from ..chunk.mutation import ChunkWriteResult
from ..models.chunk import DocumentChunk, chunk_retrieval_content
from ..models.embedding import collect_asset_file_ids
from ..models.retrieval_unit import (
    RetrievalUnit,
    RetrievalUnitKind,
    build_retrieval_units,
)
from ..vdb.field import Field
from ..vdb.pit_search import iter_async_search_after_hits
from ..vdb.vector_policy import VectorMode, VectorSearchPolicy, dense_vector_mapping, es_version
from .elasticsearch_queries import (
    VectorQuery,
    build_chunk_record_filter,
    build_filter_clauses,
    build_full_text_query,
    build_parent_lookup_query,
    build_unit_filter_clauses,
    build_vector_script_query,
    full_text_hits_to_chunks,
    merge_parent_chunks,
    normalize_vector,
    vector_hits_to_chunks,
)
from .models import RetrievalSearchOptions
from .unit_collapse import UnitCandidate

ES_DEFAULT_MAX_RESULT_WINDOW = 10000
logger = logging.getLogger(__name__)
ES_FULL_SCAN_BATCH_SIZE = 1000
EmbedFunction = Callable[[list[str]], Awaitable[list[list[float]]]]
EmbedChunksFunction = Callable[
    [list[DocumentChunk]],
    Awaitable[list[list[float] | None]],
]


class ElasticsearchResponseError(RuntimeError):
    """保留失败分片/超时原因供上层脱敏记录，不附带正常命中正文。"""

    def __init__(self, response: Mapping[str, Any], operation: str):
        super().__init__(f"Elasticsearch {operation} failed")
        self.body = {
            key: response[key]
            for key in ("timed_out", "failures", "_shards", "error", "status")
            if key in response
        }
        meta = getattr(response, "meta", None)
        self.status_code = getattr(meta, "status", None)
        headers = getattr(meta, "headers", None) or {}
        self.request_id = headers.get("x-request-id") or headers.get("x-opaque-id")


def _check_response(response: Mapping[str, Any], operation: str) -> None:
    if (
        response.get("timed_out")
        or response.get("failures")
        or (response.get("_shards") or {}).get("failed", 0)
    ):
        raise ElasticsearchResponseError(response, operation)


class AsyncEmbeddingClient(Protocol):
    async def aembed_query(self, text: str) -> list[float]: ...


def collection_name_for_knowledge(knowledge_id: uuid.UUID | str) -> str:
    return f"Vector_index_{knowledge_id}_Node".lower()


class AsyncChunkStore:
    def __init__(
        self,
        client: Any,
        knowledge_id: uuid.UUID | str,
        *,
        vectorize: bool = True,
        embed: EmbedFunction | None = None,
        embed_chunks: EmbedChunksFunction | None = None,
        embed_unit_contents: Callable[[list[Any]], Awaitable[Any]] | None = None,
        image_resolver: Any = None,
        embedding_dimension: int | None = None,
        vector_indexed: bool | None = None,
        multimodal: bool | None = None,
        mutation_context: (
            Callable[[], AbstractAsyncContextManager[ChunkWriteResult | None]] | None
        ) = None,
        index_name: str | None = None,
        document_id_field: str | None = None,
    ):
        self.client = client
        self.index = index_name or collection_name_for_knowledge(knowledge_id)
        self.document_id_field = document_id_field
        self.embed = embed
        self.vectorize = vectorize
        self.embed_chunks = embed_chunks
        self.embed_unit_contents = embed_unit_contents
        self.image_resolver = image_resolver
        self.embedding_dimension = embedding_dimension
        self.vector_indexed = vector_indexed
        self._mutation_context = mutation_context or nullcontext
        # Unit-layout index marker. Read-only callers (chunk list) set this
        # without wiring embedders so they still collapse/filter units correctly.
        self.multimodal = vectorize and (
            multimodal if multimodal is not None else embed_unit_contents is not None
        )

    @staticmethod
    def build_segment_query(
        document_id: str | None,
        query: str | None,
        chunk_types: list[str] | str | None,
        parent_ids: list[str] | str | None,
    ) -> dict[str, Any]:
        must: list[dict[str, Any]] = []
        if document_id:
            must.append({"term": {Field.DOCUMENT_ID.value: document_id}})
        if query:
            must.append(
                {
                    "multi_match": {
                        "query": query,
                        "fields": [
                            Field.CONTENT_KEY.value, Field.VISION_TEXT.value,
                            Field.QUESTION.value, Field.ANSWER.value,
                            "metadata.question", "metadata.answer",
                        ],
                        "analyzer": "ik_max_word",
                    }
                }
            )
        if chunk_types:
            values = chunk_types if isinstance(chunk_types, list) else [chunk_types]
            must.append({"terms": {Field.CHUNK_TYPE.value: values}})
        if parent_ids:
            values = parent_ids if isinstance(parent_ids, list) else [parent_ids]
            must.append({"terms": {f"metadata.{Field.PARENT_ID.value}": values}})
        return {"bool": {"must": must}}

    @staticmethod
    def segment_sort(asc: bool, *, query: str | None = None) -> list[dict[str, Any]]:
        order = "asc" if asc else "desc"
        sort = [
            {
                Field.SORT_ID.value: {
                    "order": order,
                    "unmapped_type": "long",
                    "missing": "_last",
                }
            },
            {
                Field.DOC_ID.value: {
                    "order": order,
                    "unmapped_type": "keyword",
                    "missing": "_last",
                }
            },
        ]
        if query:
            sort.insert(0, {"_score": {"order": "desc"}})
        return sort

    @staticmethod
    def hit_to_chunk(hit: Mapping[str, Any]) -> DocumentChunk:
        source = hit.get("_source") or {}
        metadata = dict(source.get(Field.METADATA_KEY.value) or {})
        chunk_type = source.get(Field.CHUNK_TYPE.value)
        page_content = source.get(Field.CONTENT_KEY.value) or ""
        if chunk_type:
            metadata["chunk_type"] = chunk_type
        if chunk_type == "qa":
            metadata["question"] = source.get(Field.QUESTION.value, "")
            metadata["answer"] = source.get(Field.ANSWER.value, "")
            page_content = f"question: {metadata['question']}\nanswer: {metadata['answer']}"
        metadata["score"] = hit.get("_score")
        return DocumentChunk(page_content=page_content, vector=None, metadata=metadata)

    def _segment_list_query(self, base: dict[str, Any]) -> dict[str, Any]:
        """Restrict segment listing to chunk_record docs on unit indexes."""

        bool_query = base.setdefault("bool", {})
        bool_query.setdefault("filter", []).append(build_chunk_record_filter())
        bool_query.setdefault("must_not", []).append({"term": {"projection_deleted": True}})
        return base

    async def search_by_segment(
        self,
        *,
        document_id: str | None = None,
        query: str | None = None,
        pagesize: int = 10,
        page: int = 1,
        asc: bool = True,
        chunk_types: list[str] | str | None = None,
        parent_ids: list[str] | str | None = None,
    ) -> tuple[int, list[DocumentChunk]]:
        if not await self.client.indices.exists(index=self.index):
            return 0, []
        offset = pagesize * (page - 1)
        segment_query = self._segment_list_query(
            self.build_segment_query(
                document_id,
                query,
                chunk_types,
                parent_ids,
            )
        )
        if offset + pagesize > ES_DEFAULT_MAX_RESULT_WINDOW:
            hits = [
                hit
                async for hit in self.iter_by_segment(
                    document_id=document_id,
                    query=query,
                    asc=asc,
                    chunk_types=chunk_types,
                    parent_ids=parent_ids,
                )
            ]
            return len(hits), [self.hit_to_chunk(hit) for hit in hits[offset : offset + pagesize]]
        response = await self.client.search(
            index=self.index,
            from_=offset,
            size=pagesize,
            query=segment_query,
            sort=self.segment_sort(asc, query=query),
            track_total_hits=True,
            allow_partial_search_results=False,
        )
        self._raise_on_failed_response(response, "segment search")
        hits = response.get("hits", {}).get("hits", [])
        total = int(response.get("hits", {}).get("total", {}).get("value", 0))
        return total, [self.hit_to_chunk(hit) for hit in hits]

    async def iter_by_segment(
        self,
        *,
        document_id: str | None = None,
        query: str | None = None,
        asc: bool = True,
        chunk_types: list[str] | str | None = None,
        parent_ids: list[str] | str | None = None,
        source_includes: Sequence[str] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        if not await self.client.indices.exists(index=self.index):
            return
        async for hit in iter_async_search_after_hits(
            self.client,
            index=self.index,
            query=self._segment_list_query(
                self.build_segment_query(
                    document_id,
                    query,
                    chunk_types,
                    parent_ids,
                )
            ),
            sort=self.segment_sort(asc, query=query),
            batch_size=ES_FULL_SCAN_BATCH_SIZE,
            source_includes=source_includes,
        ):
            yield hit

    async def get_by_segment(self, doc_id: str) -> DocumentChunk | None:
        if not await self.client.indices.exists(index=self.index):
            return None
        if self.multimodal:
            query: dict[str, Any] = {
                "bool": {
                    "must": [
                        {"term": {Field.CHUNK_ID.value: doc_id}},
                        {"term": {Field.UNIT_KIND.value: "chunk_record"}},
                    ]
                }
            }
        else:
            query = {"term": {Field.DOC_ID.value: doc_id}}
        response = await self.client.search(
            index=self.index,
            from_=0,
            size=1,
            query=query,
        )
        self._raise_on_failed_response(response, "segment get")
        hits = response.get("hits", {}).get("hits", [])
        if not hits:
            return None
        hit = hits[0]
        source = hit.get("_source") or {}
        metadata = dict(source.get(Field.METADATA_KEY.value) or {})
        metadata["score"] = hit.get("_score")
        return DocumentChunk(
            page_content=source.get(Field.CONTENT_KEY.value) or "",
            vector=source.get(Field.VECTOR.value),
            metadata=metadata,
        )

    async def add_chunks(self, chunks: list[DocumentChunk]) -> None:
        if not chunks:
            return
        if self.multimodal:
            await self.add_unit_chunks(chunks)
            return
        embeddings = await self._embed_chunks(chunks)
        actions = []
        for chunk, vector in zip(chunks, embeddings, strict=True):
            metadata = dict(chunk.metadata or {})
            source: dict[str, Any] = {
                Field.CONTENT_KEY.value: chunk.page_content,
                Field.METADATA_KEY.value: metadata,
            }
            if self.vectorize:
                source[Field.VECTOR.value] = vector
            for field, key in (
                (Field.CHUNK_TYPE, "chunk_type"),
                (Field.QUESTION, "question"),
                (Field.ANSWER, "answer"),
                (Field.SOURCE_CHUNK_ID, "source_chunk_id"),
                (Field.PARENT_ID, "parent_id"),
            ):
                if metadata.get(key):
                    source[field.value] = metadata[key]
            action = {"_index": self.index, "_source": source}
            if self.document_id_field is not None:
                action["_id"] = str(metadata[self.document_id_field])
            actions.append(action)
        async with self._mutation_context() as mutation:
            if not await self.client.indices.exists(index=self.index):
                await self._create_index(embeddings)
            await self._write_bulk(actions, mutation)

    async def _write_bulk(self, actions, mutation, **kwargs) -> None:
        if mutation is None:
            await async_bulk(self.client, actions, **kwargs)
            return
        # Record successful items even when a later item in the batch fails.
        async for ok, _ in async_streaming_bulk(self.client, actions, **kwargs):
            if ok:
                mutation.record(1)

    async def update_chunk(self, chunk: DocumentChunk) -> int:
        metadata = chunk.metadata or {}
        if self.multimodal:
            return await self._update_unit_chunk(chunk)
        chunk_type = metadata.get("chunk_type")
        vector = None
        if chunk_type not in {"source", "parent"}:
            vector = (await self._embed_chunks([chunk]))[0]
        source = "ctx._source.page_content = params.new_content;"
        params: dict[str, Any] = {"new_content": chunk.page_content}
        if self.vectorize:
            source += " ctx._source.vector = params.new_vector;"
            params["new_vector"] = vector
        if chunk_type == "qa":
            source += (
                " ctx._source.question = params.new_question;"
                " ctx._source.answer = params.new_answer;"
            )
            params["new_question"] = metadata.get("question", "")
            params["new_answer"] = metadata.get("answer", "")
        async with self._mutation_context() as mutation:
            response = await self.client.update_by_query(
                index=self.index,
                script={"source": source, "params": params},
                query={"term": {Field.DOC_ID.value: metadata["doc_id"]}},
            )
            if mutation is not None:
                mutation.record(int(response.get("updated", 0)))
            self._raise_on_failed_response(response, "segment update")
        return int(response.get("updated", 0))

    async def _update_unit_chunk(self, chunk: DocumentChunk) -> int:
        """Prepare content edits without reloading images or deleting existing units."""

        doc_id = str((chunk.metadata or {}).get("doc_id") or "")
        if not doc_id or not await self.client.indices.exists(index=self.index):
            return 0
        existing = {
            hit["_id"]: hit.get("_source") or {}
            async for hit in iter_async_search_after_hits(
                self.client,
                index=self.index,
                query={"term": {Field.CHUNK_ID.value: doc_id}},
                sort=[{Field.UNIT_ID.value: "asc"}],
                batch_size=ES_FULL_SCAN_BATCH_SIZE,
            )
        }
        record = next(
            (
                source for source in existing.values()
                if source.get(Field.UNIT_KIND.value) == RetrievalUnitKind.CHUNK_RECORD.value
            ),
            None,
        )
        if record is None:
            return 0
        # The edit API changes only the body or QA fields. Keep immutable image
        # inputs and vision_text from the authoritative stored record.
        metadata = dict(record.get(Field.METADATA_KEY.value) or {})
        if (chunk.metadata or {}).get("chunk_type") == "qa":
            metadata.update(
                chunk_type="qa",
                question=chunk.metadata.get("question", ""),
                answer=chunk.metadata.get("answer", ""),
            )
        edited = DocumentChunk(page_content=chunk.page_content, metadata=metadata)
        actions: list[dict[str, Any]] = []
        retained_ids: set[str] = set()
        for unit in build_retrieval_units(edited):
            old = existing.get(unit.unit_id)
            vector = None
            if unit.kind is RetrievalUnitKind.IMAGE:
                # Editing content does not repair missing image units or replace assets.
                if old is None:
                    continue
                vector = old.get(Field.VECTOR.value)
            elif unit.kind is RetrievalUnitKind.TEXT:
                if old is not None and old.get(Field.CONTENT_KEY.value) == unit.content:
                    vector = old.get(Field.VECTOR.value)
                else:
                    if self.embed_unit_contents is None:
                        raise RuntimeError("Embedding model is required for changed unit text")
                    vector = list(await self.embed_unit_contents(
                        [TextEmbeddingContent(text=unit.content)]
                    ))
                    if (
                        not vector
                        or (self.embedding_dimension and len(vector) != self.embedding_dimension)
                        or not all(math.isfinite(value) for value in vector)
                    ):
                        raise RuntimeError("Embedding result has an invalid vector")
            if unit.kind is not RetrievalUnitKind.CHUNK_RECORD:
                unit.metadata["original_page_content"] = edited.page_content
            actions.append(
                {
                    "_id": unit.unit_id,
                    "_index": self.index,
                    "_source": self._unit_source(unit, vector),
                }
            )
            retained_ids.add(unit.unit_id)

        # All external preparation has succeeded. Stable IDs replace documents
        # in place; failed writes never trigger removal of the previous unit set.
        async with self._mutation_context() as mutation:
            await self._write_bulk(actions, mutation, refresh="wait_for")
            stale_ids = existing.keys() - retained_ids
            if stale_ids:
                await self._write_bulk(
                    [
                        {"_op_type": "delete", "_index": self.index, "_id": unit_id}
                        for unit_id in stale_ids
                    ],
                    mutation,
                    refresh="wait_for",
                )
        return 1

    async def delete_by_ids(self, ids: list[str], *, refresh: bool = False) -> int:
        if not ids:
            return 0
        async with self._mutation_context() as mutation:
            if not await self.client.indices.exists(index=self.index):
                return 0
            if self.multimodal:
                # ids are chunk doc_ids; unit docs key off chunk_id.
                deleted = await self.delete_units_by_chunk_ids(ids, mutation=mutation)
                if refresh:
                    await self.client.indices.refresh(index=self.index)
                return deleted
            response = await self.client.delete_by_query(
                index=self.index,
                query={"terms": {Field.DOC_ID.value: ids}},
                refresh=False,
                conflicts="abort",
                wait_for_completion=True,
            )
            if mutation is not None:
                mutation.record(int(response.get("deleted", 0)))
            self._raise_on_failed_response(response, "segment delete")
            if refresh:
                await self.client.indices.refresh(index=self.index)
            return int(response.get("deleted", 0))

    async def _embed_chunks(self, chunks: list[DocumentChunk]) -> list[list[float] | None]:
        if not self.vectorize:
            return [None] * len(chunks)
        if self.embed_chunks is not None:
            embedded = await self.embed_chunks(chunks)
            if len(embedded) != len(chunks):
                raise RuntimeError("Chunk embedding result count does not match input count")
            return embedded
        texts = []
        positions = []
        vectors: list[list[float] | None] = [None] * len(chunks)
        for index, chunk in enumerate(chunks):
            if (chunk.metadata or {}).get("chunk_type") in {"source", "parent"}:
                continue
            positions.append(index)
            texts.append(chunk_retrieval_content(chunk))
        if texts:
            embedded = await self._embed_texts(texts)
            for position, vector in zip(positions, embedded, strict=True):
                vectors[position] = vector
        return vectors

    async def _embed_texts(self, texts: list[str]) -> list[list[float]]:
        if self.embed is None:
            raise RuntimeError("Embedding model is required for chunk mutation")
        return await self.embed(texts)

    async def _create_index(self, embeddings: list[list[float] | None]) -> None:
        sample = next((embedding for embedding in embeddings if embedding is not None), None)
        if sample is None and self.vectorize and self.embedding_dimension is None:
            # A first parent/source chunk has no vector. Resolve the model's dimension
            # before creating the index, without storing a vector on that chunk.
            sample = (await self._embed_chunks([DocumentChunk(page_content="dimension probe")]))[0]
        dimensions = (
            len(sample)
            if sample is not None
            else (self.embedding_dimension or 768)
        )
        vector_mapping = dense_vector_mapping(es_version(await self.client.info()), dimensions)
        if self.vector_indexed is False:
            vector_mapping = {"type": "dense_vector", "dims": dimensions, "index": False}
        await self.client.indices.create(
            index=self.index,
            mappings={
                "properties": {
                    "page_content": {"type": "text", "analyzer": "ik_max_word"},
                    "metadata": {
                        "type": "object",
                        "properties": {
                            "doc_id": {"type": "keyword"},
                            "file_id": {"type": "keyword"},
                            "file_name": {"type": "keyword"},
                            "file_created_at": {"type": "date", "format": "epoch_millis"},
                            "document_id": {"type": "keyword"},
                            "knowledge_id": {"type": "keyword"},
                            "sort_id": {"type": "long"},
                            "status": {"type": "integer"},
                            "parent_id": {"type": "keyword"},
                            "asset_file_ids": {"type": "keyword"},
                            "vision_text": {"type": "text", "analyzer": "ik_max_word"},
                        },
                    },
                    "vector": vector_mapping,
                    "chunk_type": {"type": "keyword"},
                    "question": {"type": "text", "analyzer": "ik_max_word"},
                    "answer": {"type": "text", "analyzer": "ik_max_word"},
                    "source_chunk_id": {"type": "keyword"},
                    "parent_id": {"type": "keyword"},
                    **(
                        {
                            Field.UNIT_ID.value: {"type": "keyword"},
                            Field.UNIT_KIND.value: {"type": "keyword"},
                            Field.UNIT_INDEX.value: {"type": "long"},
                            Field.CHUNK_ID.value: {"type": "keyword"},
                            Field.RETURN_CHUNK_ID.value: {"type": "keyword"},
                            Field.ASSET_FILE_ID.value: {"type": "keyword"},
                        }
                        if self.multimodal
                        else {}
                    ),
                }
            },
            settings={"index": {"refresh_interval": "1s"}},
        )

    async def add_unit_chunks(
        self,
        chunks: list[DocumentChunk],
        image_resolver: Any = None,
    ) -> None:
        """Expand multimodal chunks into retrieval units and index them."""

        if not chunks:
            return
        resolver = image_resolver if image_resolver is not None else self.image_resolver
        asset_ids = collect_asset_file_ids(chunks)
        images = (
            await resolver(asset_ids)
            if asset_ids and resolver is not None
            else {}
        )
        actions: list[dict[str, Any]] = []
        for chunk in chunks:
            units = build_retrieval_units(chunk, images)
            vectors = await self._embed_units(units, images)
            if len(vectors) != len(units):
                raise RuntimeError("Unit embedding count does not match unit count")
            for unit, vector in zip(units, vectors, strict=True):
                actions.append(
                    {
                        "_id": unit.unit_id,
                        "_index": self.index,
                        "_source": self._unit_source(unit, vector),
                    }
                )
        if actions:
            async with self._mutation_context() as mutation:
                if not await self.client.indices.exists(index=self.index):
                    await self._create_index([])
                await self._write_bulk(actions, mutation)

    @staticmethod
    def _unit_source(unit: RetrievalUnit, vector: list[float] | None) -> dict[str, Any]:
        source: dict[str, Any] = {
            Field.UNIT_ID.value: unit.unit_id,
            Field.UNIT_KIND.value: unit.kind.value,
            Field.UNIT_INDEX.value: unit.unit_index,
            Field.CHUNK_ID.value: unit.chunk_id,
            Field.RETURN_CHUNK_ID.value: unit.return_chunk_id,
            Field.CONTENT_KEY.value: unit.content,
            Field.METADATA_KEY.value: unit.metadata,
            Field.VECTOR.value: vector,
        }
        if unit.asset_file_id is not None:
            source[Field.ASSET_FILE_ID.value] = unit.asset_file_id
        for field in (
            Field.CHUNK_TYPE,
            Field.QUESTION,
            Field.ANSWER,
            Field.SOURCE_CHUNK_ID,
            Field.PARENT_ID,
        ):
            if unit.metadata.get(field.value):
                source[field.value] = unit.metadata[field.value]
        return source

    async def _embed_units(
        self,
        units: list[RetrievalUnit],
        images: Mapping[str, Any] | None = None,
    ) -> list[list[float] | None]:
        vectors: list[list[float] | None] = [None] * len(units)
        embed_contents = self.embed_unit_contents
        images = images or {}
        for index, unit in enumerate(units):
            contents: list[Any] = []
            if unit.kind is RetrievalUnitKind.TEXT and unit.content.strip():
                contents = [TextEmbeddingContent(text=unit.content)]
            elif unit.kind is RetrievalUnitKind.IMAGE and unit.asset_file_id:
                image = images.get(unit.asset_file_id)
                if image is not None:
                    contents = [image]
            if contents and embed_contents is not None:
                result = await embed_contents(contents)
                vectors[index] = list(result)
        return vectors

    async def delete_units_by_chunk_ids(
        self, chunk_ids: list[str], *, mutation: ChunkWriteResult | None = None
    ) -> int:
        """Cascade-delete every unit (and chunk_record) of the given chunks."""

        if not chunk_ids or not await self.client.indices.exists(index=self.index):
            return 0
        response = await self.client.delete_by_query(
            index=self.index,
            query={"terms": {Field.CHUNK_ID.value: chunk_ids}},
            conflicts="abort",
            wait_for_completion=True,
        )
        if mutation is not None:
            mutation.record(int(response.get("deleted", 0)))
        self._raise_on_failed_response(response, "unit delete")
        return int(response.get("deleted", 0))

    @staticmethod
    def _raise_on_failed_response(response: Mapping[str, Any], operation: str) -> None:
        _check_response(response, operation)


class AsyncElasticSearchRetrieval:
    """Native asynchronous vector and full-text retrieval."""

    def __init__(
        self, client: Any, *, track_parent_matches: bool = False,
        vector_policy: VectorSearchPolicy | None = None,
    ):
        self.client = client
        self._vector_policy = vector_policy
        self._track_parent_matches = track_parent_matches
        self._parent_matches: dict[tuple[str, str, str], set[str]] = {}

    @staticmethod
    def _raise_on_failed_response(response: Mapping[str, Any], operation: str) -> None:
        _check_response(response, operation)

    async def search_by_vector(
        self,
        embedding: AsyncEmbeddingClient,
        query: str,
        options: RetrievalSearchOptions,
    ) -> list[DocumentChunk]:
        return await self.search_by_query_vector(
            await embedding.aembed_query(query),
            options,
        )

    async def _vector_query(
        self, vector: Sequence[float], options: RetrievalSearchOptions, *, units: bool = False,
    ) -> VectorQuery:
        mode = VectorMode("configured_script")
        if self._vector_policy is not None and options.indices.startswith("vector_index_"):
            mode = await self._vector_policy.resolve(self.client, options.indices, len(vector))
            if mode.knn and options.knn_num_candidates is not None:
                mode = replace(mode, candidates=options.knn_num_candidates)
        if units:
            filters = build_unit_filter_clauses(
                options.file_names_filter, options.document_ids_include
            )
        else:
            filters = build_filter_clauses(
                options.file_names_filter, options.document_ids_include, require_vector=True,
            )
        return VectorQuery(normalize_vector(vector), filters + list(options.extra_filters), mode)

    async def _search_page(
        self, index: str, limit: int, search: VectorQuery | dict[str, Any],
    ) -> Mapping[str, Any]:
        vector = isinstance(search, VectorQuery)
        body = search.request(limit) if vector else {"query": search}
        started = time.perf_counter()
        try:
            result = await self.client.search(
                index=index, size=limit, allow_partial_search_results=False, **body
            )
            self._raise_on_failed_response(result, "vector search" if vector else "text search")
            return result
        finally:
            if isinstance(search, VectorQuery):
                logger.info(
                    "向量召回 index=%s mode=%s reason=%s k=%d num_candidates=%s elapsed_ms=%.1f",
                    index, "knn" if search.mode.knn else "script_score", search.mode.reason,
                    limit, body.get("knn", {}).get("num_candidates"),
                    (time.perf_counter() - started) * 1000,
                )

    async def search_by_query_vector(
        self, query_vector: Sequence[float], options: RetrievalSearchOptions,
    ) -> list[DocumentChunk]:
        search = await self._vector_query(query_vector, options)
        response = await self._search_page(options.indices, options.top_k, search)
        return await self.resolve_parent_chunks(
            vector_hits_to_chunks(response, options.score_threshold, divisor=search.divisor),
            options.indices,
        )

    async def search_by_full_text(
        self,
        query: str,
        options: RetrievalSearchOptions,
    ) -> list[DocumentChunk]:
        response = await self.client.search(
            index=options.indices,
            from_=0,
            size=options.top_k,
            query=build_full_text_query(
                query,
                options.file_names_filter,
                options.document_ids_include,
            ),
            allow_partial_search_results=False,
        )
        return await self.resolve_parent_chunks(
            full_text_hits_to_chunks(response, options.score_threshold),
            options.indices,
        )

    # --- Multimodal unit-granularity recall (qwen3-vl indexes) ---

    def _hit_to_unit_candidate(
        self,
        hit: Mapping[str, Any],
        score: float,
    ) -> UnitCandidate | None:
        source = hit.get("_source") or {}
        kind_raw = source.get(Field.UNIT_KIND.value)
        chunk_id = source.get(Field.CHUNK_ID.value)
        metadata = dict(source.get(Field.METADATA_KEY.value) or {})
        # 早期多模态库以一条向量记录携带原文，迁移后保留原有粒度。
        legacy = kind_raw is None and not source.get("unit_id")
        if legacy:
            kind_raw = RetrievalUnitKind.TEXT.value
            chunk_id = chunk_id or metadata.get("doc_id")
            metadata["_index_revision"] = source.get("content_revision", 0)
        if not kind_raw or not chunk_id:
            return None
        page_content = source.get(Field.CONTENT_KEY.value) or ""
        # Image-chunk text units store vision_text as content for retrieval; the
        # chunk's real markdown body is in metadata.original_page_content.
        original = metadata.pop("original_page_content", None)
        if isinstance(original, str):
            page_content = original
        chunk = DocumentChunk(
            page_content=page_content,
            metadata=metadata,
        )
        return UnitCandidate(
            unit_id=str(source.get(Field.UNIT_ID.value) or hit.get("_id") or ""),
            chunk_id=str(chunk_id),
            return_chunk_id=str(
                source.get(Field.RETURN_CHUNK_ID.value) or metadata.get("parent_id") or chunk_id
            ),
            kind=RetrievalUnitKind(kind_raw),
            asset_file_id=source.get(Field.ASSET_FILE_ID.value),
            content=source.get(Field.CONTENT_KEY.value) or "",
            score=score,
            chunk=chunk,
            unit_index=source.get(Field.UNIT_INDEX.value, 0),
            content_revision=source.get('content_revision', -1),
            legacy_record=legacy,
        )

    async def search_units_by_vector(
        self,
        query_vector: Sequence[float],
        options: RetrievalSearchOptions,
    ) -> list[UnitCandidate]:
        query = await self._vector_query(query_vector, options, units=True)
        return await self._search_units(query, options, vector=True)

    async def search_units_full_text(
        self, query: str, options: RetrievalSearchOptions,
    ) -> list[UnitCandidate]:
        """全文分词只召回可检索的 text 单元。"""
        filters = build_unit_filter_clauses(
            options.file_names_filter, options.document_ids_include,
            unit_kinds=[RetrievalUnitKind.TEXT.value],
        )
        query_body = {"bool": {
            "must": {"multi_match": {
                "query": query, "fields": [Field.CONTENT_KEY.value, Field.VISION_TEXT.value],
                "analyzer": "ik_max_word",
            }},
            "filter": filters,
        }}
        return await self._search_units(query_body, options, vector=False)

    async def filter_current_units(self, units, index):
        return units

    async def _search_units(self, query, options, *, vector: bool) -> list[UnitCandidate]:
        limit = options.top_k
        while True:
            response = await self._search_page(options.indices, limit, query)
            hits = response["hits"]
            denominator = query.divisor if vector else float(hits.get("max_score") or 1)
            distinct = {}
            for hit in hits["hits"]:
                score = float(hit.get("_score") or 0) / denominator
                if options.score_threshold is not None and score <= options.score_threshold:
                    continue
                unit = self._hit_to_unit_candidate(hit, score)
                if unit is None:
                    continue
                key = (unit.chunk.metadata.get("document_id"), unit.chunk_id,
                       unit.kind, unit.unit_index)
                previous = distinct.get(key)
                if previous is None or previous.content_revision < unit.content_revision:
                    distinct[key] = unit
            current_units = await self.filter_current_units(
                list(distinct.values()), options.indices
            )
            logical = {(unit.chunk.metadata.get("document_id"), unit.return_chunk_id)
                       for unit in current_units}
            if (
                len(logical) >= options.top_k or len(hits["hits"]) < limit
                or limit >= ES_DEFAULT_MAX_RESULT_WINDOW
                or options.score_threshold is not None and hits["hits"]
                and float(hits["hits"][-1].get("_score") or 0) / denominator
                <= options.score_threshold
            ):
                units = sorted(current_units, key=lambda unit: unit.score, reverse=True)
                return await self._materialize_unit_records(units, options.indices)
            limit = min(ES_DEFAULT_MAX_RESULT_WINDOW, max(limit * 2, limit + 1))

    async def _materialize_unit_records(
        self,
        candidates: list[UnitCandidate],
        index: str,
    ) -> list[UnitCandidate]:
        """Load return bodies in one batch without replacing unit retrieval inputs."""

        if not candidates:
            return []
        by_doc = {}
        for candidate in candidates:
            if candidate.legacy_record:
                continue
            doc_id = candidate.chunk.metadata.get("document_id")
            by_doc.setdefault(doc_id, set()).add(candidate.chunk_id)
        filters = [
            {"bool": {"filter": [{"term": {Field.DOCUMENT_ID.value: doc}},
                                 {"terms": {Field.CHUNK_ID.value: sorted(ids)}}]}}
            for doc, ids in by_doc.items() if doc
        ]
        if not filters:
            return candidates
        response = await self.client.search(
            index=index,
            size=min(len(candidates) * 2, 10_000),
            query={"bool": {
                "filter": [
                    {"term": {Field.UNIT_KIND.value: RetrievalUnitKind.CHUNK_RECORD.value}},
                    {"bool": {"should": filters, "minimum_should_match": 1}},
                ],
                "must_not": [{"term": {"projection_deleted": True}}],
            }},
            source_excludes=[Field.VECTOR.value],
            allow_partial_search_results=False,
        )
        self._raise_on_failed_response(response, "unit record lookup")
        records = {}
        for hit in (response.get("hits") or {}).get("hits", []):
            src = hit["_source"]
            doc = (src.get("metadata") or {}).get("document_id")
            key = (doc, str(src[Field.CHUNK_ID.value]))
            previous = records.get(key)
            rev = src.get("content_revision", -1)
            if previous is None or previous[0] < rev:
                records[key] = (rev, AsyncChunkStore.hit_to_chunk(hit))
        result: list[UnitCandidate] = []
        for candidate in candidates:
            if candidate.legacy_record:
                result.append(candidate)
                continue
            key = (candidate.chunk.metadata.get("document_id"), candidate.chunk_id)
            entry = records.get(key)
            record = entry[1] if entry else None
            if record is None or entry[0] != candidate.content_revision:
                continue
            chunk = record.model_copy(deep=True)
            chunk.metadata["_index_revision"] = max(candidate.content_revision, 0)
            chunk.metadata.pop("original_page_content", None)
            chunk.metadata["score"] = candidate.score
            result.append(replace(candidate, chunk=chunk))
        return result

    async def score_candidates_by_vector(
        self, query_vector: Sequence[float], chunks: Sequence[DocumentChunk],
        options: RetrievalSearchOptions,
    ) -> dict[tuple[str, str], float]:
        source_ids = {}
        for chunk in chunks:
            metadata = chunk.metadata
            scope = str(metadata.get("document_id") or "")
            key = str(metadata.get("doc_id") or "")
            if scope and key:
                source_ids[(scope, key)] = (
                    self._parent_matches.get((options.indices, scope, key), set())
                    if metadata.get("chunk_type") in {"parent", "source"} else {key}
                )
        return await self._score_document_chunks(query_vector, source_ids, options)

    async def score_units_by_vector(
        self,
        query_vector: Sequence[float],
        chunks: Sequence[DocumentChunk],
        options: RetrievalSearchOptions,
    ) -> dict[str, float]:
        """Score only selected units, without expanding to sibling or parent units."""
        unit_ids = {
            str(chunk.metadata["_unit_id"])
            for chunk in chunks
            if (chunk.metadata or {}).get("_unit_id")
        }
        return await self._score_sources_by_vector(
            query_vector, {unit_id: {unit_id} for unit_id in unit_ids}, options,
            unit_scoring=True,
        )

    async def score_chunk_units_by_vector(
        self, query_vector: Sequence[float], chunks: Sequence[DocumentChunk],
        options: RetrievalSearchOptions,
    ) -> dict[tuple[str, str], float]:
        source_ids = {}
        for chunk in chunks:
            meta = chunk.metadata
            doc = meta.get("document_id")
            key = meta.get("_chunk_id") or meta.get("doc_id")
            if doc and key:
                source_ids[(str(doc), str(key))] = {str(key)}
        return await self._score_document_chunks(query_vector, source_ids, options, units=True)

    async def _score_document_chunks(
        self, query_vector: Sequence[float], source_ids: dict[tuple[str, str], set[str]],
        options: RetrievalSearchOptions, *, units: bool = False,
    ) -> dict[tuple[str, str], float]:
        identity = Field.CHUNK_ID.value if units else Field.DOC_ID.value
        documents = {}
        for (doc, _), ids in source_ids.items():
            if ids:
                documents.setdefault(doc, set()).update(ids)
        scores = dict.fromkeys(source_ids, 0.0)
        if not documents or options.document_ids_include == ():
            return scores
        filters = (
            build_unit_filter_clauses(options.file_names_filter, options.document_ids_include)
            if units else build_filter_clauses(
                options.file_names_filter, options.document_ids_include, require_vector=True,
            )
        )
        filters.append({"bool": {"minimum_should_match": 1, "should": [
            {"bool": {"filter": [{"term": {Field.DOCUMENT_ID.value: doc}},
                                 {"terms": {identity: sorted(ids)}}]}}
            for doc, ids in documents.items()
        ]}})
        # 每个逻辑块只有有限单元，同一 doc_id 在不同文档单独计分。
        response = await self.client.search(
            index=options.indices,
            size=min(10_000, sum(map(len, documents.values())) * (22 if units else 2)),
            query=build_vector_script_query(query_vector, filters),
            source_includes=[identity, Field.DOCUMENT_ID.value],
            allow_partial_search_results=False,
        )
        self._raise_on_failed_response(response, "document chunk vector scoring")
        hits = {}
        for hit in response["hits"]["hits"]:
            value = hit["_source"]
            meta = value.get("metadata") or {}
            source_id = value.get(identity) if units else meta.get("doc_id")
            key = (str(meta.get("document_id")), str(source_id))
            score = float(hit["_score"]) / 2
            if not math.isfinite(score):
                raise RuntimeError("Elasticsearch candidate vector score is not finite")
            hits[key] = max(hits.get(key, 0.0), min(1.0, max(0.0, score)))
        for key, ids in source_ids.items():
            scores[key] = max((hits.get((key[0], source), 0.0) for source in ids), default=0.0)
        return scores

    async def _score_sources_by_vector(
        self,
        query_vector: Sequence[float],
        source_ids: dict[str, set[str]],
        options: RetrievalSearchOptions,
        *,
        unit_scoring: bool = False,
    ) -> dict[str, float]:
        ids = sorted({source for sources in source_ids.values() for source in sources})
        scores = dict.fromkeys(source_ids, 0.0)
        if not ids or options.document_ids_include == ():
            return scores
        identity_field = Field.UNIT_ID.value if unit_scoring else Field.DOC_ID.value
        filters = (
            build_unit_filter_clauses(options.file_names_filter, options.document_ids_include)
            if unit_scoring
            else build_filter_clauses(
                options.file_names_filter, options.document_ids_include, require_vector=True
            )
        )
        if unit_scoring:
            # 旧版整块向量沿用 ES _id，图文单元使用显式 unit_id。
            filters.append({"bool": {
                "should": [{"terms": {identity_field: ids}}, {"ids": {"values": ids}}],
                "minimum_should_match": 1,
            }})
        else:
            filters.append({"terms": {identity_field: ids}})
        response = await self.client.search(
            index=options.indices,
            size=len(ids),
            query=build_vector_script_query(query_vector, filters),
            source_includes=[identity_field],
            allow_partial_search_results=False,
        )
        self._raise_on_failed_response(response, "candidate vector scoring")
        by_id: dict[str, float] = {}
        for hit in (response.get("hits") or {}).get("hits", []):
            source = hit.get("_source") or {}
            doc_id = str(
                (source.get(identity_field) or hit["_id"]) if unit_scoring
                else (source.get("metadata") or {}).get("doc_id")
            )
            score = float(hit["_score"]) / 2
            if not math.isfinite(score):
                raise RuntimeError("Elasticsearch candidate vector score is not finite")
            by_id[doc_id] = max(by_id.get(doc_id, 0.0), min(1.0, max(0.0, score)))
        for doc_id, sources in source_ids.items():
            scores[doc_id] = max((by_id.get(source, 0.0) for source in sources), default=0.0)
        return scores

    async def resolve_parent_chunks(
        self,
        chunks: list[DocumentChunk],
        index: str,
    ) -> list[DocumentChunk]:
        parent_ids = list(
            dict.fromkeys(
                str(chunk.metadata.get("parent_id"))
                for chunk in chunks
                if (chunk.metadata or {}).get("chunk_type") == "child"
                and chunk.metadata.get("parent_id")
            )
        )
        if not parent_ids:
            return chunks
        if self._track_parent_matches:
            for chunk in chunks:
                metadata = chunk.metadata or {}
                if metadata.get("chunk_type") == "child" and metadata.get("parent_id"):
                    child_id = metadata.get("doc_id")
                    if child_id:
                        self._parent_matches.setdefault(
                            (index, str(metadata.get("document_id") or ""),
                             str(metadata["parent_id"])), set()
                        ).add(str(child_id))
        try:
            response = await self.client.search(
                index=index,
                size=len(parent_ids),
                query=build_parent_lookup_query(parent_ids),
                allow_partial_search_results=False,
            )
        except Exception:
            return chunks
        return merge_parent_chunks(chunks, (response.get("hits") or {}).get("hits", []))


__all__ = [
    "AsyncChunkStore",
    "AsyncElasticSearchRetrieval",
    "collection_name_for_knowledge",
]
