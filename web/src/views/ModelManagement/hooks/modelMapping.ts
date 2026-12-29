/**
 * Pure mapping helpers between Apifox response shapes and Model Plaza UI models.
 */

import type {
  CompositeGroupView,
  ConnectionView,
  CustomModelListData,
  CustomModelView,
  ModelConfigItem,
  ModelProviderGroup,
  PlazaModelItem,
} from '../types';
import { CAPABILITY_ORDER } from '../plazaConstants';
import { normalizePlazaPrice } from '../plazaPricing';
import {
  buildCapability,
  normalizePlazaType,
  parsePriceNumber,
  toBooleanFlag,
} from '../plazaUtils';
import type {
  CustomModel,
  ModelConnection,
  ModelGroup,
  ModelGroupMember,
  PlazaModel,
} from '../plazaTypes';

export interface ConfigLookup {
  byId: Map<string, ModelConfigItem>;
  byModelId: Map<string, ModelConfigItem>;
}

export const normalizeModelConfigs = (
  groups: ModelProviderGroup[] | null | undefined,
): ModelConfigItem[] => {
  const map = new Map<string, ModelConfigItem>();
  (groups ?? []).forEach((group) => {
    (group.models ?? []).forEach((model) => {
      if (!map.has(model.id)) map.set(model.id, model);
    });
  });
  return [...map.values()];
};

export const isCompositeConfig = (config: ModelConfigItem): boolean => (
  config.provider === 'composite' || Boolean(config.config?.members?.length)
);

export const normalizeNonCompositeConfigs = (
  groups: ModelProviderGroup[] | null | undefined,
): ModelConfigItem[] => normalizeModelConfigs(groups).filter(config => !isCompositeConfig(config));

export const createConfigLookup = (configs: ModelConfigItem[]): ConfigLookup => {
  const byId = new Map<string, ModelConfigItem>();
  const byModelId = new Map<string, ModelConfigItem>();
  configs.forEach((config) => {
    byId.set(config.id, config);
    if (config.model_id && !byModelId.has(config.model_id)) {
      byModelId.set(config.model_id, config);
    }
  });
  return { byId, byModelId };
};

export const mapPlazaItem = (
  item: PlazaModelItem,
  lookup?: ConfigLookup,
): PlazaModel => {
  const config = (item.model_config_id && lookup?.byId.get(item.model_config_id))
    || lookup?.byModelId.get(item.model_base_id);
  const inputModalities = item.input_modalities ?? config?.input_modalities ?? [];
  const outputModalities = item.output_modalities ?? config?.output_modalities ?? [];
  const features = item.features ?? config?.features ?? [];
  const derivedCapability = buildCapability(inputModalities, features);
  const capabilitySet = new Set([
    ...derivedCapability,
    ...(item.capability ?? []),
    ...(config ? buildCapability(config.input_modalities ?? [], config.features ?? []) : []),
  ]);
  const capability = CAPABILITY_ORDER.filter(cap => capabilitySet.has(cap));
  const provider = config?.provider || item.vendor || '';
  const rawType = item.type || config?.type || '';
  const type = normalizePlazaType(rawType, item.is_omni);
  const price = normalizePlazaPrice(item);

  return {
    id: item.model_base_id,
    name: item.display_name || item.name,
    upstream_name: item.name,
    type,
    provider,
    vendor: provider,
    logo: (item.logo ?? config?.logo ?? provider) || undefined,
    description: item.description ?? config?.description ?? '',
    tags: item.tags ?? [],
    capability,
    is_official: toBooleanFlag(item.is_official),
    is_deprecated: toBooleanFlag(item.is_deprecated),
    is_added: toBooleanFlag(item.is_added),
    model_config_id: item.model_config_id || config?.id || null,
    add_count: item.add_count ?? 0,
    context_window: item.context_length ?? null,
    max_output_tokens: item.max_output_tokens ?? null,
    input_modalities: inputModalities,
    output_modalities: outputModalities,
    price,
    sale_input: price?.values?.input ?? parsePriceNumber(item.sale_prices?.input),
    sale_output: price?.values?.output ?? parsePriceNumber(item.sale_prices?.output),
    released_at: item.published_at ?? item.released_at ?? undefined,
  };
};

