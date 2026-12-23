import { Alert, Empty, Skeleton } from 'antd';
import { useTranslation } from 'react-i18next';
import type { RecallTestData } from '../../types';
import styles from './qa.module.css';

interface Props {
  items: RecallTestData[];
  loading: boolean;
  tested: boolean;
  failed: boolean;
}

export default function QaResults({ items, loading, tested, failed }: Props) {
  const { t } = useTranslation();
  if (loading) return <Skeleton active />;
  if (failed) return <Alert type="error" message={t('knowledgeBase.qaLibrary.testFailed')} showIcon />;
  if (!items.length) return <div className={styles.center}>
    <Empty description={t(tested ? 'knowledgeBase.qaLibrary.noHit' : 'knowledgeBase.qaLibrary.testStart')} />
  </div>;
  return <div className={styles.result}>
    {items.map(({ metadata: meta, page_content }, index) => {
      const match = meta?.match_type;
      return (
        <article className={styles.card} key={meta?.qa_id ?? index}>
          <div className={styles.title}>
            <span className={styles.q}>Q</span>
            <h3>{meta?.question || meta?.matched_question || '—'}</h3>
            {typeof meta?.score === 'number' && <span className={styles.score}>{t('knowledgeBase.qaLibrary.score')} {meta.score.toFixed(3)}</span>}
          </div>
          <div className={styles.answer}>
            <span className={styles.a}>A</span>
            <div className={styles.answerText}>{meta?.answer || page_content}</div>
          </div>
          {match && <div className={styles.phrases}>
            <span>{t(`knowledgeBase.qaLibrary.match_${match}`)}</span>
            {meta.matched_question && <div className={styles.similar}><span>{meta.matched_question}</span></div>}
          </div>}
          {meta?.source && typeof meta.source === 'string' &&
            <div className={styles.muted}>{t('knowledgeBase.qaLibrary.source', {
              source: meta.source === '手动创建' ? t('knowledgeBase.qaLibrary.manual') : meta.source,
            })}</div>}
        </article>
      );
    })}
  </div>;
}
