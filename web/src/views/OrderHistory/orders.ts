import type { GroupOrder, Order } from './types'

export function isGroupOrder(data: Order | GroupOrder): data is GroupOrder {
  return 'orders' in data && Array.isArray(data.orders)
}

export function orderLines(data: Order | GroupOrder): Order[] {
  return isGroupOrder(data) ? data.orders : [data]
}

export function orderDetail(selected: Order | GroupOrder, detail: Order | GroupOrder): Order | GroupOrder {
  if (!isGroupOrder(selected) || isGroupOrder(detail)) return detail
  // A child-only response must not replace the group's totals or sibling orders.
  return {
    ...selected,
    orders: selected.orders.map((item) => item.id === detail.id ? { ...item, ...detail } : item),
  }
}
