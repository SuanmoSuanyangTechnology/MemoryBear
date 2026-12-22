import { useCallback, useEffect, useRef, useState } from 'react';
import { App } from 'antd';
import { useTranslation } from 'react-i18next';

import { getDocumentChunkListV1 } from '@/api/knowledgeBaseV1';
import { getDocumentDetailV1 } from '@/api/knowledgeBaseDocument';
import type { V1ChunkItem, V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';

interface UseDocumentDetailParams {
  documentId?: string;
  knowledgeBaseId: string;
  enabled: boolean;
  keywords?: string;
}

/** Loads document detail, preview URL and paginated v1 chunks for the detail drawer. */
const useDocumentDetail = ({ documentId, knowledgeBaseId, enabled, keywords }: UseDocumentDetailParams) => {
  const { message } = App.useApp();
  const { t } = useTranslation();
  const [detail, setDetail] = useState<V1DocumentsItem | null>(null);
  const [fileUrl, setFileUrl] = useState('');
  const [detailLoading, setDetailLoading] = useState(false);
  const [chunks, setChunks] = useState<V1ChunkItem[]>([]);
  const [chunkTotal, setChunkTotal] = useState(0);
  const [chunkHasMore, setChunkHasMore] = useState(false);
  const [chunkLoading, setChunkLoading] = useState(false);
  const chunkPageRef = useRef(1);

  const loadDetail = useCallback(() => {
    if (!documentId) return;
    setDetailLoading(true);
    getDocumentDetailV1(documentId)
      .then((response) => {
        setDetail(response);
        setFileUrl(`${window.location.origin}/api/files/${response.file_id}?original=true`);
      })
      .catch(() => message.error(t('common.loadFailed')))
      .finally(() => setDetailLoading(false));
  }, [documentId, message, t]);

  useEffect(() => {
    if (!enabled || !documentId) {
      setDetail(null);
      setFileUrl('');
      setChunks([]);
      setChunkTotal(0);
      setChunkHasMore(false);
      return;
    }
    loadDetail();
  }, [enabled, documentId, loadDetail]);

  const loadChunks = useCallback((pageNum: number, append: boolean) => {
    if (!documentId || detail?.progress !== 1) return;
    setChunkLoading(true);
    getDocumentChunkListV1(knowledgeBaseId, documentId, {
      keywords: keywords || undefined,
      page: pageNum,
      pagesize: 20,
    })
      .then((response) => {
        const items = Array.isArray(response?.items) ? response.items : [];
        setChunks((previous) => append ? [...previous, ...items] : items);
        setChunkTotal(response?.page?.total ?? 0);
        setChunkHasMore(Boolean(response?.page?.has_next ?? response?.page?.hasnext));
        chunkPageRef.current = pageNum;
      })
      .catch(() => message.error(t('common.loadFailed')))
      .finally(() => setChunkLoading(false));
  }, [documentId, detail, knowledgeBaseId, keywords, message, t]);

  useEffect(() => {
    if (detail?.progress === 1) {
      chunkPageRef.current = 1;
      loadChunks(1, false);
    }
  }, [detail, keywords, loadChunks]);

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
    reloadDetail: loadDetail,
  };
};

export default useDocumentDetail;
