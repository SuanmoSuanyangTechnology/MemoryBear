import type { TFunction } from 'i18next'
import { durationUnit, money, orderDuration } from '../Package/billing.ts'
import { typeMap } from './constant.ts'
import type { GroupOrder, Order } from './types'
import type { Package } from '@/views/Package/types'
import type { ResourcePack } from '@/views/Package/types'

function lines(data: Order | GroupOrder): Order[] {
  return 'orders' in data ? data.orders : [data]
}

export function productName(data: Order | GroupOrder, t: TFunction, en: boolean) {
  return lines(data)
    .map((order) => {
      const pack = order.package_snapshot as ResourcePack | null
      const tier = pack?.tier_snapshot
      if (
        order.source_type === 'resource_pack' ||
        order.product_type === 'resource_pack' ||
        tier ||
        pack?.billing_units
      ) {
        const quantity = order.quantity ?? order.multiplier ?? 1
        const { duration, unit } = orderDuration(tier?.billing_cycle, order.duration_multiplier, order.periods)
        const name = (en ? pack?.name_en : pack?.name_zh) || pack?.name_zh || t('package.resource_pack')
        const grants =
          tier?.credit_amount != null
            ? t('package.modelCredit') + ' ' + money(tier.credit_amount)
            : Object.entries(tier?.quota_grants ?? {})
                .map(([key, value]) => t('package.' + key, { defaultValue: key }) + ' +' + value)
                .join(', ')
        return `${name}${grants ? ' (' + grants + ')' : ''} × ${quantity} ${t('package.packShares')} · ${duration} ${t(
          'package.' + unit
        )}`
      }
      const plan = order.package_snapshot as Package | null
      const name = order.legacy_product_type
        ? t('pricing.' + (typeMap[order.legacy_product_type] || 'biz') + '.type')
        : (en ? plan?.name_en : plan?.name) || plan?.name || '-'
      const cycle = plan?.billing_cycle
      const unit = durationUnit(cycle)
      const suffix = unit === 'cycles' ? '' : ' ' + t('package.' + unit)
      return name + ' × ' + (order.multiplier ?? 1) + suffix
    })
    .join(' / ')
}
