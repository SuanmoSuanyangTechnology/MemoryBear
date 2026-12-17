import type { TFunction } from 'i18next'
import type { CartItem, Package, ResourcePackTier } from './types'
import Decimal from 'decimal.js'
import dayjs from 'dayjs'
import { getUnit, MAX_ITEMS, MAX_SHARES, MAX_QUANTITY, MAX_YEARS } from './constant.ts'

const cycles = new Map([
  ['monthly', { months: 1, unit: 'months' }],
  ['quarterly', { months: 3, unit: 'quarters' }],
  ['yearly', { months: 12, unit: 'years' }],
])
const cycleMonths = (cycle = '') => cycles.get(cycle)?.months
export const durationUnit = (cycle = '') => cycles.get(cycle)?.unit ?? 'cycles'
export const maxDuration = (cycle?: string) => (MAX_YEARS * 12) / (cycleMonths(cycle) ?? 1)

export function orderDuration(cycle?: string, multiplier?: number | null, periods?: number | null) {
  if (multiplier != null) return { duration: multiplier, unit: durationUnit(cycle) }
  const months = cycleMonths(cycle)
  if (!periods) return { duration: 1, unit: durationUnit(cycle) }
  if (!months || periods % months !== 0) return { duration: periods, unit: 'months' }
  return { duration: periods / months, unit: durationUnit(cycle) }
}

export function renewalExpiry(expiry: number | null | undefined, cycle: string | undefined, count: number, now: number) {
  const months = cycleMonths(cycle)
  if (!months || expiry == null) return undefined
  return dayjs(Math.max(now, expiry)).add(count * months, 'month').valueOf()
}

export const clampCount = (value: number | null, max: number) => Math.min(max, Math.max(1, Math.trunc(value || 1)))

// Round only after multiplying the entire line, including fractional unit prices.
export function lineAmount(price: string | number | null, quantity: number, duration: number) {
  if (price == null || !Number.isFinite(Number(price)) || !Number.isFinite(quantity * duration)) return 0
  const amount = new Decimal(String(price).trim() || '0').times(quantity).times(duration)
  const cents = amount.times(100).toDecimalPlaces(0, Decimal.ROUND_HALF_UP).toNumber()
  return Number.isSafeInteger(cents) ? cents / 100 : 0
}

export const money = (value: string | number | null | undefined) => {
  if (value == null || !Number.isFinite(Number(value))) return '—'
  return '¥' + Number(value).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

export const itemPrice = ({ tier, quantity, duration }: CartItem) => lineAmount(tier.unit_price, quantity, duration)
export const cartPrice = (items: CartItem[]) =>
  items.reduce((sum, item) => sum + Math.round(itemPrice(item) * 100), 0) / 100
export const countPacks = (items: CartItem[]) => items.reduce((sum, item) => sum + item.quantity, 0)
export const withinLimits = (items: CartItem[]) =>
  items.length > 0 &&
  items.length <= MAX_ITEMS &&
  countPacks(items) <= MAX_SHARES &&
  new Set(items.map((item) => item.pack.id)).size === items.length &&
  items.every(
    ({ pack, tier, quantity, duration }) =>
      !!pack.id &&
      !!tier.tier_id &&
      Number.isInteger(quantity) &&
      quantity >= 1 &&
      quantity <= MAX_QUANTITY &&
      Number.isInteger(duration) &&
      duration >= 1 &&
      duration <= maxDuration(tier.billing_cycle) &&
      Number.isFinite(Number(tier.unit_price)) &&
      Number(tier.unit_price) > 0 &&
      lineAmount(tier.unit_price, quantity, duration) > 0 &&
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
  if (tier.credit_amount != null) return money(lineAmount(tier.credit_amount, quantity, 1))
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
