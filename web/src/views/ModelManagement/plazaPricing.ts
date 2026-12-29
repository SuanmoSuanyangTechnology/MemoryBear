/**
 * Normalize backend plaza pricing (`sale_prices` + `unit_bases`) into the
 * prototype price structure and format values for the plaza UI.
 */

import type { PlazaModelItem, PlazaPriceTier, PlazaPrices, PlazaUnitBase } from './types';
import type {
  PlazaPriceTierValue,
  PlazaPriceUnit,
  PlazaPriceValue,
  PlazaPriceVariantValue,
} from './plazaTypes';

const DIMENSION_ORDER = [
  'input',
  'output',
  'batch_input',
  'cache_read',
  'cache_write_5m',
  'cache_write_1h',
  'audio_input',
  'per_call',
  'omni_text_input',
  'omni_audio_input',
  'omni_image_video_input',
  'omni_text_only_output',
  'omni_multimodal_output',
  'omni_audio_output',
];

const NON_PRICE_KEYS = new Set([
  'currency',
  'billing_type',
  'unit',
  'model_id',
  'name',
  'description',
  'max_tokens',
  'min_tokens',
  'tier',
  'tiers',
  'variants',
  'time_windows',
  'base_price',
]);

const UNSUPPORTED_PRICE_KEYS = new Set(['cache_write', 'cache_write_5m']);

const PRICE_DECIMALS: Record<PlazaPriceUnit, number> = {
  per_1m_tokens: 2,
  per_1k_tokens: 2,
  per_token: 2,
  per_call: 2,
  per_image: 2,
  per_second: 6,
  per_minute: 2,
  per_character: 2,
};

const dimensionRank = (key: string) => {
  const index = DIMENSION_ORDER.indexOf(key);
  return index === -1 ? DIMENSION_ORDER.length : index;
};

const toFiniteNumber = (value: unknown): number | undefined => {
  if (typeof value === 'number') return Number.isFinite(value) ? value : undefined;
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) return parsed;
  }
  return undefined;
};

const extractValues = (source: Record<string, unknown>): Record<string, number> => {
  const pairs: Array<[string, number]> = [];
  Object.entries(source).forEach(([key, raw]) => {
    if (NON_PRICE_KEYS.has(key) || UNSUPPORTED_PRICE_KEYS.has(key)) return;
    const value = toFiniteNumber(raw);
    if (value !== undefined) pairs.push([key, value]);
  });
  pairs.sort(([a], [b]) => dimensionRank(a) - dimensionRank(b));
  return Object.fromEntries(pairs);
};

/** Numeric price entries sorted in the pricing-field order. */
export const plazaPriceEntries = (values?: Record<string, number> | null): Array<[string, number]> => {
  if (!values) return [];
  return Object.entries(values)
    .filter(([key, value]) => !UNSUPPORTED_PRICE_KEYS.has(key) && typeof value === 'number' && Number.isFinite(value))
    .sort(([a], [b]) => dimensionRank(a) - dimensionRank(b));
};

/** Map raw unit strings or `unit_bases` entries to a canonical unit key. */
export const plazaUnitFromRaw = (rawUnit?: unknown, unitSize?: unknown): PlazaPriceUnit | undefined => {
  const key = typeof rawUnit === 'string' ? rawUnit.trim().toLowerCase() : '';
  if (!key) return undefined;
  const size = typeof unitSize === 'number' ? unitSize : undefined;
  switch (key) {
    case 'token':
    case 'per_token':
      if (key === 'token' && size === 1000) return 'per_1k_tokens';
      if (key === 'token' && size === 1) return 'per_token';
      return key === 'per_token' ? 'per_token' : 'per_1m_tokens';
    case 'per_1m_tokens':
    case 'per_million_tokens':
      return 'per_1m_tokens';
    case 'per_1k_tokens':
      return 'per_1k_tokens';
    case 'call':
    case 'per_call':
    case 'per_request':
    case 'request':
      return 'per_call';
    case 'image':
    case 'per_image':
      return 'per_image';
    case 'second':
    case 'per_second':
      return 'per_second';
    case 'minute':
    case 'per_minute':
      return 'per_minute';
    case 'character':
    case 'per_character':
    case 'per_1k_characters':
      return 'per_character';
    default:
      return undefined;
  }
};

