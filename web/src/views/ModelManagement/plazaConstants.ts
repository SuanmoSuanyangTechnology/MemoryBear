/**
 * Constants shared by the Model Plaza page and its drawers/modals.
 */

import type { ProviderProtocol } from './plazaTypes';

/** Platform model types shown in the rail filter, in display order. */
/** Plaza catalog type filters (includes the omni multimodal category). */
export const MODEL_TYPES = [
  'omni',
  'llm',
  'image',
  'video',
  'asr',
  'embedding',
  'rerank',
] as const;

/** Model configuration / custom connection model types. */
export const MODEL_CONFIG_TYPES = [
  'llm',
  'image',
  'video',
  'asr',
  'embedding',
  'rerank',
] as const;

/** Types supported by composite model groups (docs exclude asr). */
export const COMPOSITE_MODEL_TYPES = [
  'llm',
  'image',
  'video',
  'embedding',
  'rerank',
] as const;

/** Capability order used for card pills and detail chips. */
export const CAPABILITY_ORDER = [
  'vision',
  'audio',
  'video',
  'thinking',
  'json_output',
  'function_call',
] as const;

/** Capability flags that can be toggled in the model edit form. */
export const FEATURE_OPTIONS = ['thinking', 'json_output', 'function_call'] as const;

/** Input modality options in the model edit form. */
export const INPUT_MODALITY_OPTIONS = ['text', 'image', 'audio', 'video'] as const;

/** Output modality options for regular model types. */
export const OUTPUT_MODALITY_OPTIONS = ['text', 'image', 'audio', 'video'] as const;

/** Output modalities forced for embedding/rerank models. */
export const FORCED_OUTPUT_MODALITIES: Record<string, string[]> = {
  embedding: ['vector'],
  rerank: ['score'],
};

/** Modalities with i18n labels under modelNew. */
export const KNOWN_MODALITIES = new Set(['text', 'image', 'audio', 'video', 'vector', 'score']);

/** API protocols selectable when creating/editing a connection. */
export const PROTOCOLS: ProviderProtocol[] = [
  { value: 'openai', key: 'protocol_openai', placeholder: 'https://api.openai.com/v1' },
];

/** Protocol values supported by the documented connection APIs. */
export const SUPPORTED_PROTOCOL_VALUES = PROTOCOLS.map(protocol => protocol.value);

/** Model name/logo patterns mapped to inline brand icons. */
export const BRAND_PATTERNS: Array<{ pattern: RegExp; brand: string }> = [
  { pattern: /deepseek/i, brand: 'deepseek' },
  { pattern: /qwen|tongyi|text-embedding-v\d/i, brand: 'qwen' },
  { pattern: /claude|anthropic/i, brand: 'claude' },
  { pattern: /\b(gpt|o[134]|whisper|openai|text-embedding-3)\b|gpt-|whisper-|text-embedding-3/i, brand: 'openai' },
  { pattern: /gemini|gemma/i, brand: 'gemini' },
  { pattern: /glm|zhipu|chatglm/i, brand: 'zhipu' },
  { pattern: /kimi|moonshot/i, brand: 'kimi' },
  { pattern: /doubao|seed/i, brand: 'doubao' },
  { pattern: /minimax|abab/i, brand: 'minimax' },
  { pattern: /hunyuan/i, brand: 'hunyuan' },
  { pattern: /mistral|codestral|mixtral/i, brand: 'mistral' },
  { pattern: /cohere|command-|rerank-v/i, brand: 'cohere' },
  { pattern: /\bstep\b|step-/i, brand: 'step' },
  { pattern: /\bbge\b|bge-|baai/i, brand: 'baai' },
  { pattern: /jina/i, brand: 'jina' },
  { pattern: /kling/i, brand: 'kling' },
  { pattern: /vidu/i, brand: 'vidu' },
];
