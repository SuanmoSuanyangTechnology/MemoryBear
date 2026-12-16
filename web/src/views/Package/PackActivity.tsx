import { useEffect, useState } from 'react'
import { Alert, Button, Drawer, Flex, Select, Table, Tabs, Typography } from 'antd'
import { useTranslation } from 'react-i18next'
import { getPackInstances, getCreditRecords } from '@/api/package'
import { formatDateTime } from '@/utils/format'
import { durationUnit, lineAmount } from './billing'
import type { PackInstance, CreditRecord } from './types'

type Page<T> = { items: T[]; page: { total: number }; summary?: { total_amount: string | number } }
const date = (value?: number) => (value ? formatDateTime(value) : '—')
const money = (value?: string | number | null) => (value == null ? '—' : '¥' + Number(value).toFixed(2))

export default function PackActivity({ admin }: { admin: boolean }) {
  const { t, i18n } = useTranslation()
  const [open, setOpen] = useState(false)
  const [tab, setTab] = useState('packs')
  const [filter, setFilter] = useState('all')
  const [page, setPage] = useState(1)
  const [packs, setPacks] = useState<Page<PackInstance>>()
  const [records, setRecords] = useState<Page<CreditRecord>>()
  const [retry, setRetry] = useState(0)
  const [failed, setFailed] = useState(false)
  const [loading, setLoading] = useState(false)
  const ledger = admin && tab === 'ledger'
  useEffect(() => {
    if (!open) return
    let active = true
    setLoading(true)
    setFailed(false)
    setPacks(undefined)
    setRecords(undefined)
    const request = ledger ? getCreditRecords(page, 10, filter) : getPackInstances(page, 10)
    request
      .then((res) => {
        if (!active) return
        if (ledger) setRecords(res as Page<CreditRecord>)
        else setPacks(res as Page<PackInstance>)
      })
      .catch(() => {
        if (active) setFailed(true)
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [ledger, filter, page, open, retry])
  const pagination = {
    current: page,
    pageSize: 10,
    total: (ledger ? records : packs)?.page?.total ?? 0,
    onChange: setPage,
    showSizeChanger: false,
  }
  return (
    <>
      <Button
        onClick={() => {
          setOpen(true)
          setTab('packs')
          setPage(1)
        }}
      >
        {t('package.myPacks')}
      </Button>
      <Drawer open={open} onClose={() => setOpen(false)} width={1000} title={t('package.myPacks')}>
        {admin && (
          <Tabs
            activeKey={tab}
            onChange={(key) => {
              setTab(key)
              setPage(1)
            }}
            items={[
              { key: 'packs', label: t('package.myPacks') },
              { key: 'ledger', label: t('package.ledger') },
            ]}
          />
        )}
        {failed && (
          <Alert
            showIcon
            type="error"
            message={t('package.loadFailure')}
            action={<Button onClick={() => setRetry((n) => n + 1)}>{t('package.retryLoad')}</Button>}
          />
        )}
        {ledger ? (
          <>
            <Flex className="rb:mb-4!" align="center" gap={16}>
              <Select
                value={filter}
                style={{ width: 200 }}
                onChange={(value) => {
                  setFilter(value)
                  setPage(1)
                }}
                options={['all', 'gift', 'recharge', 'resource_pack_credit'].map((value) => ({
                  value,
                  label: t(
                    'package.' +
                      (value === 'all' ? 'allRecords' : value === 'resource_pack_credit' ? 'creditPack' : value)
                  ),
                }))}
              />
              {records?.summary && (
                <span>
                  {t('package.totalAmount')} {money(records.summary.total_amount)}
                </span>
              )}
            </Flex>
            <Table<CreditRecord>
              loading={loading}
              rowKey="id"
              scroll={{ x: 960 }}
              pagination={pagination}
              dataSource={records?.items ?? []}
              columns={[
                { title: t('pricing.created_at'), dataIndex: 'created_at', width: 175, render: date },
                {
                  title: t('package.source'),
                  width: 140,
                  render: (_, row) => row.record_type_label || row.record_type,
                },
                { title: t('package.recordAmount'), dataIndex: 'amount', width: 120, render: money },
                {
                  title: t('package.recordStatus'),
                  dataIndex: 'status',
                  width: 100,
                  render: (status) => t('package.' + status, { defaultValue: status }),
                },
                { title: t('pricing.remark'), dataIndex: 'remark' },
                {
                  title: t('package.instance'),
                  width: 200,
                  render: (_, row) =>
                    row.resource_pack_instance_id ? (
                      <Typography.Text copyable>{row.resource_pack_instance_id}</Typography.Text>
                    ) : (
                      '—'
                    ),
                },
              ]}
            />
          </>
        ) : (
          <Table<PackInstance>
            loading={loading}
            rowKey="resource_pack_instance_id"
            scroll={{ x: 1080 }}
            pagination={pagination}
            dataSource={packs?.items ?? []}
            columns={[
              {
                title: t('package.itemName'),
                width: 210,
                render: (_, row) => (
                  <>
                    {i18n.language.startsWith('en') ? row.name_en : row.name_zh}
                    <div>
                      <Typography.Text type="secondary" copyable={{ text: row.resource_pack_instance_id }}>
                        {row.resource_pack_instance_id.slice(0, 8)}…
                      </Typography.Text>
                    </div>
                  </>
                ),
              },
              { title: t('package.buyQuantity'), dataIndex: 'quantity', width: 100 },
              {
                title: t('package.duration'),
                width: 120,
                render: (_, row) =>
                  row.duration_multiplier == null
                    ? '—'
                    : row.duration_multiplier + ' ' + t('package.' + durationUnit(row.billing_cycle)),
              },
              {
                title: t('package.creditUnit'),
                width: 130,
                render: (_, row) => (row.kind === 'credit' ? money(row.credit_amount) : '—'),
              },
              {
                title: t('package.creditTotal'),
                width: 135,
                render: (_, row) =>
                  row.kind === 'credit' && row.credit_amount != null
                    ? money(lineAmount(row.credit_amount, row.quantity, 1))
                    : '—',
              },
              { title: t('package.start'), dataIndex: 'started_at', render: date },
              {
                title: t('package.expiresAt'),
                dataIndex: 'expired_at',
                render: (value) => (value === null ? t('package.permanent') : date(value)),
              },
            ]}
          />
        )}
      </Drawer>
    </>
  )
}
