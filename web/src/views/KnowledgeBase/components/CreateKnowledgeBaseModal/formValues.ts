import { defaultQaConfig, isQaLibrary } from '../../qaTypes';
import type {
  V1ChunkingConfig,
  V1IndexStrategy,
  V1KnowledgeListItem,
  V1ProcessingConfiguration,
  V1Source,
  V1SourcesConfig,
} from '@/views/KnowledgeBase/typesV1';
import type { CreateKbFormValues } from './types';

/** Deep merge with base as fallback and override taking precedence (arrays are replaced wholesale, null/undefined fall back to base, base reference is not mutated). */
export const mergeDeep = <T,>(base: T, override: unknown): T => {
  if (Array.isArray(override)) return [...override] as unknown as T;
  if (override && typeof override === 'object') {
    const baseObj = (base && typeof base === 'object' && !Array.isArray(base) ? base : {}) as Record<string, unknown>;
    const overrideObj = override as Record<string, unknown>;
    const result: Record<string, unknown> = {};
    new Set([...Object.keys(baseObj), ...Object.keys(overrideObj)]).forEach((key) => {
      result[key] = mergeDeep(baseObj[key], overrideObj[key]);
    });
    return result as unknown as T;
  }
  return (override === undefined || override === null ? base : override) as unknown as T;
};

/** Clear parsing layout defaults that the frontend does not support: set to empty when layout is 'plain' (falls back to the default mineru on submit). */
export const clearPlainParsingLayout = (pc: V1ProcessingConfiguration): V1ProcessingConfiguration => {
  if (pc.defaults?.parsing?.layout !== 'plain') return pc;
  return {
    ...pc,
    defaults: {
      ...pc.defaults,
      parsing: { ...pc.defaults.parsing, layout: undefined },
    },
  };
};

/** v1 detail → form backfill (processing_configuration is deep-merged with base as fallback). */
export const toFormValues = (record: V1KnowledgeListItem, base: V1ProcessingConfiguration): Partial<CreateKbFormValues> => {
  const indexStrategy = record.index_strategy ?? 'rag';
  const pc = clearPlainParsingLayout(mergeDeep(base, record.processing_configuration ?? {}));
  // Explicit null in the stored configuration must not be replaced by a default.
  if (record.processing_configuration?.multimodal) pc.multimodal = { ...record.processing_configuration.multimodal };
  if (!pc.graph?.entity_types?.length) {
    pc.graph = { ...pc.graph, entity_types: [''] };
  }
  return {
    name: record.name,
    description: record.description ?? '',
    content_type: isQaLibrary(record.type) ? 'qa' : 'document',
    qa_config: record.qa_config ?? defaultQaConfig,
    rag_enabled: indexStrategy !== 'wiki',
    wiki_enabled: indexStrategy === 'wiki' || indexStrategy === 'rag_wiki',
    qa_enabled: (pc.defaults?.qa?.questions_per_chunk ?? 0) > 0,
    source: record.source ?? 'space',
    embedding_id: record.embedding_id,
    llm_id: record.llm_id,
    reranker_id: record.reranker_id,
    processing_configuration: pc,
  };
};

/** Build the chunking config for a given method, taking values from the source config with sensible fallbacks. */
export const resolveChunking = (
  method: V1ChunkingConfig['method'] | undefined,
  chunking?: V1ChunkingConfig,
): V1ChunkingConfig => {
  const m = method ?? chunking?.method ?? 'default';
  if (m === 'custom') {
    return {
      method: m,
      max_tokens: chunking?.max_tokens ?? 128,
      overlap_tokens: chunking?.overlap_tokens ?? 0,
      delimiters: chunking?.delimiters ?? [],
    };
  }
  if (m === 'parent_child') {
    const parent = chunking?.parent;
    return {
      method: m,
      max_tokens: chunking?.max_tokens ?? 128,
      delimiters: chunking?.delimiters ?? [],
      parent: {
        mode: parent?.mode ?? 'paragraph',
        max_tokens: parent?.max_tokens ?? 1024,
        delimiters: parent?.delimiters ?? [],
      },
    };
  }
  return { method: 'default' };
};

/** Narrow the chunking config by method, keeping only the fields the strategy needs. */
export const buildChunking = (chunking: V1ChunkingConfig | undefined): V1ChunkingConfig =>
  resolveChunking(undefined, chunking);

/** Form → v1 processing_configuration (only does strategy narrowing: QA mutual exclusion, source filtering, clearing multimodal models, entity filtering). */
export const finalizeProcessingConfiguration = (
  pc: V1ProcessingConfiguration,
  source: V1Source,
  indexStrategy: V1IndexStrategy,
  qaEnabled: boolean,
): V1ProcessingConfiguration => {
  const method = pc.defaults?.chunking?.method ?? 'default';
  const multimodalEnabled = pc.multimodal?.enabled ?? false;
  const questionsPerChunk = qaEnabled && method !== 'parent_child' && indexStrategy !== 'wiki'
    ? pc.defaults?.qa?.questions_per_chunk ?? 3
    : 0;

  const sources: V1SourcesConfig = {};
  const rawSources = pc.sources ?? {};
  if (source === 'website' && rawSources.website) sources.website = rawSources.website;
  else if (source === 'third_party' && rawSources.third_party) sources.third_party = rawSources.third_party;

  return {
    multimodal: {
      enabled: multimodalEnabled,
      vision_model_id: multimodalEnabled ? pc.multimodal?.vision_model_id ?? null : null,
      audio_model_id: multimodalEnabled ? pc.multimodal?.audio_model_id ?? null : null,
      video_model_id: multimodalEnabled ? pc.multimodal?.video_model_id ?? null : null,
    },
    defaults: {
      parsing: { layout: pc.defaults?.parsing?.layout ?? 'mineru' },
      image: { enabled: true, mode: pc.defaults?.image?.mode ?? 1, embedded_enabled: true },
      chunking: buildChunking(pc.defaults?.chunking),
      qa: {
        questions_per_chunk: questionsPerChunk,
        prompt: questionsPerChunk > 0 ? pc.defaults?.qa?.prompt ?? null : null,
      },
    },
    graph: {
      enabled: pc.graph?.enabled ?? false,
      scene_name: pc.graph?.scene_name ?? '',
      entity_types: (pc.graph?.entity_types ?? [])
        .map((item) => item?.trim())
        .filter((item): item is string => Boolean(item)),
      method: 'general',
    },
    wiki: { language: 'zh-CN', extract_prompt: pc.wiki?.extract_prompt ?? '' },
    sources,
  };
};
