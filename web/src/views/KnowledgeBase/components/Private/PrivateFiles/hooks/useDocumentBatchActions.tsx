import { useCallback, useRef, useState } from 'react';
import type { Key } from 'react';
import { App } from 'antd';
import { useTranslation } from 'react-i18next';

import {
  batchDeleteDocumentsV1,
  batchMoveDocumentsV1,
  batchRechunkDocumentsV1,
} from '@/api/knowledgeBaseDocument';
import { usePermission } from '@/hooks/usePermission';
import type {
  V1DocumentBatchFailure,
  V1DocumentBatchResult,
  V1DocumentsItem,
} from '@/views/KnowledgeBase/typesDocumentV1';

const MAX_BATCH_SIZE = 200;

type BatchOperation = 'move' | 'delete' | 'rechunk';

const OPERATION_PERMISSION: Record<BatchOperation, string> = {
  move: 'business.knowledge:save_config',
  delete: 'business.knowledge:delete',
  rechunk: 'business.knowledge:reparse',
};

const SUCCESS_KEY: Record<BatchOperation, string> = {
  move: 'moveSuccess',
  delete: 'deleteSuccess',
  rechunk: 'rechunkSuccess',
};

const KNOWN_FAILURE_CODES = new Set([
  'KB_DOCUMENT_SHARED_FILE',
  'KB_DOCUMENT_MOVE_FAILED',
  'KB_DOCUMENT_DELETE_FAILED',
  'KB_DOCUMENT_UNAVAILABLE',
  'KB_DOCUMENT_ALREADY_PROCESSING',
  'KB_TASK_DISPATCH_FAILED',
  'KB_TASK_DISPATCH_UNKNOWN',
  'KB_DOCUMENT_QA_RECHUNK_UNSUPPORTED',
  'KB_FILE_NOT_FOUND',
  'KB_FILE_STORAGE_KEY_MISSING',
]);

interface UseDocumentBatchActionsOptions {
  knowledgeBaseId: string;
  onAfterChange: () => void;
}

