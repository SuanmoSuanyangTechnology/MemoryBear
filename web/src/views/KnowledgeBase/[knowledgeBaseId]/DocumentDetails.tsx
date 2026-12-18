import { useEffect, useMemo, useState, useRef, type FC } from 'react';
import { useNavigate, useParams, useLocation, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Button, Spin, message, Switch, App, Divider, Flex } from 'antd';
import { InfoCircleOutlined } from '@ant-design/icons';
import copy from 'copy-to-clipboard'

import { useBreadcrumbManager, type BreadcrumbPath } from '@/hooks/useBreadcrumbManager';
import { downloadFile, updateDocument } from '@/api/knowledgeBase';
import { createDocumentChunkV1, updateDocumentChunkV1, getDocumentChunkListV1 } from '@/api/knowledgeBaseV1';
import { getDocumentDetailV1 } from '@/api/knowledgeBaseDocument'
import type { V1ChunkItem, V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';
import { isQaDocument } from '@/views/KnowledgeBase/typesDocumentV1';
import { formatDateTime } from '@/utils/format';
import InfoPanel, { type InfoItem } from '../components/InfoPanel';
import DocumentChunkList from '../components/DocumentChunkList';
import SearchInput from '@/components/SearchInput';
import DocumentPreview from '@/components/DocumentPreview';
import InsertModal, { type InsertModalRef } from '../components/InsertModal';
import DocumentMetadata from '../components/DocumentMetadata';
import exitIcon from '@/assets/images/knowledgeBase/exit.png';

const DocumentDetails: FC = () => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { message: messageApi } = App.useApp()
  const { knowledgeBaseId } = useParams<{ knowledgeBaseId: string }>();
  const location = useLocation();
  const { updateBreadcrumbs } = useBreadcrumbManager({
    breadcrumbType: 'detail'
  });
  const [searchParams] = useSearchParams();
  const queryBreadcrumbPath = useMemo(() => {
    const value = searchParams.get('breadcrumbPath');
    if (!value) return undefined;
    try {
      const path = JSON.parse(value);
      const isItem = (item: unknown) => {
        if (!item || typeof item !== 'object') return false;
        const entry = item as Record<string, unknown>;
        return typeof entry.id === 'string' && typeof entry.name === 'string'
          && (entry.type === undefined || ['knowledgeBase', 'folder', 'document'].includes(entry.type as string));
      };
      if (!path || !Array.isArray(path.knowledgeBaseFolderPath)
        || !path.knowledgeBaseFolderPath.every(isItem)
        || !Array.isArray(path.documentFolderPath)
        || !path.documentFolderPath.every(isItem)
        || (path.knowledgeBase !== undefined && !isItem(path.knowledgeBase))
        || (path.document !== undefined && !isItem(path.document))) return undefined;
      return path as BreadcrumbPath;
    } catch {
      return undefined;
    }
  }, [searchParams]);
  const { 
    documentId,
    breadcrumbPath 
  } = ({
    documentId: searchParams.get('documentId') ?? undefined,
    parentId: searchParams.get('parentId') ?? undefined,
    breadcrumbPath: queryBreadcrumbPath,
    ...(location.state || {})
  }) as { 
    documentId?: string; 
    parentId?: string;
    breadcrumbPath?: BreadcrumbPath;
  };
  const [loading, setLoading] = useState(false);
  const [document, setDocument] = useState<V1DocumentsItem | null>(null);
  const [chunkList, setChunkList] = useState<V1ChunkItem[]>([]);
  const [infoItems, setInfoItems] = useState<InfoItem[]>([]);
  const [page, setPage] = useState(1);
  const [hasMore, setHasMore] = useState(true);
  const [total, setTotal] = useState(0);
  const [chunkLoading, setChunkLoading] = useState(false);
  const [keywords, setKeywords] = useState<string | undefined>(undefined);
  const [fileUrl, setFileUrl] = useState('');
  const [parserMode, setParserMode] = useState(0);
  const insertModalRef = useRef<InsertModalRef>(null);
  const [isParentChildMode, setIsParentChildMode] = useState<undefined | boolean>(false);
  
  useEffect(() => {
    if (documentId) {
      fetchDocumentDetail();
    }
  }, [documentId]);

  // Update breadcrumbs
  useEffect(() => {
    if (breadcrumbPath) {
      updateBreadcrumbs(breadcrumbPath);
    }
  }, [breadcrumbPath, updateBreadcrumbs]);

  // Load chunk list when document is loaded and progress === 1
  useEffect(() => {
    if (!documentId) return
    if (document && document.progress === 1) {
      ChunkList();
    }
  }, [document, documentId]);

  // Listen to keywords changes and re-search
  useEffect(() => {
    if (documentId && document?.progress === 1) {
      setPage(1); // Reset page number
      setChunkList([]); // Clear list
      ChunkList(1, false); // Reload first page
    }
  }, [keywords, documentId]);

  // Early return if no documentId
  if (!documentId) {
    return (
      <Flex align="center" justify="center" gap={16} vertical className="rb:h-full!">
        <div className="rb:text-gray-500">{t('knowledgeBase.documentIdRequired')}</div>
        <Button type="primary" onClick={() => navigate(-1)}>
          {t('common.back')}
        </Button>
      </Flex>
    );
  }

  const handleCopy = (value?: string) => {
    if (!value) return
    copy(value)
    messageApi.success(t('common.copySuccess'))
  }


  const formatDocumentInfo = (doc: V1DocumentsItem): InfoItem[] => {
    return [
      {
        key: 'id',
        label: 'ID',
        value: <span onClick={() => handleCopy(doc.id)}>
          {doc.id}
          <span
            className="rb:cursor-pointer rb:-mb-0.5 rb:ml-1 rb:inline-block rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/common/copy_dark.svg')]"
          ></span>
        </span>,
      },
      {
        key: 'file_name',
        label: t('knowledgeBase.fileName'),
        value: <span onClick={() => handleCopy(doc.file_name ?? '-')}>
          {doc.file_name ?? '-'}
          <span
            className="rb:cursor-pointer rb:-mb-0.5 rb:ml-1 rb:inline-block rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/common/copy_dark.svg')]"
          ></span>
        </span>,
      },
      {
        key: 'status',
        label: t('knowledgeBase.status'),
        value: doc.progress === 1 ? t('knowledgeBase.progressComplete') : t('knowledgeBase.progressing') ?? '-',
      },
      {
        key: 'chunk_num',
        label: t('knowledgeBase.chunk_num'),
        value: doc.chunk_num ?? 0,
      },
      {
        key: 'parser_id',
        label: t('knowledgeBase.processingMode'),
        value: doc.parser_id ?? '-',
      },
      {
        key: 'created_at',
        label: t('knowledgeBase.created_at'),
        value: formatDateTime(doc.created_at, 'YYYY-MM-DD HH:mm:ss'),
      },
      {
        key: 'updated_at',
        label: t('knowledgeBase.updated_at'),
        value: formatDateTime(doc.updated_at, 'YYYY-MM-DD HH:mm:ss'),
      },
    ].filter((item) => item.value !== null && item.value !== undefined && item.value !== '');
  };

  const fetchDocumentDetail = async () => {
    if (!documentId) return;
    setLoading(true);
    try {
      const response = await getDocumentDetailV1(documentId);
      setDocument(response);
      setInfoItems(formatDocumentInfo(response));
      const url = `${window.location.origin}/api/files/${response.file_id}`;
      setFileUrl(url);
      const auto_questions = response?.processing_configuration?.qa?.questions_per_chunk || 0
      setParserMode(auto_questions)
      setIsParentChildMode(response.parent_child_mode || false)
      // ChunkList will be called automatically in useEffect based on document.progress
    } catch (error) {
      console.error('Failed to fetch document details:', error);
      message.error(t('common.loadFailed'));
    } finally {
      setLoading(false);
    }
  };
  const ChunkList = async (pageNum: number = 1, append: boolean = false, force: boolean = false) => {
    if (!documentId) return;
    
    // Skip if not force refresh and already loading
    if (!force && chunkLoading) {
      return;
    }
    
    // Only fetch chunk list when document processing is complete
    if (document && document.progress !== 1) {
      return;
    }
    setChunkLoading(true);
    try {
      const response = await getDocumentChunkListV1(knowledgeBaseId || '', documentId, {
        keywords: keywords || undefined,
        page: pageNum,
        pagesize: 20,
      });
      
      const items = Array.isArray(response?.items) ? response.items : [];
      
      if (append) {
        setChunkList(prev => [...prev, ...items]);
      } else {
        setChunkList(items);
      }
      
      setHasMore(Boolean(response?.page?.has_next));
      setTotal(response?.page?.total ?? 0);
    } catch (error) {
      console.error('Failed to fetch document details:', error);
      message.error(t('common.loadFailed'));
    } finally {
      setChunkLoading(false);
    }
  };

  const loadMoreChunks = () => {
    const nextPage = page + 1;
    setPage(nextPage);
    ChunkList(nextPage, true);
  };

  const handleBack = () => {
    if (knowledgeBaseId && breadcrumbPath) {
      // Return to all files while preserving the knowledge base's folder location.
      const navigationState = {
        fromKnowledgeBaseList: true,
        knowledgeBaseFolderPath: breadcrumbPath.knowledgeBaseFolderPath,
        resetToRoot: true,
        timestamp: Date.now(), // Add timestamp to ensure state change
      };
      navigate(`/knowledge-base/${knowledgeBaseId}/private`, { state: navigationState });
    } else if (knowledgeBaseId) {
      // Fallback: Navigate directly to knowledge base detail page
      navigate(`/knowledge-base/${knowledgeBaseId}/private`);
    }
  };
  const handleSearch = (value?: string) => {
    setKeywords(value);
  };
  const handleInsert = (parentChunkId?: string) => {
    if (!documentId) {
      message.error(t('knowledgeBase.documentIdRequired'));
      return;
    }
    insertModalRef.current?.handleOpen(documentId, undefined, undefined, parentChunkId);
  };

  const reloadChunks = () => {
    setPage(1);
    ChunkList(1, false, true);
  };

  const handleEditChunk = (item: V1ChunkItem, index: number) => {
    if (!documentId) return;
    const chunkId = String(item.chunk_id || item.metadata?.doc_id || index);
    const initialContent = isQaDocument(document)
      ? `Q: ${item.question || item.content || ''}\n A: ${item.answer || ''}`
      : (item.content || item.page_content);
    insertModalRef.current?.handleOpen(documentId, initialContent, chunkId);
  };

  // Handle insert/edit content
  const handleInsertContent = async (_docId: string, content: string | Record<string, string>, chunkId?: string, parentChunkId?: string): Promise<boolean> => {
    try {
      if (chunkId) {
        // Edit mode: Update existing chunk
        await updateDocumentChunkV1(knowledgeBaseId || '', documentId, chunkId, { content });
        reloadChunks();
        return true;
      }
      // Insert mode: Create new chunk
      await createDocumentChunkV1(knowledgeBaseId || '', documentId, {
        content,
        chunk_type: isQaDocument(document) ? 'qa' : (parentChunkId ? 'child' : isParentChildMode ? 'parent' : undefined),
        parent_id: parentChunkId,
      });
      reloadChunks();
      return true;
    } catch (error) {
      console.error('Operation failed:', error);
      return false;
    }
  };

  const handleInsertChildChunk = async (parentId: string, content: string): Promise<void> => {
    if (!documentId) throw new Error('documentId required');
    await createDocumentChunkV1(knowledgeBaseId || '', documentId, {
      content,
      chunk_type: 'child',
      parent_id: parentId,
    });
    reloadChunks();
  };

  const handleDownload = () => {
    if (!document) return;
    downloadFile(document.file_id || '', document.file_name, true)
  };

  const handleExportQa = () => {
    if (!document) return;
    downloadFile(document.file_id || '', document.file_name, false)
  };
  const onChange = (checked: boolean) => {
      updateDocument(documentId, {
        status: checked ? 1 : 0,
      });
  }
  if (loading) {
    return (
      <Flex align="center" justify="center" className="rb:h-full!">
        <Spin size="large" />
      </Flex>
    );
  }

  if (document?.progress !== 1) {
    return (
      <Flex vertical className="rb:h-full rb:p-4!">
        <Flex align="center" gap={8} className='rb:mb-4! rb:cursor-pointer' onClick={handleBack}>
            <img src={exitIcon} alt='exit' className='rb:w-4 rb:h-4' />
            <span className='rb:text-gray-500 rb:text-sm'>{t('common.exit')}</span>
        </Flex>
        {/* Document preview */}
        {fileUrl && (
          <div className='rb:flex-1 rb:border rb:border-gray-400 rb:bg-white rb:rounded-xl rb:px-4 rb:pt-4 rb:overflow-hidden'>
            <h3 className="rb:text-sm rb:font-medium rb:mb-3">
              {t('knowledgeBase.documentPreview')}
            </h3>
            <DocumentPreview 
              fileUrl={fileUrl}
              fileName={document?.file_name}
              fileExt={document?.file_ext}
              height="calc(100% - 40px)"
              // mode="google"
              // showModeSwitch={true}
            />
          </div>
        )}
      </Flex>
    );
  }

  return (
    <Flex vertical className="rb:h-full! rb:p-1!">
      {/* Header */}
      <Flex vertical className="rb:text-left rb:mb-4!">
        <Flex align="center" justify="space-between">
          <Flex align="center" gap={8} className='rb:mb-4! rb:cursor-pointer' onClick={handleBack}>
              <img src={exitIcon} alt='exit' className='rb:w-4 rb:h-4' />
              <span className='rb:text-gray-500 rb:text-sm'>{t('common.exit')}</span>
          </Flex>
        </Flex>
        <Flex align="center" justify="space-between" gap={16}>
          <Flex gap={8} align="center" className="rb:text-xl rb:font-semibold rb:text-gray-800 ">
            {document.file_name || t('knowledgeBase.documentDetails')}
            <Switch checkedChildren={t('common.enable')} unCheckedChildren={t('common.disable')} defaultChecked={document.status === 1} onChange={onChange}/>
          </Flex>
          <Flex gap={12} align="center">
            <SearchInput 
              placeholder={t('knowledgeBase.search')} 
              onSearch={handleSearch}
              debounceDelay={300}
              defaultValue={keywords}
            />
            <Button type="primary" onClick={() => handleInsert()}>{t('knowledgeBase.insert')}</Button>
          </Flex>
        </Flex>
      </Flex>

      {/* Content area */}
      <Flex className="rb:h-full rb:flex-1 rb:overflow-hidden rb:bg-white rb:rounded-xl rb-border">
        {/* Left: Document info */}
        <Flex vertical className='rb:w-80 rb:h-full! rb:overflow-hidden'>
          <div className='rb:h-full rb-border-r rb:p-4 rb:overflow-y-auto'>
            {isQaDocument(document) && (
              <Flex align="flex-start" gap={2} className="rb:mb-4 rb:rounded-[10px] rb:border rb:border-[#FEDF89] rb:bg-[#FFFAEB] rb:px-3 rb:py-2.5">
                <InfoCircleOutlined className="rb:mt-0.5 rb:text-[14px] rb:text-[#B54708]" />
                <Flex vertical gap={0.5} className="rb:min-w-0 rb:flex-1">
                  <strong className="rb:text-[13px] rb:font-semibold rb:leading-5 rb:text-[#7A2E0E]">
                    {t('knowledgeBase.legacyQaNoticeTitle')}
                  </strong>
                  <span className="rb:text-[12px] rb:leading-4 rb:text-[#5B6167]">
                    {t('knowledgeBase.legacyQaNoticeDesc')}
                  </span>
                </Flex>
                <Button type="link" size="small" disabled className="rb:shrink-0 rb:!px-0">
                  {t('knowledgeBase.goCreateQaKb')}
                </Button>
              </Flex>
            )}
            <DocumentMetadata 
              documentId={documentId} 
              knowledgeBaseId={knowledgeBaseId || ''}
            />
            <Divider className="rb:my-4!" />
            <InfoPanel 
              title={t('knowledgeBase.documentInfo')} 
              items={infoItems}
            />
            <Button type='primary' onClick={handleDownload} className="rb:mt-4 rb:w-full">
              {t('knowledgeBase.downloadOriginal')}
            </Button>
            {isQaDocument(document) && (
              <Button onClick={handleExportQa} className="rb:mt-2 rb:w-full">
                {t('knowledgeBase.exportQaPairs')}
              </Button>
            )}
          </div>
        </Flex>
        
        {/* Right: Chunk list */}
        <div 
          id="chunkScrollableDiv"
          className="rb:flex-1 rb:bg-white rb:rounded-lg rb:p-4 rb:overflow-y-auto"
        >
          <DocumentChunkList
            chunks={chunkList}
            chunkTotal={total}
            chunkHasMore={hasMore}
            chunkLoading={chunkLoading}
            isParentChildMode={!!isParentChildMode}
            isQa={isQaDocument(document)}
            keywords={keywords}
            knowledgeBaseId={knowledgeBaseId || ''}
            documentId={documentId}
            scrollableTarget="chunkScrollableDiv"
            onSearch={handleSearch}
            onLoadMore={loadMoreChunks}
            onEditChunk={handleEditChunk}
            onInsertChunk={handleInsert}
            onInsertChildChunk={handleInsertChildChunk}
            refresh={reloadChunks}
          />
        </div>
      </Flex>
      
      {/* Insert content modal */}
      <InsertModal 
        ref={insertModalRef}
        isParentChildMode={!!isParentChildMode}
        parserMode={isQaDocument(document) ? 1 : parserMode}
        defaultQaMode={isQaDocument(document)}
        onInsert={handleInsertContent}
        onSuccess={reloadChunks}
      />
    </Flex>
  );
};

export default DocumentDetails;

