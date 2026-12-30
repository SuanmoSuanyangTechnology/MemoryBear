/*
 * @Author: ZhaoYing 
 * @Date: 2026-02-03 17:35:49 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-07-20 10:35:25
 */
/**
 * Order | GroupOrder Detail Component
 * Modal displaying detailed order information including payment details
 */

import { OrderCredits } from '../orderDisplay'
import { orderDetail, orderLines } from '../orders'
import { money } from '../../Package/billing'
import { forwardRef, useRef, useImperativeHandle, useState, useMemo } from 'react';
import { Alert, Button, Spin, Descriptions, type DescriptionsProps } from 'antd';
import { useTranslation } from 'react-i18next';
import dayjs from 'dayjs';

import type { Order, GroupOrder, OrderDetailRef } from '../types'
import RbModal from '@/components/RbModal'
import { STATUS } from '../constant';
import { getOrderDetail } from '@/api/package'
import { formatDateTime } from '@/utils/format';

interface OrderDetailProps {
  getProductName: (order: Order | GroupOrder) => string;
}

const OrderDetail = forwardRef<OrderDetailRef, OrderDetailProps>(({ getProductName }, ref) => {
  const { t } = useTranslation();
  const [visible, setVisible] = useState(false);
  const [data, setData] = useState<Order | GroupOrder | null>(null)

  const [failed, setFailed] = useState(false)
  const selected = useRef<Order | GroupOrder | null>(null)
  const requestId = useRef(0)
  /** Close modal */
  const handleClose = () => {
    ++requestId.current
    selected.current = null
    setVisible(false);
  };

  const loadDetail = (order: Order | GroupOrder) => {
    const current = ++requestId.current
    setFailed(false)
    setData(null)
    const orderId = orderLines(order)[0]?.id
    if (!orderId) {
      setFailed(true)
      return
    }
    getOrderDetail(orderId)
      .then(res => {
        if (current !== requestId.current) return
        if (!res || !orderLines(res).length) {
          setFailed(true)
          return
        }
        setData(orderDetail(order, res))
      }).catch(() => { if (current === requestId.current) setFailed(true) })
  };

  const handleOpen = (order: Order | GroupOrder) => {
    selected.current = order
    setVisible(true)
    loadDetail(order)
  }

  /** Format order information items */
  const formatItems = useMemo(() => {
    if (!data) return []
    const first = orderLines(data)[0]
    const status = STATUS[data.status]
    const items: DescriptionsProps['items'] = [
      {
        key: 'order_no',
        label: t('pricing.order_no'),
        children: data.order_no || '-'
      },
      {
        key: 'business_type',
        label: t('pricing.business_type'),
        children: first?.business_type ? t(`pricing.${first.business_type}`) : '-'
      },
      {
        key: 'status',
        label: t('pricing.status'),
        children: <span className={data.status === 'rejected' ? 'rb:text-[#FF5D34]' : ''}>
          {status?.key ? t(`pricing.${status.key}`) : t('package.unknownStatus')}
        </span>
      },
      {
        key: 'package_snapshot',
        label: t('pricing.package_snapshot'),
        children: getProductName(data)
      },
      {
        key: 'credit',
        label: t('package.creditDueAndState'),
        children: <OrderCredits data={data} />
      },
      {
        key: 'payable_amount',
        label: t('pricing.payable_amount'),
        children: money(data.payable_amount)
      },
      {
        key: 'created_at',
        label: t('pricing.created_at'),
        children: first?.created_at ? formatDateTime(first.created_at) : '-'
      }
    ]
    return items
  }, [data, t, getProductName])

  /** Format payment voucher items */
  const formatPayItems = useMemo(() => {
    if (!data) return []
    const items: DescriptionsProps['items'] = [
      {
        key: 'payer',
        label: t('pricing.payer'),
        children: data.payer || '-'
      },
      {
        key: 'pay_txn_id',
        label: t('pricing.pay_txn_id'),
        children: data.pay_txn_id || '-'
      },
      {
        key: 'pay_time',
        label: t('pricing.transferDate'),
        children: data.pay_time ? dayjs(data.pay_time).format('YYYY-MM-DD HH:mm:ss') : '—'
      },
    ]
    return items
  }, [data, t])

  /** Expose methods to parent component */
  useImperativeHandle(ref, () => ({
    handleOpen,
    handleClose
  }));

  return (
    <RbModal
      title={t('pricing.orderDetail')}
      open={visible}
      footer={null}
      onCancel={handleClose}
      width={600}
    >
      {failed && (
        <Alert
          type="error"
          showIcon
          message={t('package.loadFailure')}
          action={
            <Button onClick={() => selected.current && loadDetail(selected.current)}>
              {t('package.retryLoad')}
            </Button>
          }
        />
      )}
      {!failed && !data && <Spin />}
      {data && <Descriptions
        title={t('pricing.orderInfo')}
        column={1}
        items={formatItems as DescriptionsProps['items']}
        classNames={{ label: 'rb:w-50 rb:text-[#5B6167]!', title: 'rb:font-medium! rb:text-[#5B6167]!' }}
      />}
      {data && <Descriptions
        title={t('pricing.paymentVoucher')}
        column={1}
        items={formatPayItems as DescriptionsProps['items']}
        classNames={{ label: 'rb:w-50 rb:text-[#5B6167]!', title: 'rb:font-medium! rb:text-[#5B6167]!' }}
        className="rb:mt-6!"
      />}
    </RbModal>
  );
});

export default OrderDetail;
