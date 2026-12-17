/*
 * Memory Retrieval Engine configuration data types
 */

/**
 * Memory Retrieval Engine configuration form
 */
export interface ConfigForm {
  /** Configuration ID */
  config_id: number | string;
  /** Recall count limit */
  memory_recall_limit: number;
  /** Entity recall limit */
  entity_recall_limit: number;
  /** Auto rerank */
  retrieval_enable_rerank: boolean;
  /** Semantic recall weight */
  retrieval_alpha: number;
  /** Rerank document truncation length */
  retrieval_rerank_max_chars: number;
  /** Load user profile */
  retrieval_include_metadata: boolean;
  /** Generate retrieval summary */
  retrieval_generate_summary: boolean;
  /** Split query */
  retrieval_split_query: boolean;
  /** Max sub-questions */
  retrieval_max_subqueries: number;
  /** Relation retrieval rounds */
  retrieval_relation_loop_limit: number;
  /** Community Top-K */
  retrieval_community_top_k: number;
  /** Member Top-K per community */
  retrieval_community_member_top_k: number;
  /** Final evidence Top-K */
  retrieval_community_evidence_top_k: number;
  /** Community min cosine */
  retrieval_community_min_cosine: number;
  /** Scene min cosine */
  retrieval_scene_min_cosine: number;
  /** Context token budget */
  retrieval_community_token_budget: number;
  /** Retrieval timeout (seconds) */
  retrieval_community_timeout_seconds: number;
  /** Keyword score normalization center */
  retrieval_keyword_score_midpoint: number;
  /** Result deduplication */
  retrieval_dedup_enabled: boolean;
  /** Whether it is the workspace default config */
  is_default: boolean;
}

/** Configurable field names (excluding config_id / is_default) */
export type RetrievalFieldName = Exclude<keyof ConfigForm, 'config_id' | 'is_default'>

/** Config field control type */
export type RetrievalControl = 'switch' | 'slider' | 'number'

/** Config field definition */
export interface RetrievalFieldConfig {
  /** Field name (form name; label via retrievalEngine.<name>) */
  name: RetrievalFieldName;
  /** Control type */
  control: RetrievalControl;
  /** Whether to show the description (retrievalEngine.<name>_desc) */
  hasDesc?: boolean;
  min?: number;
  max?: number;
  step?: number;
  /** Numeric precision (decimal places, 0 means strict integer) */
  precision?: number;
  /** Whether editable (read-only by default) */
  editable?: boolean;
  /** Slider prefix: currentValue=current value / semantic=semantic */
  sliderPrefix?: 'currentValue' | 'semantic';
  /** Slider input class name */
  sliderInputClassName?: string;
}

/** Config section definition */
export interface RetrievalSectionConfig {
  /** Section title i18n key */
  title: string;
  /** Section description i18n key */
  desc: string;
  /** Single-column fields */
  fields?: RetrievalFieldConfig[];
  /** Two-column grid fields */
  gridFields?: RetrievalFieldConfig[];
}
