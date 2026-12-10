import { useCallback, useMemo, useState } from 'react';
import { App, Button, Divider, Flex, Input, Modal, Skeleton, Tooltip } from 'antd';
import { BranchesOutlined, DeleteOutlined, EditOutlined, PlusOutlined } from '@ant-design/icons';
import copy from 'copy-to-clipboard';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import InfiniteScroll from 'react-infinite-scroll-component';

import SearchInput from '@/components/SearchInput';
import RbMarkdown from '@/components/Markdown';
import { formatDateTime, formatFileSize } from '@/utils/format';
import { deleteDocumentChunk } from '@/api/knowledgeBase';
import type { BreadcrumbItem } from '@/hooks/useBreadcrumbManager';
import type { RecallTestData } from '@/views/KnowledgeBase/types';
import type { V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';
import DocumentMetadata from '../../../DocumentMetadata';
import InfoPanel, { type InfoItem } from '../../../InfoPanel';

/** Flattened chunk entry: a non-null `parent` means this entry is a child chunk. */
interface FlatChunk {
  item: RecallTestData;
  parent?: RecallTestData;
}

interface DocumentInfoSidebarProps {
  detail: V1DocumentsItem;
  documentId: string;
  knowledgeBaseId: string;
  folderPath?: BreadcrumbItem[];
  chunks: RecallTestData[];
  chunkTotal: number;
  chunkHasMore: boolean;
  chunkLoading: boolean;
  isParentChildMode: boolean;
  keywords?: string;
  onSearch: (value?: string) => void;
  onLoadMore: () => void;
  onEditChunk: (item: RecallTestData, index: number) => void;
  onInsertChunk: (parentChunkId?: string) => void;
  /** Create a child chunk under the given parent chunk. */
  onInsertChildChunk: (parentId: string, content: string) => Promise<void>;
  /** Refresh the chunk list after deletion. */
  refresh?: () => void;
}

/** Right sidebar of the detail drawer: document info, metadata and editable chunk list. */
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
}: DocumentInfoSidebarProps) => {
  const { t } = useTranslation();
  const { modal, message } = App.useApp();
  const [expandedChunks, setExpandedChunks] = useState<Record<string, boolean>>({});
  const [parentView, setParentView] = useState<{ id: string; content: string; childIndex: number } | null>(null);
  const [addChildTarget, setAddChildTarget] = useState<{ id: string } | null>(null);
  const [childContent, setChildContent] = useState('');
  const [childSubmitting, setChildSubmitting] = useState(false);

  const handleCopy = useCallback((value?: string) => {
    if (!value) return;
    copy(value);
    message.success(t('common.copySuccess'));
  }, [message, t]);

  const directory = folderPath && folderPath.length > 0
    ? folderPath.map((item) => item.name).join(' / ')
    : t('knowledgeBase.allFiles');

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
      value: detail.file_ext || '-',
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
      value: detail.run === 0 && typeof detail.progress === 'number' && detail.progress < 0
        ? t('knowledgeBase.failed')
        : detail.progress === 1
        ? t('knowledgeBase.completed')
        : detail.progress === 0
        ? t('knowledgeBase.pending')
        : t('knowledgeBase.processing'),
    },
    {
      key: 'chunk_num',
      label: t('knowledgeBase.chunkCount'),
      value: detail.chunk_num ?? 0,
    },
    {
      key: 'created_at',
      label: t('knowledgeBase.created_at'),
      value: formatDateTime(detail.created_at, 'YYYY-MM-DD HH:mm:ss'),
    },
  ], [detail, directory, handleCopy, t]);

  /** In parent-child mode, only child chunks are shown; a parent chunk is shown only when it has no children. */
  const flatChunks = useMemo<FlatChunk[]>(() => {
    const list: FlatChunk[] = [];
    chunks.forEach((parent) => {
      const children = parent.children || [];
      if (children.length > 0) {
        children.forEach((child) => list.push({ item: child, parent }));
      } else {
        list.push({ item: parent });
      }
    });
    return list;
  }, [chunks]);

  const toggleChunk = useCallback((key: string) => {
    setExpandedChunks((prev) => ({ ...prev, [key]: !prev[key] }));
  }, []);

  const handleDeleteChunk = useCallback((item: RecallTestData, index: number) => {
    const docId = item.metadata?.doc_id;
    if (!docId) return;
    modal.confirm({
      title: t('common.confirmDeleteDesc', { name: t('knowledgeBase.fragment', { index: index + 1 }) }),
      okText: t('common.delete'),
      cancelText: t('common.cancel'),
      okType: 'danger',
      onOk: () => {
        deleteDocumentChunk(
          item.metadata?.knowledge_id || knowledgeBaseId,
          item.metadata?.document_id || documentId,
          docId,
        )
          .then(() => {
            message.success(t('common.deleteSuccess'));
            refresh?.();
          });
      },
    });
  }, [documentId, knowledgeBaseId, modal, message, refresh, t]);

  const handleAddChild = useCallback(async () => {
    if (!addChildTarget) return;
    const content = childContent.trim();
    if (!content) {
      message.warning(t('knowledgeBase.childChunkContentRequired'));
      return;
    }
    setChildSubmitting(true);
    try {
      await onInsertChildChunk(addChildTarget.id, content);
      setAddChildTarget(null);
      setChildContent('');
      message.success(t('knowledgeBase.childChunkAdded'));
    } catch {
      message.error(t('knowledgeBase.childChunkAddFailed'));
    } finally {
      setChildSubmitting(false);
    }
  }, [addChildTarget, childContent, message, onInsertChildChunk, t]);

  const renderChunkCard = (entry: FlatChunk, index: number) => {
    const { item, parent } = entry;
    const key = `chunk_${item.metadata?.doc_id || index}`;
    const isExpanded = expandedChunks[key];
    const chunkNumber = index + 1;
    const isChild = Boolean(parent);

    return (
      <article key={key} className="rb:rounded-[10px] rb:border rb:border-[#E5E6EB] rb:bg-white rb:px-3.5 rb:py-3">
        <Flex align="center" justify="space-between" gap={2}>
          <span className="rb:inline-flex rb:items-center rb:rounded-md rb:bg-[#F2F4F7] rb:px-2 rb:text-[12px] rb:font-semibold rb:leading-4.5 rb:text-[#344054]">
            {t('knowledgeBase.fragment', { index: chunkNumber })}
          </span>
          <Flex align="center" gap={0.5}>
            {isChild && parent && (
              <Tooltip title={t('knowledgeBase.viewParentContent')}>
                <Button
                  type="text"
                  size="small"
                  icon={<BranchesOutlined />}
                  aria-label={t('knowledgeBase.viewFragmentParent', { index: chunkNumber })}
                  onClick={() => setParentView({
                    id: parent.metadata?.doc_id || '',
                    content: parent.page_content || '',
                    childIndex: chunkNumber,
                  })}
                />
              </Tooltip>
            )}
            <Tooltip title={t('knowledgeBase.editChunk')}>
              <Button
                type="text"
                size="small"
                icon={<EditOutlined />}
                aria-label={t('knowledgeBase.editFragment', { index: chunkNumber })}
                onClick={() => onEditChunk(item, index)}
              />
            </Tooltip>
            <Tooltip title={t('knowledgeBase.deleteChunk')}>
              <Button
                type="text"
                size="small"
                danger
                icon={<DeleteOutlined />}
                aria-label={t('knowledgeBase.deleteFragment', { index: chunkNumber })}
                onClick={() => handleDeleteChunk(item, index)}
              />
            </Tooltip>
          </Flex>
        </Flex>

        <div className={clsx('rb:mt-2.5 rb:overflow-hidden rb:text-[13px] rb:leading-5.25 rb:text-[#272E3B]', {
          'rb:max-h-31.5': !isExpanded,
        })}>
          <RbMarkdown content={item.page_content} showHtmlComments isNeedCopy={false} />
        </div>

        <Flex align="center" justify="space-between" gap={3} className="rb:mt-2.5 rb:border-t rb:border-[#F2F4F7] rb:pt-2">
          <button
            type="button"
            className="rb:-ml-1.5 rb:cursor-pointer rb:rounded rb:border-0 rb:bg-transparent rb:px-1.5 rb:py-0.5 rb:text-[12px] rb:font-medium rb:leading-4.5 rb:text-[#155EEF]"
            onClick={() => toggleChunk(key)}
          >
            {isExpanded ? t('common.foldUp') : t('common.expanded')}
          </button>
          <span
            className="rb:truncate rb:text-[11.5px] rb:leading-4 rb:text-gray-600"
            title={item.metadata?.doc_id}
          >
            ID: {item.metadata?.doc_id}
          </span>
        </Flex>
      </article>
    );
  };

  return (
    <>
      <Flex vertical className="rb:h-full rb:min-h-0 rb:overflow-hidden">
        <div id="documentDetailChunkScroll" className="rb:flex-1 rb:overflow-y-auto rb:p-4!">
          <InfoPanel title={t('knowledgeBase.basicInfo')} items={infoItems} columns={2} />
          <Divider className="rb:my-4!" />
          <DocumentMetadata documentId={documentId} knowledgeBaseId={knowledgeBaseId} />
          <Divider className="rb:my-4!" />

          <div className="rb:mb-3.5">
            <Flex align="center" justify="space-between" gap={3}>
              <Flex align="baseline" gap={2}>
                <h3 className="rb:text-[14px] rb:font-semibold rb:leading-5 rb:text-[#1D2129]">{t('knowledgeBase.chunkContent')}</h3>
                <span className="rb:text-[12px] rb:leading-4.5 rb:text-gray-600">{t('knowledgeBase.chunkTotalCount', { count: chunkTotal })}</span>
              </Flex>
              {!isParentChildMode && (
                <Button type="primary" size="small" icon={<PlusOutlined />} onClick={() => onInsertChunk()}>
                  {t('knowledgeBase.addChunk')}
                </Button>
              )}
            </Flex>
            <div className="rb:mt-3">
              <SearchInput
                placeholder={t('knowledgeBase.searchChunk')}
                onSearch={onSearch}
                debounceDelay={300}
                defaultValue={keywords}
                variant="outlined"
                className="rb:w-full!"
              />
            </div>
          </div>

          {chunkLoading && chunks.length === 0 ? (
            <Flex vertical gap={2.5}>
              <Skeleton active paragraph={{ rows: 2 }} />
              <Skeleton active paragraph={{ rows: 2 }} />
            </Flex>
          ) : !chunkLoading && chunks.length === 0 ? (
            <div className="rb:py-8 rb:text-center rb:text-[13px] rb:text-gray-600">
              {keywords?.trim() ? t('knowledgeBase.noMatchingChunks') : t('knowledgeBase.noChunks')}
            </div>
          ) : (
            <InfiniteScroll
              dataLength={flatChunks.length}
              next={onLoadMore}
              hasMore={chunkHasMore}
              loader={<Skeleton active paragraph={{ rows: 2 }} className="rb:mt-2.5" />}
              scrollableTarget="documentDetailChunkScroll"
            >
              <Flex vertical gap={8}>
                {flatChunks.map((entry, index) => renderChunkCard(entry, index))}
              </Flex>
            </InfiniteScroll>
          )}
        </div>
      </Flex>

      <Modal
        title={t('knowledgeBase.parentChunkContent')}
        open={!!parentView}
        maskClosable={false}
        onCancel={() => setParentView(null)}
        width={640}
        footer={[
          <Button key="close" onClick={() => setParentView(null)}>{t('knowledgeBase.close')}</Button>,
          <Button
            key="add"
            type="primary"
            icon={<PlusOutlined />}
            onClick={() => {
              if (parentView) {
                setAddChildTarget({ id: parentView.id });
                setChildContent('');
                setParentView(null);
              }
            }}
          >
            {t('knowledgeBase.addChildChunk')}
          </Button>,
        ]}
      >
        {parentView && (
          <div>
            <Flex align="center" gap={2} className="rb:mb-3! rb:mt-2! rb:text-[13px] rb:text-[#344054]">
              <BranchesOutlined className="rb:text-primary-600!" />
              <span>{t('knowledgeBase.fragmentBelongsToParent', { index: parentView.childIndex })}</span>
              <span className="rb:text-[#C0C4CC]">·</span>
              <code className="rb:rounded rb:bg-[#F2F4F7] rb:px-1.5 rb:py-0.5 rb:text-[12px] rb:text-gray-600">{parentView.id}</code>
            </Flex>
            <div className="rb:max-h-[50vh] rb:overflow-y-auto rb:rounded-lg rb:bg-[#F7F9FC] rb:p-3 rb:text-[13px] rb:leading-5.25 rb:text-[#272E3B]">
              <RbMarkdown content={parentView.content} showHtmlComments isNeedCopy={false} />
            </div>
          </div>
        )}
      </Modal>

      <Modal
        title={t('knowledgeBase.addChildChunk')}
        open={!!addChildTarget}
        maskClosable={false}
        onCancel={() => setAddChildTarget(null)}
        onOk={handleAddChild}
        confirmLoading={childSubmitting}
        okText={t('common.create')}
        cancelText={t('common.cancel')}
        width={640}
      >
        <p className="rb:mb-3 rb:text-[13px] rb:text-gray-600">{t('knowledgeBase.childChunkHint')}</p>
        <Input.TextArea
          value={childContent}
          onChange={(e) => setChildContent(e.target.value)}
          autoSize={{ minRows: 6, maxRows: 16 }}
          placeholder={t('knowledgeBase.childChunkContentPlaceholder')}
        />
      </Modal>
    </>
  );
};

export default DocumentInfoSidebar;
