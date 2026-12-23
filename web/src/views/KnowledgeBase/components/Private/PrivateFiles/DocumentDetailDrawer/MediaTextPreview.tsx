import { Alert, Button, Spin } from 'antd';
import { useTranslation } from 'react-i18next';
import type { V1ChunkItem, V1DocumentsItem } from '../../../../typesDocumentV1';

interface Props {
  media: 'asr' | 'video';
  document: V1DocumentsItem;
  chunks: V1ChunkItem[];
  loading: boolean;
  error: boolean;
  hasMore: boolean;
  loadMore: () => void;
  retry: () => void;
}

/** Read stored text only. Opening a document must not trigger another paid model call. */
export default function MediaTextPreview({ media, document, chunks, loading, error, hasMore, loadMore, retry }: Props) {
  const { t } = useTranslation();
  const failed = document.progress < 0;
  const pending = document.progress < 1 && !failed && document.run !== 2;

  return (
    <section className="rb:h-full rb:overflow-auto rb:p-6">
      <article className="rb:mx-auto rb:max-w-3xl rb:rounded-xl rb:bg-white rb:p-6 rb:shadow-sm">
        <h3 className="rb:mb-4 rb:font-semibold">{t(media === 'asr' ? 'knowledgeBase.transcript' : 'knowledgeBase.videoText')}</h3>
        {error ? (
          <Alert type="error" message={t('knowledgeBase.mediaLoadError')}
            action={<Button size="small" onClick={retry}>{t('knowledgeBase.retryOptions')}</Button>} />
        ) : failed ? (
          <Alert type="error" showIcon message={t('knowledgeBase.mediaFailed')}
            description={<span className="rb:whitespace-pre-wrap">{document.progress_msg}</span>} />
        ) : pending ? (
          <Alert type="info" showIcon message={t('knowledgeBase.mediaLoading')} />
        ) : !chunks.length && !loading && <span>{t('knowledgeBase.noChunksToPreview')}</span>}
        {chunks.map(chunk => (
          <p key={chunk.chunk_id} className="rb:mt-4 rb:whitespace-pre-wrap rb:wrap-anywhere rb:leading-7">
            {chunk.page_content || chunk.content}
          </p>
        ))}
        {loading ? <Spin className="rb:mt-4" /> : hasMore && (
          <Button type="link" onClick={loadMore}>{t('knowledgeBase.moreMediaText')}</Button>
        )}
      </article>
    </section>
  );
}
