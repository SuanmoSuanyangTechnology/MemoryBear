import { useNavigate } from 'react-router-dom';
import { usePermission } from '@/hooks/usePermission';
import { useCallback, useMemo } from 'react';
import { App, Button, Divider, Flex } from 'antd';
import copy from 'copy-to-clipboard';
import { useTranslation } from 'react-i18next';

import { formatDateTime, formatFileSize } from '@/utils/format';
import type { BreadcrumbItem } from '@/hooks/useBreadcrumbManager';
import type { V1ChunkItem, V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';
import { isDocumentParsing, isQaDocument } from '@/views/KnowledgeBase/typesDocumentV1';
import DocumentChunkList from '../../../DocumentChunkList';
import DocumentMetadata from '../../../DocumentMetadata';
import InfoPanel, { type InfoItem } from '../../../InfoPanel';
import RbAlert from '@/components/RbAlert';

interface DocumentInfoSidebarProps {
  detail: V1DocumentsItem;
  documentId: string;
  knowledgeBaseId: string;
  folderPath?: BreadcrumbItem[];
  chunks: V1ChunkItem[];
  chunkTotal: number;
  chunkHasMore: boolean;
  chunkLoading: boolean;
  isParentChildMode: boolean;
  keywords?: string;
  onSearch: (value?: string) => void;
  onLoadMore: () => void;
  onEditChunk: (item: V1ChunkItem, index: number) => void;
  onInsertChunk: (parentChunkId?: string) => void;
  /** Create a child chunk under the given parent chunk. */
  onInsertChildChunk: (parentId: string, content: string) => Promise<void>;
  /** Refresh the chunk list after deletion. */
  refresh?: () => void;
  /** Whether the current user can edit/insert/delete chunks. */
  canEditChunk?: boolean;
}

/** Right sidebar of the detail drawer: document info, metadata and chunk list. */
const DocumentInfoSidebar = ({
  detail,
  documentId,
  knowledgeBaseId,
  folderPath,
  chunks,
  chunkTotal,
  chunkHasMore,
  chunkLoading,
  isParentChildMode,
  keywords,
  onSearch,
  onLoadMore,
  onEditChunk,
  onInsertChunk,
  onInsertChildChunk,
  refresh,
  canEditChunk,
}: DocumentInfoSidebarProps) => {
  const { t } = useTranslation();
  const { message } = App.useApp();

  const isQa = isQaDocument(detail);
  const isParsing = isDocumentParsing(detail);
  const navigate = useNavigate();
  const { hasAction } = usePermission();

  const handleCopy = useCallback((value?: string) => {
    if (!value) return;
    copy(value);
    message.success(t('common.copySuccess'));
  }, [message, t]);

  const directory = folderPath && folderPath.length > 0
    ? folderPath.map((item) => item.name).join(' / ')
    : t('knowledgeBase.allFiles');

  const statusInfo = useMemo(() => {
    if (detail.run === 0 && typeof detail.progress === 'number' && detail.progress < 0) {
      return { text: t('knowledgeBase.failed'), dotClass: 'rb:bg-[#FF5D34]' };
    }
    if (detail.progress === 1) {
      return { text: t('knowledgeBase.completed'), dotClass: 'rb:bg-[#369F21]' };
    }
    if (detail.progress === 0) {
      return { text: t('knowledgeBase.pending'), dotClass: 'rb:bg-[#FF8A4C]' };
    }
    return { text: t('knowledgeBase.processing'), dotClass: 'rb:bg-[#155EEF]' };
  }, [detail, t]);

  const infoItems = useMemo<InfoItem[]>(() => [
    {
      key: 'file_name',
      label: t('knowledgeBase.fileName'),
      value: <span onClick={() => handleCopy(detail.file_name)} className="rb:cursor-pointer">{detail.file_name || '-'}</span>,
      fullWidth: true,
    },
    {
      key: 'id',
      label: t('knowledgeBase.documentId'),
      value: <span onClick={() => handleCopy(detail.id)} className="rb:cursor-pointer">{detail.id}</span>,
    },
    {
      key: 'file_ext',
      label: t('knowledgeBase.documentType'),
      value: detail.file_ext ? (
        <span className="rb:inline-flex rb:items-center rb:rounded-md rb:bg-[#F2F4F7] rb:px-2 rb:py-0.5 rb:text-[12px] rb:font-semibold rb:leading-4.5 rb:text-[#344054]">
          {detail.file_ext.replace(/^\./, '').toUpperCase()}
        </span>
      ) : '-',
    },
    {
      key: 'file_size',
      label: t('knowledgeBase.fileSize'),
      value: formatFileSize(detail.file_size),
    },
    {
      key: 'directory',
      label: t('knowledgeBase.documentDirectory'),
      value: directory,
    },
    {
      key: 'status',
      label: t('knowledgeBase.status'),
      value: (
        <Flex align="center" gap={6}>
          <span className={`rb:size-1.5 rb:shrink-0 rb:rounded-full ${statusInfo.dotClass}`} />
          <span>{statusInfo.text}</span>
        </Flex>
      ),
    },
    {
      key: 'chunk_num',
      label: t('knowledgeBase.chunkCount'),
      value: isParsing ? '—' : (detail.chunk_num ?? 0),
    },
    {
      key: 'created_at',
      label: t('knowledgeBase.created_at'),
      value: formatDateTime(detail.created_at, 'YYYY-MM-DD HH:mm:ss'),
    },
  ], [detail, directory, handleCopy, isParsing, statusInfo, t]);

  return (
    <Flex vertical className="rb:h-full rb:min-h-0 rb:overflow-hidden">
      <div id="documentDetailChunkScroll" className="rb:flex-1 rb:overflow-y-auto rb:p-4!">
        {isQa && (
          <RbAlert color="orange" className="rb:mb-3!">
            <Flex vertical gap={0.5} className="rb:min-w-0 rb:flex-1">
              <strong className="rb:text-[13px] rb:font-semibold rb:leading-5 rb:text-[#7A2E0E]">
                {t('knowledgeBase.legacyQaNoticeTitle')}
              </strong>
              <span className="rb:text-[12px] rb:leading-4 rb:text-[#5B6167]">
                {t('knowledgeBase.legacyQaNoticeDesc')}
              </span>
            </Flex>
            {hasAction('business.knowledge:create') && (
              <Button type="link" size="small" className="rb:shrink-0 rb:!px-0"
                onClick={() => navigate('/knowledge-base', { state: { createQa: true } })}>
                {t('knowledgeBase.goCreateQaKb')}
              </Button>
            )}
          </RbAlert>
        )}
        <InfoPanel
          title={t('knowledgeBase.basicInfo')}
          items={infoItems}
          columns={2}
          size="small"
          titleClassName="rb:text-base! rb:font-semibold! rb:text-gray-800! rb:mb-4!"
        />
        <Divider className="rb:my-4!" />
        <DocumentMetadata documentId={documentId} knowledgeBaseId={knowledgeBaseId} />
        <Divider className="rb:my-4!" />

        <DocumentChunkList
          chunks={chunks}
          chunkTotal={chunkTotal}
          chunkHasMore={chunkHasMore}
          chunkLoading={chunkLoading}
          isParentChildMode={isParentChildMode}
          isParsing={isParsing}
          isQa={isQa}
          keywords={keywords}
          knowledgeBaseId={knowledgeBaseId}
          documentId={documentId}
          scrollableTarget="documentDetailChunkScroll"
          onSearch={onSearch}
          onLoadMore={onLoadMore}
          onEditChunk={onEditChunk}
          onInsertChunk={onInsertChunk}
          onInsertChildChunk={onInsertChildChunk}
          refresh={refresh}
          canEdit={canEditChunk}
        />
      </div>
    </Flex>
  );
};

export default DocumentInfoSidebar;
