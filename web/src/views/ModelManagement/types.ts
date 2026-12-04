/*
 * @Author: ZhaoYing 
 * @Date: 2026-02-03 16:50:18 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-06-30 10:02:24
 */
/**
 * Type definitions for Model Management
 */

/**
 * Query parameters for model filtering
 */
export interface Query {
  /** Model type filter */
  type?: string;
  /** Model provider filter */
  provider?: string;
  is_available?: boolean;
  /** Active status filter */
  is_active?: boolean;
  /** Public status filter */
  is_public?: boolean;
  /** Composite model filter */
  is_composite?: boolean;
  is_deprecated?: boolean;
  /** Search keyword */
  search?: string;
}

/**
 * Description item for model details
 */
export interface DescriptionItem {
  /** Item key */
  key: string;
  /** Item label */
  label: string;
  /** Item content */
  children: string;
}

/**
 * Composite model form data
 */
export interface CompositeModelForm {
  /** Model logo */
  logo?: any;
  /** Model name */
  name: string;
  /** Model type */
  type?: string;
  /** Model description */
  description: string;
  members: {
    provider: string;
    model_name: string;
  }[]
}

/**
 * Group model modal ref interface
 */
export interface GroupModelModalRef {
  /** Open modal with optional model data */
  handleOpen: (model?: ModelListItem) => void;
}

/**
 * Group model modal props
 */
export interface GroupModelModalProps {
  /** Callback to refresh model list */
  refresh?: () => void;
}

/**
 * Model list detail ref interface
 */
export interface ModelListDetailRef {
  /** Open detail drawer with provider model data */
  handleOpen: (vo: ProviderModelItem) => void;
  handleRefresh: () => void;
}

/**
 * Model API key configuration
 */
export interface ModelApiKey {
  /** Model name */
  model_name: string;
  /** API key description */
  description: string | null;
  /** Model provider */
  provider: string;
  /** API key value */
  api_key: string;
  /** API base URL */
  api_base: string;
  /** Additional configuration */
  config: any;
  /** Whether API key is active */
  is_active: boolean;
  /** Priority level */
  priority: string;
  /** API key ID */
  id: string;
  /** Usage count */
  usage_count: string;
  /** Last used timestamp */
  last_used_at: number;
  /** Creation timestamp */
  created_at: number;
  /** Update timestamp */
  updated_at: number;
  /** Associated model config IDs */
  model_config_ids: string[];
  input_modalities: Modality[];
  output_modalities: Modality[];
  features: ModelFeature[];
}

/**
 * Model list item data structure
 */
export interface ModelListItem {
  model_id?: string;
  /** Runtime model name */
  name: string;
  /** Display alias; falls back to name when empty */
  display_name?: string;
  /** Model type */
  type: string;
  /** Model logo URL */
  logo: string;
  /** Model description */
  description: string;
  /** Model provider */
  provider: string;
  /** Model configuration */
  config: any;
  /** Whether model is active */
  is_active: boolean;
  /** Whether model is public */
  is_public: boolean;
  /** Model ID */
  id: string;
  /** Creation timestamp */
  created_at: number;
  /** Update timestamp */
  updated_at: number;
  input_modalities?: Modality[];
  output_modalities?: Modality[];
  features?: ModelFeature[];
  is_deprecated: boolean;
  is_available: boolean;
  members: {
    provider: string;
    model_name: string;
  }[]
}

/**
 * Provider model item grouping
 */
export interface ProviderModelItem {
  /** Provider name */
  provider: string;
  /** Provider logo URL */
  logo?: string;
  /** Provider tags */
  tags: string[];
  /** Models from this provider */
  models: ModelListItem[];
}

/**
 * Key configuration modal form data
 */
export interface KeyConfigModalForm {
  /** Model provider */
  provider: Provider;
  /** API key value */
  api_key: string;
  /** API base URL */
  api_base: string;
}

