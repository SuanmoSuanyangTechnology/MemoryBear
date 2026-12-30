import { useTranslation } from 'react-i18next'
import { money } from '../Package/billing'
import type { GroupOrder, Order } from './types'
import { isGroupOrder, orderLines } from './orders'

const CREDIT_STATUS: Record<NonNullable<Order['credit_status']>, { key: string; className?: string }> = {
  none: { key: 'package.credit_none' },
  pending: { key: 'package.credit_pending' },
  granted: { key: 'package.credit_granted' },
  skipped: { key: 'package.credit_skipped' },
  failed: { key: 'package.credit_failed', className: 'rb:text-red-500' },
}

export function OrderCredits({ data }: { data: Order | GroupOrder }) {
  const { t } = useTranslation()
  return (
    <div>
      {orderLines(data).map((order, index) => {
        const status = CREDIT_STATUS[order.credit_status ?? 'none']
        return (
          <div key={order.id} className={status?.className}>
            {isGroupOrder(data) && `${index + 1}. `}{money(order.credit_amount)} ·{' '}
            {t(status?.key ?? 'package.unknownStatus')}
          </div>
        )
      })}
    </div>
  )
}
