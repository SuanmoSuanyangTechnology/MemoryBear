import { useEffect, useState } from 'react';
import { Button, Drawer, Empty, Skeleton, Tooltip } from 'antd';
import { DownOutlined, FileTextOutlined, ReloadOutlined, RightOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';

import type { DocumentStage, DocumentStageStatus, DocumentTrace, V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';
import { documentStatus, inProgress, pendingPost } from './processing';
import { useTrace } from './useTrace';
import styles from './trace.module.css';

interface Props {
  kbId: string;
  row?: V1DocumentsItem;
  onClose: () => void;
  onNewState: (id: string) => void;
}

const key = 'knowledgeBase.trace.';
const stamp = (value?: string | null) => value ? Date.parse(value) : NaN;
const active = (stage: DocumentStage) => ['running', 'retry_wait', 'pending'].includes(stage.status);
const warning = (stage: DocumentStage) => ['failed', 'partial_failed'].includes(stage.status);

function duration(ms: number | null) {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return '—';
  if (ms < 1000) return Math.floor(ms) + 'ms';
  if (ms < 60000) return (ms / 1000).toFixed(2) + 's';
  return Math.floor(ms / 60000) + 'm ' + Math.floor((ms % 60000) / 1000) + 's';
}

function useClock(trace: DocumentTrace) {
  const [delta, setDelta] = useState(0);
  const running = inProgress(trace) || pendingPost(trace);
  useEffect(() => {
    setDelta(0);
    if (!running) return;
    const start = performance.now();
    const timer = window.setInterval(() => {
      if (!document.hidden) setDelta(performance.now() - start);
    }, 500);
    return () => window.clearInterval(timer);
  }, [trace, running]);
  return stamp(trace.server_time) + delta;
}

function timeScale(ms: number) {
  const seconds = ms / 1000;
  const unit = seconds <= 4 ? 1 : seconds <= 20 ? 5 : seconds <= 60 ? 15 : Math.ceil(seconds / 240) * 60;
  return { span: unit * 4000, labels: [0, 1, 2, 3, 4].map(i => unit >= 60 ? i * unit / 60 + 'm' : i * unit + 's') };
}

function tone(status: DocumentStageStatus) {
  if (status === 'failed' || status === 'partial_failed') return 'error';
  if (status === 'succeeded') return 'done';
  if (status === 'running' || status === 'retry_wait') return 'busy';
  return 'muted';
}

function stageHint(t: TFunction, stage: DocumentStage) {
  if (stage.code === 'multimodal' && stage.status === 'disabled') return t(key + 'noMedia');
  if (stage.code === 'faq' && stage.status === 'not_run') return t(key + 'notGenerated');
  return t(key + 'status.' + stage.status);
}

function StageLine({ stage, origin, span, now, level, expanded, toggle }: {
  stage: DocumentStage; origin: number; span: number; now: number; level: 0 | 1 | 2;
  expanded?: boolean; toggle?: () => void;
}) {
  const { t } = useTranslation();
  const start = stamp(stage.started_at);
  const length = stage.duration_ms ?? (active(stage) && Number.isFinite(start) ? Math.max(0, now - start) : null);
  const left = Math.max(0, Math.min(100, (start - origin) * 100 / span));
  const width = length == null ? 0 : Math.min(100 - left, length * 100 / span);
  const hasRange = Number.isFinite(left) && length != null;
  const title = level === 0 ? t(key + 'title') : t(key + 'stage.' + stage.code);
  const hint = stageHint(t, stage);
  const label = [title, hint, duration(length)].join(' · ');
  const canToggle = level === 1 && stage.children.length > 0 && !['not_run', 'disabled', 'skipped'].includes(stage.status);
  const content = (
    <>
      <span className={styles.stageLabel}>
        <span className={styles.stageName}>
          {canToggle && <span className={styles.chevron}>{expanded ? <DownOutlined /> : <RightOutlined />}</span>}
          <span className={styles.dot} />
          <span>{title}</span>
          {stage.attempt_count > 1 && <small>{t(key + 'attempt', { count: stage.attempt_count })}</small>}
        </span>
        <span className={styles.duration}>{duration(length)}</span>
      </span>
      <span className={styles.track}>
        {hasRange ? <span className={styles.bar} style={{ left: left + '%', width: width + '%' }} /> :
          <span className={styles.noRange}>{hint}</span>}
      </span>
    </>
  );
  const className = [styles.row, styles[tone(stage.status)], level === 0 ? styles.rootRow :
    level === 2 ? styles.child : '', expanded && canToggle ? styles.expanded : ''].join(' ');
  return (
    <>
      <Tooltip title={label}>
        {canToggle
          ? <button className={className} type="button" onClick={toggle} aria-label={label} aria-expanded={expanded}>{content}</button>
          : <div className={className} aria-label={label}>{content}</div>}
      </Tooltip>
      {canToggle && expanded && (
        <div className={styles.children} role="group" aria-label={t(key + 'children')}>
          {stage.children.map(item => <StageLine key={item.code} stage={item} origin={origin} span={span} now={now} level={2} />)}
        </div>
      )}
    </>
  );
}

function Failure({ trace, stage }: { trace: DocumentTrace; stage?: DocumentStage }) {
  const { t } = useTranslation();
  const child = stage?.children.find(warning);
  const failed = child ?? stage;
  const code = failed?.error_code ?? trace.error_code;
  const usable = trace.document_status === 'completed';
  const reason = code === 'KB_DOC_PAGE_LIMIT_EXCEEDED' ? 'pageLimit' :
    code === 'KB_DOC_EMPTY' ? 'emptyFile' : code === 'KB_DOC_ENCRYPTED' ? 'encrypted' :
      code === 'KB_DOC_UNREADABLE' ? 'unreadable' : code === 'KB_CHUNK_MODEL_INPUT_RANGE' ? 'modelLength' :
        code === 'WIKI_MODEL_TIMEOUT' ? 'wikiTimeout' : failed?.code ?? 'dispatch';
  return (
    <div className={styles.issue} role="alert">
      <strong>{usable ? t(key + 'postWarning') : failed ? t(key + 'failure.' + failed.code) : t(key + 'dispatchFailed')}</strong>
      {code && <code>{code}</code>}
      <p>{failed?.message || t(key + 'reason.' + reason)}</p>
    </div>
  );
}

function Timeline({ trace }: { trace: DocumentTrace }) {
  const { t } = useTranslation();
  const failed = trace.stages.filter(warning);
  const postError = failed.some(s => s.code === 'postprocess');
  const [expanded, setExpanded] = useState(postError);
  useEffect(() => { if (postError) setExpanded(true); }, [postError]);
  const now = useClock(trace);
  const start = stamp(trace.started_at);
  const ingest = trace.ingest_duration_ms ?? (inProgress(trace) ? now - start : null);
  const total = trace.total_duration_ms ?? ((inProgress(trace) || pendingPost(trace)) ? now - start : null);
  const dispatch = trace.status_detail === 'dispatch_reserved' ? 'dispatchReserved' :
    trace.status_detail === 'dispatch_unknown' ? 'dispatchUnknown' : 'queued';
  const queue = dispatch === 'queued'
    ? trace.queue_duration_ms ?? (trace.document_status === 'pending' ? now - stamp(trace.queued_at) : null)
    : null;
  const applicable = trace.stages.filter(item => !['disabled', 'skipped', 'unrecorded'].includes(item.status));
  const finished = applicable.filter(item => item.status === 'succeeded').length;
  const { span, labels } = timeScale(Math.max(1, Number.isFinite(total) ? Number(total) : 0,
    ...trace.stages.flatMap(stage => [stage, ...stage.children])
      .map(stage => stamp(stage.ended_at) - start).filter(Number.isFinite)));
  const root: DocumentStage = {
    code: 'parse', started_at: trace.started_at, ended_at: null,
    status: trace.document_status === 'cancelled' ? 'cancelled' : failed.length || trace.error_code ? 'failed' :
      trace.document_status === 'pending' ? 'pending' : inProgress(trace) || pendingPost(trace) ? 'running' :
        total == null ? 'unrecorded' : 'succeeded',
    duration_ms: total, attempt_count: 0, error_code: null, message: null, children: [],
  };
  const timing = [t(key + 'round', { value: trace.run_seq }), t(key + 'queue') + ' ' + duration(queue),
    t(key + 'elapsed') + ' ' + duration(ingest)].join(' · ');
  return (
    <>
      {(failed.length > 0 || trace.error_code) && <Failure trace={trace} stage={failed[0]} />}
      <div className={styles.summary}>
        <Tooltip title={timing}><span>{t(key + 'total')} <b>{duration(total)}</b></span></Tooltip>
        <span>{t(key + 'finished')} <b>{applicable.length ? `${finished} / ${applicable.length}` : '—'}</b></span>
        {failed.length > 0 && <span className={styles.failure}>{t(key + 'status.failed')} {failed.length}</span>}
        {trace.document_status === 'pending' && <span>{t(key + dispatch)}</span>}
      </div>
      <section className={styles.timeline} aria-label={t(key + 'timelineLabel')}>
        <div className={styles.tableHead}>
          <div className={styles.stageLabel}><span>{t(key + 'stages')}</span><span>{t(key + 'time')}</span></div>
          <div aria-label={t(key + 'timeline')} className={styles.axis}>
            {labels.map(label => <span key={label}>{label}</span>)}
          </div>
        </div>
        <StageLine stage={root} origin={start} span={span} now={now} level={0} />
        {trace.stages.map(stage => <StageLine key={stage.code} stage={stage} origin={start} span={span} now={now} level={1}
          expanded={stage.code === 'postprocess' && expanded} toggle={() => setExpanded(v => !v)} />)}
      </section>
      {['unavailable', 'syncing', 'partial'].includes(trace.trace_status) &&
        <div className={styles.hint}>{t(key + 'detail.' + trace.trace_status)}</div>}
      {trace.observations.length > 0 && (
        <details className={styles.calls}>
          <summary>{t(key + 'calls')} · {trace.observations.length}</summary>
          <div className={styles.callRow}><span>{t(key + 'call')}</span><span>{t(key + 'time')}</span><span>{t(key + 'tokens')}</span></div>
          {trace.observations.map((item, i) => (
            <div className={styles.callRow} key={i}>
              <span>{t(key + 'observation.' + item.name, { defaultValue: item.name })}
                {item.attempt != null && (item.attempt > 1 || item.failed) &&
                  <> · {t(key + 'callAttempt', { count: item.attempt })}</>}
                {item.failed && <strong> · {t(key + 'status.failed')}</strong>}
                {item.model && <small>{item.model}</small>}
              </span>
              <span>{duration(item.duration_ms)}</span>
              <span>{item.input_tokens ?? '—'} / {item.output_tokens ?? '—'}</span>
            </div>
          ))}
        </details>
      )}
    </>
  );
}

function TraceBody({ row, kbId, onNewState }: Required<Omit<Props, 'onClose'>>) {
  const { t } = useTranslation();
  const { trace, error, refreshing, refresh } = useTrace(kbId, row, () => onNewState(row.id));
  const state = trace?.run_id ? trace : row.processing_state;
  if (error === 'unavailable') {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t(key + error)}>
      <Button autoFocus onClick={refresh}>{t(key + 'retry')}</Button>
    </Empty>;
  }
  const status = documentStatus(t, row, state);
  const hasError = trace?.stages.some(warning) || state?.document_status === 'failed';
  const done = state?.document_status === 'completed' && !pendingPost(state);
  const badge = hasError ? 'error' : done ? 'done' : status.status === 'warning' ? 'muted' : 'busy';
  const updated = trace && new Date(trace.server_time).toTimeString().slice(0, 8);
  return (
    <div className={styles.body}>
      <div className={styles.heading}>
        <FileTextOutlined className={styles.icon} />
        <strong title={row.file_name}>{row.file_name}</strong>
        <span className={`${styles.badge} ${styles[badge]}`}>
          {hasError ? t(key + 'status.failed') : done ? t(key + 'status.succeeded') :
            pendingPost(state) ? t(key + 'active.postprocess') : status.text}
        </span>
        <div className={styles.refresh}>
          {updated && <span>{t(key + 'lastRefresh')} {updated}</span>}
          <Button size="small" type="text" aria-label={t(key + 'refresh')} title={t(key + 'refresh')}
            aria-disabled={refreshing} icon={<ReloadOutlined />} onClick={() => { if (!refreshing) refresh(); }} />
        </div>
      </div>
      {error && <div role="alert" className={styles.issue}>
        {t(key + error)} <Button type="link" onClick={refresh}>{t(key + 'retry')}</Button>
      </div>}
      {!trace && !error && <Skeleton active paragraph={{ rows: 5 }} />}
      {trace && (trace.run_id
        ? <Timeline key={trace.run_id} trace={trace} />
        : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={<><b>{t(key + 'missing')}</b><p>{t(key + 'missingHint')}</p></>} />)}
    </div>
  );
}

export default function ProcessingTraceDrawer({ kbId, row, onClose, onNewState }: Props) {
  const { t } = useTranslation();
  return (
    <Drawer open={!!row} onClose={onClose} title={t(key + 'title')} width="min(880px, 100vw)" footer={null}
      styles={{ body: { padding: '20px 24px' }, header: { padding: '18px 24px' } }} destroyOnHidden>
      {row && <TraceBody key={row.id + ':' + (row.processing_state?.run_id ?? '')} kbId={kbId} row={row} onNewState={onNewState} />}
    </Drawer>
  );
}
