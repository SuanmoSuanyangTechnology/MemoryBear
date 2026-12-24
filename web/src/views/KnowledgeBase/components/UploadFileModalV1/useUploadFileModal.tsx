import { useEffect, useRef, useState } from 'react';
import { flushSync } from 'react-dom';
import { App, Flex, Form, Progress, theme } from 'antd';
import type { FormInstance } from 'antd';
import {
  CheckCircleFilled,
  DownOutlined,
  LoadingOutlined,
  UpOutlined,
  UploadOutlined,
  WarningFilled,
} from '@ant-design/icons';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import {
  createDocumentWithFile,
  getDocumentDetailV1,
  patchDocumentConfiguration,
  rechunkDocumentV1,
  uploadAndParseDocument,
} from '@/api/knowledgeBaseDocument';
import { knowledgesChunkPolicy } from '@/api/knowledgeBase';
import { getKnowledgeBaseDetailV1, getKnowledgeConfigurationOptions } from '@/api/knowledgeBaseV1';
import { useUploadProgress, type UploadTask, type UploadTaskStatus } from '@/store/uploadProgress';
import { getFileIconClassByMimeType } from '@/utils/fileIcon';
import type { KnowledgeBaseDocumentData, KnowledgeBaseFormData } from '@/views/KnowledgeBase/types';
import type {
  DocumentProcessingWrite,
  ProcessingDispatchResult,
} from '@/views/KnowledgeBase/typesDocumentV1';
import type { V1ConfigurationOptions, V1KnowledgeListItem } from '@/views/KnowledgeBase/typesV1';
import useCreateModalModels from './useCreateModalModels';
import { fieldSectionMap } from '../CreateKnowledgeBaseModal/constants';
import {
  defaultFormValues,
  documentToFormValues,
  formValuesToProcessingConfiguration,
  isConfigSectionKey,
  processingConfigurationToFormValues,
} from './constants';
import type {
  ConfigSectionKey,
  SelectedFile,
  UploadFileModalV1Props,
  UploadFormValues,
} from './types';
import RbAlert from '@/components/RbAlert';
import Tag from '@/components/Tag'
import StatusTag from '@/components/StatusTag'

/** Default per-file size limit (100 MB, in bytes) applied when the backend does not return one. */
const DEFAULT_MAX_FILE_SIZE = 100 * 1024 * 1024;

const toSelectedFiles = (files: File[]): SelectedFile[] =>
  files.map((file, index) => ({
    uid: `${Date.now()}-${index}-${file.name}`,
    name: file.name,
    size: file.size,
    originFile: file,
  }));

/** When dispatch fails or the result is unknown, prompt the user to verify instead of treating it as pure success. */
const hasDispatchIssue = (processing?: ProcessingDispatchResult): boolean =>
  processing?.status === 'dispatch_failed' || processing?.status === 'dispatch_unknown';

const UPLOAD_NOTIFICATION_KEY = 'knowledge-base-upload-progress';
// Keep enough browser connections free for the document table refresh request.
const UPLOAD_CONCURRENCY = 4;
// Coalesce per-file list refreshes instead of aborting a previous refresh request on every upload finish.
const UPLOAD_LIST_REFRESH_DELAY = 800;

/** Run async tasks with a bounded concurrency and return every settled result. */
const runWithConcurrency = async <T, R>(
  items: T[],
  limit: number,
  worker: (item: T) => Promise<R>,
): Promise<PromiseSettledResult<R>[]> => {
  const results: PromiseSettledResult<R>[] = new Array(items.length);
  let nextIndex = 0;
  const runners = Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (nextIndex < items.length) {
      const currentIndex = nextIndex++;
      try {
        const value = await worker(items[currentIndex]);
        results[currentIndex] = { status: 'fulfilled', value };
      } catch (reason) {
        results[currentIndex] = { status: 'rejected', reason };
      }
    }
  });
  await Promise.all(runners);
  return results;
};