const defaultUnitForBilling = (billing: string): PlazaPriceUnit => {
  if (billing === 'asr' || billing === 'tts') return 'per_second';
  if (billing === 'per_call') return 'per_call';
  return 'per_1m_tokens';
};

const resolveUnit = (
  bases: Record<string, PlazaUnitBase | null> | null | undefined,
  preferredKeys: string[],
  explicitUnit: string | null | undefined,
  billing: string,
  extraCandidates: Array<PlazaPriceUnit | undefined> = [],
): PlazaPriceUnit => {
  for (const key of preferredKeys) {
    const basis = bases?.[key];
    const unit = plazaUnitFromRaw(basis?.unit, basis?.unit_size);
    if (unit) return unit;
  }
  const explicit = plazaUnitFromRaw(explicitUnit);
  if (explicit) return explicit;
  if (bases) {
    for (const basis of Object.values(bases)) {
      const unit = plazaUnitFromRaw(basis?.unit, basis?.unit_size);
      if (unit) return unit;
    }
  }
  for (const candidate of extraCandidates) {
    if (candidate) return candidate;
  }
  return defaultUnitForBilling(billing);
};

const explicitUnitOf = (sale: PlazaPrices): string | null => (
  typeof sale.unit === 'string' ? sale.unit : null
);

const rawVariantsOf = (sale: PlazaPrices): Array<Record<string, unknown>> => (
  Array.isArray(sale.variants)
    ? sale.variants.filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
    : []
);

/** Normalize a plaza item's sale prices into the prototype price shape. */
export const normalizePlazaPrice = (item: PlazaModelItem): PlazaPriceValue | null => {
  const sale = item.sale_prices;
  if (!sale || typeof sale !== 'object') return null;
  const bases = item.unit_bases ?? null;
  const billing = String(item.billing_type || sale.billing_type || '').trim().toLowerCase();
  const explicitUnit = explicitUnitOf(sale);

  const rawTiers: Array<Record<string, unknown>> = Array.isArray(sale.tiers)
    ? (sale.tiers as PlazaPriceTier[]).filter(
      (tier): tier is PlazaPriceTier & Record<string, unknown> => Boolean(tier && typeof tier === 'object'),
    )
    : [];
  const tiers: PlazaPriceTierValue[] = rawTiers
    .map((tier) => ({
      max_tokens: typeof tier.max_tokens === 'number' && Number.isFinite(tier.max_tokens)
        ? tier.max_tokens
        : null,
      values: extractValues(tier),
    }))
    .filter(tier => Object.keys(tier.values).length > 0);
  if (tiers.length) {
    const unit = resolveUnit(bases, Object.keys(tiers[0].values), explicitUnit, billing);
    return { method: 'tier', unit, tiers };
  }

  const rawVariants = rawVariantsOf(sale);
  const parsedVariants: Array<{ spec?: string; unit?: PlazaPriceUnit; price: number }> = [];
  rawVariants.forEach((variant) => {
    const price = toFiniteNumber(variant.price);
    if (price === undefined) return;
    parsedVariants.push({
      spec: typeof variant.spec === 'string' ? variant.spec : undefined,
      unit: plazaUnitFromRaw(variant.unit),
      price,
    });
  });
  const basePrice = toFiniteNumber(sale.base_price);
  if (parsedVariants.length || basePrice !== undefined) {
    const variantUnits = parsedVariants
      .map(variant => variant.unit)
      .filter((unit): unit is PlazaPriceUnit => Boolean(unit));
    const unit = resolveUnit(
      bases,
      ['per_call', 'audio_input', 'input', ...plazaPriceEntries(extractValues(sale)).map(([key]) => key)],
      explicitUnit,
      billing,
      variantUnits,
    );
    const variants: PlazaPriceVariantValue[] = parsedVariants.map(variant => ({
      spec: variant.spec,
      unit: variant.unit ?? unit,
      price: variant.price,
    }));
    return {
      method: 'fixed',
      unit,
      base_price: basePrice,
      variants,
    };
  }

  const values = extractValues(sale);
  const entries = plazaPriceEntries(values);
  if (!entries.length) return null;
  const keys = entries.map(([key]) => key);
  const unit = resolveUnit(bases, keys, explicitUnit, billing);
  const omni = Boolean(item.is_omni)
    || billing === 'omni'
    || keys.some(key => key.startsWith('omni_'));
  const isFixed = billing === 'per_call'
    || billing === 'asr'
    || unit === 'per_call'
    || unit === 'per_image'
    || unit === 'per_second'
    || unit === 'per_minute'
    || unit === 'per_character';
  if (isFixed) {
    const primary = keys.find(key => (
      key === 'per_call'
      || key === 'audio_input'
      || key === 'input'
      || key === 'per_image'
      || key === 'per_second'
    )) ?? keys[0];
    return { method: 'fixed', unit, base_price: values[primary] };
  }
  if (omni) return { method: 'multimodal', unit, values };
  return { method: 'token', unit, values };
};

