import { request } from '@/utils/request'

import type { Order, GroupOrder } from '../views/OrderHistory/types'
import type { CreditRecord, PackInstance, ResourcePack, Package, PackPage } from '@/views/Package/types'
import type { OrderForm } from '@/views/OrderPayment/types'
// Package list
export const getPackageListUrl = `/package-plans`
export const getPackageList = (query?: { category?: Package['category']; status?: boolean; search?: string; }) => {
  return request.get(getPackageListUrl, query)
}

// Order list
export const orderListUrl = '/tenant/orders';
// Submit order
export const submitOrder = (data: OrderForm) => {
  return request.post('/tenant/orders', data)
}
// Order details
export const getOrderDetail = (order_id: string) => {
  return request.get<Order | GroupOrder>(`/tenant/orders/${order_id}`)
}
// Upgrade package discount preview
export const upgradePackagePreview = (data: { target_plan_id: string; multiplier: number }) => {
  return request.get('/tenant/orders/upgrade-preview', data)
}
// Query sellable SKUs
export const getResourcePacksUrl = '/tenant/resource-packs'
export const getResourcePacks = (data?: { page?: number; pagesize?: number; }) => {
  return request.get<PackPage<ResourcePack>>(getResourcePacksUrl, data)
}

export const getPackInstances = (page: number, pagesize: number) =>
  request.get<PackPage<PackInstance>>('/tenant/resource-packs/instances', { page, pagesize })

export const getCreditRecords = (page: number, pagesize: number, record_type?: string) =>
  request.get<PackPage<CreditRecord> & { summary: { total_amount: string | number } }>(
    '/tenant/speedbear/credit_records',
    { page, pagesize, ...(record_type ? { record_type } : {}) }
  )
