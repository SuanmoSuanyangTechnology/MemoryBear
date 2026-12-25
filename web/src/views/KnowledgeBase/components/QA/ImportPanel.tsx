import { useCallback, useEffect, useRef, useState } from 'react';
import {
  Alert,
  App,
  Button,
  Dropdown,
  Flex,
  Progress,
  Radio,
  Spin,
  Upload,
} from 'antd';
import { DownloadOutlined, InboxOutlined, UploadOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { isAxiosError } from 'axios';
import RbDrawer from '@/components/RbDrawer';
import { getActiveQaImport, getQaProgress, submitQaImport } from '@/api/qaEntries';
import type { ImportMode, QaProgress } from '../../qaTypes';
import { parseQaImportFile, type LocalImport } from './importFile';
import { downloadTemplate } from './templates';
import { ImportNotice, Issues, type ImportResult } from './ImportNotices';

interface ImportPanelProps {
  kb: string;
  canImport: boolean;
  canReplace: boolean;
  rebuildId?: string;
  getCount: () => Promise<number>;
  onFinished: (changed: boolean, reembedding: boolean) => void;
}

const active = (job: QaProgress) => job.status === 'pending' || job.status === 'running';
const mutedClass = 'rb:text-gray-600 rb:text-xs';
const summaryMutedClass = 'rb:text-gray-600 rb:text-xs rb:px-3! rb:pb-3.5!';

// crypto.randomUUID 只在安全上下文可用，内网 HTTP 环境仍能生成独立的请求键。
function requestKey() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  return hex.replace(/^(.{8})(.{4})(.{4})(.{4})/, '$1-$2-$3-$4-');
}

