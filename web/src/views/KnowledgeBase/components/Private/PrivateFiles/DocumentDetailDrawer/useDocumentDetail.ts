import { useCallback, useEffect, useRef, useState } from 'react';
import { App } from 'antd';
import { useTranslation } from 'react-i18next';

import { getDocumentChunkList } from '@/api/knowledgeBase';
import { getDocumentDetailV1 } from '@/api/knowledgeBaseDocument';
import type { RecallTestData, RecallTestMetadata } from '@/views/KnowledgeBase/types';
import type { V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';

interface ChunkItem {
  page_content?: string;
  content?: string;
  metadata?: Record<string, unknown>;
  children?: RecallTestData[];
}

interface ChunkPage {
  page?: number;
  total?: number;
  has_next?: boolean;
  hasnext?: boolean;
}

interface ChunkListResponse {
  items?: ChunkItem[];
  page?: ChunkPage;
}

interface UseDocumentDetailParams {
  documentId?: string;
  knowledgeBaseId: string;
  enabled: boolean;
  keywords?: string;
}

/** Loads document detail, preview URL and paginated chunks for the detail drawer. */
const useDocumentDetail = ({ documentId, knowledgeBaseId, enabled, keywords }: UseDocumentDetailParams) => {
  const { message } = App.useApp();
  const { t } = useTranslation();
  const [detail, setDetail] = useState<V1DocumentsItem | null>(null);
  const [fileUrl, setFileUrl] = useState('');
  const [detailLoading, setDetailLoading] = useState(false);
  const [chunks, setChunks] = useState<RecallTestData[]>([]);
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
        setFileUrl(`${window.location.origin}/api/files/${response.file_id}`);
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
    getDocumentChunkList({
      kb_id: knowledgeBaseId,
      document_id: documentId,
      keywords: keywords || undefined,
      page: pageNum,
      pagesize: 20,
    })
      .then((response) => {
        const items = (response as ChunkListResponse).items ?? [];
        const formatted: RecallTestData[] = items.map((item) => ({
          page_content: item.page_content || item.content || '',
          vector: null,
          metadata: {
            doc_id: (item.metadata?.doc_id as string) || '',
            file_id: (item.metadata?.file_id as string) || detail?.file_id || '',
            file_name: (item.metadata?.file_name as string) || detail?.file_name || '',
            file_created_at: (item.metadata?.file_created_at as string) || '',
            document_id: (item.metadata?.document_id as string) || documentId,
            knowledge_id: (item.metadata?.knowledge_id as string) || knowledgeBaseId,
            sort_id: (item.metadata?.sort_id as number) || 0,
            score: null,
            status: item.metadata?.status as number | undefined,
          } as RecallTestMetadata,
          children: item.children ?? [],
        }));
        setChunks((previous) => append ? [...previous, ...formatted] : formatted);
        setChunkTotal((response as ChunkListResponse).page?.total ?? 0);
        setChunkHasMore(Boolean((response as ChunkListResponse).page?.has_next ?? (response as ChunkListResponse).page?.hasnext));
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
