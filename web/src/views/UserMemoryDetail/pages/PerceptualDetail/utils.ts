/** Pure helpers for the perceptual memory list: filtering, display formatting and file handling. */
import dayjs, { type Dayjs } from 'dayjs'

import { formatDateTime, formatFileSize as formatBytes } from '@/utils/format'

import type {
  PerceptualFilterOption,
  PerceptualMediaKind,
  PerceptualMemoryItem,
  PerceptualTimelineRecord,
  PerceptualTimelineResponse,
  PerceptualType,
} from './types'

export const IMAGE_REGEX = /\.(jpg|jpeg|png|gif|webp|svg|bmp|heic|heif)$/i
export const VIDEO_REGEX = /\.(mp4|webm|mov|mkv|avi|m4v)$/i
export const AUDIO_REGEX = /\.(mp3|wav|ogg|m4a|aac|mpeg|flac|opus)$/i

export const FILTER_OPTIONS: PerceptualFilterOption[] = [
  { key: 'all', labelKey: 'all' },
  { key: 1, labelKey: 'last_visual' },
  { key: 2, labelKey: 'last_listen' },
  { key: 3, labelKey: 'last_text' },
]

export const MEDIA_KIND_DOT_CLASSES: Record<PerceptualMediaKind, string> = {
  image: 'rb:bg-primary-600',
  video: 'rb:bg-purple-300',
  audio: 'rb:bg-orange-300',
  document: 'rb:bg-green-600',
}

export const WAVEFORM_BARS = [14, 26, 20, 34, 18, 30, 38, 22, 32, 16, 28, 24, 34, 18, 26, 14]

/** Infer the media kind from file extension (with or without leading dot) or perceptual type. */
export const getMediaKind = (
  fileName?: string,
  fileExt?: string,
  perceptualType?: number,
): PerceptualMediaKind => {
  const normalizedExt = fileExt
    ? (fileExt.startsWith('.') ? fileExt : `.${fileExt}`)
    : fileName?.includes('.')
      ? fileName.slice(fileName.lastIndexOf('.'))
      : ''
  if (IMAGE_REGEX.test(normalizedExt) || IMAGE_REGEX.test(fileName ?? '')) return 'image'
  if (VIDEO_REGEX.test(normalizedExt) || VIDEO_REGEX.test(fileName ?? '')) return 'video'
  if (AUDIO_REGEX.test(normalizedExt) || AUDIO_REGEX.test(fileName ?? '') || perceptualType === 2) return 'audio'
  if (perceptualType === 3) return 'document'
  if (perceptualType === 1) return 'image'
  return 'document'
}

/** File extension badge: PNG/JPG/MP4/WAV/DOCX, fallback to FILE. */
export const getExtLabel = (fileExt?: string, fileName?: string): string => {
  const raw = fileExt || (fileName?.includes('.') ? fileName.slice(fileName.lastIndexOf('.')) : '')
  return raw.replace(/^\./, '').toUpperCase() || 'FILE'
}

/** Speaker count, checking top-level field and meta_data.modalities. */
export const getSpeakerCount = (item: PerceptualMemoryItem): number | undefined => (
  item.speaker_count ?? item.meta_data?.modalities?.speaker_count
)

/** Section count, checking top-level field and meta_data.modalities. */
export const getSectionCount = (item: PerceptualMemoryItem): number | undefined => (
  item.section_count ?? item.meta_data?.modalities?.section_count
)

/** Scene tags, checking top-level scene and meta_data.modalities.scene. */
export const getSceneTags = (item: PerceptualMemoryItem): string[] => (
  item.scene ?? item.meta_data?.modalities?.scene ?? []
)

/** Join domain and topic for display. */
export const getDomainTopicLabel = (item: PerceptualMemoryItem): string => (
  [item.domain, item.topic].filter(Boolean).join(' · ')
)

/** Filter blank keywords and cap the list card display count. */
export const getCardKeywords = (item: PerceptualMemoryItem, max = 4): string[] => (
  Array.isArray(item.keywords) ? item.keywords.filter(Boolean).slice(0, max) : []
)

/** Trim leading/trailing whitespace (e.g. newline) from the backend file path. */
export const getSafeFilePath = (filePath?: string): string => (filePath ? filePath.trim() : '')

/** Normalize a timeline item with media kind, display time and label. */
export const normalizeTimelineRecord = (item: PerceptualMemoryItem): PerceptualTimelineRecord => ({
  ...item,
  mediaKind: getMediaKind(item.file_name, item.file_ext, item.perceptual_type),
  displayTime: item.created_time,
  displayLabel: getExtLabel(item.file_ext, item.file_name),
})

