/*
 * @Author: ZhaoYing 
 * @Date: 2026-02-03 18:32:35 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-10-19 17:36:46
 */
/**
 * Node Statistics Component
 * Displays memory node statistics by type with navigation to detail views
 */

import { useEffect, useState, forwardRef, useImperativeHandle } from 'react'
import clsx from 'clsx'
import { useTranslation } from 'react-i18next'
import { useParams, Link } from 'react-router-dom'
import { Skeleton, Flex, Divider } from 'antd';

import {
  getNodeStatistics,
} from '@/api/memory'
import type { MemorySelection } from '../memoryHighlight'
import type { NodeStatisticsItem } from '../types'

/** Memory type configuration */
const typeList = [
  { key: 'PERCEPTUAL_MEMORY', bg: 0 },
  { key: 'WORKING_MEMORY', bg: 1 },
  { key: 'EMOTIONAL_MEMORY', bg: 2 },
  { key: 'SHORT_TERM_MEMORY', bg: 3 },
  { key: 'FORGET_MEMORY', bg: 5 },
  { 
    key: 'LONG_TERM_MEMORY',
    bg: 4,
    children: [
      { key: 'IMPLICIT_MEMORY' },
      { key: 'EPISODIC_MEMORY' },
      { key: 'EXPLICIT_MEMORY' }
    ]
  },
]
export interface NodeStatisticsRef {
  getData: () => void
}

interface NodeStatisticsProps {
  highlightKeys?: string[]
  selectedType?: string
  onSelect: (selection: MemorySelection) => void
}

const NodeStatistics = forwardRef<NodeStatisticsRef, NodeStatisticsProps>(({ highlightKeys = [], selectedType, onSelect }, ref) => {
  const { t } = useTranslation()
  const { id } = useParams()
  const [loading, setLoading] = useState<boolean>(true)
  const [data, setData] = useState<NodeStatisticsItem[]>([])

  useEffect(() => {
    if (!id) return
    getData()
  }, [id])

  /** Fetch node statistics */
  const getData = () => {
    if (!id) return
    setLoading(true)
    getNodeStatistics(id).then((res) => {
      const response = res as NodeStatisticsItem[]
      setData(response)
      setLoading(false) 
    })
    .finally(() => {
      setLoading(false)
    })
  }
  const select = (key: string, keys = [key]) => {
    const types = keys.filter(type => data.some(item => item.type === type && item.count > 0))
    onSelect({ key, types })
  }

  const renderCard = (key: string, isChild = false) => {
    const count = data.find(item => item.type === key)?.count ?? 0
    const selected = selectedType === key
    const highlighted = selected || highlightKeys.includes(key) || (isChild && highlightKeys.includes('LONG_TERM_MEMORY'))
    const title = t(`userMemory.${key}`)
    const detailLabel = t('userMemory.openMemoryDetail', { type: title })
    return (
      <div className="rb:relative rb:h-full rb:w-full">
        <button
          type="button"
          aria-pressed={selected}
          onClick={() => select(key)}
          className={clsx(
            'rb:flex rb:flex-col rb:justify-between rb:text-left rb:w-full rb:h-full rb:cursor-pointer rb:rounded-xl rb:hover:bg-blue-50',
            isChild ? 'rb:px-3 rb:pt-2 rb:pb-2.5' : 'rb:p-3 rb:shadow-[0px_2px_6px_0px_rgba(33,35,50,0.08)]',
            selected ? 'rb:bg-blue-50 rb:inset-ring-2 rb:inset-ring-[#155EEF]' : 'rb:bg-white',
            highlighted && 'rb:text-[#155EEF]'
          )}
        >
          <span className={clsx('rb:leading-5 rb:font-regular', !highlighted && 'rb:text-[#5B6167]')}>{title}</span>
          <span className="rb:text-[24px] rb:leading-8 rb:font-extrabold rb:font-[MiSans-Heavy]">{count}</span>
        </button>
        <Link
          to={`/user-memory/detail/${id}/${key}`}
          aria-label={detailLabel}
          title={detailLabel}
          className={clsx(
            "rb:absolute rb:bottom-3 rb:right-2 rb:size-8 rb:bg-center rb:bg-no-repeat rb:hover:bg-[url('@/assets/images/userMemory/arrow_right_hover.svg')]",
            highlighted ? "rb:bg-[url('@/assets/images/userMemory/arrow_right_active.svg')]" : "rb:bg-[url('@/assets/images/userMemory/arrow_right.svg')]"
          )}
        />
      </div>
    )
  }
  useImperativeHandle(ref, () => ({
    getData,
  }))

  return (
    <div>
      {loading
        ? <Skeleton active />
        : <div className="rb:w-full rb:grid rb:grid-cols-8 rb:gap-3 rb:h-full">
          {typeList.map((vo) => {
            if (!vo.children) {
              return <div key={vo.key} className="rb:h-full">{renderCard(vo.key)}</div>
            }
            return (
              <div key={vo.key} className={clsx("rb:col-span-3 rb:shadow-[0px_2px_6px_0px_rgba(33,35,50,0.08)] rb:rounded-xl rb:bg-[#FFFFFF] rb:overflow-hidden")}>
                <button
                  type="button"
                  aria-pressed={selectedType === vo.key}
                  onClick={() => select(vo.key, vo.children?.map(child => child.key))}
                  className="rb:cursor-pointer rb:aria-pressed:text-[#155EEF] rb:aria-pressed:inset-ring-1 rb:w-34 rb:h-5 rb:text-xs rb:text-gray-900 rb:py-0.5 rb:font-medium rb:text-center rb:rounded-tl-xl  rb:rounded-br-xl rb:bg-[linear-gradient(90deg,#F0E3FE_0%,#D1E7FF_100%)]"
                >{t(`userMemory.${vo.key}`)}</button>
                <div className="rb:grid rb:grid-cols-3">
                  {vo.children.map((child, index) => <Flex key={child.key} align="center">
                    {index > 0 && <Divider type="vertical" className="rb:h-12! rb:mx-0!" />}
                    {renderCard(child.key, true)}
                  </Flex>)}
                </div>
              </div>
            )
          })}
          </div>
        }
    </div>
  )
})
export default NodeStatistics