/*
 * @Author: zhaoying
 * @Date: 2026-05-06 15:03:12
 * @Last Modified by: zhaoying
 * @Last Modified time: 
 */
/**
 * Type definitions for Knowledge component
 */

import type { V1KnowledgeListItem } from '@/views/KnowledgeBase/typesV1'

export interface KnowledgeBaseListItem extends V1KnowledgeListItem {
  children?: KnowledgeBaseListItem[]
}

/**
 * Reranker configuration for knowledge retrieval
 */
export interface RerankerConfig {
  rerank_model?: boolean | null;
  reranker_id?: string | null;
  reranker_top_k?: number | null;
  rerank_mode?: 'reranking_model' | 'weighted_score';
  rerank_weights?: {
    semantic_weight: number,
    participle_weight: number
  } | null;
}

/**
 * Knowledge retrieval type
 */
export type RetrieveType = 'participle' | 'semantic' | 'hybrid' | 'graph' | 'wiki-FAQ'

/**
 * Knowledge base configuration form data
 */
export interface KnowledgeConfigForm {
  id?: string;
  kb_id?: string;
  similarity_threshold?: number;
  vector_similarity_weight?: number;
  top_k?: number;
  retrieve_type?: RetrieveType;
  enable_graph_retrieval?: 0 | 1;
  weight?: number;
  config?: KnowledgeConfigForm;

  rerank_mode?: 'reranking_model' | 'weighted_score';
  reranker_id?: string | null;
  rerank_weights?: {
    semantic_weight: number,
    participle_weight: number
  } | null;
}

/**
 * Knowledge base with configuration
 */
export interface KnowledgeBase extends Omit<V1KnowledgeListItem, 'id' | 'reranker_id'>, KnowledgeConfigForm {
  id: string;
  config?: KnowledgeConfigForm
}

/**
 * Complete knowledge configuration
 */
export interface KnowledgeConfig extends RerankerConfig {
  knowledge_bases: KnowledgeBase[];
}

/**
 * Modal refs
 */
export interface KnowledgeConfigModalRef {
  handleOpen: (data: KnowledgeBase) => void;
}
export interface KnowledgeGlobalConfigModalRef {
  handleOpen: () => void;
}
export interface KnowledgeModalRef {
  handleOpen: (config?: KnowledgeConfig[]) => void;
}

/**
 * Style variant for Knowledge component
 * - application: Uses Card wrapper, larger styles for ApplicationConfig
 * - workflow: Compact styles for Workflow panel
 */
export type KnowledgeVariant = 'application' | 'workflow'