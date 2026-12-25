import { useState } from 'react';
import { Button, Tooltip } from 'antd';
import { useTranslation } from 'react-i18next';
import { formatDateTime } from '@/utils/format';
import type { QaEntry } from '../../qaTypes';
import styles from './qa.module.css';

export type EntryAction = 'edit' | 'toggle' | 'delete';

interface Props {
  entry: QaEntry;
  busy: boolean;
  pendingAction?: EntryAction;
  canEdit: boolean;
  canToggle: boolean;
  canDelete: boolean;
  act: (entry: QaEntry, action: EntryAction) => void;
}

function Phrases({ values, negative = false }: { values: string[]; negative?: boolean }) {
  const { t } = useTranslation();
  const [showAll, setShowAll] = useState(false);
  const title = t(negative ? 'knowledgeBase.qaLibrary.negative_questions' : 'knowledgeBase.qaLibrary.similar_questions');
  if (!values.length) return <div className={styles.phrases}>
    <span>{title}</span><span className={styles.muted}>{t('knowledgeBase.qaLibrary.none', { title })}</span>
  </div>;
  return <div className={styles.phrases}>
    <span>{title} ({values.length})</span>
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

export default function EntryCard({ entry, busy, pendingAction, canEdit, canToggle, canDelete, act }: Props) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const canExpand = entry.standard_answer.length > 96 || /[\r\n]/.test(entry.standard_answer);
  const source = entry.source === '手动创建' ? t('knowledgeBase.qaLibrary.manual') : entry.source;
  return (
    <article className={styles.card} aria-busy={!!pendingAction}>
      <div className={styles.title}>
        <span className={styles.q}>Q</span>
        <h3>{entry.standard_question}</h3>
        <span className={entry.is_enabled ? styles.enabled : styles.disabled}>
          {t(entry.is_enabled ? 'knowledgeBase.qaLibrary.enabled' : 'knowledgeBase.qaLibrary.disabled')}
        </span>
      </div>
      <div className={styles.answer}>
        <span className={styles.a}>A</span>
        <div className={styles.answerText}>
          <div className={canExpand && !expanded ? styles.collapsed : undefined}>{entry.standard_answer}</div>
          {canExpand && <button type="button" className={styles.expand} aria-expanded={expanded}
            onClick={() => setExpanded(open => !open)}>
            {t(expanded ? 'knowledgeBase.qaLibrary.collapse' : 'knowledgeBase.qaLibrary.expand')}
          </button>}
        </div>
      </div>
      <div className={styles.groups}>
        <Phrases values={entry.similar_questions} />
        <Phrases values={entry.negative_questions} negative />
      </div>
      <footer className={styles.footer}>
        <Tooltip title={source}>
          <span className={styles.source}>{t('knowledgeBase.qaLibrary.source', { source })}</span>
        </Tooltip>
        <time>{formatDateTime(entry.updated_at, 'YYYY-MM-DD HH:mm')}</time>
        {(canEdit || canToggle || canDelete) && <div className={styles.actions}>
          {canEdit && <Button type="link" size="small" loading={pendingAction === 'edit'} disabled={busy} onClick={() => act(entry, 'edit')}>{t('common.edit')}</Button>}
          {canToggle && <Button type="link" size="small" loading={pendingAction === 'toggle'} disabled={busy} onClick={() => act(entry, 'toggle')}>
            {t(entry.is_enabled ? 'knowledgeBase.qaLibrary.disable' : 'common.enable')}
          </Button>}
          {canDelete && <Button type="link" size="small" danger loading={pendingAction === 'delete'} disabled={busy} onClick={() => act(entry, 'delete')}>{t('common.delete')}</Button>}
        </div>}
      </footer>
    </article>
  );
}
