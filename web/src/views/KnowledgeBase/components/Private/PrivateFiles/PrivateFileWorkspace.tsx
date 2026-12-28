import {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
  type Dispatch,
  type SetStateAction,
} from 'react';
import { MoreOutlined } from '@ant-design/icons';
import { App, Button, Dropdown, Flex, Tooltip, Upload } from 'antd';
import type { MenuProps, UploadProps } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import type { UploadRef } from 'antd/es/upload/Upload';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import {
  createSync,
  deleteDocument,
  downloadFile,
  knowledgesChunkPolicy,
} from '@/api/knowledgeBase';
import { getDocumentListV1Url, rechunkDocumentV1 } from '@/api/knowledgeBaseDocument';
import SearchInput from '@/components/SearchInput';
import traceStyles from './ProcessingTrace/trace.module.css';
import Table, { type TableRef } from '@/components/Table';
import { formatDateTime, formatFileSize } from '@/utils/format';
import { getFileIconClassByExtension } from '@/utils/fileIcon';
import type { BreadcrumbItem } from '@/hooks/useBreadcrumbManager';
import type {
  CreateFolderModalRef,
  FolderFormData,
} from '@/views/KnowledgeBase/types';
import type { V1KnowledgeListItem } from '@/views/KnowledgeBase/typesV1'
import DirectoryToggle from '../DirectoryToggle';
import RelatedWikiDrawer, { type RelatedWikiDrawerRef } from './RelatedWikiDrawer';
import CreateFolderModal from '../../CreateFolderModal';
import { mediaGroup } from '../../../modelOptions';
import UploadFileModalV1, { type UploadFileModalV1Ref } from '../../UploadFileModalV1';
import type { ProcessingDispatchResult, V1DocumentListQuery, V1DocumentsItem } from '../../../typesDocumentV1'
import { isQaDocument } from '../../../typesDocumentV1'
import DocumentDetailDrawer, { type DocumentDetailDrawerRef } from './DocumentDetailDrawer';
import Tag from '@/components/Tag';
import { usePermission } from '@/hooks/usePermission'
import { documentStatus, pendingPost } from './ProcessingTrace/processing';
import { useProcessingRows } from './ProcessingTrace/useProcessingRows';
import ProcessingTraceDrawer from './ProcessingTrace/ProcessingTraceDrawer';

export interface PrivateFileWorkspaceRef {
  refreshTable: () => void;
  openCreateFolder: (parentId: string, parentName?: string, parentPath?: string[]) => void;
}

