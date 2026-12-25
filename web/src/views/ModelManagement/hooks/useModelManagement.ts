/**
 * State and API actions for the Model Management page.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { App } from 'antd';
import { useTranslation } from 'react-i18next';

import {
  addModelFromPlaza,
  createCompositeModel,
  createCustomConnection,
  deleteCompositeModel,
  deleteCustomConnection,
  deleteCustomModelConfig,
  getCompositeGroups,
  getCustomModelConnections,
  getModelConfigGroups,
  removeModelConfig,
  updateCompositeModel,
  updateCustomConnection,
  updateCustomModelConfig,
} from '@/api/modelManagement';
import type {
  CustomModelListData,
  ModelConfigItem,
  ModelProviderGroup,
} from '@/api/modelManagement';
import {
  mapCompositeGroups,
  mapCustomModelList,
  mapGroupCandidates,
  normalizeNonCompositeConfigs,
} from './modelMapping';
import {
  toFeaturesForApi,
  toInputModalitiesForApi,
  toOutputModalitiesForApi,
} from '../plazaUtils';
import type {
  CustomModel,
  ModelConnection,
  ModelConnectionInput,
  ModelGroup,
  ModelGroupSaveInput,
  ModelProfilePayload,
  PendingState,
  PlazaModel,
} from '../plazaTypes';

interface ModelManagementReadPermission {
  /** `tenant.models:custom_model` grants reading custom connections and non-composite configs. */
  canReadCustom?: boolean;
  /** `tenant.models:manage_group` grants reading composite groups and candidates. */
  canReadGroups?: boolean;
}

const toConnectionModelPayload = (
  model: CustomModel,
  originalByLower?: Map<string, CustomModel>,
) => {
  const lower = model.model_id.trim().toLowerCase();
  const original = originalByLower?.get(lower);
  if (original) {
    return { upstream_model_id: original.model_id };
  }
  return {
    upstream_model_id: model.model_id,
    display_name: model.name || model.model_id,
    type: model.type ?? '',
    input_modalities: toInputModalitiesForApi(model.input_modalities),
    output_modalities: toOutputModalitiesForApi(model.type, model.output_modalities),
    features: toFeaturesForApi(model.capability),
    is_active: model.is_active ?? true,
  };
};