/** Q&A import trigger, file validation drawer and shared re-embedding/import progress feedback. */
export default function ImportPanel({
  kb,
  canImport,
  canReplace,
  rebuildId,
  getCount,
  onFinished,
}: ImportPanelProps) {
  const { t } = useTranslation();
  const { modal } = App.useApp();
  const [opened, setOpened] = useState(false);
  const [mode, setMode] = useState<ImportMode>('append');
  const [file, setFile] = useState<File>();
  const [preview, setPreview] = useState<LocalImport>();
  const [checking, setChecking] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [failure, setFailure] = useState('');
  const [task, setTask] = useState<string>();
  const [reembedding, setReembedding] = useState(false);
  const [progress, setProgress] = useState<QaProgress>();
  const [results, setResults] = useState<ImportResult[]>([]);
  const [hiddenIssues, setHiddenIssues] = useState(0);
  const [pollError, setPollError] = useState(false);
  const [iteration, setIteration] = useState(0);
  const [resuming, setResuming] = useState(true);
  const dismiss = useCallback((id: string) => {
    setResults(list => list.filter(item => item.job.task_id !== id));
  }, []);
  const fileController = useRef<AbortController>();
  const submittedJson = useRef<boolean>();
  const idempotency = useRef('');
  const storageKey = `kb-qa-import:${kb}`;
  const lastRefresh = useRef(onFinished);
  lastRefresh.current = onFinished;

  useEffect(() => () => fileController.current?.abort(), []);

  useEffect(() => {
    const controller = new AbortController();
    getActiveQaImport(kb, controller.signal).then(({ task_id, is_reembedding }) => {
      if (controller.signal.aborted) return;
      setReembedding(task_id ? is_reembedding : !!rebuildId);
      setTask(task_id ?? rebuildId ?? sessionStorage.getItem(storageKey) ?? undefined);
    }).catch(() => {
      if (!controller.signal.aborted) {
        setTask(rebuildId ?? sessionStorage.getItem(storageKey) ?? undefined);
      }
    }).finally(() => {
      if (!controller.signal.aborted) setResuming(false);
    });
    return () => controller.abort();
  }, [kb, storageKey, rebuildId]);

  useEffect(() => {
    if (!task) return;
    const controller = new AbortController();
    let timer: number;
    const poll = () => {
      getQaProgress(kb, task, controller.signal)
        .then(result => {
          if (controller.signal.aborted) return;
          setProgress(result);
          setPollError(false);
          if (active(result)) {
            timer = window.setTimeout(poll, 2000);
            return;
          }
          sessionStorage.removeItem(storageKey);
          setTask(undefined);
          setProgress(undefined);
          const finished = { job: result, json: submittedJson.current };
          setResults(list => [
            finished,
            ...list.filter(item => item.job.task_id !== result.task_id),
          ]);
          lastRefresh.current(result.status !== 'failed', result.is_reembedding);
        })
        .catch(err => {
          if (controller.signal.aborted) return;
          if (isAxiosError(err) && [403, 404].includes(err.response?.status ?? 0)) {
            sessionStorage.removeItem(storageKey);
            setTask(undefined);
            setProgress(undefined);
          } else {
            setPollError(true);
          }
        });
    };
    poll();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [kb, task, iteration, storageKey]);

  const validate = (next: File) => {
    fileController.current?.abort();
    const controller = new AbortController();
    fileController.current = controller;
    setFile(next);
    setFailure('');
    setPreview(undefined);
    setChecking(true);
    parseQaImportFile(next, t)
      .then(checked => {
        if (controller.signal.aborted) return;
        idempotency.current = requestKey();
        setPreview(checked);
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailure(t('knowledgeBase.qaLibrary.previewFailed'));
      })
      .finally(() => {
        if (!controller.signal.aborted) setChecking(false);
      });
  };

  const track = (id: string, embedding = false) => {
    setReembedding(embedding);
    sessionStorage.setItem(storageKey, id);
    submittedJson.current = file?.name.toLowerCase().endsWith('.json');
    setHiddenIssues(0);
    setTask(id);
    setProgress(undefined);
    setPollError(false);
    setOpened(false);
  };

  const submit = () => {
    if (!file || !preview || preview.invalid || checking || submitting || task) return;
    setSubmitting(true);
    setFailure('');
    submitQaImport(kb, {
      mode,
      file_name: file.name,
      items: preview.items,
      idempotency_key: idempotency.current,
    })
      .then(accepted => {
        track(accepted.task_id);
      })
      .catch((error: unknown) => getActiveQaImport(kb).catch(() => null).then(current => {
        if (current?.task_id) {
          track(current.task_id, current.is_reembedding);
        } else if (isAxiosError(error) && error.response?.status === 409) {
          setFailure(t('knowledgeBase.qaLibrary.taskConflict'));
        } else {
          setFailure(t('knowledgeBase.qaLibrary.submitFailed'));
        }
      }))
      .finally(() => {
        setSubmitting(false);
      });
  };

  const open = () => {
    setFile(undefined);
    setPreview(undefined);
    setMode('append');
    setFailure('');
    setChecking(false);
    setOpened(true);
  };

  const confirm = () => {
    if (mode === 'append') return submit();
    if (!canReplace || !preview || submitting) return;
    setSubmitting(true);
    getCount()
      .then(current => {
        setSubmitting(false);
        modal.confirm({
          title: t('knowledgeBase.qaLibrary.replaceTitle'),
          content: t('knowledgeBase.qaLibrary.replaceHint', { count: preview.total, current }),
          okText: t('knowledgeBase.qaLibrary.replaceOk'),
          okButtonProps: { danger: true },
          onOk: submit,
        });
      })
      .catch(() => {
        setSubmitting(false);
        setFailure(t('knowledgeBase.qaLibrary.loadFailed'));
      });
  };

  const cancelDrawer = () => {
    fileController.current?.abort();
    setOpened(false);
  };

  const canSubmit = preview
    && !preview.invalid
    && !checking
    && !task
    && (mode !== 'replace' || canReplace);

  return (
    <>
      {canImport && (
        <Button icon={<UploadOutlined />} disabled={resuming || !!task} onClick={open}>
          {t('knowledgeBase.qaLibrary.import')}
        </Button>
      )}
      {(task || results.length > 0) && (
        <Flex
          vertical
          gap={8}
          className="rb:w-full! rb:order-10 rb:max-h-[min(30vh,290px)] rb:overflow-auto rb:text-[13px]"
          role="status"
        >
          {task && (
            pollError ? (
              <Alert
                type="warning"
                showIcon
                message={t('knowledgeBase.qaLibrary.pollError')}
                action={(
                  <Button
                    size="small"
                    onClick={() => {
                      setPollError(false);
                      setIteration(i => i + 1);
                    }}
                  >
                    {t('knowledgeBase.qaLibrary.resume')}
                  </Button>
                )}
              />
            ) : (
              <>
                <Flex align="center" gap={14}>
                  <span>
                    {progress && !progress.is_reembedding && progress.stage === 'committing'
                      ? t('knowledgeBase.qaLibrary.finishing')
                      : t(
                        (progress?.is_reembedding ?? reembedding)
                          ? 'knowledgeBase.qaLibrary.reembedding'
                          : 'knowledgeBase.qaLibrary.importing',
                        { done: progress?.processed ?? 0, total: progress?.total ?? '…' },
                      )}
                  </span>
                  <Progress
                    className="rb:max-w-[280px]"
                    size="small"
                    showInfo={false}
                    percent={progress?.total
                      ? Math.min(99, (progress.processed / progress.total) * 100)
                      : 0}
                  />
                </Flex>
                {progress && !progress.is_reembedding && progress.errors.length > hiddenIssues && (
                  <Alert
                    showIcon
                    type="warning"
                    key={hiddenIssues}
                    closable
                    onClose={() => setHiddenIssues(progress.errors.length)}
                    message={t('knowledgeBase.qaLibrary.issuesWhileRunning', {
                      count: progress.failed_count,
                    })}
                    description={(
                      <Issues errors={progress.errors} json={submittedJson.current} />
                    )}
                  />
                )}
              </>
            )
          )}
          {results.map(item => (
            <ImportNotice
              key={item.job.task_id}
              result={item}
              dismiss={dismiss}
            />
          ))}
        </Flex>
      )}
      <RbDrawer
        title={t('knowledgeBase.qaLibrary.importTitle')}
        width={520}
        open={opened}
        onClose={() => {
          if (!submitting) cancelDrawer();
        }}
        closable={!submitting}
        maskClosable={false}
        keyboard={!submitting}
        destroyOnHidden
        footer={(
          <Flex align="center" justify="space-between" gap={12}>
            <span className={mutedClass}>
              {!file
                ? t('knowledgeBase.qaLibrary.chooseFirst')
                : preview && preview.invalid > 0 && t('knowledgeBase.qaLibrary.blocked')}
            </span>
            <Flex gap={10}>
              <Button disabled={submitting} onClick={cancelDrawer}>
                {t('common.cancel')}
              </Button>
              {canSubmit && (
                <Button
                  type="primary"
                  danger={mode === 'replace'}
                  onClick={confirm}
                  loading={submitting}
                >
                  {t('knowledgeBase.qaLibrary.confirm', { count: preview.items.length })}
                </Button>
              )}
            </Flex>
          </Flex>
        )}
      >
        <Flex vertical gap={16} className="rb:text-sm">
          <b>{t('knowledgeBase.qaLibrary.mode')}</b>
          <Radio.Group
            value={mode}
            disabled={submitting}
            onChange={e => {
              setMode(e.target.value);
              idempotency.current = requestKey();
            }}
          >
            <Radio value="append">{t('knowledgeBase.qaLibrary.append')}</Radio>
            {canReplace && (
              <Radio value="replace">{t('knowledgeBase.qaLibrary.replace')}</Radio>
            )}
          </Radio.Group>
          {mode === 'replace' && (
            <Alert
              showIcon
              type="warning"
              message={t('knowledgeBase.qaLibrary.replaceWarning')}
            />
          )}
          <Flex align="center" justify="space-between">
            <b>{t('knowledgeBase.qaLibrary.file')}</b>
            <Dropdown
              trigger={['click']}
              menu={{
                items: ['csv', 'xlsx', 'json'].map(key => ({
                  key,
                  label: `${key.toUpperCase()} (.${key})`,
                })),
                onClick: ({ key }) => downloadTemplate(
                  key,
                  t('knowledgeBase.qaLibrary.templateName'),
                ),
              }}
            >
              <Button type="link" icon={<DownloadOutlined />}>
                {t('knowledgeBase.qaLibrary.sample')}
              </Button>
            </Dropdown>
          </Flex>
          <Upload.Dragger
            accept=".csv,.xlsx,.json"
            maxCount={1}
            showUploadList={false}
            disabled={submitting}
            beforeUpload={next => {
              validate(next);
              return false;
            }}
          >
            <InboxOutlined className="rb:text-[34px] rb:text-primary-600 rb:mt-3.5" />
            <p className="rb:font-medium rb:mt-2.5 rb:mb-1.5 rb:[overflow-wrap:anywhere]">
              {file?.name ?? t('knowledgeBase.qaLibrary.drop')}
            </p>
            <p className={summaryMutedClass}>
              {t('knowledgeBase.qaLibrary.formats')}
            </p>
          </Upload.Dragger>
          {checking && (
            <Flex align="center" gap={10}>
              <Spin size="small" />
              {t('knowledgeBase.qaLibrary.checking')}
            </Flex>
          )}
          {preview && (
            <Alert
              showIcon
              type={!preview.invalid ? 'success' : 'error'}
              message={t(
                !preview.invalid
                  ? 'knowledgeBase.qaLibrary.previewOk'
                  : 'knowledgeBase.qaLibrary.previewInvalid',
                { total: preview.total, invalid: preview.invalid },
              )}
              description={(
                <Issues
                  key={file?.name}
                  errors={preview.errors}
                  json={!!file?.name.toLowerCase().endsWith('.json')}
                />
              )}
            />
          )}
          {failure && (
            <Alert
              type="warning"
              showIcon
              message={failure}
              action={file && !preview ? (
                <Button size="small" onClick={() => validate(file)}>
                  {t('knowledgeBase.qaLibrary.recheck')}
                </Button>
              ) : undefined}
            />
          )}
        </Flex>
      </RbDrawer>
    </>
  );
}