const isPerceptualMemoryItem = (value: unknown): value is PerceptualMemoryItem => {
  if (!value || typeof value !== 'object') return false
  const record = value as Record<string, unknown>
  return typeof record.id === 'string' && typeof record.perceptual_type === 'number'
}

/** Card grid: auto-fills columns based on container width with a 300px min card width (no overflow on narrow screens). */
export const PERCEPTUAL_GRID_CLASS = 'rb:grid rb:grid-cols-[repeat(auto-fill,minmax(min(100%,300px),1fr))] rb:gap-3'

/**
 * Parse timeline data following the actual API response shape
 * { page: { page, pagesize, total, hasnext }, items }.
 * @param raw - Unwrapped data object from the timeline API
 * @returns Normalized items and total count
 */
export const normalizeTimelineResponse = (
  raw: PerceptualTimelineResponse,
): { items: PerceptualTimelineRecord[]; total: number } => {
  const items = (Array.isArray(raw?.items) ? raw.items : [])
    .filter(isPerceptualMemoryItem)
    .map(normalizeTimelineRecord)
  const total = typeof raw?.page?.total === 'number' ? raw.page.total : items.length
  return { items, total }
}

/** Format timeline date/time for cards. */
export const formatTimelineTime = (value: number | string): string => (
  formatDateTime(value, 'YYYY-MM-DD HH:mm')
)

/** Format dialog time for the preview drawer. */
export const formatDialogTime = (value: number | string): string => (
  formatDateTime(value, 'YYYY-MM-DD HH:mm:ss')
)

/** Format file size as B/KB/MB. */
export const formatFileSize = (size?: number): string => {
  if (!size || !Number.isFinite(size) || size <= 0) return ''
  return formatBytes(size)
}

/** Estimate display size for a data URL or remote resource when file_size is missing. */
export const resolveDisplayFileSize = async (item: PerceptualMemoryItem): Promise<string> => {
  if (typeof item.file_size === 'number' && item.file_size > 0) return formatFileSize(item.file_size)
  if (!item.file_path) return ''
  if (item.file_path.startsWith('data:')) {
    return formatFileSize(getDataUrlByteSize(item.file_path))
  }
  try {
    const response = await fetch(item.file_path, { method: 'HEAD' })
    const bytes = Number(response.headers.get('content-length'))
    return formatFileSize(bytes)
  } catch {
    return ''
  }
}

/** Approximate byte length of a data URL. */
export const getDataUrlByteSize = (dataUrl: string): number => {
  const commaIndex = dataUrl.indexOf(',')
  if (commaIndex < 0) return 0
  const header = dataUrl.slice(0, commaIndex)
  const payload = dataUrl.slice(commaIndex + 1)
  if (header.includes(';base64')) {
    const padding = payload.endsWith('==') ? 2 : payload.endsWith('=') ? 1 : 0
    return Math.max(0, Math.floor(3 * payload.length / 4) - padding)
  }
  return new TextEncoder().encode(decodeURIComponent(payload)).length
}

/** Convert a date range to an inclusive UTC millisecond range aligned with API start_time/end_time. */
export const toTimeRangeParams = (range: [Dayjs | null, Dayjs | null] | null | undefined) => {
  if (!range?.[0] || !range?.[1]) return {}
  return {
    start_time: range[0].startOf('day').valueOf(),
    end_time: range[1].endOf('day').valueOf(),
  }
}

/** Validate the date range (API returns 1003 when start_time > end_time). */
export const validateTimeRange = (range: [Dayjs | null, Dayjs | null] | null | undefined): string | null => {
  if (!range?.[0] || !range?.[1]) return null
  if (range[0].isAfter(range[1])) return 'rangeInvalid'
  return null
}

/** Whether any filter condition is active. */
export const hasActiveFilters = (
  perceptualType: PerceptualType | undefined,
  keyword: string,
  range: [Dayjs | null, Dayjs | null] | null | undefined,
): boolean => (
  perceptualType !== undefined || keyword.trim().length > 0 || Boolean(range?.[0] && range?.[1])
)

/** Open the original file in a new tab for download or preview. */
export const openFileInNewTab = (filePath?: string): void => {
  if (!filePath) return
  window.open(filePath, '_blank', 'noopener,noreferrer')
}

/** Whether the value falls on the same calendar day, used for drawer date helpers. */
export const isSameDay = (value: number | string, day: Dayjs): boolean => (
  dayjs(value).isSame(day, 'day')
)
