/**
 * Formatting and model profile helpers for the Model Plaza page.
 */

import dayjs from 'dayjs';
import type { TFunction } from 'i18next';

import { BRAND_SVGS, type BrandKey } from './brandIcons';
import {
  BRAND_PATTERNS,
  COMPOSITE_MODEL_TYPES,
  FEATURE_OPTIONS,
  FORCED_OUTPUT_MODALITIES,
  INPUT_MODALITY_OPTIONS,
  KNOWN_MODALITIES,
  MODEL_CONFIG_TYPES,
  MODEL_TYPES,
  OUTPUT_MODALITY_OPTIONS,
} from './plazaConstants';
import type { CustomModel } from './plazaTypes';
import { getLogoUrl } from './utils';

const KNOWN_TYPE_LABELS = new Set<string>([
  ...MODEL_TYPES,
  ...MODEL_CONFIG_TYPES,
  ...COMPOSITE_MODEL_TYPES,
  'multimodal',
  'vision',
  'audio',
  'chat',
]);

/** Normalize legacy / compatibility plaza catalog type codes. */
export const normalizePlazaType = (type?: string | null, isOmni?: boolean | null): string => {
  const key = String(type || '').toLowerCase();
  if (isOmni || key === 'multimodal') return 'omni';
  if (key === 'vision') return 'image';
  if (key === 'audio') return 'asr';
  if (key === 'chat') return 'llm';
  return key;
};

/** Format a model type into its translated display label. */
export const formatTypeLabel = (type: string | undefined, t: TFunction): string => {
  const key = String(type || '').toLowerCase();
  if (!key) return '';
  if (KNOWN_TYPE_LABELS.has(key)) {
    return t(`modelNew.typeLabel_${key}`);
  }
  return key === 'llm' ? 'LLM' : `${key.charAt(0).toUpperCase()}${key.slice(1)}`;
};

/** Coerce the boolean-like values documented/returned by older schema variants. */
export const toBooleanFlag = (value: unknown): boolean => (
  value === true || value === 1 || value === 'true' || value === '1'
);

/** Parse string or numeric price fields from the plaza catalog. */
export const parsePriceNumber = (value?: string | number | null): number | null => {
  if (value === null || value === undefined || value === '') return null;
  const parsed = typeof value === 'number' ? value : Number.parseFloat(String(value));
  return Number.isFinite(parsed) ? parsed : null;
};

/** Keep only input modalities accepted by the connection/model APIs. */
export const toInputModalitiesForApi = (values?: string[]): string[] => (
  (values ?? []).filter(value => (INPUT_MODALITY_OPTIONS as readonly string[]).includes(value))
);

/** Output modalities for API writes; vector/rerank outputs are derived by backend. */
export const toOutputModalitiesForApi = (type?: string, values?: string[]): string[] => {
  if (getForcedOutputModalities(type)) return [];
  return (values ?? []).filter(value => (OUTPUT_MODALITY_OPTIONS as readonly string[]).includes(value));
};

/** Keep only feature flags accepted by the connection/model APIs. */
export const toFeaturesForApi = (values?: string[]): string[] => (
  (values ?? []).filter(value => (FEATURE_OPTIONS as readonly string[]).includes(value))
);

/** Format context/output token counts the same way as the prototype. */
export const formatTokens = (value?: number | null): string => {
  if (!value) return '—';
  if (value >= 1048576) return `${Math.round((value / 1024 / 1024) * 10) / 10}M`;
  if (value >= 1024) return `${Math.round(value / 1024)}K`;
  return String(value);
};

/** Format prices in CNY with two decimals. */
export const formatPrice = (value?: number | null): string => {
  if (value === null || value === undefined) return '—';
  return `¥${value.toFixed(2)}`;
};

