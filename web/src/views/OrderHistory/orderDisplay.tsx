import { useTranslation } from 'react-i18next'
import { money } from '../Package/billing'
import type { GroupOrder, Order } from './types'

export function OrderCredits({ data }: { data: Order | GroupOrder }) {
  const { t } = useTranslation()
  return (
    <div>
      {('orders' in data ? data.orders : [data]).map((order, index) => {
        const status = order.credit_status ?? 'none'
        return (
          <div key={order.id} style={{ color: status === 'failed' ? '#cf1322' : undefined }}>
            {'orders' in data && `${index + 1}. `}{money(order.credit_amount)} ·{' '}
            {t('package.credit_' + status, { defaultValue: t('package.unknownStatus') })}
          </div>
        )
      })}
    </div>
  )
}
