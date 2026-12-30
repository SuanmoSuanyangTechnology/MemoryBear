/** Perceptual memory timeline data loading, filtering and pagination state management. */
import { useCallback, useEffect, useRef, useState } from 'react'
import type { Dayjs } from 'dayjs'

import { getPerceptualTimeline } from '@/api/memory'

import { normalizeTimelineResponse, toTimeRangeParams, validateTimeRange } from '../utils'
import type {
  PerceptualPageSize,
  PerceptualTimelineQuery,
  PerceptualTimelineRecord,
  PerceptualType,
} from '../types'

/** Filter inputs. */
export interface PerceptualFilters {
  perceptual_type?: PerceptualType
  keyword: string
  range: [Dayjs | null, Dayjs | null] | null
}

/** Hook return value. */
export interface UsePerceptualTimelineResult {
  items: PerceptualTimelineRecord[]
  total: number
  loading: boolean
  error: boolean
  page: number
  pageSize: PerceptualPageSize
  rangeInvalid: boolean
  setPage: (page: number) => void
  setPageSize: (pageSize: PerceptualPageSize) => void
  reload: () => void
}

/**
 * Orchestrates timeline requests:
 * - Resets to page 1 and refetches when filters change
 * - Drops stale responses using an incrementing request version
 * - Skips requests when the date range is invalid (start after end)
 */
const usePerceptualTimeline = (
  endUserId: string | undefined,
  filters: PerceptualFilters,
): UsePerceptualTimelineResult => {
  const { perceptual_type, keyword, range } = filters
  const requestVersionRef = useRef(0)
  const [items, setItems] = useState<PerceptualTimelineRecord[]>([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(false)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState<PerceptualPageSize>(12)
  const [refreshTick, setRefreshTick] = useState(0)

  const rangeInvalid = validateTimeRange(range) !== null
  const trimmedKeyword = keyword.trim()
  const rangeParams = toTimeRangeParams(range)
  const startTime = rangeParams.start_time
  const endTime = rangeParams.end_time

  useEffect(() => {
    setPage(1)
    setPageSize(12)
  }, [endUserId])

  useEffect(() => {
    setPage(1)
  }, [perceptual_type, trimmedKeyword, startTime, endTime])

  useEffect(() => {
    if (!endUserId || rangeInvalid) return
    const version = ++requestVersionRef.current
    const query: PerceptualTimelineQuery = {
      page,
      pagesize: pageSize,
      ...(perceptual_type !== undefined ? { perceptual_type } : {}),
      ...(trimmedKeyword ? { keyword: trimmedKeyword } : {}),
      ...(startTime !== undefined ? { start_time: startTime } : {}),
      ...(endTime !== undefined ? { end_time: endTime } : {}),
    }
    setLoading(true)
    setError(false)
    getPerceptualTimeline(endUserId, query)
      .then((res) => {
        if (version !== requestVersionRef.current) return
        const normalized = normalizeTimelineResponse(res)
        setItems(normalized.items)
        setTotal(normalized.total)
      })
      .catch(() => {
        if (version !== requestVersionRef.current) return
        setError(true)
        setItems([])
      })
      .finally(() => {
        if (version === requestVersionRef.current) setLoading(false)
      })
    return () => {
      requestVersionRef.current += 1
    }
  }, [
    endUserId,
    page,
    pageSize,
    perceptual_type,
    trimmedKeyword,
    startTime,
    endTime,
    rangeInvalid,
    refreshTick,
  ])

  const reload = useCallback(() => {
    setRefreshTick(tick => tick + 1)
  }, [])

  return {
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
  }
}

export default usePerceptualTimeline
