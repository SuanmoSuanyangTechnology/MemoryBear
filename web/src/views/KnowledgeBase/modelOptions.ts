import type { Model } from '@/views/ModelManagement/types';

export const modelGroups = ['llm', 'embedding', 'rerank', 'vision', 'asr', 'video'] as const;
export type ModelGroup = typeof modelGroups[number];

export type KnowledgeModel = Pick<Model,
  'id' | 'name' | 'provider' | 'type' | 'is_public' | 'is_deprecated' |
  'input_modalities' | 'output_modalities' | 'features'
> & { display_name: string | null; logo: string | null };

export type KnowledgeModelOptions = Record<ModelGroup, KnowledgeModel[]>;

export const availableId = (options: KnowledgeModel[], id?: string | null) =>
  options.find((model) => model.id === id)?.id ?? null;

export const mediaGroup = (filename: string) => {
  if (/\.(mp3|wav)$/i.test(filename)) return 'asr';
  if (/\.(mp4|mov)$/i.test(filename)) return 'video';
  return null;
};
