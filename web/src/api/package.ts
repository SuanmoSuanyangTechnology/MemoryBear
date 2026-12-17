import { request } from '@/utils/request'

import type { Package } from '@/views/Package/types'
import type { OrderForm } from '@/views/OrderPayment/types'
// Package list
export const getPackageListUrl = `/package-plans`
export const getPackageList = (query?: { category?: Package['category']; status?: boolean; search?: string; }) => {
  return request.get(getPackageListUrl, query)
}

// Order list
export const orderListUrl = '/tenant/orders';
// Submit order
export const submitOrder = (data: OrderForm, idempotencyKey: string) => {
  return request.post<{ order_no: string }>(orderListUrl, data, {
    timeout: 60_000,
    headers: { 'Idempotency-Key': idempotencyKey },
  })
}
// Order details
export const getOrderDetail = (order_id: string) => {
  return request.get(`/tenant/orders/${order_id}`)
}
// Upgrade package discount preview
export const upgradePackagePreview = (data: { target_plan_id: string; multiplier: number }) => {
  return request.get('/tenant/orders/upgrade-preview', data)
}
// Query sellable SKUs
export const getResourcePacksUrl = '/tenant/resource-packs'
export const getResourcePacks = (data?: { page?: number; pagesize?: number; }) => {
  return request.get(getResourcePacksUrl, data)
}

export const getPackInstances = (page: number, pagesize: number) =>
  request.get('/tenant/resource-packs/instances', { page, pagesize })

export const getCreditRecords = (page: number, pagesize: number, record_type?: string) =>
  request.get('/tenant/speedbear/credit_records', { page, pagesize, ...(record_type && { record_type }) })
