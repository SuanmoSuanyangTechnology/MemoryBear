/** Perceptual memory card: renders image/video/audio/document preview plus summary metadata. */
import { type FC } from 'react'
import { Flex } from 'antd'
import { useTranslation } from 'react-i18next'
import clsx from 'clsx'

import {
  MEDIA_KIND_DOT_CLASSES,
  WAVEFORM_BARS,
  getCardKeywords,
  getDomainTopicLabel,
  getSafeFilePath,
  getSectionCount,
  getSpeakerCount,
  formatTimelineTime,
} from '../utils'
import type { PerceptualTimelineRecord } from '../types'

/** Card props. */
export interface PerceptualMemoryCardProps {
  record: PerceptualTimelineRecord
  selected: boolean
  onOpen: (record: PerceptualTimelineRecord) => void
}

/** Single perceptual memory card; opens the right preview drawer on click, with theme-color selected/hover states. */
const PerceptualMemoryCard: FC<PerceptualMemoryCardProps> = ({ record, selected, onOpen }) => {
  const { t } = useTranslation()
  const {
    mediaKind,
    displayLabel,
    poster,
    file_name,
    summary,
    topic,
  } = record
  const filePath = getSafeFilePath(record.file_path)
  const keywordList = getCardKeywords(record)
  const metaLabel = getDomainTopicLabel(record)
  const speakerCount = getSpeakerCount(record)
  const sectionCount = getSectionCount(record)
  const displayTime = formatTimelineTime(record.displayTime)

  const renderPreview = () => {
    if (!filePath) {
      return (
        <Flex vertical align="center" justify="center" gap={6} className="rb:h-full rb:px-4!">
          <div className="rb:w-7.5 rb:h-9 rb:opacity-50 rb:bg-cover rb:bg-[url('@/assets/images/userMemory/file.svg')]" />
          <span className="rb:text-[12px] rb:text-gray-600">
            {t('perceptualDetail.fileUnavailableShort')}
          </span>
        </Flex>
      )
    }
    if (mediaKind === 'image') {
      return (
        <img
          src={filePath}
          alt={file_name}
          loading="lazy"
          className="rb:w-full rb:h-full rb:object-cover rb:group-hover:scale-[1.02] rb:transition-transform rb:duration-200"
        />
      )
    }
    if (mediaKind === 'video') {
      return (
        <>
          <video
            src={filePath}
            poster={poster}
            preload="metadata"
            muted
            className="rb:w-full rb:h-full rb:object-cover rb:bg-gray-900"
          />
        <Flex
          align="center"
          justify="center"
          className="rb:absolute rb:inset-0 rb:bg-black/15 rb:group-hover:bg-black/25 rb:transition-colors"
        >
          <Flex
            align="center"
            justify="center"
            className="rb:size-9 rb:rounded-full rb:bg-white/90 rb:shadow-sm"
          >
            <svg width="16" height="16" viewBox="0 0 18 18" fill="none">
              <path d="M5.5 3.8L14.5 9L5.5 14.2V3.8Z" fill="#171719" />
            </svg>
          </Flex>
        </Flex>
        </>
      )
    }
    if (mediaKind === 'audio') {
      return (
        <Flex vertical align="center" justify="center" gap={10} className="rb:h-full rb:px-5!">
          <Flex align="center" gap={3} className="rb:h-10">
            {WAVEFORM_BARS.map((height, index) => (
              <span
                key={index}
                className="rb:w-1 rb:rounded-full rb:bg-gray-900/25 rb:group-hover:bg-primary-600/50 rb:transition-colors"
                style={{ height: `${height}px` }}
              />
            ))}
          </Flex>
          <Flex align="center" gap={8} className="rb:text-[12px] rb:text-gray-600">
            <span className="rb:bg-white rb:border rb:border-gray-200 rb:rounded rb:px-1.5 rb:py-0.5 rb:font-medium rb:text-gray-800 rb:text-[11px]">
              {displayLabel}
            </span>
            {typeof speakerCount === 'number' && (
              <span>{t('perceptualDetail.speakerCountUnit', { count: speakerCount })}</span>
            )}
          </Flex>
        </Flex>
      )
    }
    return (
      <Flex align="center" justify="center" className="rb:h-full rb:px-5!">
        <Flex
          align="center"
          gap={12}
          className="rb:bg-white rb:border rb:border-gray-200 rb:rounded-lg rb:px-3.5! rb:py-3! rb:w-full rb:max-w-[260px]"
        >
          <div className="rb:w-7.5 rb:h-9 rb:shrink-0 rb:bg-cover rb:bg-[url('@/assets/images/userMemory/file.svg')]" />
          <div className="rb:min-w-0 rb:flex-1">
            <Flex align="center" gap={6} className="rb:mb-1!">
              <span className="rb:bg-gray-100 rb:text-gray-800 rb:rounded rb:px-1.5 rb:py-0.5 rb:text-[10px] rb:font-semibold">
                {displayLabel}
              </span>
              {typeof sectionCount === 'number' && (
                <span className="rb:text-[11px] rb:text-gray-600">
                  {t('perceptualDetail.sectionCountUnit', { count: sectionCount })}
                </span>
              )}
            </Flex>
            <div className="rb:text-[12px] rb:text-gray-600 rb:truncate">
              {topic || file_name}
            </div>
          </div>
        </Flex>
      </Flex>
    )
  }

  return (
    <div
      role="button"
      tabIndex={0}
      onClick={() => onOpen(record)}
      onKeyDown={(event) => {
        if (event.key !== 'Enter' && event.key !== ' ') return
        event.preventDefault()
        onOpen(record)
      }}
      className={clsx(
        'rb:bg-white rb:border rb:rounded-xl rb:overflow-hidden rb:flex rb:flex-col rb:cursor-pointer rb:transition-all rb:group',
        selected
          ? 'rb:border-primary-600 rb:shadow-[0_2px_8px_rgba(21,94,239,0.18)]'
          : 'rb:border-gray-200 rb:hover:border-primary-600 rb:hover:shadow-[0_2px_8px_rgba(21,94,239,0.12)]',
      )}
    >
      <div className="rb:relative rb:h-38 rb:w-full rb:bg-gray-100 rb:overflow-hidden rb:border-b rb:border-gray-200 rb:shrink-0">
        {renderPreview()}
        <Flex
          align="center"
          gap={5}
          className="rb:absolute rb:top-2.5 rb:left-2.5 rb:bg-white/92 rb:border rb:border-gray-200 rb:rounded-md rb:px-2! rb:py-0.5! rb:text-[11px] rb:font-medium rb:text-gray-800"
        >
          <span className={clsx('rb:inline-block rb:size-1.5 rb:rounded-full', MEDIA_KIND_DOT_CLASSES[mediaKind])} />
          <span>{t(`perceptualDetail.${mediaKind}`)}</span>
        </Flex>
      </div>
      <div className="rb:p-3.5 rb:flex rb:flex-col rb:flex-1 rb:gap-2">
        <div>
          <div
            className="rb:text-[14px] rb:font-medium rb:leading-5 rb:text-gray-900 rb:truncate"
            title={file_name}
          >
            {file_name || '-'}
          </div>
          <Flex align="center" gap={6} className="rb:mt-1! rb:text-[12px] rb:leading-4.5 rb:text-gray-600 rb:min-w-0">
            <span className="rb:shrink-0 rb:tabular-nums">{displayTime}</span>
            {metaLabel && (
              <>
                <span className="rb:shrink-0">·</span>
                <span className="rb:truncate" title={metaLabel}>{metaLabel}</span>
              </>
            )}
          </Flex>
        </div>
        <div
          className="rb:text-[13px] rb:leading-5 rb:text-gray-600 rb:line-clamp-3 rb:flex-1"
          title={summary}
        >
          {summary || '-'}
        </div>
        {keywordList.length > 0 && (
          <Flex gap={6} wrap className="rb:pt-0.5!">
            {keywordList.map((keyword, index) => (
              <span
                key={`${record.id}-kw-${index}`}
                className="rb:bg-gray-100 rb:text-gray-800 rb:rounded-[10px] rb:px-2 rb:py-0.5 rb:text-[11px] rb:leading-4"
              >
                {keyword}
              </span>
            ))}
          </Flex>
        )}
      </div>
    </div>
  )
}

export default PerceptualMemoryCard
