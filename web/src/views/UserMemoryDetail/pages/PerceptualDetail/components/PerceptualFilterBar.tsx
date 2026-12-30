/** Perceptual memory filter toolbar: type pills, keyword search, date range and total count. */
import { type FC } from 'react'
import { DatePicker, Flex } from 'antd'
import { useTranslation } from 'react-i18next'
import type { Dayjs } from 'dayjs'
import clsx from 'clsx'

import SearchInput from '@/components/SearchInput'

import { FILTER_OPTIONS } from '../utils'
import type { PerceptualType } from '../types'

const { RangePicker } = DatePicker

/** Filter toolbar props. */
export interface PerceptualFilterBarProps {
  perceptualType?: PerceptualType
  keyword: string
  range: [Dayjs | null, Dayjs | null] | null
  total: number
  showTotal: boolean
  onPerceptualTypeChange: (value?: PerceptualType) => void
  onKeywordChange: (value: string) => void
  onRangeChange: (value: [Dayjs | null, Dayjs | null] | null) => void
}

/** Top filter bar: type pills on the left, search box, date range and total on the right. */
const PerceptualFilterBar: FC<PerceptualFilterBarProps> = ({
  perceptualType,
  keyword,
  range,
  total,
  showTotal,
  onPerceptualTypeChange,
  onKeywordChange,
  onRangeChange,
}) => {
  const { t } = useTranslation()

  const handleOptionClick = (value?: PerceptualType) => {
    if (value === perceptualType) return
    onPerceptualTypeChange(value)
  }

  const handleKeywordSearch = (value: string) => {
    if (value !== keyword) onKeywordChange(value)
  }

  return (
    <Flex
      align="center"
      justify="space-between"
      wrap
      gap={12}
      className="rb:pb-3.5! rb:mb-4! rb:border-b rb:border-gray-200 rb:shrink-0"
    >
      <Flex align="center" gap={8} wrap role="group" aria-label={t('perceptualDetail.filterTypeLabel')}>
        {FILTER_OPTIONS.map((option) => {
          const active = option.key === (perceptualType ?? 'all')
          const value = option.key === 'all' ? undefined : option.key
          return (
            <div
              key={option.key}
              role="button"
              tabIndex={0}
              aria-pressed={active}
              className={clsx(
                'rb:text-[12px] rb:rounded-[14px] rb:py-1 rb:px-3 rb:cursor-pointer rb:transition-colors',
                active
                  ? 'rb:bg-primary-600 rb:text-white'
                  : 'rb:bg-gray-100 rb:text-gray-900 rb:hover:bg-primary-50 rb:hover:text-primary-600',
              )}
              onClick={() => handleOptionClick(value)}
              onKeyDown={(event) => {
                if (event.key !== 'Enter' && event.key !== ' ') return
                event.preventDefault()
                handleOptionClick(value)
              }}
            >
              {t(`perceptualDetail.${option.labelKey}`)}
            </div>
          )
        })}
      </Flex>

      <Flex align="center" gap={8} wrap>
        <div className="rb:w-[220px]">
          <SearchInput
            placeholder={t('perceptualDetail.searchPlaceholder')}
            variant="outlined"
            hasPrefix
            immediateClear
            onSearch={handleKeywordSearch}
            className="rb:w-full!"
          />
        </div>
        <RangePicker
          allowClear
          value={range}
          onChange={(value) => onRangeChange(value)}
          className="rb:w-[240px]!"
        />
        {showTotal && (
          <span className="rb:text-[12px] rb:text-gray-600 rb:ml-1 rb:whitespace-nowrap">
            {t('perceptualDetail.totalRecords', { total })}
          </span>
        )}
      </Flex>
    </Flex>
  )
}

export default PerceptualFilterBar
