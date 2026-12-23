import { useState } from 'react';
import { Button, Tooltip, Typography } from 'antd';
import { useTranslation } from 'react-i18next';
import { formatDateTime } from '@/utils/format';
import type { QaEntry } from '../../qaTypes';
import styles from './qa.module.css';

export type EntryAction = 'edit' | 'toggle' | 'delete' | 'retry';

interface Props {
  entry: QaEntry;
  busy: boolean;
  canEdit: boolean;
  canDelete: boolean;
  act: (entry: QaEntry, action: EntryAction) => void;
}

function Phrases({ values, negative = false }: { values: string[]; negative?: boolean }) {
  const { t } = useTranslation();
  const [showAll, setShowAll] = useState(false);
  if (!values.length) return null;
  return <div className={styles.phrases}>
    <span>{t(negative ? 'knowledgeBase.qaLibrary.negative_questions' : 'knowledgeBase.qaLibrary.similar_questions')} ({values.length})</span>
    <div className={negative ? styles.negative : styles.similar}>
      {(showAll ? values : values.slice(0, 3)).map(text =>
        <span key={text}>{text}</span>
      )}
      {values.length > 3 && <button type="button" aria-expanded={showAll} onClick={() => setShowAll(!showAll)}>
        {showAll ? t('knowledgeBase.qaLibrary.collapse') : `+${values.length - 3}`}
      </button>}
    </div>
  </div>;
}

export default function EntryCard({ entry, busy, canEdit, canDelete, act }: Props) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const status = entry.indexing.status;
  const indexing = status === 'indexing' || status === 'pending';
  const source = entry.source === '手动创建' ? t('knowledgeBase.qaLibrary.manual') : entry.source;
  return (
    <article className={styles.card} aria-busy={busy}>
      <div className={styles.title}>
        <span className={styles.q}>Q</span>
        <h3>{entry.standard_question}</h3>
        <span className={entry.is_enabled ? styles.enabled : styles.disabled}>
          {t(entry.is_enabled ? 'knowledgeBase.qaLibrary.enabled' : 'knowledgeBase.qaLibrary.disabled')}
        </span>
      </div>
      <div className={styles.answer}>
        <span className={styles.a}>A</span>
        <Typography.Paragraph
          className={styles.answerText}
          ellipsis={{
            rows: 3, expandable: 'collapsible', expanded,
            symbol: isOpen => t(isOpen ? 'knowledgeBase.qaLibrary.collapse' : 'knowledgeBase.qaLibrary.expand'),
            onExpand: (_, info) => setExpanded(info.expanded),
          }}
        >{entry.standard_answer}</Typography.Paragraph>
      </div>
      <div className={styles.groups}>
        <Phrases values={entry.similar_questions} />
        <Phrases values={entry.negative_questions} negative />
      </div>
      {indexing && <div role="status" className={styles.indexing}>{t('knowledgeBase.qaLibrary.indexing')}</div>}
      {status === 'failed' && <div className={styles.failure}>
        <span>{entry.indexing.error_message || t('knowledgeBase.qaLibrary.indexFailed')}</span>
        {entry.indexing.retryable && canEdit && <Button type="link" size="small" disabled={busy}
          onClick={() => act(entry, 'retry')}>{t('knowledgeBase.qaLibrary.retry')}</Button>}
      </div>}
      <footer className={styles.footer}>
        <Tooltip title={source}>
          <span className={styles.source}>{t('knowledgeBase.qaLibrary.source', { source })}</span>
        </Tooltip>
        <time>{formatDateTime(entry.updated_at, 'YYYY-MM-DD HH:mm')}</time>
        {(canEdit || canDelete) && <div className={styles.actions}>
          {canEdit && <>
            <Button type="link" size="small" disabled={busy} onClick={() => act(entry, 'edit')}>{t('common.edit')}</Button>
            <Button type="link" size="small" disabled={busy} onClick={() => act(entry, 'toggle')}>
              {t(entry.is_enabled ? 'common.disable' : 'common.enable')}
            </Button>
          </>}
          {canDelete && <Button type="link" size="small" danger disabled={busy} onClick={() => act(entry, 'delete')}>{t('common.delete')}</Button>}
        </div>}
      </footer>
    </article>
  );
}
