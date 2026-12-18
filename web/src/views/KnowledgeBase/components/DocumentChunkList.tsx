import { useCallback, useMemo, useState } from 'react';
import { App, Button, Flex, Input, Modal, Skeleton, Tooltip } from 'antd';
import { BranchesOutlined, DeleteOutlined, EditOutlined, PlusOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import InfiniteScroll from 'react-infinite-scroll-component';

import SearchInput from '@/components/SearchInput';
import RbMarkdown from '@/components/Markdown';
import { deleteDocumentChunkV1 } from '@/api/knowledgeBaseV1';
import type { V1ChunkItem } from '@/views/KnowledgeBase/typesDocumentV1';

/** Flattened chunk entry: a non-null `parent` means this entry is a child chunk. */
interface FlatChunk {
  item: V1ChunkItem;
  parent?: V1ChunkItem;
}

const chunkIdOf = (item: V1ChunkItem) => item.chunk_id || item.metadata?.doc_id || '';
const chunkContentOf = (item: V1ChunkItem) => item.content || item.page_content || '';

interface DocumentChunkListProps {
  chunks: V1ChunkItem[];
  chunkTotal: number;
  chunkHasMore: boolean;
  chunkLoading: boolean;
  isParentChildMode: boolean;
  /** Legacy Q&A document: render as Q&A pairs, supports edit/delete/add. */
  isQa: boolean;
  keywords?: string;
  knowledgeBaseId: string;
  documentId: string;
  /** Scroll container id for InfiniteScroll. */
  scrollableTarget: string;
  onSearch: (value?: string) => void;
  onLoadMore: () => void;
  onEditChunk: (item: V1ChunkItem, index: number) => void;
  onInsertChunk: (parentChunkId?: string) => void;
  /** Add a child chunk under the given parent chunk. */
  onInsertChildChunk: (parentId: string, content: string) => Promise<void>;
  /** Refresh the chunk list after deletion. */
  refresh?: () => void;
  /** Whether the user can edit/insert/delete chunks. */
  canEdit?: boolean;
}

/** Document detail chunk list: independent of recall-test result rendering, consumes v1 chunk objects. */
const DocumentChunkList = ({
  chunks,
  chunkTotal,
  chunkHasMore,
  chunkLoading,
  isParentChildMode,
  isQa,
  keywords,
  knowledgeBaseId,
  documentId,
  scrollableTarget,
  onSearch,
  onLoadMore,
  onEditChunk,
  onInsertChunk,
  onInsertChildChunk,
  refresh,
  canEdit = true,
}: DocumentChunkListProps) => {
  const { t } = useTranslation();
  const { modal, message } = App.useApp();
  const [expandedChunks, setExpandedChunks] = useState<Record<string, boolean>>({});
  const [parentView, setParentView] = useState<{ id: string; content: string; childIndex: number } | null>(null);
  const [addChildTarget, setAddChildTarget] = useState<{ id: string } | null>(null);
  const [childContent, setChildContent] = useState('');
  const [childSubmitting, setChildSubmitting] = useState(false);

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

  const handleDeleteChunk = useCallback((item: V1ChunkItem, index: number) => {
    const docId = chunkIdOf(item);
    if (!docId) return;
    modal.confirm({
      title: t('common.confirmDeleteDesc', {
        name: isQa
          ? t('knowledgeBase.qaItem', { index: index + 1 })
          : t('knowledgeBase.fragment', { index: index + 1 }),
      }),
      okText: t('common.delete'),
      cancelText: t('common.cancel'),
      okType: 'danger',
      onOk: () => {
        deleteDocumentChunkV1(knowledgeBaseId, documentId, docId)
          .then(() => {
            message.success(t('common.deleteSuccess'));
            refresh?.();
          });
      },
    });
  }, [documentId, isQa, knowledgeBaseId, modal, message, refresh, t]);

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
    const key = `chunk_${chunkIdOf(item) || index}`;
    const isExpanded = expandedChunks[key];
    const chunkNumber = index + 1;
    const isChild = Boolean(parent);

    return (
      <article
        key={key}
        onClick={() => onEditChunk(item, index)}
        className="rb:cursor-pointer rb:rounded-[10px] rb:border rb:border-[#E5E6EB] rb:bg-white rb:px-3.5 rb:py-3 rb:hover:border-[#155EEF]"
      >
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
                  onClick={(e) => {
                    e.stopPropagation();
                    setParentView({
                      id: chunkIdOf(parent),
                      content: chunkContentOf(parent),
                      childIndex: chunkNumber,
                    });
                  }}
                />
              </Tooltip>
            )}
            {canEdit && (
              <Tooltip title={t('knowledgeBase.editChunk')}>
                <Button
                  type="text"
                  size="small"
                  icon={<EditOutlined />}
                  aria-label={t('knowledgeBase.editFragment', { index: chunkNumber })}
                  onClick={(e) => {
                    e.stopPropagation();
                    onEditChunk(item, index);
                  }}
                />
              </Tooltip>
            )}
            {canEdit && (
              <Tooltip title={t('knowledgeBase.deleteChunk')}>
                <Button
                  type="text"
                  size="small"
                  danger
                  icon={<DeleteOutlined />}
                  aria-label={t('knowledgeBase.deleteFragment', { index: chunkNumber })}
                  onClick={(e) => {
                    e.stopPropagation();
                    handleDeleteChunk(item, index);
                  }}
                />
              </Tooltip>
            )}
          </Flex>
        </Flex>

        <div className={clsx('rb:mt-2.5 rb:overflow-hidden rb:text-[13px] rb:leading-5.25 rb:text-[#272E3B]', {
          'rb:max-h-31.5': !isExpanded,
        })}>
          <RbMarkdown content={chunkContentOf(item)} showHtmlComments isNeedCopy={false} />
        </div>

        <Flex align="center" justify="space-between" gap={3} className="rb:mt-2.5 rb:border-t rb:border-[#F2F4F7] rb:pt-2!">
          <button
            type="button"
            className="rb:-ml-1.5 rb:cursor-pointer rb:rounded rb:border-0 rb:bg-transparent rb:px-1.5 rb:py-0.5 rb:text-[12px] rb:font-medium rb:leading-4.5 rb:text-[#155EEF]"
            onClick={(e) => {
              e.stopPropagation();
              toggleChunk(key);
            }}
          >
            {isExpanded ? t('common.foldUp') : t('common.expanded')}
          </button>
          <span
            className="rb:truncate rb:text-[11.5px] rb:leading-4 rb:text-gray-600"
            title={chunkIdOf(item)}
          >
            ID: {chunkIdOf(item)}
          </span>
        </Flex>
      </article>
    );
  };

  /** Legacy Q&A: card layout ("Q&A N" index + question/answer badges + delete), click to edit the whole card. */
  const renderQaCard = (item: V1ChunkItem, index: number) => {
    const question = item.question || item.content || '';
    const answer = item.answer || '';
    return (
      <article
        key={`qa_${chunkIdOf(item) || index}`}
        onClick={() => onEditChunk(item, index)}
        className="rb:cursor-pointer rb:rounded-[10px] rb:border rb:border-[#E5E6EB] rb:bg-white rb:px-3.5 rb:py-3 rb:hover:border-[#155EEF]"
      >
        <Flex align="center" justify="space-between" gap={2} className="rb:mb-2.5!">
          <span className="rb:inline-flex rb:items-center rb:rounded-md rb:bg-[#F2F4F7] rb:px-2 rb:text-[12px] rb:font-semibold rb:leading-4.5 rb:text-[#344054]">
            {t('knowledgeBase.qaItem', { index: index + 1 })}
          </span>
          <Flex align="center" gap={0.5}>
            {canEdit && (
              <Tooltip title={t('knowledgeBase.editChunk')}>
                <Button
                  type="text"
                  size="small"
                  icon={<EditOutlined />}
                  aria-label={t('knowledgeBase.editFragment', { index: index + 1 })}
                  onClick={(e) => {
                    e.stopPropagation();
                    onEditChunk(item, index);
                  }}
                />
              </Tooltip>
            )}
            {canEdit && (
              <Tooltip title={t('knowledgeBase.deleteChunk')}>
                <Button
                  type="text"
                  size="small"
                  danger
                  icon={<DeleteOutlined />}
                  aria-label={t('knowledgeBase.deleteFragment', { index: index + 1 })}
                  onClick={(e) => {
                    e.stopPropagation();
                    handleDeleteChunk(item, index);
                  }}
                />
              </Tooltip>
            )}
          </Flex>
        </Flex>

        <Flex align="flex-start" gap={8}>
          <span className="rb:inline-flex rb:h-5 rb:min-w-5 rb:shrink-0 rb:items-center rb:justify-center rb:rounded-md rb:bg-[#EFF6FF] rb:px-1 rb:text-[12px] rb:font-semibold rb:leading-3 rb:text-[#155EEF]">
            {t('knowledgeBase.qaQuestionBadge')}
          </span>
          <div className="rb:min-w-0 rb:flex-1 rb:text-[13px] rb:font-semibold rb:leading-[21.45px] rb:text-[#171719]">
            {question || '-'}
          </div>
        </Flex>

        <Flex align="flex-start" gap={8} className="rb:mt-2.5">
          <span className="rb:inline-flex rb:h-5 rb:min-w-5 rb:shrink-0 rb:items-center rb:justify-center rb:rounded-md rb:bg-[#EDF9EE] rb:px-1 rb:text-[12px] rb:font-semibold rb:leading-3 rb:text-[#369F21]">
            {t('knowledgeBase.qaAnswerBadge')}
          </span>
          <div className="rb:min-w-0 rb:flex-1 rb:text-[13px] rb:leading-[21px] rb:text-[#272E3B]">
            <RbMarkdown content={answer || '-'} showHtmlComments isNeedCopy={false} />
          </div>
        </Flex>
      </article>
    );
  };

  const renderList = () => {
    if (isQa) {
      return (
        <Flex vertical gap={2.5}>
          {chunks.map((item, index) => renderQaCard(item, index))}
        </Flex>
      );
    }
    return (
      <Flex vertical gap={8}>
        {flatChunks.map((entry, index) => renderChunkCard(entry, index))}
      </Flex>
    );
  };

  return (
    <>
      <div className="rb:mb-3.5">
        <Flex align="center" justify="space-between" gap={3}>
          <Flex align="baseline" gap={2}>
            <h3 className="rb:text-[14px] rb:font-semibold rb:leading-5 rb:text-[#1D2129]">
              {isQa ? t('knowledgeBase.qaContent') : t('knowledgeBase.chunkContent')}
            </h3>
            <span className="rb:text-[12px] rb:leading-4.5 rb:text-gray-600">{t('knowledgeBase.chunkTotalCount', { count: chunkTotal })}</span>
          </Flex>
          {canEdit && (isQa ? (
            <Button type="primary" size="small" icon={<PlusOutlined />} onClick={() => onInsertChunk()}>
              {t('knowledgeBase.addQa')}
            </Button>
          ) : !isParentChildMode && (
            <Button type="primary" size="small" icon={<PlusOutlined />} onClick={() => onInsertChunk()}>
              {t('knowledgeBase.addChunk')}
            </Button>
          ))}
        </Flex>
        <div className="rb:mt-3">
          <SearchInput
            placeholder={isQa ? t('knowledgeBase.searchQuestionOrAnswer') : t('knowledgeBase.searchChunk')}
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
          dataLength={isQa ? chunks.length : flatChunks.length}
          next={onLoadMore}
          hasMore={chunkHasMore}
          loader={<Skeleton active paragraph={{ rows: 2 }} className="rb:mt-2.5" />}
          scrollableTarget={scrollableTarget}
        >
          {renderList()}
        </InfiniteScroll>
      )}

      <Modal
        title={t('knowledgeBase.parentChunkContent')}
        open={!!parentView}
        maskClosable={false}
        onCancel={() => setParentView(null)}
        width={640}
        footer={[
          <Button key="close" onClick={() => setParentView(null)}>{t('knowledgeBase.close')}</Button>,
          ...(canEdit ? [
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
          ] : []),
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

export default DocumentChunkList;
