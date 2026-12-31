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
import {
  DeleteOutlined,
  FolderOutlined,
  MoreOutlined,
  ReloadOutlined,
  SortAscendingOutlined,
  SortDescendingOutlined,
} from '@ant-design/icons';
import { App, Button, Dropdown, Flex, Select, Space, Upload } from 'antd';
import type { MenuProps, TableProps, UploadProps } from 'antd';
import type { UploadRef } from 'antd/es/upload/Upload';
import { useTranslation } from 'react-i18next';

import {
  createSync,
  downloadFile,
  knowledgesChunkPolicy,
} from '@/api/knowledgeBase';
import { getDocumentListV1Url, rechunkDocumentV1 } from '@/api/knowledgeBaseDocument';
import SearchInput from '@/components/SearchInput';
import Table, { type TableRef } from '@/components/Table';
import type { BreadcrumbItem } from '@/hooks/useBreadcrumbManager';
import { usePermission } from '@/hooks/usePermission';
import type {
  CreateFolderModalRef,
  FolderFormData,
} from '@/views/KnowledgeBase/types';
import type { V1KnowledgeListItem } from '@/views/KnowledgeBase/typesV1';
import DirectoryToggle from '../DirectoryToggle';
import DocumentTraceDrawer, { type DocumentTraceDrawerRef } from './DocumentTrace/DocumentTraceDrawer';
import CreateFolderModal from '../../CreateFolderModal';
import UploadFileModalV1, { type UploadFileModalV1Ref } from '../../UploadFileModalV1';
import type {
  ProcessingDispatchResult,
  V1DocumentListQuery,
  V1DocumentListResponse,
  V1DocumentsItem,
} from '../../../typesDocumentV1';
import { isQaDocument } from '../../../typesDocumentV1';
import DocumentDetailDrawer, { type DocumentDetailDrawerRef } from './DocumentDetailDrawer';
import DocumentFilterPopover, { ActiveFilterBar } from './DocumentFilterPopover';
import DocumentMoveModal from './DocumentMoveModal';
import {
  filtersFromQuery,
  filtersToQueryPatch,
  type DocumentFilters,
} from './documentFilters';
import useDocumentColumns from './hooks/useDocumentColumns';
import useDocumentBatchActions from './hooks/useDocumentBatchActions';
import useDocumentListPolling from './hooks/useDocumentListPolling';

export interface PrivateFileWorkspaceRef {
  refreshTable: () => void;
  openCreateFolder: (parentId: string, parentName?: string, parentPath?: string[]) => void;
}

