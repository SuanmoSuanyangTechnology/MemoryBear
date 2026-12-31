import { useCallback, useEffect, useRef, useState } from 'react';
import { getDocumentChunkListV1 } from '@/api/knowledgeBaseV1';
import { getDocumentDetailV1 } from '@/api/knowledgeBaseDocument';
import { isDocumentParsing } from '@/views/KnowledgeBase/typesDocumentV1';
import { mediaGroup } from '../../../../modelOptions';
import { isPostprocessActive } from '../documentStatus';
import type { V1ChunkItem, V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';

interface UseDocumentDetailParams {
  documentId?: string;
  knowledgeBaseId: string;
  enabled: boolean;
  keywords?: string;
  processing?: V1DocumentsItem['processing_state'];
}

/** Loads document detail, preview URL and paginated v1 chunks for the detail drawer. */
const useDocumentDetail = ({ documentId, knowledgeBaseId, enabled, keywords, processing }: UseDocumentDetailParams) => {
  const { current: requests } = useRef({ detail: 0, chunks: 0 });
  const [detail, setDetail] = useState<V1DocumentsItem | null>(null);
  const fileUrl = enabled && detail?.id === documentId && detail?.file_id
    ? `${window.location.origin}/api/files/${detail.file_id}?original=true`
    : '';
  const [detailLoading, setDetailLoading] = useState(false);
  const [chunks, setChunks] = useState<V1ChunkItem[]>([]);
  const [chunkTotal, setChunkTotal] = useState(0);
  const [chunkHasMore, setChunkHasMore] = useState(false);
  const [chunkLoading, setChunkLoading] = useState(false);
  const chunkPageRef = useRef(1);

  const loadDetail = useCallback((silent = false) => {
    if (!documentId || !enabled) return;
    const request = ++requests.detail;
    if (!silent) setDetailLoading(true);
    getDocumentDetailV1(documentId)
      .then((response) => {
        if (requests.detail !== request) return;
        setDetail(response);
      })
      .catch(() => undefined) // Request errors are reported by the shared interceptor.
      .finally(() => { if (request === requests.detail) setDetailLoading(false); });
  }, [documentId, enabled, requests]);

  useEffect(() => {
    setDetail(null);
    setChunks([]);
    setChunkTotal(0);
    setChunkHasMore(false);
    setChunkLoading(false);
    loadDetail();
    return () => {
      requests.detail++;
      requests.chunks++;
    };
  }, [loadDetail, requests]);

  useEffect(() => {
    if (processing || !enabled || !detail || detail.id !== documentId) return undefined;
    const stillParsing = isDocumentParsing(detail);
    const postprocessActive = isPostprocessActive(detail);
    // Media documents keep polling through the legacy progress lifecycle even without processing_state.
    const legacyMediaParsing = mediaGroup(detail.file_name)
      && !detail.processing_state
      && detail.run !== 2
      && typeof detail.progress === 'number'
      && detail.progress >= 0
      && detail.progress < 1;
    if (!stillParsing && !postprocessActive && !legacyMediaParsing) return undefined;
    const timer = window.setTimeout(() => loadDetail(true), 4000);
    return () => window.clearTimeout(timer);
  }, [enabled, detail, documentId, loadDetail, processing]);

  const lastStatus = useRef<string>();
  useEffect(() => {
    const status = enabled ? processing?.document_status : undefined;
    if (status === 'completed' && lastStatus.current && lastStatus.current !== status) loadDetail(true);
    lastStatus.current = status;
  }, [enabled, processing?.document_status, loadDetail]);

  const loadChunks = useCallback((pageNum: number, append: boolean) => {
    if (!enabled || !documentId || detail?.id !== documentId) return;
    const ready = detail.processing_state
      ? detail.processing_state.document_status === 'completed'
      : detail.progress === 1;
    if (!mediaGroup(detail.file_name) && !ready) return;
    const request = ++requests.chunks;
    setChunkLoading(true);
    getDocumentChunkListV1(knowledgeBaseId, documentId, {
      keywords: keywords || undefined,
      page: pageNum,
      pagesize: 20,
    })
      .then((response) => {
        if (request !== requests.chunks) return;
        const items = Array.isArray(response?.items) ? response.items : [];
        setChunks((previous) => append ? [...previous, ...items] : items);
        setChunkTotal(response?.page?.total ?? 0);
        setChunkHasMore(Boolean(response?.page?.has_next ?? response?.page?.hasnext));
        chunkPageRef.current = pageNum;
      })
      .catch(() => undefined) // Keep the original preview and any already loaded pages.
      .finally(() => { if (request === requests.chunks) setChunkLoading(false); });
  }, [documentId, enabled, detail, knowledgeBaseId, keywords, requests]);

  useEffect(() => {
    if (detail) {
      chunkPageRef.current = 1;
      loadChunks(1, false);
      return () => { requests.chunks++; };
    }
  }, [detail, keywords, loadChunks, requests]);

  const loadMoreChunks = useCallback(() => {
    if (!chunkHasMore || chunkLoading) return;
    const nextPage = chunkPageRef.current + 1;
    loadChunks(nextPage, true);
  }, [chunkHasMore, chunkLoading, loadChunks]);

  return {
    detail,
    fileUrl,
    detailLoading,
    chunks,
    chunkTotal,
    chunkHasMore,
    chunkLoading,
    setDetail,
    loadMoreChunks,
    reloadChunks: () => loadChunks(1, false),
  };
};

export default useDocumentDetail;
