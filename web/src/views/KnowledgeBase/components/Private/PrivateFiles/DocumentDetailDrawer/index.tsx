import { forwardRef, useCallback, useImperativeHandle, useRef, useState } from 'react';
import { App, Button, Flex, Spin, Switch } from 'antd';
import { DownloadOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { usePermission } from '@/hooks/usePermission';

import { downloadFile, updateDocument } from '@/api/knowledgeBase';
import { createDocumentChunkV1, updateDocumentChunkV1 } from '@/api/knowledgeBaseV1';
import DocumentPreview from '@/components/DocumentPreview';
import RbDrawer from '@/components/RbDrawer';
import { getFileIconClassByExtension } from '@/utils/fileIcon';
import type { BreadcrumbItem } from '@/hooks/useBreadcrumbManager';
import type { V1ChunkItem, V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';
import { isQaDocument } from '@/views/KnowledgeBase/typesDocumentV1';
import InsertModal, { type InsertModalRef } from '../../../InsertModal';
import DocumentInfoSidebar from './DocumentInfoSidebar';
import useDocumentDetail from './useDocumentDetail';

export interface DocumentDetailDrawerRef {
  handleOpen: (document: V1DocumentsItem, folderPath?: BreadcrumbItem[]) => void;
}

interface DocumentDetailDrawerProps {
  knowledgeBaseId: string;
  onStatusChange?: () => void;
}

/** Full-screen detail drawer: file preview on the left, document info/metadata/chunks on the right. */
const DocumentDetailDrawer = forwardRef<DocumentDetailDrawerRef, DocumentDetailDrawerProps>(({
  knowledgeBaseId,
  onStatusChange,
}, ref) => {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const { hasAction } = usePermission();
  const canUpdateChunk = hasAction('business.knowledge:chunk_update');
  const canDownload = hasAction('business.knowledge:download');
  const [visible, setVisible] = useState(false);
  const [activeDocument, setActiveDocument] = useState<V1DocumentsItem | null>(null);
  const [folderPath, setFolderPath] = useState<BreadcrumbItem[]>([]);
  const [keywords, setKeywords] = useState<string | undefined>(undefined);
  const insertModalRef = useRef<InsertModalRef>(null);
  const documentId = activeDocument?.id;

  useImperativeHandle(ref, () => ({
    handleOpen: (document, folderPath) => {
      setActiveDocument(document);
      setFolderPath(folderPath ?? []);
      setKeywords(undefined);
      setVisible(true);
    },
  }));

  const {
    detail,
    fileUrl,
    detailLoading,
    chunks,
    chunkTotal,
    chunkHasMore,
    chunkLoading,
    setDetail,
    loadMoreChunks,
    reloadChunks,
  } = useDocumentDetail({ documentId, knowledgeBaseId, enabled: visible, keywords });

  const currentDocument = detail ?? activeDocument;
  const isParentChildMode = Boolean(currentDocument?.parent_child_mode);
  // Legacy Q&A document: Q&A pairs are editable/addable; the header shows "Export Q&A pairs" and "Create a Q&A knowledge base".
  const isQa = isQaDocument(currentDocument);
  // Force QA documents to open InsertModal in Q&A mode.
  const parserMode = isQa ? 1 : (currentDocument?.processing_configuration?.qa?.questions_per_chunk ?? 0);

  const handleStatusChange = useCallback((checked: boolean) => {
    if (!documentId) return;
    updateDocument(documentId, { status: checked ? 1 : 0 })
      .then((res) => {
        setDetail(res as unknown as V1DocumentsItem)
        onStatusChange?.();
      })
      .catch(() => message.error(t('common.loadFailed')));
  }, [documentId, message, setDetail, onStatusChange, t]);

  // Download original file: always return the original file (original=true).
  const handleDownload = () => {
    if (!currentDocument) return;
    downloadFile(currentDocument.file_id, currentDocument.file_name, true);
  };

  // Export Q&A pairs: export the current Q&A content as CSV (original=false).
  const handleExportQa = () => {
    if (!currentDocument) return;
    const csvName = `${currentDocument.file_name.replace(/\.[^.]+$/, '')}.csv`;
    downloadFile(currentDocument.file_id, csvName, false);
  };

  const handleInsert = (parentChunkId?: string) => {
    if (!documentId || !canUpdateChunk) return;
    insertModalRef.current?.handleOpen(documentId, undefined, undefined, parentChunkId);
  };

  const handleEditChunk = (item: V1ChunkItem, index: number) => {
    if (!documentId || !canUpdateChunk) return;
    const chunkId = String(item.chunk_id || item.metadata?.doc_id || index);
    // Q&A chunks are passed in Q/A format so InsertModal parses them and enters Q&A edit mode.
    const initialContent = isQa
      ? `Q: ${item.question || item.content || ''}\n A: ${item.answer || ''}`
      : (item.content || item.page_content);
    const chunkType = isQa ? 'qa' : (item.chunk_type || undefined);
    insertModalRef.current?.handleOpen(documentId, initialContent, chunkId, undefined, chunkType);
  };

  const handleInsertContent = useCallback((_docId: string, content: string | Record<string, string>, chunkId?: string, parentChunkId?: string) => {
    if (!documentId) return Promise.resolve(false);
    if (chunkId) {
      return updateDocumentChunkV1(knowledgeBaseId, documentId, chunkId, { content })
        .then(() => {
          reloadChunks();
          return true;
        })
        .catch(() => false);
    }
    return createDocumentChunkV1(knowledgeBaseId, documentId, {
      content,
      chunk_type: isQa ? 'qa' : (parentChunkId ? 'child' : isParentChildMode ? 'parent' : undefined),
      parent_id: parentChunkId,
    })
      .then(() => {
        reloadChunks();
        return true;
      })
      .catch(() => false);
  }, [documentId, isParentChildMode, isQa, knowledgeBaseId, reloadChunks]);

  const handleInsertChildChunk = useCallback((parentId: string, content: string) => {
    if (!documentId) return Promise.reject(new Error('documentId required'));
    return createDocumentChunkV1(knowledgeBaseId, documentId, {
      content,
      chunk_type: 'child',
      parent_id: parentId,
    }).then(() => {
      reloadChunks();
    });
  }, [documentId, knowledgeBaseId, reloadChunks]);

  return (
    <>
      <RbDrawer
        open={visible}
        onClose={() => setVisible(false)}
        width="calc(100vw - 220px)"
        title={currentDocument ? (
          <Flex align="center" justify="space-between" gap={12} className="rb:shrink-0">
              <Flex align="center" gap={8} className="rb:min-w-0">
                <div className={['rb:size-5 rb:shrink-0 rb:bg-cover', getFileIconClassByExtension(currentDocument.file_ext, currentDocument.file_name)].join(' ')} />
                <span className="rb:truncate rb:text-base rb:font-medium">{currentDocument.file_name}</span>
                {isQa && (
                  <span className="rb:shrink-0 rb:rounded-full rb:bg-[#FFF7ED] rb:px-1.5 rb:py-0.5 rb:text-[11px] rb:font-medium rb:leading-5 rb:text-[#B54708]">
                    {t('knowledgeBase.legacyQaReadOnly')}
                  </span>
                )}
              </Flex>
              <Flex align="center" gap={8}>
                <Switch
                  checkedChildren={t('common.enable')}
                  unCheckedChildren={t('common.disable')}
                  checked={currentDocument.status === 1}
                  onChange={handleStatusChange}
                />
                {canDownload && isQa && (
                  <Button icon={<DownloadOutlined />} onClick={handleExportQa}>
                    {t('knowledgeBase.exportQaPairs')}
                  </Button>
                )}
                {canDownload && (
                  <Button icon={<DownloadOutlined />} onClick={handleDownload}>
                    {t('knowledgeBase.downloadOriginalFile')}
                  </Button>
                )}
              </Flex>
            </Flex>
        ) : null}
        className="rb:document-detail-drawer"
      >
        {currentDocument && (
          <Flex className="rb:h-full rb:min-h-0 rb:overflow-hidden">
            <div className="rb:w-[58%] rb:h-full rb:min-w-0 rb:border-r rb:border-gray-200 rb:bg-gray-100">
              {detailLoading && (
                <Flex align="center" justify="center" className="rb:h-full">
                  <Spin size="large" />
                </Flex>
              )}
              {!detailLoading && fileUrl && (
                <DocumentPreview
                  fileUrl={fileUrl}
                  fileName={currentDocument.file_name}
                  fileExt={currentDocument.file_ext}
                  height="100%"
                />
              )}
            </div>
            <div className="rb:w-[42%] rb:h-full rb:min-w-0">
              <DocumentInfoSidebar
                detail={currentDocument}
                documentId={documentId || ''}
                knowledgeBaseId={knowledgeBaseId}
                folderPath={folderPath}
                canEditChunk={canUpdateChunk}
                chunks={chunks}
                chunkTotal={chunkTotal}
                chunkHasMore={chunkHasMore}
                chunkLoading={chunkLoading}
                isParentChildMode={isParentChildMode}
                keywords={keywords}
                onSearch={setKeywords}
                onLoadMore={loadMoreChunks}
                onEditChunk={handleEditChunk}
                onInsertChunk={handleInsert}
                onInsertChildChunk={handleInsertChildChunk}
                refresh={reloadChunks}
              />
            </div>
          </Flex>
        )}
      </RbDrawer>
      <InsertModal
        ref={insertModalRef}
        isParentChildMode={isParentChildMode}
        parserMode={parserMode}
        defaultQaMode={isQa}
        onInsert={handleInsertContent}
        onSuccess={reloadChunks}
      />
    </>
  );
});

export default DocumentDetailDrawer;
