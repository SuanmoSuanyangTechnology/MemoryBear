/** Perceptual memory page: filter bar + responsive card grid + pagination + preview drawer. */
import { type FC, useRef, useState } from 'react'
import { Button, Flex, Pagination, Skeleton } from 'antd'
import { useTranslation } from 'react-i18next'
import type { Dayjs } from 'dayjs'

import RbCard from '@/components/RbCard/Card'
import Empty from '@/components/Empty'

import PerceptualFilterBar from './components/PerceptualFilterBar'
import PerceptualMemoryCard from './components/PerceptualMemoryCard'
import PerceptualPreviewDrawer, {
  type PerceptualPreviewDrawerRef,
} from './components/PerceptualPreviewDrawer'
import usePerceptualTimeline from './hooks/usePerceptualTimeline'
import { PERCEPTUAL_GRID_CLASS, hasActiveFilters } from './utils'
import type {
  PerceptualPageSize,
  PerceptualTimelineRecord,
  PerceptualType,
} from './types'

/** Perceptual detail page props. */
export interface PerceptualDetailProps {
  /** End-user ID from the route param. */
  endUserId?: string
}

/** Perceptual memory page: lists a user's perceptual memories with type/keyword/date filters, pagination and preview. */
const PerceptualDetailPage: FC<PerceptualDetailProps> = ({ endUserId }) => {
  const { t } = useTranslation()
  const previewDrawerRef = useRef<PerceptualPreviewDrawerRef>(null)
  const listScrollRef = useRef<HTMLDivElement>(null)
  const [perceptualType, setPerceptualType] = useState<PerceptualType | undefined>()
  const [keyword, setKeyword] = useState('')
  const [range, setRange] = useState<[Dayjs | null, Dayjs | null] | null>(null)
  const [selectedId, setSelectedId] = useState<string | null>(null)

  const scrollListToTop = () => {
    listScrollRef.current?.scrollTo({ top: 0 })
  }

  const {
    items,
    total,
    loading,
    error,
    page,
    pageSize,
    rangeInvalid,
    setPage,
    setPageSize,
    reload,
  } = usePerceptualTimeline(endUserId, {
    perceptual_type: perceptualType,
    keyword,
    range,
  })

  const isFiltering = hasActiveFilters(perceptualType, keyword, range)

  const handleOpenPreview = (record: PerceptualTimelineRecord) => {
    setSelectedId(record.id)
    previewDrawerRef.current?.handleOpen(record)
  }

  const renderContent = () => {
    if (loading) {
      return (
        <div className={PERCEPTUAL_GRID_CLASS}>
          {Array.from({ length: 6 }).map((_, index) => (
            <div key={`sk-${index}`} className="rb:bg-white rb:border rb:border-gray-200 rb:rounded-xl rb:p-4">
              <Skeleton active paragraph={{ rows: 4 }} />
            </div>
          ))}
        </div>
      )
    }
    if (error) {
      return (
        <Flex vertical align="center" justify="center" gap={12} className="rb:h-full rb:py-12!">
          <div className="rb:text-gray-600">{t('perceptualDetail.loadError')}</div>
          <Button onClick={reload}>{t('perceptualDetail.retry')}</Button>
        </Flex>
      )
    }
    if (rangeInvalid) {
      return (
        <Flex vertical align="center" justify="center" className="rb:h-full rb:py-12!">
          <Empty
            size={88}
            title={t('perceptualDetail.rangeInvalid')}
            subTitle={t('perceptualDetail.rangeInvalidDesc')}
          />
        </Flex>
      )
    }
    if (items.length === 0) {
      return (
        <Empty
          title={isFiltering ? t('perceptualDetail.emptyFilter') : undefined}
          className="rb:h-full!"
        />
      )
    }
    return (
      <div className={PERCEPTUAL_GRID_CLASS}>
        {items.map((record) => (
          <PerceptualMemoryCard
            key={record.id}
            record={record}
            selected={selectedId === record.id}
            onOpen={handleOpenPreview}
          />
        ))}
      </div>
    )
  }

  return (
    <>
      <RbCard
        headerType="borderless"
        bodyClassName="rb:p-4! rb:h-full rb:flex rb:flex-col rb:overflow-hidden"
        className="rb:h-full! rb:w-full!"
      >
        <PerceptualFilterBar
          perceptualType={perceptualType}
          keyword={keyword}
          range={range}
          total={total}
          showTotal={!error && !rangeInvalid}
          onPerceptualTypeChange={(value) => {
            setPerceptualType(value)
            setPage(1)
            scrollListToTop()
          }}
          onKeywordChange={(value) => {
            setKeyword(value)
            setPage(1)
            scrollListToTop()
          }}
          onRangeChange={(value) => {
            setRange(value)
            setPage(1)
            scrollListToTop()
          }}
        />

        <div ref={listScrollRef} className="rb:flex-1 rb:min-h-0 rb:overflow-y-auto rb:pr-1">
          {renderContent()}
        </div>

        {!loading && !error && !rangeInvalid && total > 12 && (
          <Flex
            justify="flex-end"
            className="rb:pt-3! rb:mt-3! rb:border-t rb:border-gray-200 rb:shrink-0"
          >
            <Pagination
              current={page}
              pageSize={pageSize}
              total={total}
              size="small"
              showSizeChanger
              pageSizeOptions={['12', '24', '48']}
              onChange={(nextPage, nextPageSize) => {
                if (nextPageSize !== pageSize) {
                  setPageSize(nextPageSize as PerceptualPageSize)
                  setPage(1)
                } else {
                  setPage(nextPage)
                }
                scrollListToTop()
              }}
            />
          </Flex>
        )}
      </RbCard>

      <PerceptualPreviewDrawer ref={previewDrawerRef} onClose={() => setSelectedId(null)} />
    </>
  )
}

export default PerceptualDetailPage
