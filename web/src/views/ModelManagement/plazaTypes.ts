/**
 * Type definitions for the replicated Model Plaza page.
 * Covers platform models, custom model connections and model groups.
 */

export type PendingAction = 'add' | 'remove';

export type PlazaPriceMethod = 'token' | 'multimodal' | 'tier' | 'fixed';

export type PlazaPriceUnit =
  | 'per_1m_tokens'
  | 'per_1k_tokens'
  | 'per_token'
  | 'per_call'
  | 'per_image'
  | 'per_second'
  | 'per_minute'
  | 'per_character';

export interface PlazaPriceTierValue {
  max_tokens: number | null;
  values: Record<string, number>;
}

export interface PlazaPriceVariantValue {
  spec?: string;
  unit: PlazaPriceUnit;
  price: number;
}

export interface PlazaPriceValue {
  method: PlazaPriceMethod;
  unit: PlazaPriceUnit;
  values?: Record<string, number>;
  tiers?: PlazaPriceTierValue[];
  base_price?: number;
  variants?: PlazaPriceVariantValue[];
}

export interface PendingState {
  id: string;
  action: PendingAction;
}

/** Platform model displayed in the plaza grid/list. */
export interface PlazaModel {
  id: string;
  name: string;
  /** Runtime upstream model name returned by the catalog (`name`). */
  upstream_name?: string;
  type: string;
  provider: string;
  vendor?: string;
  logo?: string;
  description: string;
  tags?: string[];
  capability?: string[];
  is_official: boolean;
  is_deprecated?: boolean;
  is_added: boolean;
  model_config_id?: string | null;
  add_count: number;
  context_window?: number | null;
  max_output_tokens?: number | null;
  input_modalities?: string[];
  output_modalities?: string[];
  sale_input?: number | null;
  sale_output?: number | null;
  price?: PlazaPriceValue | null;
  released_at?: number;
}

/** Custom model that belongs to a connection. */
export interface CustomModel {
  id: string;
  /** Plaza catalog base model ID for migrated models; null/undefined for self-declared ones. */
  catalog_model_id?: string | null;
  name: string;
  model_id: string;
  type: string;
  provider: string;
  connection_id: string;
  connection_name?: string;
  access_mode?: string;
  api_base?: string;
  logo?: string;
  description?: string;
  capability?: string[];
  features?: string[];
  input_modalities?: string[];
  output_modalities?: string[];
  is_active?: boolean;
  upstream_name?: string | null;
  created_at?: number;
  updated_at?: number;
}

/** Connection grouping custom models that share a base URL and API key. */
export interface ModelConnection {
  id: string;
  name: string;
  provider: string;
  api_base?: string | null;
  access_mode?: string;
  protocol?: string;
  api_key_masked?: string | null;
  key_count?: number;
  version: string;
  is_active?: boolean;
  created_at?: number;
  updated_at?: number;
}

export interface DiscoveredModel {
  model_id: string;
  name: string;
  type?: string;
}

/** Editable profile of a custom/discovered model. */
export interface ModelProfile {
  name: string;
  type: string;
  input_modalities: string[];
  output_modalities: string[];
  capability: string[];
}

/** Values produced by the Edit model modal. */
export interface ModelProfilePayload extends ModelProfile {
  model_id: string;
  description: string;
  logo: string;
}

export interface ModelGroupMember {
  id: string;
  /** Model configuration ID (`model_config_id`) used by API writes. */
  config_id?: string;
  provider: string;
  name: string;
  /** Runtime upstream model name (`model_name` in the composite API). */
  model_id: string;
  type: string;
  source: 'official' | 'custom';
  logo?: string;
  connection_name?: string;
}

export interface ModelGroup {
  id: string;
  name: string;
  type: string;
  routing_strategy: string;
  members: ModelGroupMember[];
  created_at?: number;
  updated_at?: number;
}

export interface ModelConnectionInput {
  id?: string;
  name: string;
  provider: string;
  api_base: string;
  api_key?: string;
  models: CustomModel[];
}

export interface ModelGroupSaveInput {
  id?: string;
  name: string;
  type: string;
  routing_strategy: string;
  members: ModelGroupMember[];
}

export interface ProviderProtocol {
  value: string;
  key: string;
  placeholder: string;
}

export interface ModelDetailDrawerRef {
  handleOpen: (modelId: string) => void;
}

export interface CustomModelsDrawerRef {
  handleOpen: (openNewConnection?: boolean) => void;
}

export interface ModelGroupsDrawerRef {
  handleOpen: () => void;
}

export interface ConnectionModalRef {
  handleOpen: (connection?: ModelConnection | null) => void;
  handleClose: () => void;
}

export interface EditModelModalRef {
  handleOpen: (model?: CustomModel | null) => void;
  handleClose: () => void;
}

export interface GroupModalRef {
  handleOpen: (group?: ModelGroup | null) => void;
  handleClose: () => void;
}