export type PlazaPriceSummary =
  | { kind: 'empty' }
  | { kind: 'multimodal'; dimensionCount: number }
  | { kind: 'tier'; unit: PlazaPriceUnit; tierCount: number; input?: number; output?: number }
  | {
    kind: 'fixed';
    unit: PlazaPriceUnit;
    amount: number;
    variantCount: number;
    hasMultiple: boolean;
  }
  | { kind: 'token'; unit: PlazaPriceUnit; input?: number; output?: number };

/** Compact price summary used by the card metric strip and list pricing cell. */
export const summarizePlazaPrice = (price?: PlazaPriceValue | null): PlazaPriceSummary => {
  if (!price) return { kind: 'empty' };
  if (price.method === 'multimodal') {
    const entries = plazaPriceEntries(price.values);
    if (!entries.length) return { kind: 'empty' };
    return { kind: 'multimodal', dimensionCount: entries.length };
  }
  if (price.method === 'tier') {
    const tiers = (price.tiers ?? []).filter(tier => plazaPriceEntries(tier.values).length > 0);
    if (!tiers.length) return { kind: 'empty' };
    const first = tiers[0];
    const entries = plazaPriceEntries(first.values);
    const input = typeof first.values.input === 'number'
      ? first.values.input
      : entries[0]?.[1];
    const output = typeof first.values.output === 'number' ? first.values.output : undefined;
    return {
      kind: 'tier',
      unit: price.unit,
      tierCount: tiers.length,
      input,
      output,
    };
  }
  if (price.method === 'fixed') {
    const variants = (price.variants ?? []).filter(variant => (
      typeof variant.price === 'number' && Number.isFinite(variant.price)
    ));
    if (variants.length > 1) {
      const lowest = [...variants].sort((a, b) => a.price - b.price)[0];
      return {
        kind: 'fixed',
        unit: lowest.unit,
        amount: lowest.price,
        variantCount: variants.length,
        hasMultiple: true,
      };
    }
    if (variants.length === 1) {
      return {
        kind: 'fixed',
        unit: variants[0].unit,
        amount: variants[0].price,
        variantCount: 1,
        hasMultiple: false,
      };
    }
    if (typeof price.base_price === 'number' && Number.isFinite(price.base_price)) {
      return {
        kind: 'fixed',
        unit: price.unit,
        amount: price.base_price,
        variantCount: 1,
        hasMultiple: false,
      };
    }
    return { kind: 'empty' };
  }
  const entries = plazaPriceEntries(price.values);
  if (!entries.length) return { kind: 'empty' };
  const input = typeof price.values?.input === 'number'
    ? price.values.input
    : entries[0]?.[1];
  const output = typeof price.values?.output === 'number' ? price.values.output : undefined;
  return { kind: 'token', unit: price.unit, input, output };
};

/** Format a price amount with the per-unit precision used by the prototype. */
export const formatPlazaPrice = (value: number, unit: PlazaPriceUnit = 'per_1m_tokens'): string => {
  const decimals = PRICE_DECIMALS[unit] ?? 2;
  const fixed = value.toFixed(decimals);
  if (decimals <= 2) return `¥${fixed}`;
  const [whole, fraction] = fixed.split('.');
  return `¥${whole}.${fraction.replace(/0+$/, '').padEnd(2, '0')}`;
};

/** Format token amounts in tier ranges: exact million/thousand units or locale number. */
export const formatTokenRange = (value: number): string => {
  if (value >= 1e6 && value % 1e6 === 0) return `${value / 1e6}M`;
  if (value >= 1048576 && value % 1048576 === 0) return `${value / 1048576}M`;
  if (value >= 1e3 && value % 1e3 === 0) return `${value / 1e3}K`;
  if (value >= 1024 && value % 1024 === 0) return `${value / 1024}K`;
  return value.toLocaleString();
};
