import { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, App, Button, Drawer, Dropdown, Flex, Pagination, Progress, Radio, Spin, Upload } from 'antd';
import { DownloadOutlined, InboxOutlined, UploadOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { isAxiosError } from 'axios';
import { getActiveQaImport, getQaProgress, submitQaImport } from '@/api/qaEntries';
import type { ImportIssue, ImportMode, QaProgress } from '../../qaTypes';
import { parseQaImportFile, type LocalImport } from './importFile';
import { downloadTemplate } from './templates';
import styles from './qa.module.css';

interface Props {
  kb: string;
  canImport: boolean;
  canReplace: boolean;
  rebuildId?: string;
  getCount: () => Promise<number>;
  onFinished: (changed: boolean, reembedding: boolean) => void;
}

const active = (job: QaProgress) => job.status === 'pending' || job.status === 'running';

// crypto.randomUUID 只在安全上下文可用，内网 HTTP 环境仍能生成独立的请求键。
function requestKey() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  return hex.replace(/^(.{8})(.{4})(.{4})(.{4})/, '$1-$2-$3-$4-');
}

const pageSize = 5;

function Issues({ errors, json }: { errors: ImportIssue[]; json?: boolean }) {
  const { t } = useTranslation();
  const [page, setPage] = useState(1);
  if (!errors.length) return null;
  const first = (page - 1) * pageSize;
  return <>
    <ul className={styles.errors}>
      {errors.slice(first, first + pageSize).map((issue, index) => <li key={first + index}>
        {issue.question !== undefined && <strong>{issue.question || t('knowledgeBase.qaLibrary.missingQuestion')}</strong>}
        <div><b>{t(json === false ? 'knowledgeBase.qaLibrary.rowPosition' : 'knowledgeBase.qaLibrary.jsonPosition', {
          position: issue.position,
        })}</b>{issue.message}</div>
      </li>)}
    </ul>
    {errors.length > pageSize && <Pagination size="small" align="end" current={page} total={errors.length}
      pageSize={pageSize} showSizeChanger={false} onChange={setPage} />}
  </>;
}

interface ImportResult {
  job: QaProgress;
  json?: boolean;
}

function ImportNotice({ result, dismiss }: { result: ImportResult; dismiss: (id: string) => void }) {
  const { t } = useTranslation();
  const { job, json } = result;
  useEffect(() => {
    if (job.status !== 'succeeded') return;
    const timer = window.setTimeout(() => dismiss(job.task_id), 4000);
    return () => window.clearTimeout(timer);
  }, [job.status, job.task_id, dismiss]);
  if (job.is_reembedding) return <Alert showIcon closable onClose={() => dismiss(job.task_id)}
    type={job.status === 'succeeded' ? 'success' : 'error'}
    message={t(job.status === 'succeeded' ? 'knowledgeBase.qaLibrary.switched' : 'knowledgeBase.qaLibrary.switchFailed')}
    description={job.message} />;
  return <Alert showIcon closable onClose={() => dismiss(job.task_id)}
    type={job.status === 'succeeded' ? 'success' : job.status === 'failed' ? 'error' : 'warning'}
    message={t('knowledgeBase.qaLibrary.summary', {
      total: job.total, success: job.success_count, failed: job.failed_count + job.conflict_count,
    })}
    description={<>
      {job.message}
      <Issues errors={job.errors} json={json} />
    </>} />;
}

