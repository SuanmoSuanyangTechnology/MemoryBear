import type { SpaceConfigData, SpaceModelSlot } from '@/views/SpaceConfig/types';

type SpaceModelFieldConfig = {
  key: SpaceModelSlot;
  labelKey: string;
  nameKey: 'llm_name' | 'embedding_name' | 'rerank_name' | 'vision_name' | 'audio_name' | 'video_name';
  deprecatedKey:
    | 'llm_deprecated'
    | 'embedding_deprecated'
    | 'rerank_deprecated'
    | 'vision_deprecated'
    | 'audio_deprecated'
    | 'video_deprecated';
};

/** Fixed slot order: base models first, then optional multimodal models */
export const SPACE_MODEL_FIELDS: SpaceModelFieldConfig[] = [
  { key: 'llm', labelKey: 'space.llmModel', nameKey: 'llm_name', deprecatedKey: 'llm_deprecated' },
  { key: 'embedding', labelKey: 'space.embeddingModel', nameKey: 'embedding_name', deprecatedKey: 'embedding_deprecated' },
  { key: 'rerank', labelKey: 'space.rerankModel', nameKey: 'rerank_name', deprecatedKey: 'rerank_deprecated' },
  { key: 'vision', labelKey: 'space.visionModel', nameKey: 'vision_name', deprecatedKey: 'vision_deprecated' },
  { key: 'audio', labelKey: 'space.audioModel', nameKey: 'audio_name', deprecatedKey: 'audio_deprecated' },
  { key: 'video', labelKey: 'space.videoModel', nameKey: 'video_name', deprecatedKey: 'video_deprecated' },
];

export interface DeprecatedSpaceModel {
  slot: SpaceModelSlot;
  labelKey: string;
  modelId: string;
  modelName: string;
}

const getSpaceModelField = (slot: SpaceModelSlot) => SPACE_MODEL_FIELDS.find(field => field.key === slot);

/** Whether the saved workspace config binds a deprecated model for the slot */
export const isSpaceModelDeprecated = (
  config: SpaceConfigData | null | undefined,
  slot: SpaceModelSlot,
): boolean => {
  if (!config) return false;
  const field = getSpaceModelField(slot);
  if (!field) return false;
  return Boolean(config[field.deprecatedKey] && config[slot]);
};

/** Model display name returned by the workspace models endpoint */
export const getSpaceModelName = (
  config: SpaceConfigData | null | undefined,
  slot: SpaceModelSlot,
): string | null => {
  if (!config) return null;
  const field = getSpaceModelField(slot);
  return field ? config[field.nameKey] || null : null;
};

/** Deprecated models of the saved workspace config in fixed slot order */
export const getDeprecatedSpaceModels = (
  config: SpaceConfigData | null | undefined,
): DeprecatedSpaceModel[] => {
  if (!config) return [];
  return SPACE_MODEL_FIELDS.reduce<DeprecatedSpaceModel[]>((result, field) => {
    const modelId = config[field.key];
    if (config[field.deprecatedKey] && modelId) {
      result.push({
        slot: field.key,
        labelKey: field.labelKey,
        modelId,
        modelName: config[field.nameKey] || modelId,
      });
    }
    return result;
  }, []);
};