export const mapPlazaItems = (
  items: PlazaModelItem[],
  configs: ModelConfigItem[],
): PlazaModel[] => {
  const lookup = createConfigLookup(configs);
  return items.map(item => mapPlazaItem(item, lookup));
};

const mapCustomModelView = (
  connection: ConnectionView,
  model: CustomModelView,
): CustomModel => {
  const inputModalities = model.input_modalities ?? [];
  const outputModalities = model.output_modalities ?? [];
  const features = model.features ?? [];
  const capability = model.capability?.length
    ? model.capability
    : buildCapability(inputModalities, features);

  return {
    id: model.model_config_id,
    catalog_model_id: model.model_id ?? null,
    name: model.display_name || model.upstream_model_id,
    model_id: model.upstream_model_id,
    type: normalizePlazaType(model.type),
    provider: connection.provider,
    connection_id: connection.connection_id,
    connection_name: connection.connection_name,
    api_base: connection.api_base ?? undefined,
    logo: model.logo ?? '',
    description: model.description ?? '',
    capability,
    features,
    input_modalities: inputModalities,
    output_modalities: outputModalities,
    is_active: model.is_active,
  };
};

export const mapCustomModelList = (
  data: CustomModelListData | null | undefined,
): { connections: ModelConnection[]; models: CustomModel[] } => {
  const connections: ModelConnection[] = [];
  const models: CustomModel[] = [];
  (data?.connections ?? []).forEach((connection) => {
    connections.push({
      id: connection.connection_id,
      name: connection.connection_name,
      provider: connection.provider,
      protocol: connection.protocol,
      api_base: connection.api_base ?? null,
      api_key_masked: connection.credential_masked,
      key_count: connection.credential_masked ? 1 : 0,
      version: connection.version,
      is_active: connection.is_active,
    });
    (connection.models ?? []).forEach((model) => {
      models.push(mapCustomModelView(connection, model));
    });
  });
  return { connections, models };
};

export const mapModelConfigToCandidate = (config: ModelConfigItem): ModelGroupMember => {
  const source = config.source
    ?? ((config.custom_channel_id || config.connection_id || !config.model_id) ? 'custom' : 'official');
  const isCustom = source === 'custom';
  return {
    id: config.id,
    config_id: isCustom ? config.id : undefined,
    provider: config.provider,
    model_id: config.name,
    name: config.display_name || config.name,
    type: config.type || '',
    source,
    logo: config.logo ?? undefined,
    connection_name: config.connection_name ?? undefined,
  };
};

export const mapGroupCandidates = (configs: ModelConfigItem[]): ModelGroupMember[] => (
  configs.filter(config => Boolean(config.type)).map(mapModelConfigToCandidate)
);

export const mapCompositeGroups = (
  groups: CompositeGroupView[] | null | undefined,
): ModelGroup[] => (groups ?? []).map(group => ({
  id: group.id,
  name: group.name,
  type: group.type || '',
  routing_strategy: group.routing_strategy || 'sequential',
  members: (group.members ?? []).map((member) => {
    const source = member.source === 'custom' || member.source === 'official'
      ? member.source
      : (member.connection_name || member.model_config_id ? 'custom' : 'official');
    return {
      id: member.model_config_id || `${group.id}:${member.provider}:${member.model_name}`,
      config_id: member.model_config_id || undefined,
      provider: member.provider,
      name: member.display_name || member.model_name,
      model_id: member.model_name,
      type: group.type || '',
      source,
      logo: member.logo ?? undefined,
      connection_name: member.connection_name ?? undefined,
    };
  }),
}));
