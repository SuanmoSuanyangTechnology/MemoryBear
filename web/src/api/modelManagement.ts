/**
 * Model Management API layer (Apifox project 7257691, branch 8994131,
 * folder 70272973 `模型` and its v1 subfolder).
 *
 * The shared `request` instance already has `/api` as baseURL, so gateway
 * paths like `/api/models/plaza` are called as `/models/plaza`.
 */

import { request } from '@/utils/request';

export interface PlazaPrices {
  currency?: string | null;
  billing_type?: string | null;
  unit?: string | null;
  input?: string | number | null;
  output?: string | number | null;
}

export interface PlazaModelItem {
  model_base_id: string;
  name: string;
  display_name?: string | null;
  type: string;
  vendor?: string | null;
  is_official?: boolean | string | null;
  listing_status?: string | null;
  context_length?: number | null;
  max_input_tokens?: number | null;
  max_output_tokens?: number | null;
  billing_type?: string | null;
  cost_prices?: PlazaPrices | null;
  sale_prices?: PlazaPrices | null;
  is_added?: boolean | string | null;
  model_config_id?: string | null;
  // Optional extras returned by older/alternative catalog payloads.
  logo?: string | null;
  description?: string | null;
  tags?: string[] | null;
  capability?: string[] | null;
  capability_tags?: string[] | null;
  features?: string[] | null;
  input_modalities?: string[] | null;
  output_modalities?: string[] | null;
  is_omni?: boolean | null;
  published_at?: number | null;
  created_at?: number | null;
  updated_at?: number | null;
  lifecycle?: {
    phase?: string | null;
    is_callable?: boolean | null;
    listed_at?: number | null;
    sunset_at?: number | null;
    retired_at?: number | null;
    replacement_model_ids?: string[] | null;
    sunset_reason?: string | null;
  } | null;
  unit_bases?: Record<string, unknown> | null;
  released_at?: number | null;
  is_deprecated?: boolean | null;
  add_count?: number | null;
}

export interface PlazaListData {
  items: PlazaModelItem[];
  page?: {
    page: number;
    pagesize: number;
    total: number;
    hasnext: boolean | string;
  };
  type_counts?: Record<string, number>;
  total_count?: number;
  added_count?: number;
}

export interface PlazaAddResult {
  model_config_id: string;
  model_base_id: string;
  is_added: boolean | string;
  is_active: boolean | string;
}

export const getModelPlazaList = (params: {
  page?: number;
  pagesize?: number;
  keyword?: string;
  type?: string;
  only_added?: boolean;
  is_official?: boolean;
}) => request.get<PlazaListData>('/models/plaza', params);

export const addModelFromPlaza = (model_base_id: string) => (
  request.post<PlazaAddResult>(`/models/plaza/${model_base_id}/add`)
);

export const removeModelConfig = (model_config_id: string) => (
  request.delete<Record<string, never>>(`/models/${model_config_id}`)
);

export interface CustomModelView {
  model_config_id: string;
  /** Plaza catalog base model ID; null for self-declared custom models. */
  model_id?: string | null;
  upstream_model_id: string;
  display_name: string;
  logo?: string | null;
  description?: string | null;
  type: string;
  input_modalities?: string[];
  output_modalities?: string[];
  features?: string[];
  capability?: string[];
  is_active?: boolean;
}

export interface ConnectionView {
  connection_id: string;
  connection_name: string;
  api_base: string | null;
  provider: string;
  protocol: string;
  credential_masked: string;
  version: string;
  is_active?: boolean;
  models: CustomModelView[];
}

export interface CustomModelListData {
  maintenance_mode?: 'legacy' | 'connection';
  connection_count: number;
  model_count: number;
  connections: ConnectionView[];
}

export interface DiscoveredModelItem {
  upstream_model_id: string;
  upstream_name?: string | null;
}

export interface DiscoverModelsData {
  models: DiscoveredModelItem[];
  reason?: string | null;
}

export interface ConnectionModelPayload {
  upstream_model_id: string;
  upstream_name?: string | null;
  display_name?: string | null;
  type?: string;
  input_modalities?: string[];
  output_modalities?: string[];
  features?: string[];
  is_active?: boolean;
}

export interface CreateConnectionPayload {
  protocol: string;
  api_base: string;
  api_key: string;
  connection_name: string;
  models?: ConnectionModelPayload[];
  is_active?: boolean;
}

export interface UpdateConnectionPayload {
  version: string;
  connection_name?: string;
  api_base?: string;
  api_key?: string;
  models?: ConnectionModelPayload[];
  is_active?: boolean;
}