/** Selection state and batch move/delete/rechunk flows for the document list. */
const useDocumentBatchActions = ({ knowledgeBaseId, onAfterChange }: UseDocumentBatchActionsOptions) => {
  const { t } = useTranslation();
  const { message: messageApi, modal } = App.useApp();
  const { hasAction } = usePermission();
  const [selectedKeys, setSelectedKeys] = useState<Key[]>([]);
  const [selectedRows, setSelectedRows] = useState<V1DocumentsItem[]>([]);
  const [busy, setBusy] = useState(false);
  const [moveOpen, setMoveOpen] = useState(false);
  const [moveCount, setMoveCount] = useState(0);
  const [moveName, setMoveName] = useState<string | undefined>(undefined);
  const [moveSingle, setMoveSingle] = useState(false);
  const moveRowsRef = useRef<V1DocumentsItem[]>([]);

  const canOperate = useCallback((operation: BatchOperation): boolean => {
    if (hasAction(OPERATION_PERMISSION[operation])) return true;
    messageApi.warning(t('common.permissionDenied'));
    return false;
  }, [hasAction, messageApi, t]);

  const clearSelection = useCallback(() => {
    setSelectedKeys([]);
    setSelectedRows([]);
  }, []);

  const handleSelectionChange = useCallback((keys: Key[], rows: V1DocumentsItem[]) => {
    setSelectedKeys(keys);
    setSelectedRows(rows);
  }, []);

  const failureReason = useCallback((failure: V1DocumentBatchFailure): string => {
    if (failure.code && KNOWN_FAILURE_CODES.has(failure.code)) {
      return t(`knowledgeBase.batch.failureCode.${failure.code}`);
    }
    return failure.message || failure.code || '—';
  }, [t]);

  const showFailures = useCallback((failures: V1DocumentBatchFailure[], rows: V1DocumentsItem[]) => {
    if (!failures.length) return;
    const nameById = new Map(rows.map((row) => [row.id, row.file_name]));
    modal.warning({
      title: t('knowledgeBase.batch.failuresTitle'),
      width: 560,
      okText: t('common.confirm'),
      content: (
        <ul className="rb:m-0! rb:max-h-80 rb:list-none rb:overflow-y-auto rb:p-0!">
          {failures.map((failure, index) => (
            <li
              key={`${failure.document_id}-${index}`}
              className="rb:border-b rb:border-[#EEF1F4] rb:py-2.5 rb:last:border-b-0"
            >
              <div className="rb:text-[13px] rb:font-medium rb:text-gray-800 rb:wrap-anywhere">
                {nameById.get(failure.document_id) ?? failure.document_id}
              </div>
              <div className="rb:mt-1 rb:text-[12px] rb:text-[#C23C2C] rb:wrap-anywhere">
                {failureReason(failure)}
              </div>
            </li>
          ))}
        </ul>
      ),
    });
  }, [failureReason, modal, t]);

  const submit = useCallback((
    operation: BatchOperation,
    rows: V1DocumentsItem[],
    parentId?: string,
  ): Promise<void> => {
    if (!canOperate(operation)) return Promise.resolve();
    const ids = Array.from(new Set(rows.map((row) => row.id).filter(Boolean)));
    if (!ids.length) return Promise.resolve();
    if (ids.length > MAX_BATCH_SIZE) {
      messageApi.warning(t('knowledgeBase.batch.maxExceeded', { max: MAX_BATCH_SIZE }));
      return Promise.resolve();
    }
    setBusy(true);
    const request: Promise<V1DocumentBatchResult> = operation === 'move'
      ? batchMoveDocumentsV1(knowledgeBaseId, { document_ids: ids, parent_id: parentId || knowledgeBaseId })
      : operation === 'delete'
        ? batchDeleteDocumentsV1(knowledgeBaseId, { document_ids: ids })
        : batchRechunkDocumentsV1(knowledgeBaseId, { document_ids: ids });

    return request
      .then((result) => {
        const success = result?.success_count ?? 0;
        const failure = result?.failure_count ?? 0;
        const failures = Array.isArray(result?.failures) ? result.failures : [];
        if (success > 0 && failure === 0) {
          messageApi.success(t(`knowledgeBase.batch.${SUCCESS_KEY[operation]}`, { count: success }));
        } else if (success > 0) {
          messageApi.warning(t('knowledgeBase.batch.partialResult', { success, failure }));
          showFailures(failures, rows);
        } else {
          messageApi.error(t('knowledgeBase.batch.allFailed'));
          showFailures(failures, rows);
        }
        clearSelection();
        onAfterChange();
      })
      .catch(() => undefined)
      .finally(() => setBusy(false));
  }, [canOperate, clearSelection, knowledgeBaseId, messageApi, onAfterChange, showFailures, t]);

  const confirmDelete = useCallback((rows: V1DocumentsItem[]) => {
    if (!rows.length || !canOperate('delete')) return;
    const single = rows.length === 1;
    modal.confirm({
      title: t(single ? 'knowledgeBase.batch.deleteSingleTitle' : 'knowledgeBase.batch.deleteTitle'),
      content: single
        ? t('knowledgeBase.batch.deleteSingleConfirm', { name: rows[0].file_name })
        : t('knowledgeBase.batch.deleteConfirm', { count: rows.length }),
      okText: t('knowledgeBase.batch.confirmDelete'),
      okType: 'danger',
      onOk: () => submit('delete', rows),
    });
  }, [modal, submit, t, canOperate]);

  const confirmRechunk = useCallback((rows: V1DocumentsItem[]) => {
    if (!rows.length || !canOperate('rechunk')) return;
    modal.confirm({
      title: t('knowledgeBase.batch.rechunkTitle'),
      content: t('knowledgeBase.batch.rechunkConfirm', { count: rows.length }),
      okText: t('knowledgeBase.batch.confirmRechunk'),
      onOk: () => submit('rechunk', rows),
    });
  }, [modal, submit, t, canOperate]);

  const openMove = useCallback((rows: V1DocumentsItem[], single = false) => {
    if (!rows.length || !canOperate('move')) return;
    if (rows.length > MAX_BATCH_SIZE) {
      messageApi.warning(t('knowledgeBase.batch.maxExceeded', { max: MAX_BATCH_SIZE }));
      return;
    }
    moveRowsRef.current = rows;
    setMoveCount(rows.length);
    setMoveSingle(single);
    setMoveName(single && rows.length === 1 ? rows[0].file_name : undefined);
    setMoveOpen(true);
  }, [canOperate, messageApi, t]);

  const closeMove = useCallback(() => setMoveOpen(false), []);

  const confirmMove = useCallback((parentId: string) => {
    setMoveOpen(false);
    return submit('move', moveRowsRef.current, parentId);
  }, [submit]);

  return {
    selectedKeys,
    selectedRows,
    busy,
    moveOpen,
    moveCount,
    moveName,
    moveSingle,
    clearSelection,
    handleSelectionChange,
    confirmDelete,
    confirmRechunk,
    openMove,
    closeMove,
    confirmMove,
  };
};

export default useDocumentBatchActions;