export default function ImportPanel({ kb, canImport, canReplace, rebuildId, getCount, onFinished }: Props) {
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
  const dismiss = useCallback((id: string) => {
    setResults(list => list.filter(item => item.job.task_id !== id));
  }, []);
  const [pollError, setPollError] = useState(false);
  const [iteration, setIteration] = useState(0);
  const [resuming, setResuming] = useState(true);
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
      if (!controller.signal.aborted) setTask(rebuildId ?? sessionStorage.getItem(storageKey) ?? undefined);
    }).finally(() => {
      if (!controller.signal.aborted) setResuming(false);
    });
    return () => controller.abort();
  }, [kb, storageKey, rebuildId]);

  useEffect(() => {
    if (!task) return;
    const controller = new AbortController();
    let timer: number;
    const poll = async () => {
      try {
        const result = await getQaProgress(kb, task, controller.signal);
        if (controller.signal.aborted) return;
        setProgress(result);
        setPollError(false);
        if (active(result)) {
          timer = window.setTimeout(poll, 2000);
        } else {
          sessionStorage.removeItem(storageKey);
          setTask(undefined);
          setProgress(undefined);
          const finished = { job: result, json: submittedJson.current };
          setResults(list => [finished, ...list.filter(item => item.job.task_id !== result.task_id)]);
          lastRefresh.current(result.status !== 'failed', result.is_reembedding);
        }
      } catch (err) {
        if (controller.signal.aborted) return;
        if (isAxiosError(err) && [403, 404].includes(err.response?.status ?? 0)) {
          sessionStorage.removeItem(storageKey);
          setTask(undefined);
          setProgress(undefined);
        } else setPollError(true);
      }
    };
    void poll();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [kb, task, iteration, storageKey]);

  const validate = async (next: File) => {
    fileController.current?.abort();
    const controller = new AbortController();
    fileController.current = controller;
    setFile(next);
    setFailure('');
    setPreview(undefined);
    setChecking(true);
    try {
      const checked = await parseQaImportFile(next, t);
      if (controller.signal.aborted) return;
      idempotency.current = requestKey();
      setPreview(checked);
    } catch {
      if (!controller.signal.aborted) setFailure(t('knowledgeBase.qaLibrary.previewFailed'));
    } finally {
      if (!controller.signal.aborted) setChecking(false);
    }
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

  const submit = async () => {
    if (!file || !preview || preview.invalid || checking || submitting || task) return;
    setSubmitting(true);
    setFailure('');
    try {
      const accepted = await submitQaImport(kb, {
        mode, file_name: file.name, items: preview.items, idempotency_key: idempotency.current,
      });
      track(accepted.task_id);
    } catch (error) {
      const current = await getActiveQaImport(kb).catch(() => null);
      if (current?.task_id) track(current.task_id, current.is_reembedding);
      else if (isAxiosError(error) && error.response?.status === 409) setFailure(t('knowledgeBase.qaLibrary.taskConflict'));
      else setFailure(t('knowledgeBase.qaLibrary.submitFailed'));
    } finally {
      setSubmitting(false);
    }
  };

  const open = () => {
    setFile(undefined);
    setPreview(undefined);
    setMode('append');
    setFailure('');
    setChecking(false);
    setOpened(true);
  };

  const confirm = async () => {
    if (mode === 'append') return void submit();
    if (!canReplace || !preview || submitting) return;
    setSubmitting(true);
    let current: number;
    try {
      current = await getCount();
    } catch {
      setFailure(t('knowledgeBase.qaLibrary.loadFailed'));
      return;
    } finally {
      setSubmitting(false);
    }
    modal.confirm({
      title: t('knowledgeBase.qaLibrary.replaceTitle'),
      content: t('knowledgeBase.qaLibrary.replaceHint', { count: preview.total, current }),
      okText: t('knowledgeBase.qaLibrary.replaceOk'),
      okButtonProps: { danger: true },
      onOk: submit,
    });
  };

  return <>
    {canImport && <Button icon={<UploadOutlined />} disabled={resuming || !!task} onClick={open}>
      {t('knowledgeBase.qaLibrary.import')}
    </Button>}
    {(task || results.length > 0) && <div className={styles.task} role="status">
      {task && (pollError ? <Alert type="warning" showIcon message={t('knowledgeBase.qaLibrary.pollError')}
        action={<Button onClick={() => { setPollError(false); setIteration(i => i + 1); }} size="small">{t('knowledgeBase.qaLibrary.resume')}</Button>} />
        : <>
          <Flex align="center" gap={14}>
            <span>{progress && !progress.is_reembedding && progress.stage === 'committing'
              ? t('knowledgeBase.qaLibrary.finishing')
              : t((progress?.is_reembedding ?? reembedding) ? 'knowledgeBase.qaLibrary.reembedding' : 'knowledgeBase.qaLibrary.importing',
                { done: progress?.processed ?? 0, total: progress?.total ?? '…' })}</span>
            <Progress className={styles.progress} size="small" showInfo={false}
              percent={progress?.total ? Math.min(99, (progress.processed / progress.total) * 100) : 0} />
          </Flex>
          {progress && !progress.is_reembedding && progress.errors.length > hiddenIssues && <Alert showIcon type="warning"
            key={hiddenIssues} closable onClose={() => setHiddenIssues(progress.errors.length)}
            message={t('knowledgeBase.qaLibrary.issuesWhileRunning', { count: progress.failed_count })}
            description={<Issues errors={progress.errors} json={submittedJson.current} />} />}
        </>)}
      {results.map(item => <ImportNotice key={item.job.task_id} result={item} dismiss={dismiss} />)}
    </div>}
    <Drawer title={t('knowledgeBase.qaLibrary.importTitle')} width={520} open={opened}
      onClose={() => { if (!submitting) { fileController.current?.abort(); setOpened(false); } }}
      closable={!submitting} maskClosable={false} keyboard={!submitting} destroyOnHidden
      footer={<Flex align="center" justify="space-between" gap={12}>
        <span className={styles.muted}>{!file ? t('knowledgeBase.qaLibrary.chooseFirst')
          : preview && preview.invalid > 0 && t('knowledgeBase.qaLibrary.blocked')}</span>
        <Flex gap={10}>
          <Button disabled={submitting} onClick={() => { fileController.current?.abort(); setOpened(false); }}>{t('common.cancel')}</Button>
          {preview && !preview.invalid && !checking && !task && (mode !== 'replace' || canReplace) &&
            <Button type="primary" danger={mode === 'replace'} onClick={confirm} loading={submitting}>
              {t('knowledgeBase.qaLibrary.confirm', { count: preview.items.length })}
            </Button>}
        </Flex>
      </Flex>}>
      <div className={styles.importBody}>
        <b>{t('knowledgeBase.qaLibrary.mode')}</b>
        <Radio.Group value={mode} disabled={submitting} onChange={e => {
          setMode(e.target.value);
          idempotency.current = requestKey();
        }}>
          <Radio value="append">{t('knowledgeBase.qaLibrary.append')}</Radio>
          {canReplace && <Radio value="replace">{t('knowledgeBase.qaLibrary.replace')}</Radio>}
        </Radio.Group>
        {mode === 'replace' && <Alert showIcon type="warning" message={t('knowledgeBase.qaLibrary.replaceWarning')} />}
        <Flex align="center" justify="space-between">
          <b>{t('knowledgeBase.qaLibrary.file')}</b>
          <Dropdown trigger={['click']} menu={{
            items: ['csv', 'xlsx', 'json'].map(key => ({ key, label: `${key.toUpperCase()} (.${key})` })),
            onClick: ({ key }) => void downloadTemplate(key, t('knowledgeBase.qaLibrary.templateName')),
          }}>
            <Button type="link" icon={<DownloadOutlined />}>{t('knowledgeBase.qaLibrary.sample')}</Button>
          </Dropdown>
        </Flex>
        <Upload.Dragger accept=".csv,.xlsx,.json" maxCount={1} showUploadList={false} disabled={submitting}
          beforeUpload={next => { void validate(next); return false; }}>
          <InboxOutlined className={styles.dropIcon} />
          <p className={styles.filename}>{file?.name ?? t('knowledgeBase.qaLibrary.drop')}</p>
          <p className={styles.muted}>{t('knowledgeBase.qaLibrary.formats')}</p>
        </Upload.Dragger>
        {checking && <Flex align="center" gap={10}><Spin size="small" />{t('knowledgeBase.qaLibrary.checking')}</Flex>}
        {preview && <Alert showIcon type={!preview.invalid ? 'success' : 'error'}
          message={t(!preview.invalid ? 'knowledgeBase.qaLibrary.previewOk' : 'knowledgeBase.qaLibrary.previewInvalid',
            { total: preview.total, invalid: preview.invalid })}
          description={<Issues key={file?.name} errors={preview.errors} json={!!file?.name.toLowerCase().endsWith('.json')} />} />}
        {failure && <Alert type="warning" showIcon message={failure}
          action={file && !preview ? <Button size="small" onClick={() => void validate(file)}>{t('knowledgeBase.qaLibrary.recheck')}</Button> : undefined} />}
      </div>
    </Drawer>
  </>;
}
