/*
 * @Author: ZhaoYing 
 * @Date: 2026-02-03 17:35:32 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-05-08 17:35:57
 */

import type { Package, ResourcePack } from '@/views/Package/types';

/**
 * Order query parameters
 */
export interface Query {
  product_type?: string | null;
  status?: string | null;
  page_size?: number;
  business_type?: string | null;
}
/**
 * Order data structure
 */
export interface Order {
  id: string;
  order_no: string;
  from_view: 'platform' | 'tenant_self' | 'system_auto';
  status: 'pending' | 'approved' | 'rejected';
  tenant_id: string;
  user_id: string;
  tenant_name: string;
  user_email: string;
  package_plan_id: string;
  package_version: string;
  product_type: string;
  legacy_product_type?: string;
  package_snapshot: Package | ResourcePack | null;
  business_type: 'purchase' | 'renewal' | 'upgrade' | 'recharge' | 'downgrade' | 'free';
  multiplier: number;
  quantity?: number | null;
  periods?: number | null;
  duration_multiplier?: number | null;
  source_type?: 'resource_pack' | 'package_plan';
  credit_amount?: string | number | null;
  credit_status?: 'none' | 'pending' | 'granted' | 'skipped' | 'failed';
  payable_amount: string;
  payment_method: 'bank_transfer' | 'alipay' | 'wechat_pay';
  pay_txn_id: string;
  payer: string;
  pay_time: number;
  remarks: string;
  servicer_id: string | null;
  subscription_id: string;
  subscription: null;
  valid_time?: number | null;
  reject_reason: string | null;
  created_by: string | null;
  created_at: number;
  updated_at: number;
}

/**
 * Order detail component ref interface
 */
export interface OrderDetailRef {
  handleOpen: (order: Order | GroupOrder) => void;
}

export interface OrderItem extends Order {
  resource_pack_instance_id: string | null;
  source_type: 'resource_pack' | 'package_plan';
  /** OrderResponse channels documented for direct and SSO orders. */
  source_channel: 'direct' | 'sso';
  source_id: string | null;
}
export interface GroupOrder {
  order_no: string;
  status: 'pending' | 'approved' | 'rejected';
  order_count: number;
  payable_amount: string;
  payment_method: 'bank_transfer' | 'alipay' | 'wechat_pay';
  pay_txn_id: string;
  payer: string;
  pay_time: number;
  remarks: string | null;
  orders: OrderItem[];
}