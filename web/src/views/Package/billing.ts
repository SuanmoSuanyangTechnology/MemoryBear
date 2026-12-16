import type { TFunction } from 'i18next'
import type { CartItem, Package, ResourcePackTier } from './types'
import { getUnit } from './constant.ts'

export const maxDuration = (cycle?: string) => (cycle === 'yearly' ? 10 : cycle === 'quarterly' ? 40 : 120)
export const durationUnit = (cycle?: string) =>
  cycle === 'yearly' ? 'years' : cycle === 'quarterly' ? 'quarters' : cycle === 'monthly' ? 'months' : 'cycles'
export const clampCount = (value: number | null, max: number) => Math.min(max, Math.max(1, Math.trunc(value || 1)))

// Multiply in cents, then round the complete line once for fractional unit prices.
export function lineAmount(price: string | number | null, quantity: number, duration: number) {
  const [integer, fraction = ''] = String(price ?? 0).split('.')
  const factor = 10 ** fraction.length
  return Math.round(((Number(integer) * factor + Number(fraction)) * quantity * duration * 100) / factor) / 100
}

export const itemPrice = ({ tier, quantity, duration }: CartItem) => lineAmount(tier.unit_price, quantity, duration)
export const cartPrice = (items: CartItem[]) =>
  items.reduce((sum, item) => sum + Math.round(itemPrice(item) * 100), 0) / 100
export const countPacks = (items: CartItem[]) => items.reduce((sum, item) => sum + item.quantity, 0)
export const withinLimits = (items: CartItem[]) =>
  items.length > 0 &&
  items.length <= 50 &&
  countPacks(items) <= 120 &&
  new Set(items.map((item) => item.pack.id)).size === items.length &&
  items.every(
    ({ pack, tier, quantity, duration }) =>
      !!pack.id &&
      !!tier.tier_id &&
      Number.isInteger(quantity) &&
      quantity >= 1 &&
      quantity <= 100 &&
      Number.isInteger(duration) &&
      duration >= 1 &&
      duration <= maxDuration(tier.billing_cycle) &&
      Number.isFinite(Number(tier.unit_price)) &&
      Number(tier.unit_price) > 0 &&
      (pack.kind !== 'credit' || Number(tier.credit_amount) > 0)
  )

export function orderItems(items: CartItem[]) {
  return items.map(({ pack, tier, quantity, duration }) => ({
    resource_pack_id: pack.id,
    tier_id: tier.tier_id,
    quantity,
    duration_multiplier: duration,
  }))
}

export function grantLabel(tier: ResourcePackTier, quantity: number, t: TFunction) {
  if (tier.credit_amount != null) return '¥' + lineAmount(tier.credit_amount, quantity, 1).toFixed(2)
  return (
    Object.entries(tier.quota_grants ?? {})
      .map(
        ([key, value]) =>
          `${t('package.' + key)} ${Number((Number(value) * quantity).toFixed(8))} ${t('package.' + getUnit(key))}`
      )
      .join(' + ') || '-'
  )
}

export function planCredit(config: Package['credit_config'], t: TFunction) {
  if (config?.calc_type === 'fixed' && config.fixed_amount != null)
    return t('package.perCycle', { amount: Number(config.fixed_amount).toFixed(2) })
  if (config?.calc_type === 'ratio' && config.ratio != null)
    return t('package.percentOfPaid', { percent: Number((Number(config.ratio) * 100).toFixed(10)) })
  return ''
}
