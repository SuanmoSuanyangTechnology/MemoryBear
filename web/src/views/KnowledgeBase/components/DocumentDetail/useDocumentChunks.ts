import { useEffect, useState } from 'react'
import { listManagedChunks, type DocumentChunkView } from '@/api/knowledgeBaseChunk'
import type { V1DocumentsItem } from '../../typesDocumentV1'

const PAGE_SIZE = 20

export function chunkBody(chunk: DocumentChunkView) {
  if (chunk.chunk_type === 'qa' && chunk.question !== null) {
    return `Q: ${chunk.question}\nA: ${chunk.answer ?? ''}`
  }
  return chunk.content
}

interface ChunkCardEntry {
  chunk: DocumentChunkView
  parent?: DocumentChunkView
}

function chunkCards(rows: DocumentChunkView[]): ChunkCardEntry[] {
  // V1 先按父块分组和分页，返回整组子块。客户端按接口结果展示。
  return rows.flatMap((row) =>
    row.children?.length
      ? row.children.map((chunk) => ({ chunk, parent: row }))
      : [{ chunk: row }],
  )
}

export default function useDocumentChunks(doc: V1DocumentsItem, input: string, readable: boolean) {
  const [rows, setRows] = useState<DocumentChunkView[]>([])
  const batch = String(doc.process_begin_at ?? '')
  const [cursor, setCursor] = useState({ keyword: '', page: 1, batch })
  const { keyword } = cursor
  const page = cursor.batch === batch ? cursor.page : 1
  const resultKey = JSON.stringify([doc.id, keyword, batch])
  const [shownKey, setShownKey] = useState('')
  const [total, setTotal] = useState(0)
  const [hasMore, setHasMore] = useState(false)
  const [busy, setBusy] = useState(readable)
  const [failed, setFailed] = useState(false)
  const [reloadCount, setReloadCount] = useState(0)

  useEffect(() => {
    const next = input.trim()
    const timer = setTimeout(
      () => setCursor((previous) => (
        previous.keyword === next && previous.batch === batch
          ? previous
          : { keyword: next, page: 1, batch }
      )),
      250,
    )
    return () => clearTimeout(timer)
  }, [input, batch])

  useEffect(() => {
    if (!readable) return
    const controller = new AbortController()
    setBusy(true)
    setFailed(false)
    listManagedChunks(doc.kb_id, doc.id, { page, pagesize: PAGE_SIZE, keywords: keyword || undefined },
      controller.signal,
    )
      .then((result) => {
        if (controller.signal.aborted) return
        setShownKey(resultKey)
        setRows((previous) => {
          if (page === 1) return result.items
          const byId = new Map(previous.map((chunk) => [chunk.chunk_id, chunk]))
          for (const chunk of result.items) byId.set(chunk.chunk_id, chunk)
          return [...byId.values()]
        })
        setTotal(result.page.total)
        setHasMore(result.page.has_next)
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true)
      })
      .finally(() => {
        if (!controller.signal.aborted) setBusy(false)
      })
    return () => controller.abort()
  }, [doc.id, doc.kb_id, page, keyword, resultKey, readable, reloadCount])

  const current = readable && resultKey === shownKey
  return {
    keyword,
    cards: current ? chunkCards(rows) : [],
    total: current ? total : 0,
    hasMore: current && hasMore,
    busy: readable && (busy || (!current && !failed)),
    failed: readable && failed,
    reload: () => {
      setCursor({ keyword, page: 1, batch })
      setReloadCount((count) => count + 1)
    },
    next: () => {
      if (!busy && hasMore) {
        setBusy(true)
        setCursor({ keyword, page: page + 1, batch })
      }
    },
    retry: () => setReloadCount((count) => count + 1),
  }
}
