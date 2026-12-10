/*
 * Memory Retrieval Engine configuration constants
 * Defines config defaults, retrieval mode matrix and section field list, for data-driven rendering in index.tsx.
 */

import type { RetrievalSectionConfig } from './types'

/**
 * Memory Retrieval Engine configuration defaults
 */
export const RETRIEVAL_DEFAULTS = {
  memory_recall_limit: 10,
  entity_recall_limit: 2,
  retrieval_enable_rerank: true,
  retrieval_alpha: 0.6,
  retrieval_rerank_max_chars: 2000,
  retrieval_include_metadata: true,
  retrieval_generate_summary: true,
  retrieval_split_query: true,
  retrieval_max_subqueries: 5,
  retrieval_relation_loop_limit: 6,
  retrieval_community_top_k: 7,
  retrieval_community_member_top_k: 15,
  retrieval_community_evidence_top_k: 15,
  retrieval_community_min_cosine: 0.2,
  retrieval_scene_min_cosine: 0.2,
  retrieval_community_token_budget: 2400,
  retrieval_community_timeout_seconds: 60,
  retrieval_keyword_score_midpoint: 1.5,
  retrieval_dedup_enabled: true,
} as const

/**
 * Retrieval mode matrix (read-only display)
 */
export const MODE_MATRIX = [
  { key: 'deep', split: '✓', search: 'mixed', relation: '✓', summary: '✓', rerank: '✓' },
  { key: 'normal', split: '✓', search: 'mixed', relation: '—', summary: '✓', rerank: '✓' },
  { key: 'quick', split: '—', search: 'mixed', relation: '—', summary: '—', rerank: '✓' },
  { key: 'express', split: '—', search: 'fullText', relation: '—', summary: '—', rerank: '—' },
  { key: 'community', split: '—', search: 'community', relation: '—', summary: '—', rerank: '—' },
] as const

/** Retrieval mode matrix columns */
export const MODE_COLUMNS = ['split', 'search', 'relation', 'summary', 'rerank'] as const

/** Retrieval mode matrix grid */
export const MODE_GRID = 'rb:grid rb:grid-cols-[1.1fr_48px_64px_64px_48px_48px_1.4fr] rb:gap-2 rb:min-w-[680px] rb:items-center'

/**
 * Retrieval config section list
 * "Retrieval mode" is a read-only capability matrix rendered separately, so it is not in this list.
 */
export const retrievalConfigList: RetrievalSectionConfig[] = [
  {
    title: 'recallLimitSection',
    desc: 'recallLimitSectionDesc',
    fields: [
      {
        name: 'memory_recall_limit',
        control: 'slider',
        min: 5,
        max: 50,
        step: 1,
        editable: true,
        sliderPrefix: 'currentValue',
        sliderInputClassName: 'rb:w-[155px]!',
      },
      {
        // Max = current value of recall count limit (memory_recall_limit), computed dynamically in index.tsx
        name: 'entity_recall_limit',
        control: 'number',
        min: 0,
        step: 1,
        precision: 0,
        editable: true,
      },
    ],
  },
  {
    title: 'fusionSection',
    desc: 'fusionSectionDesc',
    fields: [
      { name: 'retrieval_enable_rerank', control: 'switch', hasDesc: true },
      {
        name: 'retrieval_alpha',
        control: 'slider',
        min: 0.1,
        max: 0.9,
        step: 0.05,
        hasDesc: true,
        sliderPrefix: 'semantic',
        sliderInputClassName: 'rb:w-[120px]!',
      },
      { name: 'retrieval_rerank_max_chars', control: 'number', min: 500, max: 4000, step: 100, hasDesc: true },
    ],
  },
  {
    title: 'enhancementSection',
    desc: 'enhancementSectionDesc',
    fields: [
      { name: 'retrieval_include_metadata', control: 'switch', hasDesc: true },
      { name: 'retrieval_generate_summary', control: 'switch', hasDesc: true },
    ],
  },
  {
    title: 'queryExpandSection',
    desc: 'queryExpandSectionDesc',
    fields: [
      { name: 'retrieval_split_query', control: 'switch', hasDesc: true },
      { name: 'retrieval_max_subqueries', control: 'number', min: 1, max: 5, hasDesc: true },
    ],
  },
  {
    title: 'communitySection',
    desc: 'communitySectionDesc',
    fields: [
      { name: 'retrieval_relation_loop_limit', control: 'number', min: 1, max: 10, hasDesc: true },
    ],
    gridFields: [
      { name: 'retrieval_community_top_k', control: 'number', min: 1, max: 50, hasDesc: true },
      { name: 'retrieval_community_member_top_k', control: 'number', min: 1, max: 100, hasDesc: true },
      { name: 'retrieval_community_evidence_top_k', control: 'number', min: 1, max: 100, hasDesc: true },
      { name: 'retrieval_community_min_cosine', control: 'number', min: 0, max: 1, step: 0.05, hasDesc: true },
      { name: 'retrieval_scene_min_cosine', control: 'number', min: 0, max: 1, step: 0.05, hasDesc: true },
      { name: 'retrieval_community_token_budget', control: 'number', min: 256, max: 8192, step: 128, hasDesc: true },
      { name: 'retrieval_community_timeout_seconds', control: 'number', min: 1, max: 600, hasDesc: true },
    ],
  },
  {
    title: 'sortSection',
    desc: 'sortSectionDesc',
    fields: [
      { name: 'retrieval_keyword_score_midpoint', control: 'number', min: 0, max: 10, step: 0.1, hasDesc: true },
      { name: 'retrieval_dedup_enabled', control: 'switch', hasDesc: true },
    ],
  },
]
