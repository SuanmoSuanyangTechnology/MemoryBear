// #2782 consumes the managed Chunk v1 view in the document detail.
import { request } from '@/utils/request'

export type ChunkIndexStatus = 'pending' | 'indexing' | 'done' | 'failed' | 'not_required'
export type ChunkContent = string | { question: string; answer: string }

export interface DocumentChunkView {
  chunk_id: string
  chunk_type: 'chunk' | 'parent' | 'child' | 'source' | 'qa' | null
  parent_id: string | null
  content: string
  question: string | null
  answer: string | null
  index_status: ChunkIndexStatus
  children: DocumentChunkView[] | null
}

interface ChunkPage {
  items: DocumentChunkView[]
  page: {
    page: number
    pagesize: number
    total: number
    has_next: boolean
  }
}

// 追加使用已有文档入口，独立于新建 QA 文档和 Wiki FAQ 导入。
export const appendDocumentQa = (kbId: string, documentId: string, file: File) => {
  const form = new FormData()
  form.append('file', file)
  return request.uploadFile<{ task_id: string }>(
    `/chunks/${encodeURIComponent(kbId)}/${encodeURIComponent(documentId)}/import_qa`,
    form,
  )
}

const path = (kbId: string, documentId: string) =>
  `/chunks/v1/${encodeURIComponent(kbId)}/${encodeURIComponent(documentId)}`

export const listManagedChunks = (
  kbId: string,
  documentId: string,
  query: { page: number; pagesize: number; keywords?: string },
  signal?: AbortSignal,
) => request.get<ChunkPage>(`${path(kbId, documentId)}/chunks`, query, { signal })

export const readManagedChunk = (kbId: string, documentId: string, id: string, signal?: AbortSignal) =>
  request.get<DocumentChunkView>(`${path(kbId, documentId)}/${encodeURIComponent(id)}`, undefined, {
    signal,
  })

export const addManagedChunk = (
  kbId: string,
  documentId: string,
  data: { content: ChunkContent; chunk_type: 'chunk' | 'child' | 'qa'; parent_id?: string },
  requestId?: string,
) => request.post<DocumentChunkView>(`${path(kbId, documentId)}/chunk`, data, {
  params: { request_id: requestId },
})

export const editManagedChunk = (
  kbId: string, documentId: string, id: string, content: ChunkContent,
) => request.put<DocumentChunkView>(`${path(kbId, documentId)}/${encodeURIComponent(id)}`, { content })

export const removeManagedChunk = (kbId: string, documentId: string, id: string) =>
  request.delete<{ chunk_id: string; index_status: ChunkIndexStatus }>(
    `${path(kbId, documentId)}/${encodeURIComponent(id)}`,
  )
