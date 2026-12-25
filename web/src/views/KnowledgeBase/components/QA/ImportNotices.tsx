import { useEffect, useState } from 'react';
import { Alert, Pagination } from 'antd';
import { useTranslation } from 'react-i18next';
import type { ImportIssue, QaProgress } from '../../qaTypes';

export interface ImportResult {
  job: QaProgress;
  json?: boolean;
}

interface IssuesProps {
  errors: ImportIssue[];
  json?: boolean;
}

interface ImportNoticeProps {
  result: ImportResult;
  dismiss: (id: string) => void;
}

const pageSize = 5;

/** Paginated validation issue list shown inside import preview/result alerts. */
export function Issues({ errors, json }: IssuesProps) {
  const { t } = useTranslation();
  const [page, setPage] = useState(1);
  if (!errors.length) return null;
  const first = (page - 1) * pageSize;
  return (
    <>
      <ul className="rb:max-h-[30vh] rb:overflow-auto rb:mt-2 rb:list-none rb:p-0">
        {errors.slice(first, first + pageSize).map((issue, index) => (
          <li
            key={first + index}
            className="rb:py-1 rb:text-red-300 rb:text-[13px] rb:[overflow-wrap:anywhere]"
          >
            {issue.question !== undefined && (
              <strong className="rb:text-gray-800">
                {issue.question || t('knowledgeBase.qaLibrary.missingQuestion')}
              </strong>
            )}
            <div>
              <b className="rb:mr-2 rb:font-medium">
                {t(
                  json === false
                    ? 'knowledgeBase.qaLibrary.rowPosition'
                    : 'knowledgeBase.qaLibrary.jsonPosition',
                  { position: issue.position },
                )}
              </b>
              {issue.message}
            </div>
          </li>
        ))}
      </ul>
      {errors.length > pageSize && (
        <Pagination
          size="small"
          align="end"
          current={page}
          total={errors.length}
          pageSize={pageSize}
          showSizeChanger={false}
          onChange={setPage}
        />
      )}
    </>
  );
}

/** Auto-dismissing import/re-embedding result alert for a finished task. */
export function ImportNotice({ result, dismiss }: ImportNoticeProps) {
  const { t } = useTranslation();
  const { job, json } = result;

  useEffect(() => {
    if (job.status !== 'succeeded') return;
    const timer = window.setTimeout(() => dismiss(job.task_id), 4000);
    return () => window.clearTimeout(timer);
  }, [job.status, job.task_id, dismiss]);

  if (job.is_reembedding) {
    return (
      <Alert
        showIcon
        closable
        onClose={() => dismiss(job.task_id)}
        type={job.status === 'succeeded' ? 'success' : 'error'}
        message={t(
          job.status === 'succeeded'
            ? 'knowledgeBase.qaLibrary.switched'
            : 'knowledgeBase.qaLibrary.switchFailed',
        )}
        description={job.message}
      />
    );
  }

  return (
    <Alert
      showIcon
      closable
      onClose={() => dismiss(job.task_id)}
      type={job.status === 'succeeded' ? 'success' : job.status === 'failed' ? 'error' : 'warning'}
      message={t('knowledgeBase.qaLibrary.summary', {
        total: job.total,
        success: job.success_count,
        failed: job.failed_count + job.conflict_count,
      })}
      description={(
        <>
          {job.message}
          <Issues errors={job.errors} json={json} />
        </>
      )}
    />
  );
}