/**
 * Multi-key configuration form data
 */
export interface MultiKeyForm {
  /** Model config ID */
  model_config_id?: string;
  /** Model name */
  model_name: string;
  /** Model provider */
  provider: string;
  /** API key value */
  api_key: string;
  /** API base URL */
  api_base: string;
}

/**
 * Multi-key configuration modal ref interface
 */
export interface MultiKeyConfigModalRef {
  /** Open modal with model data */
  handleOpen: (vo: ModelListItem | ProviderModelItem, provider?: Provider) => void;
  handleClose: () => void;
}

/**
 * Multi-key configuration modal props
 */
export interface MultiKeyConfigModalProps {
  /** Callback to refresh model list */
  refresh?: () => void;
  source?: 'provider';
}

/**
 * Model plaza grouping by provider
 */
export interface ModelPlaza {
  /** Provider name */
  provider: string;
  /** Models from this provider */
  models: ModelPlazaItem[];
}

/**
 * Model plaza item data structure
 */
export interface ModelPlazaItem {
  /** Model ID */
  id: string;
  /** Runtime model name */
  name: string;
  /** Display alias; falls back to name when empty */
  display_name?: string;
  /** Model type */
  type: string;
  /** Model provider */
  provider: string;
  /** Model logo URL */
  logo: string;
  /** Model description */
  description: string;
  /** Whether model is deprecated */
  is_deprecated: boolean;
  /** Whether model is official */
  is_official: boolean;
  /** Model tags */
  tags: string[];
  /** Number of times added */
  add_count: number;
  /** Whether user has added this model */
  is_added: boolean;
  input_modalities?: Modality[];
  output_modalities?: Modality[];
  features?: ModelFeature[];
}

/**
 * Custom model form data
 */
export interface CustomModelForm {
  /** Model name */
  name: string;
  /** Model type */
  type?: string;
  /** Model provider */
  provider?: string;
  /** Model logo */
  logo?: any;
  /** Model description */
  description: string;
  is_vision?: boolean;
  is_video?: boolean;
  is_audio?: boolean;
  is_thinking?: boolean;
  thinking_only?: boolean;
  json_output?: boolean;
  function_call?: boolean;
  input_modalities?: Modality[];
  output_modalities?: Modality[];
  features?: ModelFeature[];
  credential: {
    api_key: string;
    api_base?: string;
    remark?: string;
    priority?: number;
  }
}

/**
 * Custom model modal ref interface
 */
export interface CustomModelModalRef {
  /** Open modal with optional model plaza item */
  handleOpen: (vo?: ModelListItem) => void;
  handleClose: () => void;
}

/**
 * Custom model modal props
 */
export interface CustomModelModalProps {
  /** Callback to refresh model list */
  refresh?: (flag?: boolean) => void;
}

/**
 * Base ref interface for list components
 */
export interface BaseRef {
  /** Refresh list data */
  getList: () => void;
  modelListDetailRefresh?: () => void;
}

export type Modality = 'text' | 'image' | 'audio' | 'video';
export type ModelFeature = 'thinking' | 'thinking_only' | 'json_output' | 'function_call';
export interface Model {
  /** Runtime model name */
  name: string;
  /** Display alias; falls back to name when empty */
  display_name?: string;
  type: string;
  logo: string;
  description: string | null;
  provider: string;
  config: Record<string, unknown>;
  is_available?: boolean;
  is_active?: boolean;
  is_public: boolean;
  load_balance_strategy: string;
  input_modalities: Modality[];
  output_modalities: Modality[];
  features: ModelFeature[];
  model_id: string | null;
  id: string;
  created_at: number;
  updated_at: number;
  is_deprecated: boolean;
}

export interface Provider {
  provider: string;
  default_api_base: string;
}

export enum ModelType {
  Asr = "asr",
  Embedding = "embedding",
  Image = "image",
  Llm = "llm",
  Rerank = "rerank",
  Video = "video",
}