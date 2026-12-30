/** Shared types for the perceptual memory list, filters and preview drawer. */

/** Perceptual type: 1=visual (image/video), 2=audio, 3=text. */
export type PerceptualType = 1 | 2 | 3

/** Media display kind inferred from file name/extension and perceptual_type. */
export type PerceptualMediaKind = 'image' | 'video' | 'audio' | 'document'

/** Raw timeline item returned by the API. */
export interface PerceptualMemoryItem {
  id: string
  perceptual_type: PerceptualType
  file_name: string
  file_path?: string
  file_ext?: string
  file_size?: number
  storage_service?: number
  storage_type?: number
  summary?: string
  topic?: string
  domain?: string
  keywords?: string[]
  scene?: string[]
  speaker_count?: number
  section_count?: number
  created_time: number | string
  poster?: string
  meta_data?: PerceptualMetaData | null
}

/** Extra metadata exposed under meta_data. */
export interface PerceptualMetaData {
  modalities?: {
    scene?: string[]
    speaker_count?: number
    section_count?: number
  }
  [key: string]: unknown
}

/** Pagination metadata (matches data.page from the API). */
export interface PerceptualPageMeta {
  page: number
  pagesize: number
  total: number
  hasnext: boolean
}

/** Timeline response (matches the API shape { page, items }). */
export interface PerceptualTimelineResponse {
  page: PerceptualPageMeta
  items: PerceptualMemoryItem[]
}

/** Timeline query params (API query key is pagesize). */
export interface PerceptualTimelineQuery {
  page: number
  pagesize: number
  perceptual_type?: PerceptualType
  keyword?: string
  start_time?: number
  end_time?: number
}

/** Normalized timeline record used in the page. */
export interface PerceptualTimelineRecord extends PerceptualMemoryItem {
  mediaKind: PerceptualMediaKind
  displayTime: number | string
  displayLabel: string
}

/** Filter bar option. */
export interface PerceptualFilterOption {
  key: 'all' | PerceptualType
  labelKey: string
}

/** Available page sizes. */
export type PerceptualPageSize = 12 | 24 | 48