/** Translate a provider protocol value or fall back to a capitalized label. */
export const providerLabel = (value: string | undefined, t: TFunction): string => {
  const normalized = String(value || 'openai').toLowerCase();
  const protocol = [
    { value: 'openai', key: 'protocol_openai' },
    { value: 'openai-responses', key: 'protocol_openai_responses' },
    { value: 'anthropic', key: 'protocol_anthropic' },
    { value: 'gemini', key: 'protocol_gemini' },
    { value: 'azure-openai', key: 'protocol_azure_openai' },
    { value: 'bedrock', key: 'protocol_bedrock' },
  ].find(item => item.value === normalized);
  if (protocol) return t(`modelNew.${protocol.key}`);
  return `${normalized.charAt(0).toUpperCase()}${normalized.slice(1)}`;
};

/** Parse comma/newline separated model IDs, deduplicating case-insensitively. */
export const parseModelIds = (text: string): string[] => {
  const seen = new Set<string>();
  const ids: string[] = [];
  text
    .split(/[,，\n]+/)
    .map(item => item.trim())
    .filter(Boolean)
    .forEach((item) => {
      const lower = item.toLowerCase();
      if (seen.has(lower)) return;
      seen.add(lower);
      ids.push(item);
    });
  return ids;
};

/** Derive capability list from input modalities and feature toggles. */
export const buildCapability = (inputs: string[] = [], features: string[] = []): string[] => {
  const result: string[] = [];
  if (inputs.includes('image')) result.push('vision');
  if (inputs.includes('audio')) result.push('audio');
  if (inputs.includes('video')) result.push('video');
  FEATURE_OPTIONS.forEach((feature) => {
    if (features.includes(feature)) result.push(feature);
  });
  return result;
};

/** Whether a custom model has any declared capability or modality. */
export const isCapabilityDeclared = (
  model: Pick<CustomModel, 'input_modalities' | 'output_modalities' | 'capability'>,
): boolean => Boolean(
  model.input_modalities?.length
  || model.output_modalities?.length
  || model.capability?.length,
);

/** Translate a modality key when it has a known label. */
export const modalityLabel = (value: string, t: TFunction): string => (
  KNOWN_MODALITIES.has(value) ? t(`modelNew.${value}`) : value
);

/** Join modality lists with " / " for the detail drawer. */
export const formatModalities = (values: string[] | undefined, t: TFunction): string => (
  values?.length ? values.map(value => modalityLabel(value, t)).join(' / ') : '—'
);

/** Modality arrow summary used on cards when no capability is present. */
export const formatModalityArrow = (
  inputs: string[] | undefined,
  outputs: string[] | undefined,
  t: TFunction,
): string | null => {
  if (!inputs?.length || !outputs?.length) return null;
  return `${inputs.map(value => modalityLabel(value, t)).join('/')} → ${outputs.map(value => modalityLabel(value, t)).join('/')}`;
};

/** Format a release timestamp as YYYY-MM-DD. */
export const formatReleaseDate = (value?: number | null): string => {
  if (!value) return '—';
  return dayjs(value).format('YYYY-MM-DD');
};

/** Find the inline brand icon key from a model logo or name. */
/** Whether a model provides any displayable icon (remote logo URL or matched brand logo). */
export const hasModelIcon = (
  logo?: string | null,
  name?: string | null,
  provider?: string | null,
): boolean => {
  if (logo && logo.startsWith('http')) return true;
  if (getLogoUrl(logo) || getLogoUrl(provider)) return true;
  return Boolean(resolveBrand(logo || undefined, name || undefined) || resolveBrand(provider || undefined));
};

export const resolveBrand = (logo?: string, name?: string): BrandKey | null => {
  const candidates = [logo, name].filter(Boolean) as string[];
  for (const candidate of candidates) {
    const direct = candidate.toLowerCase() as BrandKey;
    if (direct in BRAND_SVGS) return direct;
    const matched = BRAND_PATTERNS.find(item => item.pattern.test(candidate));
    if (matched && matched.brand in BRAND_SVGS) return matched.brand as BrandKey;
  }
  return null;
};

/** Output modalities to show for a model type. */
export const getForcedOutputModalities = (type?: string): string[] | undefined => (
  type ? FORCED_OUTPUT_MODALITIES[type] : undefined
);
