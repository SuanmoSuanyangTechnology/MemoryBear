import { forwardRef, useCallback, useImperativeHandle, useRef, useState } from 'react';
import { App, Button, Flex, Spin, Switch } from 'antd';
import { DownloadOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { usePermission } from '@/hooks/usePermission';

import { downloadFile } from '@/api/knowledgeBase';
import { patchDocumentStatusV1 } from '@/api/knowledgeBaseDocument';
import { createDocumentChunkV1, updateDocumentChunkV1 } from '@/api/knowledgeBaseV1';
import DocumentPreview from '@/components/DocumentPreview';
import RbDrawer from '@/components/RbDrawer';
import Tag from '@/components/Tag';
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
  liveRows?: ReadonlyMap<string, V1DocumentsItem>;
}

/** Full-screen detail drawer: file preview on the left, document info/metadata/chunks on the right. */
const DocumentDetailDrawer = forwardRef<DocumentDetailDrawerRef, DocumentDetailDrawerProps>(({
  knowledgeBaseId,
  onStatusChange,
  liveRows,
}, ref) => {
  const { t } = useTranslation();
  const { message: messageApi } = App.useApp();
  const { hasAction } = usePermission();
  const canUpdateChunk = hasAction('business.knowledge:chunk_update');
  const canDownload = hasAction('business.knowledge:download');
  const canSaveConfig = hasAction('business.knowledge:save_config');
  const [visible, setVisible] = useState(false);
  const [statusLoading, setStatusLoading] = useState(false);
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
  } = useDocumentDetail({
    documentId, knowledgeBaseId, enabled: visible, keywords,
    processing: documentId ? liveRows?.get(documentId)?.processing_state : undefined,
  });

  const live = documentId ? liveRows?.get(documentId) : undefined;
  const selected = detail?.id === documentId ? detail : activeDocument;
  const currentDocument = selected && live ? {
    ...selected,
    processing_state: live.processing_state,
    progress: live.progress,
    run: live.run,
    chunk_num: live.chunk_num,
  } : selected;
  const isParentChildMode = Boolean(currentDocument?.parent_child_mode);
  // Legacy Q&A documents are read-only: chunk editing/inserting is disabled.
  const isQa = isQaDocument(currentDocument);

  const handleStatusChange = useCallback((checked: boolean) => {
    if (!documentId || !canSaveConfig || statusLoading) return;
    setStatusLoading(true);
    patchDocumentStatusV1(documentId, checked ? 1 : 0)
      .then((res) => {
        // PATCH status response has no processing_state; keep the current processing state.
        setDetail((previous) => (previous
          ? { ...previous, ...res, processing_state: previous.processing_state }
          : res));
        messageApi.success(t(checked ? 'knowledgeBase.documentStatus.enableSuccess' : 'knowledgeBase.documentStatus.disableSuccess'));
        onStatusChange?.();
      })
      .catch(() => {
        messageApi.error(t('knowledgeBase.documentStatus.updateFailed'));
      })
      .finally(() => setStatusLoading(false));
  }, [canSaveConfig, documentId, messageApi, onStatusChange, setDetail, statusLoading, t]);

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
    // Legacy Q&A documents are read-only: chunks cannot be added.
    if (!documentId || !canUpdateChunk || isQa) return;
    insertModalRef.current?.handleOpen(documentId, undefined, undefined, parentChunkId);
  };

  const handleEditChunk = (item: V1ChunkItem, index: number) => {
    // Legacy Q&A documents are read-only: chunks cannot be edited.
    if (!documentId || !canUpdateChunk || isQa) return;
    const chunkId = String(item.chunk_id || item.metadata?.doc_id || index);
    insertModalRef.current?.handleOpen(documentId, item.content || item.page_content, chunkId);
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
        width="1180px"
        title={currentDocument ? (
          <Flex align="center" justify="space-between" gap={24} className="rb:w-full rb:min-w-0 rb:overflow-hidden!">
            <Flex align="center" gap={8} className="rb:min-w-0 rb:flex-1">
              <div className={['rb:size-7 rb:shrink-0 rb:bg-cover', getFileIconClassByExtension(currentDocument.file_ext, currentDocument.file_name)].join(' ')} />
              <Flex vertical gap={4} align="flex-start" className="rb:min-w-0 rb:flex-1">
                <span title={currentDocument.file_name} className="rb:block rb:w-full rb:min-w-0 rb:truncate rb:text-base rb:font-medium">{currentDocument.file_name}</span>
                {isQa && (
                  <Tag color="warning" circle size="small" className="rb:shrink-0">
                    {t('knowledgeBase.legacyQaReadOnly')}
                  </Tag>
                )}
              </Flex>
            </Flex>
            <Flex align="center" gap={8} className="rb:shrink-0">
              {canSaveConfig && (
                <Switch
                  checkedChildren={t('common.enable')}
                  unCheckedChildren={t('common.disable')}
                  checked={currentDocument.status === 1}
                  loading={statusLoading}
                  onChange={handleStatusChange}
                />
              )}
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
        classNames={{
          header: 'rb:min-w-0! rb:[&_.ant-drawer-header-title]:min-w-0! rb:[&_.ant-drawer-title]:flex-1! rb:[&_.ant-drawer-title]:min-w-0!',
        }}
        destroyOnHidden={true}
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
                  key={fileUrl}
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
        onInsert={handleInsertContent}
        onSuccess={reloadChunks}
      />
    </>
  );
});

export default DocumentDetailDrawer;
