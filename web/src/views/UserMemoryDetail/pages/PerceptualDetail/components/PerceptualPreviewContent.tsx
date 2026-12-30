/** Preview drawer body: image/video/audio/document preview plus metadata details. */
import { type FC, useEffect, useState } from 'react'
import { Image, Flex } from 'antd'
import { useTranslation } from 'react-i18next'

import AudioPlayer from '@/views/UserMemoryDetail/components/AudioPlayer'
import VideoPlayer from '@/views/UserMemoryDetail/components/VideoPlayer'

import {
  MEDIA_KIND_DOT_CLASSES,
  formatDialogTime,
  getSafeFilePath,
  getSceneTags,
  getSectionCount,
  getSpeakerCount,
  resolveDisplayFileSize,
} from '../utils'
import type { PerceptualTimelineRecord } from '../types'

/** Preview content props. */
export interface PerceptualPreviewContentProps {
  record: PerceptualTimelineRecord
}

/** Preview drawer body: media preview + summary/domain-topic/scene/speaker count/section count/keywords. */
const PerceptualPreviewContent: FC<PerceptualPreviewContentProps> = ({ record }) => {
  const { t } = useTranslation()
  const [fileSize, setFileSize] = useState('')
  const filePath = getSafeFilePath(record.file_path)
  const sceneTags = getSceneTags(record)
  const speakerCount = getSpeakerCount(record)
  const sectionCount = getSectionCount(record)
  const keywords = Array.isArray(record.keywords) ? record.keywords.filter(Boolean) : []
  const domainTopic = [record.domain, record.topic].filter(Boolean).join(' | ')

  useEffect(() => {
    let active = true
    setFileSize('')
    resolveDisplayFileSize(record).then((size) => {
      if (active) setFileSize(size)
    })
    return () => {
      active = false
    }
  }, [record])

  const renderMedia = () => {
    if (!filePath) {
      return (
        <div className="rb:bg-gray-100 rb:rounded-xl rb:p-4 rb:text-[13px] rb:text-gray-600">
          {t('perceptualDetail.fileUnavailable')}
        </div>
      )
    }
    if (record.mediaKind === 'image') {
      return (
        <div className="rb:bg-gray-100 rb:rounded-xl rb:p-2 rb:flex rb:justify-center">
          <Image
            src={filePath}
            alt={record.file_name}
            className="rb:rounded-lg rb:max-h-90! rb:object-contain"
          />
        </div>
      )
    }
    if (record.mediaKind === 'video') {
      return <VideoPlayer src={filePath} poster={record.poster} />
    }
    if (record.mediaKind === 'audio') {
      return <AudioPlayer src={filePath} fileName={record.file_name} fileSize={fileSize} />
    }
    return (
      <Flex
        gap={12}
        align="center"
        justify="space-between"
        className="rb:bg-gray-100 rb:min-h-15.5! rb:rounded-xl rb:p-3!"
      >
        <Flex gap={12} align="center" className="rb:min-w-0 rb:flex-1">
          <div className="rb:w-7.5 rb:h-9 rb:shrink-0 rb:bg-cover rb:bg-[url('@/assets/images/userMemory/file.svg')]" />
          <div className="rb:min-w-0 rb:flex-1">
            <div
              className="rb:leading-5 rb:font-medium rb:mb-1 rb:truncate"
              title={record.file_name}
            >
              {record.file_name}
            </div>
            <div className="rb:text-gray-600 rb:text-[12px] rb:leading-4.5">
              {fileSize || record.file_ext || '-'}
            </div>
          </div>
        </Flex>
        <div
          className="rb:size-6 rb:shrink-0 rb:bg-cover rb:cursor-pointer rb:bg-[url('@/assets/images/userMemory/download.svg')] rb:hover:bg-[url('@/assets/images/userMemory/download_hover.svg')] rb:hover:brightness-100"
          title={t('perceptualDetail.downloadFile')}
          onClick={() => window.open(filePath, '_blank', 'noopener,noreferrer')}
        />
      </Flex>
    )
  }

  return (
    <Flex vertical gap={16}>
      <Flex align="center" gap={8} className="rb:text-[12px] rb:text-gray-600">
        <Flex
          align="center"
          gap={5}
          className="rb:bg-gray-100 rb:text-gray-800 rb:rounded rb:px-2! rb:py-0.5! rb:font-medium"
        >
          <span
            className={`rb:inline-block rb:size-1.5 rb:rounded-full ${MEDIA_KIND_DOT_CLASSES[record.mediaKind]}`}
          />
          <span>{t(`perceptualDetail.${record.mediaKind}`)}</span>
        </Flex>
        <span className="rb:tabular-nums">
          {t('perceptualDetail.dialogTime')}：{formatDialogTime(record.displayTime)}
        </span>
      </Flex>

      {renderMedia()}

      <div className="rb:leading-5">
        <div className="rb:text-gray-600 rb:text-[12px] rb:mb-1">{t('perceptualDetail.summary')}</div>
        <div className="rb:text-gray-900">{record.summary || '-'}</div>
      </div>

      {(record.domain || record.topic) && (
        <div className="rb:leading-5">
          <div className="rb:text-gray-600 rb:text-[12px] rb:mb-1">
            {t('perceptualDetail.domain')} / {t('perceptualDetail.topic')}
          </div>
          <div className="rb:text-gray-900">{domainTopic}</div>
        </div>
      )}

      {sceneTags.length > 0 && (
        <div className="rb:leading-5">
          <div className="rb:text-gray-600 rb:text-[12px] rb:mb-1">{t('perceptualDetail.scene')}</div>
          <Flex gap={8} wrap>
            {sceneTags.map((scene, index) => (
              <span
                key={`scene-${index}`}
                className="rb:bg-gray-100 rb:rounded-[13px] rb:py-1 rb:px-2 rb:font-medium rb:leading-4.5 rb:text-[12px]"
              >
                {scene}
              </span>
            ))}
          </Flex>
        </div>
      )}

      {typeof speakerCount === 'number' && (
        <div className="rb:leading-5">
          <div className="rb:text-gray-600 rb:text-[12px] rb:mb-1">{t('perceptualDetail.speaker_count')}</div>
          <div className="rb:text-gray-900">{speakerCount}</div>
        </div>
      )}

      {typeof sectionCount === 'number' && (
        <div className="rb:leading-5">
          <div className="rb:text-gray-600 rb:text-[12px] rb:mb-1">{t('perceptualDetail.section_count')}</div>
          <div className="rb:text-gray-900">{sectionCount}</div>
        </div>
      )}

      {keywords.length > 0 && (
        <div className="rb:leading-5">
          <div className="rb:text-gray-600 rb:text-[12px] rb:mb-1">{t('perceptualDetail.keywords')}</div>
          <Flex gap={8} wrap>
            {keywords.map((keyword, index) => (
              <div
                key={`kw-${index}`}
                className="rb:bg-gray-100 rb:rounded-[13px] rb:py-1 rb:px-2 rb:font-medium rb:leading-4.5 rb:text-[12px]"
              >
                {keyword}
              </div>
            ))}
          </Flex>
        </div>
      )}
    </Flex>
  )
}

export default PerceptualPreviewContent