export interface UpdateCustomModelPayload {
  version: string;
  display_name: string;
  type?: string;
  input_modalities?: string[];
  output_modalities?: string[];
  features?: string[];
  is_active?: boolean;
}

export const getCustomModelConnections = () => (
  request.get<CustomModelListData>('/models/custom')
);

export const discoverCustomModels = (data: {
  protocol: string;
  api_base: string;
  api_key?: string;
  connection_id?: string | null;
}) => request.post<DiscoverModelsData>('/models/custom/discover', data);

export const createCustomConnection = (data: CreateConnectionPayload) => (
  request.post<ConnectionView>('/models/custom/connections', data)
);

export const updateCustomConnection = (id: string, data: UpdateConnectionPayload) => (
  request.patch<ConnectionView>(`/models/custom/connections/${id}`, data)
);

export const deleteCustomConnection = (id: string, version: string) => (
  request.delete<Record<string, never>>(`/models/custom/connections/${id}`, {
    params: { version },
  })
);

export const updateCustomModelConfig = (configId: string, data: UpdateCustomModelPayload) => (
  request.patch<ConnectionView>(`/models/custom/models/${configId}`, data)
);

export const deleteCustomModelConfig = (configId: string, version: string) => (
  request.delete<Record<string, never>>(`/models/custom/models/${configId}`, {
    params: { version },
  })
);

export interface ModelConfigMember {
  provider: string;
  model_name: string;
  model_config_id?: string | null;
  display_name?: string | null;
  logo?: string | null;
  source?: 'custom' | 'official' | null;
  connection_name?: string | null;
  is_available?: boolean | null;
  unavailable_reason?: string | null;
  /** Legacy field from the previous schema. */
  connection_id?: string | null;
}

export interface ModelConfigItem {
  id: string;
  model_id?: string | null;
  name: string;
  display_name?: string | null;
  type: string;
  logo?: string | null;
  provider: string;
  description?: string | null;
  config?: {
    members?: ModelConfigMember[];
    [key: string]: unknown;
  } | null;
  is_active?: boolean;
  is_public?: boolean;
  is_deprecated?: boolean;
  is_available?: boolean | null;
  load_balance_strategy?: string | null;
  input_modalities?: string[];
  output_modalities?: string[];
  features?: string[];
  members?: ModelConfigMember[];
  created_at?: number;
  updated_at?: number;
  connection_id?: string | null;
  connection_name?: string | null;
  custom_channel_id?: string | null;
  source?: 'custom' | 'official' | null;
}

export interface ModelProviderGroup {
  provider: string;
  logo?: string | null;
  tags?: string[];
  models: ModelConfigItem[];
}

export const getModelConfigGroups = (params?: {
  type?: string | string[];
  provider?: string;
  is_active?: boolean;
  is_public?: boolean;
  search?: string;
  is_available?: boolean;
  is_composite?: boolean;
}) => request.get<ModelProviderGroup[]>('/models/new', params);

export interface CompositeMemberPayload {
  provider: string;
  model_name: string;
  model_config_id?: string | null;
}

export interface CreateCompositePayload {
  name: string;
  type?: string | null;
  logo?: string | null;
  description?: string | null;
  config?: Record<string, unknown> | null;
  is_active?: boolean;
  is_public?: boolean;
  members?: CompositeMemberPayload[] | null;
  load_balance_strategy?: 'none' | 'round_robin' | string | null;
  routing_strategy?: 'sequential' | string;
}

export type UpdateCompositePayload = Omit<CreateCompositePayload, 'type'> & {
  type?: null;
};

export const createCompositeModel = (data: CreateCompositePayload) => (
  request.post<ModelConfigItem>('/models/composite', data)
);

export const updateCompositeModel = (id: string, data: UpdateCompositePayload) => (
  request.put<ModelConfigItem>(`/models/composite/${id}`, data)
);

export const deleteCompositeModel = (id: string) => (
  request.delete<Record<string, never>>(`/models/composite/${id}`)
);

export interface CompositeGroupMemberView {
  provider: string;
  model_name: string;
  model_config_id?: string | null;
  display_name?: string | null;
  logo?: string | null;
  source?: 'custom' | 'official' | null;
  connection_name?: string | null;
  is_available?: boolean | null;
  unavailable_reason?: string | null;
}

export interface CompositeGroupView {
  id: string;
  name: string;
  type: string;
  routing_strategy?: string;
  is_active?: boolean;
  is_available?: boolean;
  members: CompositeGroupMemberView[];
}

export const getCompositeGroups = (params?: { search?: string }) => (
  request.get<CompositeGroupView[]>('/models/composite', params)
);
