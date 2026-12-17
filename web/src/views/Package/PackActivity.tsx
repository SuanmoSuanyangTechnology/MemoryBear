import { useEffect, useState } from 'react'
import { Alert, Button, Drawer, Flex, Select, Table, Tabs, Typography } from 'antd'
import { useTranslation } from 'react-i18next'
import { getPackInstances, getCreditRecords } from '@/api/package'
import { formatDateTime } from '@/utils/format'
import { durationUnit, lineAmount, money } from './billing'
import type { PackInstance, CreditRecord, PackPage } from './types'

type PackRow = PackInstance & { rowKey: string }
const date = (value?: number) => (value ? formatDateTime(value) : '—')
const PAGE_SIZE = 10

export default function PackActivity({ admin }: { admin: boolean }) {
  const { t, i18n } = useTranslation()
  const [open, setOpen] = useState(false)
  const [tab, setTab] = useState('packs')
  const [filter, setFilter] = useState('all')
  const [packPage, setPackPage] = useState(1)
  const [ledgerPage, setLedgerPage] = useState(1)
  const [packs, setPacks] = useState<PackPage<PackRow>>()
  const [records, setRecords] = useState<Awaited<ReturnType<typeof getCreditRecords>>>()
  const [retry, setRetry] = useState(0)
  const [failed, setFailed] = useState(false)
  const [loading, setLoading] = useState(false)
  const ledger = admin && tab === 'ledger'
  const page = ledger ? ledgerPage : packPage
  const recordType = ledger && filter !== 'all' ? filter : undefined
  useEffect(() => {
    if (!open) return
    let active = true
    setLoading(true)
    setFailed(false)
    async function loadPage() {
      if (ledger) {
        const result = await getCreditRecords(page, PAGE_SIZE, recordType)
        if (active) setRecords(result)
        return
      }
      const result = await getPackInstances(page, PAGE_SIZE)
      if (!active) return
      const items = result.items.map((row, index) => ({
        ...row,
        rowKey: row.resource_pack_instance_id || row.id || `missing-${page}-${index}`,
      }))
      setPacks({ ...result, items })
    }
    loadPage()
      .catch(() => {
        if (!active) return
        if (ledger) setRecords(undefined)
        else setPacks(undefined)
        setFailed(true)
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [ledger, recordType, page, open, retry])
  const pagination = {
    current: page,
    pageSize: PAGE_SIZE,
    total: (ledger ? records : packs)?.page?.total ?? 0,
    onChange: ledger ? setLedgerPage : setPackPage,
    showSizeChanger: false,
  }
  return (
    <>
      <Button
        onClick={() => {
          setOpen(true)
          setTab('packs')
          setPackPage(1)
          setLedgerPage(1)
          setFilter('all')
          setFailed(false)
          setRecords(undefined)
          setPacks(undefined)
        }}
      >
        {t('package.myPacks')}
      </Button>
      <Drawer open={open} onClose={() => setOpen(false)} width={1000} title={t('package.myPacks')}>
        {admin && (
          <Tabs
            activeKey={tab}
            onChange={setTab}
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
                  setLedgerPage(1)
                }}
                options={[
                  { value: 'all', label: t('package.allRecords') },
                  { value: 'gift', label: t('package.gift') },
                  { value: 'recharge', label: t('package.recharge') },
                  { value: 'resource_pack_credit', label: t('package.creditPack') },
                ]}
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
          <Table<PackRow>
            loading={loading}
            rowKey="rowKey"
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
        )}
      </Drawer>
    </>
  )
}