/** Manages the upload modal's file list, form validation targeting, and modal state for the presentation components to consume. */
const useUploadFileModal = ({ refresh }: UploadFileModalV1Props) => {
  const { t } = useTranslation();
  const { message: messageApi, notification: notificationApi } = App.useApp();
  const { token } = theme.useToken();
  const [form] = Form.useForm<UploadFormValues>();
  const [visible, setVisible] = useState(false);
  const [loading, setLoading] = useState(false);
  const [activeSection, setActiveSection] = useState<ConfigSectionKey>('parsing');
  const [fileList, setFileList] = useState<SelectedFile[]>([]);
  const [isRechunkMode, setIsRechunkMode] = useState(false);
  const [isParentChildMode, setIsParentChildMode] = useState<boolean | null>(null);
  const [maxFileSize, setMaxFileSize] = useState<number | null>(DEFAULT_MAX_FILE_SIZE);
  const contextRef = useRef<{ knowledgeBaseId: string; parentId?: string; kbName: string }>({ knowledgeBaseId: '', kbName: '' });
  const rechunkDocumentRef = useRef<string | null>(null);
  const rechunkRequestIdRef = useRef(0);
  const uploadNotificationTimerRef = useRef<number | null>(null);
  const uploadListRefreshTimerRef = useRef<number | null>(null);
  const { addTasks, updateProgress, finishTask, dismiss, setExpanded } = useUploadProgress();

  const { customModels, getTypeList, resetModelInfo } = useCreateModalModels({
    form: form as unknown as FormInstance<KnowledgeBaseFormData>,
    datasets: null,
    visible,
  });

  const resetParsingForm = () => {
    form.resetFields();
    form.setFieldsValue(defaultFormValues);
  };

  /** Refresh the bottom-right notification with the same key to avoid producing multiple notifications for multiple files. */
  /** Refresh the bottom-right notification with the same key; tasks from multiple uploads are grouped and accumulated by knowledge base. */
  const cancelScheduledUploadNotification = () => {
    if (uploadNotificationTimerRef.current !== null) {
      window.clearTimeout(uploadNotificationTimerRef.current);
      uploadNotificationTimerRef.current = null;
    }
  };

  const renderUploadNotification = () => {
    cancelScheduledUploadNotification();
    const { tasks, dismissed, expanded } = useUploadProgress.getState();
    if (tasks.length === 0 || dismissed) return;

    const uploadingCount = tasks.filter((task) => task.status === 'uploading').length;
    const successCount = tasks.filter((task) => task.status === 'success' || task.status === 'dispatch_issue').length;
    const failedCount = tasks.filter((task) => task.status === 'failed').length;
    const doneCount = tasks.length - uploadingCount;
    const allDone = uploadingCount === 0;
    const hasFailure = failedCount > 0;
    const hasIssue = hasFailure || tasks.some((task) => task.status === 'dispatch_issue');
    const totalBytes = tasks.reduce((sum, task) => sum + task.total, 0);
    const loadedBytes = tasks.reduce((sum, task) => sum + task.loaded, 0);
    const overallPercent = totalBytes > 0 ? Math.min(100, Math.round((loadedBytes / totalBytes) * 100)) : 0;

    const kbNames = Array.from(new Set(tasks.map((task) => task.kbName)));
    const groups = new Map<string, UploadTask[]>();
    tasks.forEach((task) => {
      const group = groups.get(task.batchId) ?? [];
      group.push(task);
      groups.set(task.batchId, group);
    });

    notificationApi.open({
      key: UPLOAD_NOTIFICATION_KEY,
      placement: 'bottomRight',
      duration: 0,
      onClose: () => dismiss(),
      message: (
        <Flex gap={12} className={`rb:p-4!${expanded ? ' rb:pb-0!' : ''}`}>
          <Tag
            circle={true}
            color={hasFailure && allDone ? 'error' : 'success'}
            variant="borderless"
            className="rb:shrink-0! rb:size-9! rb:text-center rb:text-[18px]! rb:py-1.75!"
          >
            <UploadOutlined />
          </Tag>
          <Flex vertical gap={4} className="rb:flex-1 rb:pr-3!">
            <Flex align="center" justify="space-between" gap={6} className="rb:w-full!">
              <div className="rb:font-semibold rb:truncate">
                {allDone
                  ? t('knowledgeBase.uploadModal.importCompleted', { done: doneCount, total: tasks.length })
                  : t('knowledgeBase.uploadModal.importing', { done: doneCount, total: tasks.length })}
              </div>
              <button
                type="button"
                title={t('knowledgeBase.uploadModal.togglePanel')}
                aria-label={t('knowledgeBase.uploadModal.togglePanel')}
                onClick={(e) => {
                  e.stopPropagation();
                  setExpanded(!useUploadProgress.getState().expanded);
                  renderUploadNotification();
                }}
                className="rb:shrink-0 rb:size-5.5 rb:-mb-1.5! rb:cursor-pointer rb:border-none rb:bg-transparent rb:leading-none rb:text-gray-600 rb:rounded-lg rb:hover:text-gray-900 rb:hover:bg-[rgba(23,23,25,0.06)]"
              >
                {expanded ? <UpOutlined className="rb:text-xs" /> : <DownOutlined className="rb:text-xs" />}
              </button>
            </Flex>
            <div className="rb:text-xs rb:text-gray-500">
              {groups.size === 1
                ? t('knowledgeBase.uploadModal.uploadingTo', { name: tasks[0]?.kbName ?? '' })
                : t('knowledgeBase.uploadModal.uploadingToCount', { count: kbNames.length })}
            </div>
          </Flex>
        </Flex>
      ),
      description: expanded ? (
        <Flex vertical gap={8} className="rb:-mt-2!">
          <Flex vertical className="rb:px-4!">
            <Progress
              percent={overallPercent}
              showInfo={false}
              size="small"
              strokeColor={hasFailure && allDone ? token.colorError : token.colorSuccess}
            />

            <Flex align="center" gap={8}>
              {uploadingCount > 0 &&
                <Flex align="center" className="rb:text-[12px]!">
                  <StatusTag className="rb:border-none! rb:text-primary-600! rb:mr-0!" status="default" text={t('knowledgeBase.uploadModal.importingCount', { count: uploadingCount })} />
                  <span className="rb:font-medium">{uploadingCount}</span>
                </Flex>
              }
              {failedCount > 0 &&
                <Flex align="center" className="rb:text-[12px]!">
                  <StatusTag className="rb:border-none! rb:text-red-500!" status="error" text={t('knowledgeBase.uploadModal.importFailedCount', { count: failedCount })} />
                  <span className="rb:font-medium">{failedCount}</span>
                </Flex>
              }
              {successCount > 0 &&
                <Flex align="center" className="rb:text-[12px]!">
                  <StatusTag className="rb:border-none! rb:text-green-600!" status="success" text={t('knowledgeBase.uploadModal.importSuccessCount', { count: successCount })} />
                  <span className="rb:font-medium">{successCount}</span>
                </Flex>
              }
            </Flex>
          </Flex>
          <Flex vertical gap={8} className="rb-border-t rb:px-4! rb:py-3!">
            <RbAlert color={uploadingCount > 0 ? 'blue' : hasIssue ? 'red' : 'green'}>
              <Flex align="center" gap={6}>
                {hasIssue && allDone ? <WarningFilled /> : null}
                <span>
                  {uploadingCount > 0
                    ? t('knowledgeBase.uploadModal.importWarning')
                    : hasFailure
                      ? t('knowledgeBase.uploadModal.importFailedTip')
                      : hasIssue
                        ? t('knowledgeBase.uploadModal.importIssueTip')
                        : t('knowledgeBase.uploadModal.importSuccessTip')}
                </span>
              </Flex>
            </RbAlert>
            <Flex vertical gap={8} className="rb:max-h-80 rb:overflow-y-auto! rb:overflow-x-hidden! rb:pr-1! rb:[scrollbar-gutter:stable]">
              {Array.from(groups.entries()).map(([batchId, groupTasks]) => (
                <Flex vertical gap={8} key={batchId}>
                  <span className="rb:text-xs rb:text-gray-600 rb:mb-1!">
                    {t('knowledgeBase.uploadModal.uploadingTo', { name: groupTasks[0]?.kbName ?? '' })}
                  </span>
                  {groupTasks.map((task) => (
                    <Flex vertical gap={4} key={task.id}>
                      <Flex justify="space-between" gap={8} className="rb:py-1 rb:text-xs">
                        <Flex align="center" gap={8} className="rb:min-w-0 rb:flex-1">
                          <div
                            className={clsx(
                              'rb:size-6! rb:shrink-0 rb:bg-cover rb:opacity-65',
                              getFileIconClassByMimeType(task.mimeType, task.fileName),
                            )}
                          />
                          <div className="rb:min-w-0 rb:flex-1">
                            <div className="rb:truncate">{task.fileName}</div>
                            <div className="rb:mt-1 rb:truncate rb:text-gray-600">
                              {task.status === 'uploading'
                                ? t('knowledgeBase.uploadModal.fileImporting', {
                                    percent: task.total > 0 ? Math.min(100, Math.round((task.loaded / task.total) * 100)) : 0,
                                  })
                                : task.status === 'failed'
                                  ? t('knowledgeBase.uploadModal.fileFailed')
                                  : t('knowledgeBase.uploadModal.fileSuccess')
                              }
                            </div>
                          </div>
                        </Flex>
                        <span className="rb:shrink-0">
                          {task.status === 'uploading'
                            ? <LoadingOutlined className="rb:text-blue-500!" />
                            : task.status === 'failed'
                              ? <WarningFilled className="rb:text-red-500!" />
                              : <CheckCircleFilled className="rb:text-green-600!" />
                          }
                        </span>
                      </Flex>
                    </Flex>
                  ))}
                </Flex>
              ))}
            </Flex>
          </Flex>
        </Flex>
      ) : undefined,
      className: 'rb:shadow-[0_6px_28px_#17171924,0_1px_4px_#17171912]! rb:p-0!'
    });
  };

  const updateUploadProgress = (id: string, loaded: number, total?: number) => {
    updateProgress(id, loaded, total);
    // Throttle notification re-renders: xhr progress fires very frequently and
    // rebuilding the notice each time can cause scrollbar/layout flicker.
    if (uploadNotificationTimerRef.current !== null) return;
    uploadNotificationTimerRef.current = window.setTimeout(() => {
      uploadNotificationTimerRef.current = null;
      renderUploadNotification();
    }, 100);
  };

  useEffect(() => {
    return () => {
      cancelScheduledUploadNotification();
      if (uploadListRefreshTimerRef.current !== null) {
        window.clearTimeout(uploadListRefreshTimerRef.current);
        uploadListRefreshTimerRef.current = null;
      }
    };
  }, []);

  const cancelScheduledUploadRefresh = () => {
    if (uploadListRefreshTimerRef.current !== null) {
      window.clearTimeout(uploadListRefreshTimerRef.current);
      uploadListRefreshTimerRef.current = null;
    }
  };

  const scheduleUploadRefresh = () => {
    if (uploadListRefreshTimerRef.current !== null) return;
    uploadListRefreshTimerRef.current = window.setTimeout(() => {
      uploadListRefreshTimerRef.current = null;
      refresh?.();
    }, UPLOAD_LIST_REFRESH_DELAY);
  };

  const flushUploadRefresh = () => {
    cancelScheduledUploadRefresh();
    refresh?.();
  };

  const finishUploadTask = (id: string, status: UploadTaskStatus) => {
    finishTask(id, status);
    renderUploadNotification();
    if (status !== 'failed') {
      // Refresh the document list with a coalesced delay; the final flush runs after the batch settles.
      scheduleUploadRefresh();
    }
  };

  const handleClose = () => {
    setVisible(false);
    setLoading(false);
    setActiveSection('parsing');
    setIsRechunkMode(false);
    setIsParentChildMode(null);
    setMaxFileSize(DEFAULT_MAX_FILE_SIZE);
    setFileList([]);
    rechunkDocumentRef.current = null;
    form.resetFields();
    resetModelInfo();
  };

  /** Fetch the knowledge base chunking strategy: parent_child_mode determines the available chunking methods; when applyDefault, initialize the default chunking method accordingly. */
  const fetchChunkPolicy = (knowledgeBaseId: string, applyDefault = false) => {
    void knowledgesChunkPolicy(knowledgeBaseId)
      .then((response) => {
        const { parent_child_mode: parentChildMode, max_file_size: maxFileSize } = response;
        setIsParentChildMode(parentChildMode);
        setMaxFileSize(maxFileSize ?? DEFAULT_MAX_FILE_SIZE);
        if (applyDefault) {
          form.setFieldValue('chunk_strategy', parentChildMode ? 'parent-child' : 'default');
        }
      })
      .catch(() => {
        setIsParentChildMode(null);
        setMaxFileSize(DEFAULT_MAX_FILE_SIZE);
      });
  };

  /** Merge the knowledge base detail's processing config into the upload form; multimodal models fall back to space defaults when disabled. */
  const applyKnowledgeBaseDefaults = (knowledgeBase: V1KnowledgeListItem, options: V1ConfigurationOptions | null) => {
    const pc = knowledgeBase.processing_configuration;
    // The KB detail's defaults (parsing/image/chunking/qa) + multimodal group are isomorphic with a document's processing_configuration.
    const processing = {
      parsing: pc?.defaults?.parsing,
      image: pc?.defaults?.image,
      chunking: pc?.defaults?.chunking,
      qa: pc?.defaults?.qa,
      multimodal: pc?.multimodal,
    } as unknown as DocumentProcessingWrite;
    const values = processingConfigurationToFormValues(processing);

    // When the knowledge base has multimodal disabled, default the multimodal models to the
    // space-level defaults so enabling multimodal during upload still has sensible model values.
    if (!pc?.multimodal?.enabled) {
      const workspaceModels = options?.workspace_models;
      values.image2text_id = workspaceModels?.vision_model_id ?? null;
      values.audio2text_id = workspaceModels?.audio_model_id ?? null;
      values.video2text_id = workspaceModels?.video_model_id ?? null;
    }

    form.setFieldsValue(values);
  };

  // Called after the parent selects files: show the files and open the parsing config modal.
  const handleOpen = (files: File[], knowledgeBaseId: string, parentId?: string, kbName?: string) => {
    const requestId = ++rechunkRequestIdRef.current;
    contextRef.current = { knowledgeBaseId, parentId, kbName: kbName ?? '' };
    rechunkDocumentRef.current = null;
    setIsRechunkMode(false);
    setActiveSection('parsing');
    setFileList(toSelectedFiles(files));
    resetParsingForm();
    setVisible(true);
    getTypeList();
    fetchChunkPolicy(knowledgeBaseId);

    // Backfill config defaults from the knowledge base detail (and space multimodal model defaults).
    void Promise.all([
      getKnowledgeBaseDetailV1(knowledgeBaseId),
      getKnowledgeConfigurationOptions(),
    ])
      .then(([knowledgeBase, options]) => {
        if (requestId === rechunkRequestIdRef.current) {
          applyKnowledgeBaseDefaults(knowledgeBase, options);
        }
      })
      .catch(() => undefined);
  };

  // Rechunking: first backfill from the list config, then override with the detail API's processing config.
  const handleRechunk = (document: KnowledgeBaseDocumentData, knowledgeBaseId: string, parentId?: string) => {
    const requestId = ++rechunkRequestIdRef.current;
    const documentId = document.id || document.file_id;
    contextRef.current = { knowledgeBaseId, parentId, kbName: '' };
    rechunkDocumentRef.current = documentId || null;
    setIsRechunkMode(true);
    setActiveSection('parsing');
    setFileList([{
      uid: documentId || 'rechunk-document',
      name: document.file_name || '',
      size: document.file_size || 0,
      originFile: new File([], document.file_name || ''),
      documentId,
    }]);
    setVisible(true);
    getTypeList();
    fetchChunkPolicy(knowledgeBaseId);

    const legacyValues = documentToFormValues(document);
    const fillForm = (configuration?: DocumentProcessingWrite | null) => {
      const values = processingConfigurationToFormValues(configuration);
      form.setFieldsValue({
        ...values,
        // Fall back to the list config's document type when the detail is not yet returned.
        document_kind: configuration ? values.document_kind : legacyValues.document_kind,
      });
    };
    form.resetFields();
    fillForm(null);
    if (documentId) {
      getDocumentDetailV1(documentId)
        .then((detail) => {
          if (requestId === rechunkRequestIdRef.current) fillForm(detail.processing_configuration);
        })
        .catch(() => undefined);
    }
  };

  // "Add files" in the modal appends after the parent selects again, without resetting the existing config.
  const handleAddFiles = (files: File[]) => {
    setFileList((prev) => [...prev, ...toSelectedFiles(files)]);
  };

  const handleRemove = (uid: string) => {
    setFileList((prev) => prev.filter((item) => item.uid !== uid));
  };

  const handleConfirm = () => {
    if (fileList.length === 0) {
      messageApi.warning(t('knowledgeBase.uploadModal.addFileFirst'));
      return;
    }

    form
      .validateFields()
      .then((values) => {
        setLoading(true);
        const processingConfiguration = formValuesToProcessingConfiguration(values);
        const { knowledgeBaseId, parentId, kbName } = contextRef.current;
        const documentId = rechunkDocumentRef.current;

        if (isRechunkMode) {
          if (!documentId) {
            messageApi.warning(t('knowledgeBase.uploadModal.rechunkMissingId'));
            return Promise.resolve();
          }
          return patchDocumentConfiguration(documentId, { processing_configuration: processingConfiguration })
            .then(() => rechunkDocumentV1(documentId))
            .then((result) => {
              if (hasDispatchIssue(result.processing)) {
                messageApi.warning(t('knowledgeBase.uploadModal.dispatchIssue'));
              } else {
                messageApi.success(t('knowledgeBase.uploadModal.rechunkSuccess'));
              }
            });
        }

        addTasks(fileList.map((item) => ({
          id: item.uid,
          fileName: item.name,
          kbName,
          mimeType: item.originFile?.type,
          status: 'uploading',
          loaded: 0,
          total: item.size || 1,
        })));
        renderUploadNotification();
        // Close the modal immediately after starting the import; progress is shown in the bottom-right notification.
        handleClose();

        return runWithConcurrency(fileList, UPLOAD_CONCURRENCY, async (item) => {
          try {
            if (item.fileId) {
              await createDocumentWithFile({
                kb_id: knowledgeBaseId,
                file_id: item.fileId,
                processing_configuration: processingConfiguration,
              });
              finishUploadTask(item.uid, 'success');
              return undefined;
            }
            const result = await uploadAndParseDocument(
              item.originFile,
              knowledgeBaseId,
              parentId || knowledgeBaseId,
              processingConfiguration,
              {
                onUploadProgress: (event) => {
                  const total = event.total && event.total > 0 ? event.total : item.size;
                  updateUploadProgress(item.uid, event.loaded, total);
                },
              },
            );
            finishUploadTask(item.uid, hasDispatchIssue(result.processing) ? 'dispatch_issue' : 'success');
            return result.processing;
          } catch (error) {
            finishUploadTask(item.uid, 'failed');
            throw error;
          }
        })
          .then((settledResults) => {
            // Ensure the list reflects all finished uploads even when the last completion is inside the throttle window.
            flushUploadRefresh();
            const dispatchResults = settledResults
              .filter((result): result is PromiseFulfilledResult<ProcessingDispatchResult | undefined> => result.status === 'fulfilled')
              .map((result) => result.value);
            if (dispatchResults.some((result) => Boolean(result) && hasDispatchIssue(result))) {
              messageApi.warning(t('knowledgeBase.uploadModal.dispatchIssue'));
            } else if (!settledResults.some((result) => result.status === 'rejected')) {
              messageApi.success(t('knowledgeBase.uploadSuccess'));
            }
          });
      })
      .then(() => {
        // Uploads already refresh per-file in finishUploadTask; only rechunking still needs a one-time refresh here.
        if (isRechunkMode) {
          refresh?.();
          handleClose();
        }
      })
      .catch((error: { errorFields?: { name: (string | number)[] }[] }) => {
        const first = error?.errorFields?.[0];
        if (!first?.name?.length) return;
        const section = fieldSectionMap[String(first.name[0])];
        if (section && isConfigSectionKey(section) && section !== activeSection) {
          // Switch sections synchronously to ensure fields are mounted before scrolling to them.
          flushSync(() => setActiveSection(section));
        }
        form.scrollToField(first.name, { behavior: 'smooth', block: 'center', focus: true });
      })
      .finally(() => setLoading(false));
  };

  const hasInvalidFiles = fileList.some((item) => maxFileSize != null && item.size > maxFileSize);

  return {
    form,
    visible,
    loading,
    activeSection,
    setActiveSection,
    fileList,
    isRechunkMode,
    isParentChildMode,
    maxFileSize,
    hasInvalidFiles,
    customModels,
    handleOpen,
    handleAddFiles,
    handleRechunk,
    handleClose,
    handleRemove,
    handleConfirm,
  };
};

export default useUploadFileModal;
