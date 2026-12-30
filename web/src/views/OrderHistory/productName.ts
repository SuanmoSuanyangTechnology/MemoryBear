import type { TFunction } from 'i18next'
import { durationUnit, grantLabel, money, orderDuration } from '../Package/billing.ts'
import { typeMap } from './constant.ts'
import type { GroupOrder, Order } from './types'
import type { Package, ResourcePack } from '../Package/types'
import { orderLines } from './orders.ts'

function isResourcePack(order: Order) {
  if (order.source_type) return order.source_type === 'resource_pack'
  if (order.product_type) return order.product_type === 'resource_pack'
  const snapshot = order.package_snapshot
  return !!snapshot && 'tier_snapshot' in snapshot && !!snapshot.tier_snapshot?.tier_id &&
    (snapshot.kind === 'credit' || snapshot.kind === 'quota' || Array.isArray(snapshot.billing_units))
}

export function productName(data: Order | GroupOrder, t: TFunction, en: boolean) {
  return orderLines(data)
    .map((order) => {
      if (isResourcePack(order)) {
        const pack = order.package_snapshot as ResourcePack | null
        const tier = pack?.tier_snapshot
        const quantity = order.quantity ?? order.multiplier ?? 1
        const { duration, unit } = orderDuration(tier?.billing_cycle, order.duration_multiplier, order.periods)
        const name = (en ? pack?.name_en : pack?.name_zh) || pack?.name_zh || t('package.resource_pack')
        let grants = ''
        if (tier?.credit_amount != null) grants = t('package.modelCredit') + ' ' + money(tier.credit_amount)
        else if (tier && Object.keys(tier.quota_grants ?? {}).length) grants = grantLabel(tier, 1, t)
        const shares = t('package.packShares', { count: quantity })
        return `${name}${grants ? ' (' + grants + ')' : ''} × ${shares} · ${t('package.duration_' + unit, { count: duration })}`
      }
      const plan = order.package_snapshot as Package | null
      const name = order.legacy_product_type
        ? t('pricing.' + (typeMap[order.legacy_product_type] || 'biz') + '.type')
        : (en ? plan?.name_en : plan?.name) || plan?.name || '-'
      const cycle = plan?.billing_cycle
      const unit = durationUnit(cycle)
      // Plan multipliers count billing cycles. Older snapshots may only include quantity.
      const count = order.multiplier ?? order.quantity ?? 1
      return name + ' × ' + (unit === 'cycles' ? count : t('package.duration_' + unit, { count }))
    })
    .join(' / ')
}