/** Default allowed file extensions, aligned with the backend chunk-policy list (lowercase, dot-prefixed). */
const DEFAULT_ALLOWED_EXTENSIONS = ['.pdf', '.doc', '.docx', '.ppt', '.pptx', '.xls', '.xlsx', '.csv', '.txt', '.md', '.markdown', '.htm', '.html', '.json', '.jsonl', '.ldjson', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.mp3', '.wav', '.mp4', '.mov'];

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
  onOpenWikiPage: (pageId: string) => Promise<boolean> | void;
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
  const { message: messageApi } = App.useApp();
  const tableRef = useRef<TableRef>(null);
  const documentDetailDrawerRef = useRef<DocumentDetailDrawerRef>(null);
  const documentTraceDrawerRef = useRef<DocumentTraceDrawerRef>(null);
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
  const [rows, setRows] = useState<V1DocumentsItem[]>([]);
  const [pageVersion, setPageVersion] = useState(0);
  const [traceDrawerOpen, setTraceDrawerOpen] = useState(false);
  const apiUrl = getDocumentListV1Url(knowledgeBaseId);
  const filters = useMemo(() => filtersFromQuery(query), [query]);

  const handleFiltersChange = useCallback((next: DocumentFilters) => {
    setQuery((previous) => {
      const merged = { ...previous, ...filtersToQueryPatch(next) };
      Object.keys(merged).forEach((key) => {
        if (merged[key] === undefined) delete merged[key];
      });
      return merged;
    });
  }, [setQuery]);

  const sortField = query.orderby === 'file_name' ? 'file_name' : 'created_at';
  const sortDesc = query.desc !== false && query.desc !== 'false';

  const handleSortFieldChange = (value: string) => {
    setQuery((previous) => ({ ...previous, orderby: value, desc: sortDesc }));
  };

  const toggleSortOrder = () => {
    setQuery((previous) => ({ ...previous, orderby: sortField, desc: !sortDesc }));
  };

  const refreshTable = useCallback(() => tableRef.current?.loadData(), []);
  const refreshAfterFileChange = useCallback(() => {
    refreshTable();
    void onRefreshKnowledgeBase(true);
  }, [onRefreshKnowledgeBase, refreshTable]);

  useEffect(() => {
    refreshTable();
  }, [apiUrl, refreshTable]);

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

  const handleBeforeUpload: NonNullable<UploadProps['beforeUpload']> = (file, fileList) => {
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

  const handleRechunking = useCallback((item: V1DocumentsItem) => {
    if (hasAction('business.knowledge:save_config')) {
      uploadFileModalRef.current?.handleRechunk(item, knowledgeBaseId);
      return;
    }
    rechunkDocumentV1(item.id)
      .then((result) => {
        const status = result.processing.status;
        if (status === 'dispatch_unknown') {
          messageApi.warning(t('knowledgeBase.documentTrace.retryDispatchUnknown'));
        } else if (status === 'dispatch_failed') {
          messageApi.error(t('knowledgeBase.documentTrace.retryFailed'));
        } else if (status === 'already_processing') {
          messageApi.info(t('knowledgeBase.documentTrace.retryAlreadyProcessing'));
        } else {
          messageApi.success(t('knowledgeBase.documentTrace.retrySuccess'));
        }
        refreshTable();
      })
  }, [hasAction, knowledgeBaseId, messageApi, refreshTable, t]);

  const batch = useDocumentBatchActions({
    knowledgeBaseId,
    onAfterChange: refreshAfterFileChange,
  });
  const { clearSelection: clearBatchSelection, selectedKeys: batchSelectedKeys, handleSelectionChange, confirmDelete, openMove } = batch;

  const handleDelete = useCallback((item: V1DocumentsItem) => {
    if (!item?.id) return;
    confirmDelete([item]);
  }, [confirmDelete]);

  const getOptMenuItems = useCallback((row: V1DocumentsItem): MenuProps['items'] => {
    const isQa = isQaDocument(row);
    return [
      {
        key: 'trace',
        label: t('knowledgeBase.documentTrace.viewTrace'),
        onClick: () => documentTraceDrawerRef.current?.handleOpen(row),
      },
      ...(!isQa && hasAction('business.knowledge:reparse') ? [{
        key: 'rechunking',
        label: t('knowledgeBase.reparseTitle'),
        onClick: () => handleRechunking(row),
      }] : []),
      ...(hasAction('business.knowledge:save_config') ? [{
        key: 'move',
        label: t('knowledgeBase.batch.move'),
        onClick: () => openMove([row]),
      }] : []),
      ...(isQa ? [{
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
  }, [openMove, handleDelete, handleRechunking, hasAction, t]);

  const openDetail = useCallback((record: V1DocumentsItem) => {
    documentDetailDrawerRef.current?.handleOpen(record, folderPath);
  }, [folderPath]);

  const openTrace = useCallback((record: V1DocumentsItem) => {
    documentTraceDrawerRef.current?.handleOpen(record);
  }, []);

  const renderActions = useCallback((record: V1DocumentsItem) => (
    <Space size="middle">
      <Dropdown menu={{ items: getOptMenuItems(record) }} trigger={['click']}>
        <MoreOutlined className="rb:text-base rb:font-semibold" />
      </Dropdown>
    </Space>
  ), [getOptMenuItems]);

  const columns = useDocumentColumns({
    showActionColumn: hasAction('business.knowledge:download') || hasAction('business.knowledge:delete') || hasAction('business.knowledge:reparse'),
    onOpenDetail: openDetail,
    onOpenTrace: openTrace,
    renderActions,
  });

  const handleTableLoad = useCallback((response: V1DocumentListResponse) => {
    const items = Array.isArray(response?.items) ? response.items : [];
    setRows(items);
    setPageVersion((version) => version + 1);
    clearBatchSelection();
  }, [clearBatchSelection]);

  const { resetPolling } = useDocumentListPolling({
    kbId: knowledgeBaseId,
    enabled: Boolean(knowledgeBaseId) && !traceDrawerOpen,
    tableRef,
    rows,
    pageVersion,
    setRows,
  });

  const liveRows = useMemo(() => new Map(rows.map((item) => [item.id, item])), [rows]);

  const handleModalRechunk = useCallback((_id: string, processing: ProcessingDispatchResult) => {
    if (processing.status === 'dispatch_unknown') {
      messageApi.warning(t('knowledgeBase.documentTrace.retryDispatchUnknown'));
    } else if (processing.status === 'dispatch_failed') {
      messageApi.error(t('knowledgeBase.documentTrace.retryFailed'));
    } else if (processing.status === 'already_processing') {
      messageApi.info(t('knowledgeBase.documentTrace.retryAlreadyProcessing'));
    } else {
      messageApi.success(t('knowledgeBase.documentTrace.retrySuccess'));
    }
    resetPolling();
    refreshAfterFileChange();
  }, [messageApi, refreshAfterFileChange, resetPolling, t]);

  const rowSelection: TableProps<V1DocumentsItem>['rowSelection'] = useMemo(() => ({
    selectedRowKeys: batchSelectedKeys,
    onChange: handleSelectionChange,
  }), [batchSelectedKeys, handleSelectionChange]);

  const hasBatchActions = hasAction('business.knowledge:save_config')
    || hasAction('business.knowledge:delete')
    || hasAction('business.knowledge:reparse');

  const allCurrentSelected = rows.length > 0 && rows.every((row) => batchSelectedKeys.includes(row.id));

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
        <Flex align="center" justify="space-between" gap={12}>
          <Flex align="center" gap={10} className="rb:min-w-0 rb:flex-1">
            <DirectoryToggle
              directoryCollapsed={directoryCollapsed}
              onToggleDirectory={onToggleDirectory}
            />
            <SearchInput
              className="rb:w-60!"
              placeholder={t('knowledgeBase.search')}
              variant="outlined"
              onSearch={(value) => setQuery((previous) => ({ ...previous, keywords: value }))}
            />
            <DocumentFilterPopover value={filters} onChange={handleFiltersChange} />
          </Flex>
          <Flex align="center" gap={8} className="rb:shrink-0">
            <Flex align="center" gap={4}>
              <Select
                aria-label={t('knowledgeBase.filters.sort.label')}
                style={{ width: 108 }}
                value={sortField}
                onChange={handleSortFieldChange}
                options={[
                  { value: 'created_at', label: t('knowledgeBase.filters.sort.uploadTime') },
                  { value: 'file_name', label: t('knowledgeBase.filters.sort.fileName') },
                ]}
              />
              <Button
                aria-label={t(sortDesc ? 'knowledgeBase.filters.sort.desc' : 'knowledgeBase.filters.sort.asc')}
                icon={sortDesc ? <SortDescendingOutlined /> : <SortAscendingOutlined />}
                onClick={toggleSortOrder}
              />
            </Flex>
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

        <Flex vertical className="rb:flex-1! rb:min-h-0">
          <ActiveFilterBar value={filters} onChange={handleFiltersChange} />
          {batch.selectedKeys.length > 0 && (
            <Flex
              align="center"
              justify="space-between"
              gap={12}
              className="rb:bg-[#f7f9ff] rb:border-b rb:border-b-[#e8edf9] rb:px-3! rb:py-2!"
            >
              <Flex align="center" gap={12} className="rb:min-w-0">
                <span className="rb:whitespace-nowrap rb:text-[13px] rb:font-medium rb:text-gray-800">
                  {t('knowledgeBase.batch.selectedCount', { count: batch.selectedKeys.length })}
                </span>
                {!allCurrentSelected && rows.length > 0 && (
                  <Button
                    type="link"
                    size="small"
                    className="rb:px-0! rb:text-[13px]!"
                    disabled={batch.busy}
                    onClick={() => batch.handleSelectionChange(rows.map((row) => row.id), rows)}
                  >
                    {t('knowledgeBase.batch.selectAllCurrent', { count: rows.length })}
                  </Button>
                )}
                <Button
                  type="link"
                  size="small"
                  className="rb:px-0! rb:text-[13px]!"
                  disabled={batch.busy}
                  onClick={batch.clearSelection}
                >
                  {t('knowledgeBase.batch.cancelSelection')}
                </Button>
              </Flex>
              <Flex align="center" gap={8} className="rb:shrink-0">
                {hasAction('business.knowledge:save_config') && (
                  <Button
                    icon={<FolderOutlined />}
                    disabled={batch.busy}
                    onClick={() => batch.openMove(batch.selectedRows)}
                  >
                    {t('knowledgeBase.batch.move')}
                  </Button>
                )}
                {hasAction('business.knowledge:reparse') && (
                  <Button
                    icon={<ReloadOutlined />}
                    disabled={batch.busy}
                    onClick={() => batch.confirmRechunk(batch.selectedRows)}
                  >
                    {t('knowledgeBase.batch.rechunk')}
                  </Button>
                )}
                {hasAction('business.knowledge:delete') && (
                  <Button
                    danger
                    icon={<DeleteOutlined />}
                    disabled={batch.busy}
                    onClick={() => batch.confirmDelete(batch.selectedRows)}
                  >
                    {t('knowledgeBase.batch.delete')}
                  </Button>
                )}
              </Flex>
            </Flex>
          )}
          <div className="rb:flex-1 rb:min-h-0 rb:overflow-hidden">
            <Table<V1DocumentsItem, V1DocumentListQuery>
              ref={tableRef}
              apiUrl={apiUrl}
              apiParams={query as V1DocumentListQuery}
              columns={columns}
              rowKey="id"
              rowSelection={hasBatchActions ? rowSelection : undefined}
              scrollX={1500}
              fillHeight
              onLoad={handleTableLoad}
            />
          </div>
        </Flex>
      </Flex>
      <DocumentDetailDrawer
        ref={documentDetailDrawerRef}
        knowledgeBaseId={knowledgeBaseId}
        liveRows={liveRows}
        onStatusChange={refreshTable}
      />
      <DocumentTraceDrawer
        ref={documentTraceDrawerRef}
        knowledgeBaseId={knowledgeBaseId}
        onRefreshList={refreshTable}
        onOpenChange={setTraceDrawerOpen}
        onOpenWikiPage={onOpenWikiPage}
      />
      <DocumentMoveModal
        open={batch.moveOpen}
        knowledgeBaseId={knowledgeBaseId}
        count={batch.moveCount}
        documentName={batch.moveSingle ? batch.moveName : undefined}
        currentPath={folderPath.map((item) => item.name).join(' / ')}
        loading={batch.busy}
        onCancel={batch.closeMove}
        onConfirm={batch.confirmMove}
      />
      <UploadFileModalV1
        ref={uploadFileModalRef}
        refresh={refreshAfterFileChange}
        onRechunk={handleModalRechunk}
        onRequestFiles={() => openFilePicker('append')}
      />
      <CreateFolderModal ref={createFolderModalRef} refreshTable={onRefreshDirectory} />
    </>
  );
});

export default PrivateFileWorkspace;
