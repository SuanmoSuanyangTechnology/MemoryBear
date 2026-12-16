import type { TFunction } from 'i18next'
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
        const cycle = tier?.billing_cycle as string | undefined
        const unit =
          cycle === 'yearly'
            ? 'years'
            : cycle === 'quarterly'
            ? 'quarters'
            : cycle === 'monthly' || (order.duration_multiplier == null && order.periods)
            ? 'months'
            : 'cycles'
        const duration =
          order.duration_multiplier ??
          (order.periods ? order.periods / (cycle === 'yearly' ? 12 : cycle === 'quarterly' ? 3 : 1) : 1)
        const name = (en ? pack?.name_en : pack?.name_zh) || pack?.name_zh || t('package.resource_pack')
        const grants =
          tier?.credit_amount != null
            ? t('package.modelCredit') + ' ¥' + tier.credit_amount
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
      return `${name} × ${order.multiplier ?? 1}${
        cycle === 'monthly' || cycle === 'yearly'
          ? ' ' + t(cycle === 'yearly' ? 'package.years' : 'package.months')
          : ''
      }`
    })
    .join(' / ')
}