const useModelManagement = ({
  canReadCustom = true,
  canReadGroups = true,
}: ModelManagementReadPermission = {}) => {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const mountedRef = useRef(true);

  const [connections, setConnections] = useState<ModelConnection[]>([]);
  const [customModels, setCustomModels] = useState<CustomModel[]>([]);
  const [groups, setGroups] = useState<ModelGroup[]>([]);
  const [modelConfigs, setModelConfigs] = useState<ModelConfigItem[]>([]);
  const [pending, setPending] = useState<PendingState | null>(null);
  const [customLoading, setCustomLoading] = useState(canReadCustom);
  const [groupsLoading, setGroupsLoading] = useState(canReadGroups);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const applyCustomData = useCallback((data: CustomModelListData | null | undefined) => {
    const mapped = mapCustomModelList(data);
    setConnections(mapped.connections);
    setCustomModels(mapped.models);
  }, []);

  const refreshModelConfigs = useCallback((): Promise<ModelConfigItem[]> => {
    if (!canReadCustom && !canReadGroups) return Promise.resolve([]);
    return getModelConfigGroups({ is_composite: false, is_available: true })
      .then((groupsData) => {
        const configs = normalizeNonCompositeConfigs(groupsData);
        if (mountedRef.current) setModelConfigs(configs);
        return configs;
      })
      .catch(() => []);
  }, [canReadCustom, canReadGroups]);

  const refreshCustom = useCallback((): Promise<void> => {
    if (!canReadCustom) return Promise.resolve();
    setCustomLoading(true);
    return getCustomModelConnections()
      .then((data) => {
        if (!mountedRef.current) return;
        applyCustomData(data);
      })
      .catch(() => undefined)
      .finally(() => {
        if (mountedRef.current) setCustomLoading(false);
      });
  }, [applyCustomData, canReadCustom]);

  const refreshGroupData = useCallback((): Promise<void> => {
    if (!canReadGroups) return Promise.resolve();
    setGroupsLoading(true);
    return Promise.all([
      getModelConfigGroups({ is_composite: false, is_available: true }).catch(() => [] as ModelProviderGroup[]),
      getCompositeGroups().catch(() => []),
    ])
      .then(([nonComposite, composite]) => {
        if (!mountedRef.current) return;
        setModelConfigs(normalizeNonCompositeConfigs(nonComposite));
        setGroups(mapCompositeGroups(composite));
      })
      .catch(() => undefined)
      .finally(() => {
        if (mountedRef.current) setGroupsLoading(false);
      });
  }, [canReadGroups]);

  const refreshCompositeGroups = useCallback((): Promise<void> => {
    if (!canReadGroups) return Promise.resolve();
    return getCompositeGroups()
      .then((composite) => {
        if (mountedRef.current) setGroups(mapCompositeGroups(composite));
      })
      .catch(() => undefined);
  }, [canReadGroups]);

  useEffect(() => {
    let cancelled = false;
    const needConfigs = canReadCustom || canReadGroups;
    if (canReadCustom) setCustomLoading(true);
    if (canReadGroups) setGroupsLoading(true);

    Promise.all([
      needConfigs
        ? getModelConfigGroups({ is_composite: false, is_available: true }).catch(() => [] as ModelProviderGroup[])
        : Promise.resolve([] as ModelProviderGroup[]),
      canReadGroups ? getCompositeGroups().catch(() => []) : Promise.resolve([]),
      canReadCustom ? getCustomModelConnections().catch(() => null) : Promise.resolve(null),
    ])
      .then(([nonComposite, composite, customData]) => {
        if (cancelled) return;
        setModelConfigs(normalizeNonCompositeConfigs(nonComposite));
        setGroups(mapCompositeGroups(composite));
        if (customData) applyCustomData(customData);
      })
      .catch(() => undefined)
      .finally(() => {
        if (cancelled) return;
        setCustomLoading(false);
        setGroupsLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [applyCustomData, canReadCustom, canReadGroups]);

  const addModel = useCallback((model: PlazaModel): Promise<boolean> => {
    if (model.is_added || pending) return Promise.resolve(false);
    setPending({ id: model.id, action: 'add' });
    return addModelFromPlaza(model.id)
      .then(() => {
        if (!mountedRef.current) return false;
        message.success(`${model.name} ${t('modelNew.addSuccess')}`);
        refreshModelConfigs();
        return true;
      })
      .catch(() => false)
      .finally(() => {
        if (mountedRef.current) setPending(null);
      });
  }, [message, pending, refreshModelConfigs, t]);

  const removeModel = useCallback((model: PlazaModel): Promise<boolean> => {
    if (!model.is_added || model.is_official || pending) return Promise.resolve(false);
    if (!model.model_config_id) {
      message.error(t('modelNew.removeFailed'));
      return Promise.resolve(false);
    }
    setPending({ id: model.id, action: 'remove' });
    return removeModelConfig(model.model_config_id)
      .then(() => {
        if (!mountedRef.current) return false;
        message.success(t('modelNew.removeSuccess'));
        refreshModelConfigs();
        return true;
      })
      .catch(() => false)
      .finally(() => {
        if (mountedRef.current) setPending(null);
      });
  }, [message, pending, refreshModelConfigs, t]);

  const saveConnection = useCallback((input: ModelConnectionInput): Promise<void> => {
    if (input.id) {
      const connection = connections.find(item => item.id === input.id);
      if (!connection) return Promise.resolve();
      const originals = customModels.filter(item => item.connection_id === connection.id);
      const originalByLower = new Map(
        originals.map(item => [item.model_id.trim().toLowerCase(), item]),
      );
      return updateCustomConnection(connection.id, {
        version: connection.version,
        connection_name: input.name,
        ...(input.api_base.trim() ? { api_base: input.api_base } : {}),
        ...(input.api_key ? { api_key: input.api_key } : {}),
        models: input.models.map(model => toConnectionModelPayload(model, originalByLower)),
      })
        .then(() => refreshCustom())
        .then(() => {
          refreshModelConfigs();
        });
    }

    return createCustomConnection({
      protocol: input.provider || 'openai',
      api_base: input.api_base,
      api_key: input.api_key || '',
      connection_name: input.name,
      models: input.models.map(model => toConnectionModelPayload(model)),
    })
      .then(() => refreshCustom())
      .then(() => {
        refreshModelConfigs();
      });
  }, [connections, customModels, refreshCustom, refreshModelConfigs]);

  const deleteConnection = useCallback((connectionId: string): Promise<void> => {
    const connection = connections.find(item => item.id === connectionId);
    if (!connection) return Promise.resolve();
    return deleteCustomConnection(connectionId, connection.version)
      .then(() => refreshCustom())
      .then(() => {
        refreshModelConfigs();
        message.success(t('common.deleteSuccess'));
      })
      .catch(() => undefined);
  }, [connections, message, refreshCustom, refreshModelConfigs, t]);

  const deleteCustomModel = useCallback((modelId: string): Promise<void> => {
    const model = customModels.find(item => item.id === modelId);
    const connection = model
      ? connections.find(item => item.id === model.connection_id)
      : undefined;
    if (!model || !connection) return Promise.resolve();
    return deleteCustomModelConfig(model.id, connection.version)
      .then(() => refreshCustom())
      .then(() => {
        refreshModelConfigs();
        message.success(t('common.deleteSuccess'));
      })
      .catch(() => undefined);
  }, [connections, customModels, message, refreshCustom, refreshModelConfigs, t]);

  const updateCustomModel = useCallback((
    modelId: string,
    payload: ModelProfilePayload,
  ): Promise<void> => {
    const model = customModels.find(item => item.id === modelId);
    const connection = model
      ? connections.find(item => item.id === model.connection_id)
      : undefined;
    if (!model || !connection) return Promise.resolve();
    const catalogLocked = Boolean(model.catalog_model_id);
    return updateCustomModelConfig(model.id, {
      version: connection.version,
      display_name: payload.name.trim(),
      is_active: model.is_active ?? true,
      ...(catalogLocked ? {} : {
        type: payload.type ?? '',
        input_modalities: toInputModalitiesForApi(payload.input_modalities),
        output_modalities: toOutputModalitiesForApi(payload.type, payload.output_modalities),
        features: toFeaturesForApi(payload.capability),
      }),
    })
      .then(() => refreshCustom())
      .then(() => {
        refreshModelConfigs();
        message.success(t('modelNew.modelUpdated'));
      });
  }, [connections, customModels, message, refreshCustom, refreshModelConfigs, t]);

  const saveGroup = useCallback((input: ModelGroupSaveInput): Promise<void> => {
    const members = input.members.map(member => ({
      provider: member.provider,
      model_name: member.model_id,
      ...(member.config_id ? { model_config_id: member.config_id } : {}),
    }));
    const base = {
      name: input.name,
      members,
      routing_strategy: input.routing_strategy || 'sequential',
      is_active: true,
      is_public: false,
    };
    if (input.id) {
      return updateCompositeModel(input.id, base).then(() => refreshCompositeGroups());
    }
    return createCompositeModel({ ...base, type: input.type }).then(() => refreshCompositeGroups());
  }, [refreshCompositeGroups]);

  const deleteGroup = useCallback((groupId: string): Promise<void> => (
    deleteCompositeModel(groupId)
      .then(() => refreshCompositeGroups())
      .then(() => {
        message.success(t('common.deleteSuccess'));
      })
      .catch(() => undefined)
  ), [message, refreshCompositeGroups, t]);

  const groupCandidates = useMemo(() => mapGroupCandidates(modelConfigs), [modelConfigs]);

  return {
    modelConfigs,
    connections,
    customModels,
    groups,
    groupCandidates,
    pending,
    customLoading,
    groupsLoading,
    addModel,
    removeModel,
    saveConnection,
    deleteConnection,
    deleteCustomModel,
    updateCustomModel,
    saveGroup,
    deleteGroup,
    refreshCustom,
    refreshGroupData,
  };
};

export default useModelManagement;
