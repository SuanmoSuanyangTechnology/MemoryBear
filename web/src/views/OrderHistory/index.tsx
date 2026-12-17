/*
 * @Author: ZhaoYing 
 * @Date: 2026-02-03 17:35:41 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-08-14 17:17:46
 */
/**
 * Order History Page
 * Displays order list with filtering by status, product type, and time range
 * Supports order detail viewing
 */

import React, { useCallback, useMemo, useRef, useState, useEffect } from 'react';
import { Button, Space, Select, Flex } from 'antd';
import { useTranslation } from 'react-i18next';
import type { ColumnsType } from 'antd/es/table';
import { useLocation } from 'react-router-dom';

import Table, { type TableRef } from '@/components/Table'
import StatusTag from '@/components/StatusTag'
import { formatDateTime } from '@/utils/format';
import type { Order, GroupOrder, OrderDetailRef, Query } from './types'
import OrderDetail from './components/OrderDetail'
import { orderListUrl } from '@/api/package'
import { useI18n } from '@/store/locale'
import { productName } from './productName'
import { OrderCredits } from './orderDisplay'
import { STATUS } from './constant'
import { orderLines } from './orders'
import { money } from '../Package/billing'

const OrderHistory: React.FC = () => {
  const { t } = useTranslation();
  const { language } = useI18n()
  const location = useLocation();
  const orderDetailRef = useRef<OrderDetailRef>(null)
  const tableRef = useRef<TableRef>(null);
  const [query, setQuery] = useState<Query>({
    status: null,
    product_type: null,
    business_type: null,
  } as Query)

  const productTypeOptions = [
    { label: t('pricing.allType'), value: null },
    { label: t('package.saas_personal'), value: 'saas_personal' },
    { label: t('package.commercial_deployment'), value: 'commercial_deployment' },
    { label: t('package.resource_pack'), value: 'resource_pack' },
  ]

  const businessTypeOptions = [
    { label: t('pricing.allBusinessType'), value: null },
    { label: t('pricing.purchase'), value: 'purchase' },
    { label: t('pricing.renewal'), value: 'renewal' },
    { label: t('pricing.upgrade'), value: 'upgrade' },
    { label: t('pricing.downgrade'), value: 'downgrade' },
    { label: t('pricing.recharge'), value: 'recharge' },
    { label: t('pricing.free'), value: 'free' }
  ]

  useEffect(() => {
    if (location.state) {
      setQuery(location.state || {})
    }
  }, [location.state])

  /** Handle status filter change */
  const handleChangeStatus = (value: string) => {
    if (value !== query.status) {
      setQuery(prev => ({
        ...prev,
        status: value
      }))
    }
  }
  /** Handle product type filter change */
  const handleChangeType = (value: string) => {
    if (value !== query.product_type) {
      setQuery(prev => ({
        ...prev,
        product_type: value
      }))
    }
  }
  const handleChangeBusinessType = (value: string) => {
    if (value !== query.business_type) {
      setQuery(prev => ({
        ...prev,
        business_type: value
      }))
    }
  }

  const getProductName = useCallback(
    (data: Order | GroupOrder) => productName(data, t, language === 'en'),
    [t, language]
  )

  /** Table column configuration */
  const columns = useMemo<ColumnsType<Order | GroupOrder>>(() => [
    {
      title: t('pricing.order_no'),
      dataIndex: 'order_no',
      key: 'order_no',
      fixed: 'left',
    },
    {
      title: t('pricing.package_snapshot'),
      dataIndex: 'package_snapshot',
      key: 'package_snapshot',
      render: (_, record) => getProductName(record)
    },
    {
      title: t('package.creditDueAndState'),
      key: 'credit',
      width: 200,
      render: (_, record) => <OrderCredits data={record} />,
    },
    {
      title: t('pricing.payable_amount'),
      dataIndex: 'payable_amount',
      key: 'payable_amount',
      render: money,
    },
    {
      title: t('pricing.status'),
      dataIndex: 'status',
      key: 'status',
      render: (status: Order['status']) => {
        const info = STATUS[status]
        return <StatusTag status={info?.status ?? 'default'} text={info?.key ? t(`pricing.${info.key}`) : t('package.unknownStatus')} />
      }
    },
    {
      title: t('pricing.business_type'),
      dataIndex: 'business_type',
      key: 'business_type',
      render: (_, record) => {
        const type = orderLines(record)[0]?.business_type
        return type ? t(`pricing.${type}`) : '—'
      }
    },
    {
      title: t('pricing.pay_time'),
      dataIndex: 'pay_time',
      key: 'pay_time',
      render: (payTime) => payTime ? formatDateTime(payTime, 'YYYY-MM-DD HH:mm:ss') : '—'
    },
    {
      title: t('common.operation'),
      key: 'action',
      fixed: 'right',
      render: (_, record) => (
        <Space size="large">
          <Button
            type="link"
            onClick={() => orderDetailRef.current?.handleOpen(record)}
          >
            {t(`common.viewDetail`)}
          </Button>
        </Space>
      ),
    },
  ], [t, getProductName])

  return (
    <Flex vertical gap={12} className="rb:h-full! rb:overflow-hidden! rb:bg-white rb:rounded-lg rb:pt-3! rb:px-3!">
      <Flex gap={10}>
        {/* Filter by order status */}
        <Select
          value={query.status}
          placeholder={t('common.select')}
          options={[
            { label: t('pricing.allStatus'), value: null },
            ...(Object.keys(STATUS) as Array<keyof typeof STATUS>).map(status => ({
              value: status,
              label: t(`pricing.${STATUS[status].key}`)
            }))
          ]}
          className="rb:w-40"
          onChange={handleChangeStatus}
        />
        {/* Filter by business type */}
        <Select
          value={query.business_type}
          placeholder={t('common.select')}
          options={businessTypeOptions}
          className="rb:w-40"
          onChange={handleChangeBusinessType}
        />
        {/* Filter by product type */}
        <Select
          value={query.product_type}
          placeholder={t('common.select')}
          options={productTypeOptions}
          className="rb:w-40"
          onChange={handleChangeType}
        />
      </Flex>
      <Table<Order | GroupOrder, Query>
        ref={tableRef}
        apiUrl={orderListUrl}
        apiParams={query}
        columns={columns}
        rowKey="order_no"
        fillHeight={true}
      />

      <OrderDetail ref={orderDetailRef}
        getProductName={getProductName}
      />
    </Flex>
  );
};

export default OrderHistory;
