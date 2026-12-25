import { Alert, Flex, Skeleton } from 'antd';
import { useTranslation } from 'react-i18next';
import type { RecallTestData } from '../../types';
import { NoData } from '../noData';

interface QaResultsProps {
  items: RecallTestData[];
  loading: boolean;
  tested: boolean;
  failed: boolean;
  showScore?: boolean;
}

const cardClass = 'rb:min-w-0 rb:px-[18px]! rb:pt-[17px]! rb:pb-4! rb:bg-white rb:border rb:border-gray-400 rb:rounded-xl rb:text-[13px] rb:leading-[1.6] rb:transition-colors rb:duration-150 rb:hover:border-blue-100 rb:focus-within:border-blue-100 rb:@max-[600px]:px-3!';
const markerClass = 'rb:inline-grid rb:place-items-center rb:w-[22px] rb:h-[22px] rb:flex-none rb:rounded-md rb:text-[13px] rb:font-semibold';
const answerTextClass = 'rb:flex-1 rb:min-w-0 rb:whitespace-pre-wrap rb:break-words rb:[overflow-wrap:anywhere] rb:text-slate-300 rb:text-sm rb:leading-[22px] rb:m-0';
const phraseChipClass = 'rb:px-2 rb:py-0.5 rb:rounded-[5px] rb:[overflow-wrap:anywhere] rb:bg-blue-50 rb:text-blue-500';

/** Recall-test result list for the Q&A library (loading/empty/error states included). */
export default function QaResults({
  items,
  loading,
  tested,
  failed,
  showScore = true,
}: QaResultsProps) {
  const { t } = useTranslation();
  if (loading) {
    return (
      <Flex vertical>
        <Flex align="center" justify="start" gap={8} className="rb:mb-4!">
          <span className="rb:text-lg rb:font-medium">{t('knowledgeBase.recallResult')}</span>
        </Flex>
        <Skeleton active />
      </Flex>
    );
  }
  if (failed) {
    return <Alert type="error" message={t('knowledgeBase.qaLibrary.testFailed')} showIcon />;
  }
  if (!items.length) {
    return (
      <NoData
        title={t(tested ? 'knowledgeBase.qaLibrary.noHit' : 'knowledgeBase.qaLibrary.testStart')}
        subTitle={t('knowledgeBase.recallTestUnStartSubTitle')}
        className="rb:h-full!"
      />
    );
  }
  return (
    <Flex vertical gap={16}>
      <Flex align="center" justify="start" gap={8}>
        <span className="rb:text-lg rb:font-medium">{t('knowledgeBase.recallResult')}</span>
        <span className="rb:text-gray-500 rb:text-xs rb:pt-0.5">
          (<span className="rb:text-[#155EEF]">{items.length}</span> results)
        </span>
      </Flex>
      <Flex vertical gap={12}>
        {items.map(({ metadata: meta, page_content }, index) => {
          const match = meta?.match_type;
          const score = meta?.score;
          return (
            <Flex
              component="article"
              vertical
              gap={12}
              className={cardClass}
              key={meta?.qa_id ?? index}
            >
              <Flex align="start" gap={10}>
                <span className={`${markerClass} rb:bg-blue-50 rb:text-blue-500`}>Q</span>
                <h3 className="rb:m-0 rb:flex-1 rb:text-sm rb:text-gray-900 rb:font-semibold rb:leading-[1.55] rb:[overflow-wrap:anywhere]">
                  {meta?.question || meta?.matched_question || '—'}
                </h3>
                {showScore && typeof score === 'number' && (
                  <span className="rb:ml-auto rb:text-primary-600 rb:tabular-nums">
                    {t('knowledgeBase.qaLibrary.score')} {score.toFixed(3)}
                  </span>
                )}
              </Flex>
              <Flex align="start" gap={10} className="rb:p-3! rb:bg-gray-50 rb:rounded-lg">
                <span className={`${markerClass} rb:bg-green-100 rb:text-green-900`}>A</span>
                <div className={answerTextClass}>{meta?.answer || page_content}</div>
              </Flex>
              {match && (
                <Flex align="start" gap={8} className="rb:text-gray-600 rb:text-xs">
                  <span>{t(`knowledgeBase.qaLibrary.match_${match}`)}</span>
                  {meta.matched_question && (
                    <Flex align="center" wrap gap={5} className="rb:min-w-0">
                      <span className={phraseChipClass}>{meta.matched_question}</span>
                    </Flex>
                  )}
                </Flex>
              )}
              {meta?.source && typeof meta.source === 'string' && (
                <div className="rb:text-gray-600 rb:text-xs">
                  {t('knowledgeBase.qaLibrary.source', {
                    source: meta.source === '手动创建'
                      ? t('knowledgeBase.qaLibrary.manual')
                      : meta.source,
                  })}
                </div>
              )}
            </Flex>
          );
        })}
      </Flex>
    </Flex>
  );
}
