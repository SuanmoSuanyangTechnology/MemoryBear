import { useEffect, useState } from 'react'
import { Alert, Button, Empty, Flex, InputNumber, Spin, App, Popconfirm } from 'antd'
import { useNavigate } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import clsx from 'clsx'
import { CheckCircleFilled, MinusOutlined, PlusOutlined } from '@ant-design/icons'
import { getResourcePacks } from '@/api/package'
import { getQuotaUsage } from '@/api/user'
import PackageIcon from './PackageIcon'
import type { CartItem, ResourcePack, ResourceUsageItem } from './types'
import { getUnit, billingUnits, MAX_QUANTITY, MAX_YEARS, CART_LIMITS } from './constant'
import {
  cartPrice,
  clampCount,
  countPacks,
  durationUnit,
  lineAmount,
  money,
  maxDuration,
  grantLabel,
  withinLimits,
} from './billing'

const MAX_CATALOG_PAGES = 50
const PAGE_SIZE = 100

export default function ResourcePackage() {
  const { t, i18n } = useTranslation()
  const navigate = useNavigate()
  const en = i18n.language.startsWith('en')
  const [packs, setPacks] = useState<ResourcePack[]>([])
  const { message } = App.useApp()
  const [usage, setUsage] = useState<Record<string, ResourceUsageItem>>({})
  const [usageFailed, setUsageFailed] = useState(false)
  const [usageRetry, setUsageRetry] = useState(0)
  const [selectedId, setSelectedId] = useState('')
  const [tierId, setTierId] = useState('')
  const [quantity, setQuantity] = useState(1)
  const [duration, setDuration] = useState(1)
  const [cart, setCart] = useState<CartItem[]>([])
  const [failed, setFailed] = useState(false)
  const [cartOpen, setCartOpen] = useState(false)
  const [loading, setLoading] = useState(true)
  const [requestKey, setRequestKey] = useState(0)

  useEffect(() => {
    let active = true
    setFailed(false)
    setLoading(true)
    async function loadPacks() {
      const rows: ResourcePack[] = []
      const seen = new Set<string>()
      for (let page = 1; active && page <= MAX_CATALOG_PAGES; page++) {
        const result = (await getResourcePacks({ page, pagesize: PAGE_SIZE })) as {
          items: ResourcePack[]
          page?: { hasnext: boolean }
        }
        if (!active) return
        const fresh = result.items.filter((item) => !seen.has(item.id))
        if (!fresh.length && result.page?.hasnext) throw new Error('Resource pack pagination did not advance')
        fresh.forEach((item) => seen.add(item.id))
        rows.push(
          ...fresh.filter(
            (p) => p.status !== false && p.tiers?.length && (!p.kind || ['credit', 'quota'].includes(p.kind))
          )
        )
        if (!result.page?.hasnext) break
        if (page === MAX_CATALOG_PAGES) throw new Error('Resource pack page limit exceeded')
      }
      if (!active) return
      setPacks(rows)
      setSelectedId(rows[0]?.id ?? '')
      setTierId(rows[0]?.tiers[0]?.tier_id ?? '')
    }
    loadPacks()
      .catch(() => {
        if (active) setFailed(true)
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [requestKey])

  useEffect(() => {
    let active = true
    setUsageFailed(false)
    getQuotaUsage()
      .then((data) => {
        if (!data || typeof data !== 'object') throw new Error('Invalid quota response')
        if (active) setUsage(data as Record<string, ResourceUsageItem>)
      })
      .catch(() => {
        if (active) setUsageFailed(true)
      })
    return () => {
      active = false
    }
  }, [usageRetry])
  const pack = packs.find((item) => item.id === selectedId)
  const tier = pack?.tiers.find((item) => item.tier_id === tierId) ?? pack?.tiers[0]
  const cycle = tier?.billing_cycle
  const durationMax = maxDuration(cycle)
  const add = () => {
    if (!pack || !tier) return
    const next = [...cart.filter((item) => item.pack.id !== pack.id), { pack, tier, quantity, duration }]
    if (!withinLimits(next)) {
      message.warning(t('package.cartLimit', CART_LIMITS))
      return
    }
    setCart(next)
    message.success(t('package.cartUpdated'))
  }
  const go = () => navigate('/order-pay', { state: { cart, jumpFrom: '/pricing' } })
  const selectPack = (item: ResourcePack) => {
    const firstTier = item.tiers?.[0]
    if (!firstTier) return
    const saved = cart.find((row) => row.pack.id === item.id)
    setSelectedId(item.id)
    setTierId(saved?.tier.tier_id ?? firstTier.tier_id)
    setQuantity(saved?.quantity ?? 1)
    setDuration(saved?.duration ?? 1)
  }
  const update = (row: CartItem, patch: Partial<Pick<CartItem, 'quantity' | 'duration'>>) => {
    setCart((rows) => rows.map((item) => (item === row ? { ...item, ...patch } : item)))
    if (row.pack.id === pack?.id && row.tier.tier_id === tier?.tier_id) {
      if (patch.quantity) setQuantity(patch.quantity)
      if (patch.duration) setDuration(patch.duration)
    }
  }
  return (
    <Flex vertical gap={14} className="rb:flex-1 rb:min-h-0 rb:overflow-y-auto">
      <Flex wrap gap={12} justify="space-between" align="center">
        <div>
          <h2 className="rb:m-0 rb:text-lg rb:font-semibold">{t('package.resourcePackTitle')}</h2>
          <p className="rb:mb-0 rb:mt-1 rb:text-sm rb:text-[#737780]">{t('package.resourcePackDesc')}</p>
        </div>
      </Flex>
      {failed && (
        <Alert
          type="error"
          showIcon
          message={t('package.loadFailure')}
          action={
            <Button size="small" onClick={() => setRequestKey((x) => x + 1)}>
              {t('package.retryLoad')}
            </Button>
          }
        />
      )}
      {loading ? (
        <Spin className="rb:m-auto" />
      ) : packs.length > 0 ? (
        <Flex gap={14} className="rb:min-h-[380px] rb:flex-1 rb:max-md:flex-col! rb:max-md:min-h-[600px]">
          <Flex
            vertical
            gap={8}
            className="rb:w-64 rb:max-md:w-full rb:max-md:max-h-32 rb:shrink-0 rb:overflow-auto rb:pr-1!"
          >
            {packs.map((item) => {
              const active = item.id === selectedId
              return (
                <button
                  type="button"
                  aria-pressed={active}
                  key={item.id}
                  onClick={() => {
                    if (!active) selectPack(item)
                  }}
                  className={clsx(
                    'rb:flex rb:w-full rb:cursor-pointer rb:items-center rb:gap-3 rb:rounded-lg rb:p-3 rb:text-left rb:transition-colors rb:focus-visible:outline-2 rb:focus-visible:outline-[#155EEF]',
                    active
                      ? 'rb:border rb:border-[#171719] rb:bg-[#171719] rb:text-white'
                      : 'rb:border rb:border-[#E5E7EB] rb:bg-white rb:hover:border-[#155EEF]'
                  )}
                >
                  <PackageIcon
                    iconKey={
                      item.kind === 'credit'
                        ? 'model'
                        : billingUnits.find((unit) => unit.key === item.billing_units[0])?.icon ?? 'space'
                    }
                    color={active ? '#fff' : '#155EEF'}
                  />
                  <span className="rb:min-w-0 rb:flex-1 rb:truncate">
                    {en ? item.name_en : item.name_zh}
                    <span className="rb:block rb:text-xs rb:opacity-65">
                      {item.kind === 'credit' ? t('package.creditPack') : t('package.quotaPack')}
                    </span>
                  </span>
                </button>
              )
            })}
          </Flex>
          <Flex
            vertical
            justify="space-between"
            className="rb:min-w-0 rb:flex-1 rb:overflow-y-auto rb:rounded-xl rb:border rb:border-[#E5E7EB] rb:bg-white rb:p-5!"
          >
            <div>
              {pack && (
                <Flex
                  wrap
                  justify="space-between"
                  gap={10}
                  className="rb:mb-5! rb:border-b rb:border-[#E5E7EB] rb:pb-4!"
                >
                  <div>
                    <strong>{en ? pack.name_en : pack.name_zh}</strong>
                    <div className="rb:mt-1 rb:text-xs rb:text-[#737780]">
                      {en ? pack.description_en : pack.description_zh}
                    </div>
                  </div>
                  {pack.kind !== 'credit' && usageFailed && (
                    <Alert
                      type="warning"
                      showIcon
                      message={t('package.quotaUnavailable')}
                      action={<Button size="small" onClick={() => setUsageRetry((n) => n + 1)}>{t('package.retryLoad')}</Button>}
                    />
                  )}
                  {pack.kind !== 'credit' && !usageFailed && (
                    <div className="rb:rounded-lg rb:bg-[#F4F5F7] rb:px-3 rb:py-2 rb:text-sm">
                      {t('package.currentTotalQuota')}{' '}
                      {pack.billing_units
                        .map((key) => {
                          const limit = usage[key]?.limit
                          if (limit === null) return t('package.unlimited')
                          return limit === undefined ? '—' : limit + ' ' + t('package.' + getUnit(key))
                        })
                        .join(' · ')}
                    </div>
                  )}
                </Flex>
              )}
              <div className="rb:mb-2 rb:text-sm rb:font-medium">{t('package.chooseCategory')}</div>
              <div className="rb:grid rb:grid-cols-[repeat(auto-fit,minmax(175px,1fr))] rb:gap-3">
                {pack?.tiers.map((item) => (
                  <button
                    type="button"
                    key={item.tier_id}
                    aria-pressed={item.tier_id === tier?.tier_id}
                    onClick={() => {
                      if (item.tier_id !== tier?.tier_id) {
                        setTierId(item.tier_id)
                        setDuration(1)
                      }
                    }}
                    className={clsx(
                      'rb:relative rb:cursor-pointer rb:rounded-lg rb:border rb:p-4 rb:pr-9 rb:text-left rb:focus-visible:outline-2 rb:focus-visible:outline-[#155EEF]',
                      item.tier_id === tier?.tier_id
                        ? 'rb:border-[#155EEF] rb:bg-[#F5F8FF]'
                        : 'rb:border-[#E5E7EB] rb:hover:border-[#155EEF]'
                    )}
                  >
                    {item.tier_id === tier?.tier_id && (
                      <CheckCircleFilled className="rb:absolute rb:right-3 rb:top-3 rb:text-[#155EEF]!" />
                    )}
                    <strong className="rb:text-lg">{grantLabel(item, 1, t)}</strong>
                    <span className="rb:mt-1 rb:block rb:text-xs rb:text-[#737780]">
                      {t(pack.kind === 'credit' ? 'package.creditUnit' : 'package.perShareQuota')}
                    </span>
                    <span className="rb:mt-3 rb:block rb:text-sm">
                      {t('package.price')}: {money(item.unit_price)} / {t('package.' + item.billing_cycle, { defaultValue: t('package.cycles') })}
                    </span>
                  </button>
                ))}
              </div>
            </div>
            {tier && (
              <Flex
                wrap
                justify="space-between"
                align="end"
                gap={12}
                className="rb:mt-5! rb:border-t rb:border-[#E5E7EB] rb:pt-4!"
              >
                <Flex wrap gap={12}>
                  <label className="rb:text-sm">
                    {t('package.buyQuantity')}{' '}
                    <InputNumber
                      aria-label={t('package.buyQuantity')}
                      value={quantity}
                      min={1}
                      max={MAX_QUANTITY}
                      precision={0}
                      onChange={(value) => setQuantity(clampCount(value, MAX_QUANTITY))}
                    />
                  </label>
                  <label className="rb:text-sm">
                    {t('package.duration')}{' '}
                    <InputNumber
                      aria-label={t('package.duration')}
                      value={duration}
                      min={1}
                      max={durationMax}
                      precision={0}
                      controls={false}
                      style={{ width: 130 }}
                      onChange={(value) => setDuration(clampCount(value, durationMax))}
                      suffix={t('package.' + durationUnit(cycle))}
                    />
                  </label>
                </Flex>
                <Flex align="center" gap={12}>
                  <div className="rb:text-right rb:text-sm">
                    {t('package.added')} {grantLabel(tier, quantity, t)}
                    <strong className="rb:block rb:text-xl">
                      {money(lineAmount(tier.unit_price, quantity, duration))}
                    </strong>
                  </div>
                  <Button
                    type="primary"
                    disabled={
                      !(Number(tier.unit_price) > 0) || (pack?.kind === 'credit' && !(Number(tier.credit_amount) > 0))
                    }
                    onClick={add}
                  >
                    {cart.some((item) => item.pack.id === pack?.id)
                      ? t('package.confirmUpdateCart')
                      : t('package.confirmAddCart')}
                  </Button>
                </Flex>
                {cycle === 'yearly' && (
                  <div className="rb:w-full rb:text-xs rb:text-[#737780]">{t('package.periodLimit', { years: MAX_YEARS })}</div>
                )}
              </Flex>
            )}
          </Flex>
        </Flex>
      ) : (
        !failed && <Empty className="rb:m-auto" description={t('package.noPacks')} />
      )}

      <div className="rb:sticky rb:bottom-0 rb:flex rb:flex-wrap rb:items-center rb:justify-between rb:gap-3 rb:border-t rb:border-[#E5E7EB] rb:bg-white rb:px-2 rb:py-3">
        <button
          type="button"
          disabled={!cart.length}
          aria-expanded={cartOpen}
          className="rb:enabled:cursor-pointer rb:text-sm rb:text-[#5B6167] rb:focus-visible:outline-2"
          onClick={() => setCartOpen((value) => !value)}
        >
          {t('package.packsSelected', { count: cart.length, shares: countPacks(cart) })} · {money(cartPrice(cart))}{' '}
          {cartOpen ? <MinusOutlined /> : <PlusOutlined />}
        </button>
        <Flex gap={8}>
          <Popconfirm
            disabled={!cart.length}
            title={t('package.clearCartConfirm')}
            onConfirm={() => {
              setCart([])
              setCartOpen(false)
            }}
          >
            <Button disabled={!cart.length}>{t('package.clearCart')}</Button>
          </Popconfirm>
          <Button type="primary" disabled={!cart.length || !withinLimits(cart)} onClick={go}>
            {t('package.goToOrder')}
          </Button>
        </Flex>
      </div>
      {cartOpen && cart.length > 0 && (
        <div className="rb:shrink-0 rb:max-h-52 rb:overflow-auto rb:border-t rb:border-[#E5E7EB] rb:bg-white rb:p-3">
          {!withinLimits(cart) && <Alert type="error" message={t('package.cartLimit', CART_LIMITS)} />}
          {cart.map((item) => (
            <Flex
              key={item.pack.id}
              wrap
              gap={10}
              align="center"
              justify="space-between"
              className="rb:border-b rb:border-[#E5E7EB] rb:py-2!"
            >
              <span className="rb:flex-1 rb:text-sm">
                {en ? item.pack.name_en : item.pack.name_zh} · {grantLabel(item.tier, item.quantity, t)} ·{' '}
                {item.quantity} {t('package.packShares')} × {item.duration}{' '}
                {t('package.' + durationUnit(item.tier.billing_cycle))}
              </span>
              <InputNumber
                min={1}
                max={MAX_QUANTITY}
                value={item.quantity}
                aria-label={t('package.buyQuantity')}
                precision={0}
                onChange={(v) => update(item, { quantity: clampCount(v, MAX_QUANTITY) })}
              />
              <InputNumber
                min={1}
                max={maxDuration(item.tier.billing_cycle)}
                value={item.duration}
                aria-label={t('package.duration')}
                addonAfter={t('package.' + durationUnit(item.tier.billing_cycle))}
                precision={0}
                onChange={(v) => update(item, { duration: clampCount(v, maxDuration(item.tier.billing_cycle)) })}
              />
              <strong>{money(lineAmount(item.tier.unit_price, item.quantity, item.duration))}</strong>
              <Button danger onClick={() => setCart((rows) => rows.filter((row) => row.pack.id !== item.pack.id))}>
                {t('common.delete')}
              </Button>
            </Flex>
          ))}
        </div>
      )}
    </Flex>
  )
}
