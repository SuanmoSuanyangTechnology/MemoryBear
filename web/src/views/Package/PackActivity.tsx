import { useMemo, useState } from 'react'
import { Alert, Button, Drawer, Flex, Select, Tabs, Typography } from 'antd'
import { useTranslation } from 'react-i18next'
import Table from '@/components/Table'
import { packInstancesUrl, creditRecordsUrl } from '@/api/package'
import { formatDateTime } from '@/utils/format'
import { durationUnit, lineAmount, money } from './billing'
import type { PackInstance, CreditRecord, PackPage } from './types'

const date = (value?: number) => (value ? formatDateTime(value) : '—')
const pagination = { pagesize: 10 }

function useTableRetry() {
  const { t } = useTranslation()
  const [retry, setRetry] = useState<() => void>()
  const clearError = () => setRetry(undefined)
  const showError = (reload: () => void) => setRetry(() => reload)
  const error = retry && (
    <Alert
      showIcon
      type="error"
      message={t('package.loadFailure')}
      action={<Button onClick={() => { clearError(); retry() }}>{t('package.retryLoad')}</Button>}
    />
  )
  return { error, showError, clearError }
}

function CreditLedger() {
  const { t } = useTranslation()
  const [filter, setFilter] = useState('all')
  const [total, setTotal] = useState<string | number>()
  const { error, showError, clearError } = useTableRetry()
  const params = useMemo(() => filter === 'all' ? {} : { record_type: filter }, [filter])
  return (
    <>
      <Flex className="rb:mb-4!" align="center" gap={16}>
        <Select
          value={filter}
          className="rb:w-50"
          onChange={(value) => {
            setFilter(value)
            setTotal(undefined)
            clearError()
          }}
          options={[
            { value: 'all', label: t('package.allRecords') },
            { value: 'gift', label: t('package.gift') },
            { value: 'recharge', label: t('package.recharge') },
            { value: 'resource_pack_credit', label: t('package.creditPack') },
          ]}
        />
        {total != null && <span>{t('package.totalAmount')} {money(total)}</span>}
      </Flex>
      {error}
      <Table<CreditRecord>
        key={filter}
        apiUrl={creditRecordsUrl}
        apiParams={params}
        rowKey="id"
        scrollX={960}
        pagination={pagination}
        onLoad={(res: { summary?: { total_amount: string | number } }) => {
          clearError()
          setTotal(res.summary?.total_amount)
        }}
        onLoadError={(reload) => {
          setTotal(undefined)
          showError(reload)
        }}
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
  )
}

function PackInstances() {
  const { t, i18n } = useTranslation()
  const { error, showError, clearError } = useTableRetry()
  const fallbackKeys = useMemo(() => new WeakMap<PackInstance, string>(), [])
  return (
    <>
      {error}
      <Table<PackInstance>
        apiUrl={packInstancesUrl}
        rowKey={(row) => row.resource_pack_instance_id || row.id || fallbackKeys.get(row)!}
        scrollX={1080}
        pagination={pagination}
        onLoad={({ items, page }: PackPage<PackInstance>) => {
          clearError()
          items.forEach((item, index) => {
            if (!item.resource_pack_instance_id && !item.id) fallbackKeys.set(item, `missing-${page.page}-${index}`)
          })
        }}
        onLoadError={showError}
        columns={[
          {
            title: t('package.itemName'),
            width: 210,
            render: (_, row) => (
              <>
                {i18n.language.startsWith('en') ? row.name_en : row.name_zh}
                <div>
                  {row.resource_pack_instance_id ? (
                    <Typography.Text type="secondary" copyable={{ text: row.resource_pack_instance_id }}>
                      {row.resource_pack_instance_id.slice(0, 8)}…
                    </Typography.Text>
                  ) : '—'}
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
                : t('package.duration_' + durationUnit(row.billing_cycle), { count: row.duration_multiplier }),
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
                ? money(lineAmount(row.credit_amount, row.quantity))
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
    </>
  )
}

export default function PackActivity({ admin }: { admin: boolean }) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  return (
    <>
      <Button onClick={() => setOpen(true)}>{t('package.myPacks')}</Button>
      <Drawer open={open} onClose={() => setOpen(false)} width={1000} title={t('package.myPacks')}>
        {open && (admin ? (
          <Tabs
            items={[
              { key: 'packs', label: t('package.myPacks'), children: <PackInstances /> },
              { key: 'ledger', label: t('package.ledger'), children: <CreditLedger /> },
            ]}
          />
        ) : (
          <PackInstances />
        ))}
      </Drawer>
    </>
  )
}
