/**
 * Model Management API layer (Apifox project 7257691, branch 8994131,
 * folder 70272973 `模型` and its v1 subfolder).
 *
 * The shared `request` instance already has `/api` as baseURL, so gateway
 * paths like `/api/models/plaza` are called as `/models/plaza`.
 */

import { request } from '@/utils/request';
import type {
  PlazaListData,
  PlazaAddResult,
  CustomModelListData,
  DiscoverModelsData,
  ConnectionView,
  CreateConnectionPayload,
  UpdateConnectionPayload,
  UpdateCustomModelPayload,
  ModelConfigItem,
  ModelProviderGroup,
  CreateCompositePayload,
  UpdateCompositePayload,
  CompositeGroupView,
} from '@/views/ModelManagement/types';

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

export const getModelConfigGroups = (params?: {
  type?: string | string[];
  provider?: string;
  is_active?: boolean;
  is_public?: boolean;
  search?: string;
  is_available?: boolean;
  is_composite?: boolean;
}) => request.get<ModelProviderGroup[]>('/models/new', params);

export const createCompositeModel = (data: CreateCompositePayload) => (
  request.post<ModelConfigItem>('/models/composite', data)
);

export const updateCompositeModel = (id: string, data: UpdateCompositePayload) => (
  request.put<ModelConfigItem>(`/models/composite/${id}`, data)
);

export const deleteCompositeModel = (id: string) => (
  request.delete<Record<string, never>>(`/models/composite/${id}`)
);

export const getCompositeGroups = (params?: { search?: string }) => (
  request.get<CompositeGroupView[]>('/models/composite', params)
);