/** Default allowed file extensions, aligned with the backend chunk-policy list (lowercase, dot-prefixed). */
const DEFAULT_ALLOWED_EXTENSIONS = ['.pdf', '.doc', '.docx', '.ppt', '.pptx', '.xls', '.xlsx', '.csv', '.txt', '.md', '.markdown', '.htm', '.html', '.json', '.jsonl', '.ldjson', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.mp3', '.wav', '.mp4', '.mov'];

/** Remove the extension only when it actually sits at the end of the file name, so matching substrings elsewhere are kept */
const stripFileNameExtension = (fileName: string, fileExt?: string): string => {
  if (!fileExt) return fileName;
  const ext = fileExt.startsWith('.') ? fileExt : `.${fileExt}`;
  return fileName.toLowerCase().endsWith(ext.toLowerCase())
    ? fileName.slice(0, -ext.length)
    : fileName;
};

interface PrivateFileWorkspaceProps {
  knowledgeBase: V1KnowledgeListItem;
  knowledgeBaseId: string;
  parentId: string;
  folder: FolderFormData;
  folderPath: BreadcrumbItem[];
  knowledgeBaseFolderPath: BreadcrumbItem[];
  query: Record<string, unknown>;
  setQuery: Dispatch<SetStateAction<Record<string, unknown>>>;
  directoryCollapsed: boolean;
  onToggleDirectory: () => void;
  onRefreshKnowledgeBase: (silent?: boolean) => Promise<V1KnowledgeListItem | null>;
  onRefreshDirectory: () => Promise<void>;
  onOpenWikiPage: (pageId: string) => void;
}

const PrivateFileWorkspace = forwardRef<PrivateFileWorkspaceRef, PrivateFileWorkspaceProps>(({
  knowledgeBase,
  knowledgeBaseId,
  folder,
  folderPath,
  query,
  setQuery,
  directoryCollapsed,
  onToggleDirectory,
  onRefreshKnowledgeBase,
  onRefreshDirectory,
  onOpenWikiPage,
}, ref) => {
  const { t } = useTranslation();
  const { hasAction } = usePermission();
  const { modal, message: messageApi } = App.useApp();
  const tableRef = useRef<TableRef>(null);
  const documentDetailDrawerRef = useRef<DocumentDetailDrawerRef>(null);
  const relatedWikiDrawerRef = useRef<RelatedWikiDrawerRef>(null);
  const createFolderModalRef = useRef<CreateFolderModalRef>(null);
  const uploadFileModalRef = useRef<UploadFileModalV1Ref>(null);
  const uploadRef = useRef<UploadRef>(null);
  const uploadContextRef = useRef({ knowledgeBaseId: '', parentId: '' });
  const uploadModeRef = useRef<'open' | 'append'>('open');
  const syncIntervalRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const syncTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const syncStartTimeRef = useRef<number | null>(null);
  const [isSyncing, setIsSyncing] = useState(false);
  const [acceptFileTypes, setAcceptFileTypes] = useState<string>(DEFAULT_ALLOWED_EXTENSIONS.join(','));
  const apiUrl = getDocumentListV1Url(knowledgeBaseId);
  const tableQuery = useMemo(() => ({ ...query, include_wiki_count: true }), [query]);
  // Whether the knowledge base index strategy generates Wiki pages; gates the Wiki column.
  const hasWikiIndex = knowledgeBase.index_strategy === 'wiki' || knowledgeBase.index_strategy === 'rag_wiki';

  const tracking = useProcessingRows(knowledgeBaseId, tableQuery);
  const [tracedDocumentId, setTracedDocumentId] = useState<string>();
  const tracedRow = tracedDocumentId ? tracking.rows.get(tracedDocumentId) : undefined;

  const refreshTable = useCallback(() => tableRef.current?.loadData(), []);
  // File changes should refresh both the file table and the knowledge base detail (doc_num etc.).
  const refreshAfterFileChange = useCallback(() => {
    refreshTable();
    void onRefreshKnowledgeBase(true);
  }, [onRefreshKnowledgeBase, refreshTable]);

  useEffect(() => {
    setTracedDocumentId(undefined);
    refreshTable();
  }, [apiUrl, refreshTable]);

  // Fetch the upload policy once per knowledge base: the file picker accept list follows the backend `allowed_extensions`.
  useEffect(() => {
    knowledgesChunkPolicy(knowledgeBaseId)
      .then((response) => {
        const allowed = (response as { allowed_extensions?: string[] }).allowed_extensions;
        if (Array.isArray(allowed) && allowed.length > 0) {
          setAcceptFileTypes(allowed.join(','));
        }
      })
      .catch(() => undefined);
  }, [knowledgeBaseId]);

  const stopSyncing = useCallback(() => {
    if (syncIntervalRef.current) clearInterval(syncIntervalRef.current);
    if (syncTimeoutRef.current) clearTimeout(syncTimeoutRef.current);
    syncIntervalRef.current = null;
    syncTimeoutRef.current = null;
    syncStartTimeRef.current = null;
    setIsSyncing(false);
  }, []);

  useEffect(() => stopSyncing, [stopSyncing]);

  const handleRefreshTable = useCallback(async () => {
    if (syncStartTimeRef.current && Date.now() - syncStartTimeRef.current > 60000) {
      stopSyncing();
      messageApi.warning(t('knowledgeBase.syncTimeout'));
      return;
    }

    const updatedKnowledgeBase = await onRefreshKnowledgeBase();
    refreshTable();
    if (syncStartTimeRef.current && updatedKnowledgeBase?.doc_num && updatedKnowledgeBase.doc_num > 0) {
      stopSyncing();
      messageApi.success(t('knowledgeBase.syncCompleted'));
    }
  }, [messageApi, onRefreshKnowledgeBase, refreshTable, stopSyncing, t]);

  const handleSync = async () => {
    if (!knowledgeBase.id) {
      messageApi.error(t('knowledgeBase.syncError'));
      return;
    }

    try {
      setIsSyncing(true);
      syncStartTimeRef.current = Date.now();
      await createSync(knowledgeBase.id);
      messageApi.success(t('knowledgeBase.syncSuccess'));
      syncIntervalRef.current = setInterval(() => void handleRefreshTable(), 5000);
      syncTimeoutRef.current = setTimeout(() => void handleRefreshTable(), 1000);
    } catch {
      stopSyncing();
      messageApi.error(t('knowledgeBase.syncFailed'));
    }
  };

  useImperativeHandle(ref, () => ({
    refreshTable,
    openCreateFolder: (targetParentId, parentName, parentPath) => createFolderModalRef.current?.handleOpen({
      kb_id: knowledgeBase.id,
      parent_id: targetParentId,
      parent_name: parentName,
    }, undefined, parentPath),
  }));

  // File selection is handled by antd Upload: beforeUpload intercepts the upload and passes the whole batch to the modal.
  const handleBeforeUpload: NonNullable<UploadProps['beforeUpload']> = (file, fileList) => {
    // When multiple is selected, beforeUpload is called once per file; process the batch only on the first file.
    if (file !== fileList[0]) return false;

    const selected: File[] = fileList.map((item) => item as File);
    if (selected.length === 0) return false;

    if (uploadModeRef.current === 'open') {
      const { knowledgeBaseId: kbId, parentId } = uploadContextRef.current;
      uploadFileModalRef.current?.handleOpen(selected, kbId, parentId, knowledgeBase.name);
    } else {
      uploadFileModalRef.current?.handleAddFiles(selected);
    }
    return false;
  };

  const openFilePicker = (mode: 'open' | 'append', parentId?: string) => {
    uploadModeRef.current = mode;
    uploadContextRef.current = { knowledgeBaseId: knowledgeBase.id, parentId: parentId ?? knowledgeBase.id };
    uploadRef.current?.nativeElement?.querySelector('input')?.click();
  };

  const onReparse = (id: string, processing: ProcessingDispatchResult) => {
    tracking.onDispatch(id, processing);
    switch (processing.status) {
      case 'submitted':
        return messageApi.success(t('knowledgeBase.uploadModal.rechunkSuccess'));
      case 'already_processing':
        return messageApi.info(t('knowledgeBase.uploadModal.reparseRunning'));
      case 'dispatch_failed':
        return messageApi.error(t('knowledgeBase.uploadModal.reparseFailed'));
      case 'dispatch_unknown':
        return messageApi.warning(t('knowledgeBase.uploadModal.reparseUnknown'));
    }
  };

  const handleRechunking = (item: V1DocumentsItem) => {
    const canConfigure = mediaGroup(item.file_name) && hasAction('business.knowledge:save_config');
    modal.confirm({
      title: t('knowledgeBase.reparseTitle'),
      content: t(canConfigure ? 'knowledgeBase.mediaReparse' : 'knowledgeBase.reparseConfirmContent', { name: item.file_name }),
      onOk: () => {
        if (canConfigure) {
          uploadFileModalRef.current?.handleRechunk(item, knowledgeBaseId);
          return;
        }
        return rechunkDocumentV1(item.id)
          .then(({ processing }) => { onReparse(item.id, processing); })
      },
    })
  };

  const handleDelete = (item: V1DocumentsItem) => {
    if (!item?.id) return
    modal.confirm({
      title: t('common.deleteWarning'),
      content: t('common.deleteWarningContent', { content: item.file_name }),
      onOk: async () => {
        await deleteDocument(item.id as string);
        messageApi.success(t('common.deleteSuccess'));
        refreshAfterFileChange();
      },
    });
  };

  const getOptMenuItems = (row: V1DocumentsItem): MenuProps['items'] => {
    const isQa = isQaDocument(row);
    const options: MenuProps['items'] = [
      ...(isQa && hasAction('business.knowledge:download') ? [{
        key: 'exportQaPairs',
        label: t('knowledgeBase.exportQaPairs'),
        onClick: () => void downloadFile(row.file_id ?? '', row.file_name ?? '', false),
      }] : []),
      ...(hasAction('business.knowledge:download') ? [{
        key: 'download',
        label: t('knowledgeBase.download'),
        onClick: () => void downloadFile(row.file_id ?? '', row.file_name ?? ''),
      }] : []),
      ...(hasAction('business.knowledge:delete') ? [{
        key: 'delete',
        label: t('knowledgeBase.delete'),
        onClick: () => handleDelete(row),
      }] : []),
    ];
    return [
      {
        key: 'trace',
        label: t('knowledgeBase.trace.view'),
        onClick: () => setTracedDocumentId(row.id),
      },
      ...(!isQa && hasAction('business.knowledge:reparse') ? [{
        key: 'rechunking',
        label: t('knowledgeBase.reparseTitle'),
        onClick: () => handleRechunking(row),
      }] : []),
      ...options,
    ];
  };

  const columns: ColumnsType<V1DocumentsItem> = [
    {
      title: t('knowledgeBase.name'),
      dataIndex: 'file_name',
      key: 'file_name',
      render: (text, record) => {
        return (
          <Flex align="center" gap={8} className="rb:min-w-0">
            <div
              className={clsx(
                'rb:size-5 rb:shrink-0 rb:bg-cover',
                getFileIconClassByExtension(record.file_ext, record.file_name),
              )}
            />
            <span
              className="rb:min-w-0 rb:cursor-pointer rb:truncate rb:font-medium rb:text-gray-900 rb:hover:underline"
              onClick={() => documentDetailDrawerRef.current?.handleOpen(record, folderPath)}
            >
              {stripFileNameExtension(record.file_name || text, record.file_ext)}
            </span>
            {isQaDocument(record) && (
              <Tag color="warning" size="small">
                {t('knowledgeBase.legacyQa')}
              </Tag>
            )}
          </Flex>
        );
      },
    },
    { title: t('knowledgeBase.fileSize'), dataIndex: 'file_size', key: 'file_size', render: (file_size) => formatFileSize(file_size) },
    {
      title: t('knowledgeBase.uploadTime'),
      dataIndex: 'created_at',
      key: 'created_at',
      render: (value) => <span>{formatDateTime(value)}</span>,
    },
    {
      title: t('knowledgeBase.wikiColumn'),
      key: 'wiki',
      width: 120,
      render: (_, record) => {
        // When the index strategy does not include Wiki, the column is fixed to "disabled".
        if (!hasWikiIndex) {
          return (
            <span className="rb:text-gray-500">
              {t('knowledgeBase.documentWiki.disabled')}
            </span>
          );
        }
        // Match the prototype: only "Organized · N" is a clickable link; other states are plain gray text
        const count = record.wiki_count ?? 0;
        if (pendingPost(record.processing_state) && count === 0) {
          return <span className="rb:text-gray-600">{t('knowledgeBase.documentWiki.processing')}</span>;
        }
        if (count > 0) {
          return (
            <button
              type="button"
              onClick={() => relatedWikiDrawerRef.current?.handleOpen(record)}
              className="rb:p-0! rb:border-0 rb:bg-transparent rb:cursor-pointer rb:text-primary-600 rb:whitespace-nowrap rb:hover:underline"
            >
              {t('knowledgeBase.documentWiki.ready', { count })}
            </button>
          );
        }
        return (
          <span className="rb:text-gray-600">
            {t('knowledgeBase.documentWiki.pending')}
          </span>
        );
      },
    },
    {
      title: t('knowledgeBase.status'),
      dataIndex: 'progress',
      key: 'progress',
      width: 120,
      render: (_, record) => {
        const status = documentStatus(t, record);
        const pending = tracking.awaiting(record.id);
        const state = record.processing_state;
        const postFailed = state?.document_status === 'completed' &&
          ['failed', 'partial_failed'].includes(state.postprocess_status);
        const openable = !pending && (status.status === 'error' || postFailed);
        const postKey = state?.status_detail === 'wiki_failed' ? 'wikiFailed' :
          state?.status_detail === 'faq_failed' ? 'faqFailed' : 'postFailed';
        const text = pending ? t(pending === 'submitted' ? 'knowledgeBase.pending' : 'knowledgeBase.trace.dispatchUnknown')
          : postFailed ? t('knowledgeBase.trace.' + postKey) : status.text;
        return (
          <Tooltip title={postFailed ? t('knowledgeBase.trace.postWarning') : record.progress_msg || text}>
            {openable
              ? <button type="button" className={traceStyles.fileStatus} data-tone={postFailed ? 'warning' : status.status}
                  onClick={() => setTracedDocumentId(record.id)}><i />{text}</button>
              : <span className={traceStyles.fileStatus} data-tone={pending ? 'warning' : status.status}><i />{text}</span>}
          </Tooltip>
        );
      },
    },
    {
      title: t('knowledgeBase.processMsg'),
      dataIndex: 'progress_msg',
      key: 'progress_msg',
      width: 320,
      render: (value) => {
        if (!value) return '-';
        const formattedText = value.replace(/\\n/g, '\n');
        return (
          <Tooltip
            placement="topLeft"
            title={<pre className="rb:m-0 rb:max-h-50 rb:overflow-y-auto rb:whitespace-pre-wrap">{formattedText}</pre>}
          >
            <div className="rb:max-w-80 rb:line-clamp-2 rb:wrap-break-word rb:whitespace-pre-wrap rb:leading-normal">
              {formattedText}
            </div>
          </Tooltip>
        );
      },
    },
    { title: 'ID', dataIndex: 'id', key: 'id' },
    {
      title: t('common.operation'),
      key: 'action',
      fixed: 'right',
      width: 80,
      render: (_: unknown, record: V1DocumentsItem) => (
        <Dropdown menu={{ items: getOptMenuItems(record) }} trigger={['click']}>
          <Button type="text" aria-label={t('common.operation')} icon={<MoreOutlined />} />
        </Dropdown>
      ),
    },
  ];

  const createItems: MenuProps['items'] = [
    ...(hasAction('business.knowledge:upload') ? [{
      key: 'uploadFile',
      icon: <div className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/knowledgeBase/image.png')]" />,
      label: t('common.uploadFile'),
      onClick: () => openFilePicker('open', folder.parent_id ?? knowledgeBase.id),
    }] : []),
    ...(hasAction('business.knowledge:create') ? [{
      key: 'folder',
      icon: <div className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/knowledgeBase/folder.svg')]" />,
      label: <span>{t('knowledgeBase.createA')}{t('knowledgeBase.folder')}</span>,
      onClick: () => createFolderModalRef.current?.handleOpen({
        kb_id: knowledgeBase.id,
        parent_id: folder.parent_id ?? knowledgeBase.id,
        parent_name: folderPath.find((item) => item.id === folder.parent_id)?.name,
      }, undefined, folderPath.map((item) => item.name), true),
    }] : []),
  ];

  const isSyncKnowledgeBase = typeof knowledgeBase?.processing_configuration?.sources?.website === 'object' || typeof knowledgeBase?.processing_configuration?.sources?.third_party === 'object';

  return (
    <>
      <Flex vertical gap={16} className="rb:h-full rb:min-w-0 rb:flex-1 rb:pt-3! rb:pr-3!">
        <Flex align="center" justify="space-between">
          <Flex align="center" gap={12}>
            <DirectoryToggle
              directoryCollapsed={directoryCollapsed}
              onToggleDirectory={onToggleDirectory}
            />
          </Flex>
          <Flex align="center" justify="flex-end" gap={12} className="rb:flex-1">
            <SearchInput
              placeholder={t('knowledgeBase.search')}
              variant="outlined"
              onSearch={(value) => setQuery((previous) => ({ ...previous, keywords: value }))}
            />
            {isSyncKnowledgeBase ? (
              hasAction('business.knowledge:sync') && (
                <Button type="primary" loading={isSyncing} onClick={isSyncing ? stopSyncing : handleSync}>
                  {isSyncing ? t('knowledgeBase.syncing') : t('knowledgeBase.syncNow')}
                </Button>
              )
            ) : (
              <>
                {createItems.length > 0 && <Dropdown menu={{ items: createItems }} trigger={['click']}>
                  <Button type="primary">+ {t('knowledgeBase.createImport')}</Button>
                </Dropdown>}
                <Upload
                  ref={uploadRef}
                  multiple
                  accept={acceptFileTypes}
                  showUploadList={false}
                  beforeUpload={handleBeforeUpload}
                  className="rb:hidden"
                >
                  <span />
                </Upload>
              </>
            )}
          </Flex>
        </Flex>

        <div className="rb:flex-1 rb:overflow-hidden">
          <Table<V1DocumentsItem, V1DocumentListQuery>
            ref={tableRef}
            apiUrl={apiUrl}
            onLoad={tracking.onLoad}
            onChange={() => { setTracedDocumentId(undefined); tracking.reset(); }}
            projectRows={items => items.flatMap(row => tracking.rows.get(row.id) ?? [])}
            apiParams={tableQuery as V1DocumentListQuery}
            columns={columns}
            rowKey="id"
            scrollX={1500}
            fillHeight
          />
        </div>
      </Flex>
      <ProcessingTraceDrawer
        key={knowledgeBaseId}
        kbId={knowledgeBaseId}
        row={tracedRow}
        onNewState={tracking.refreshRow}
        onClose={() => setTracedDocumentId(undefined)}
      />
      <DocumentDetailDrawer
        liveRows={tracking.rows}
        ref={documentDetailDrawerRef}
        knowledgeBaseId={knowledgeBaseId}
        onStatusChange={refreshTable}
      />
      <RelatedWikiDrawer
        ref={relatedWikiDrawerRef}
        knowledgeBaseId={knowledgeBaseId}
        onOpenWikiPage={onOpenWikiPage}
      />
      <UploadFileModalV1
        ref={uploadFileModalRef}
        refresh={refreshAfterFileChange}
        onRechunk={onReparse}
        onRequestFiles={() => openFilePicker('append')}
      />
      <CreateFolderModal ref={createFolderModalRef} refreshTable={onRefreshDirectory} />
    </>
  );
});

export default PrivateFileWorkspace;
