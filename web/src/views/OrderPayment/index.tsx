import { useEffect, useRef, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { Alert, App, Button, DatePicker, Drawer, Empty, Flex, Form, Input, InputNumber, Spin, Typography } from 'antd'
import { CheckCircleFilled } from '@ant-design/icons'
import { useTranslation } from 'react-i18next'
import dayjs, { type Dayjs } from 'dayjs'
import { submitOrder, getPackageList, upgradePackagePreview } from '@/api/package'
import type { Package, CartItem } from '@/views/Package/types'
import { billingUnits, CART_LIMITS, MAX_QUANTITY, MAX_PLAN_CYCLES } from '@/views/Package/constant'
import {
  lineAmount,
  money,
  renewalExpiry,
  cartPrice,
  countPacks,
  clampCount,
  durationUnit,
  maxDuration,
  orderItems,
  withinLimits,
  grantLabel,
  planCredit,
  itemPrice,
} from '@/views/Package/billing'
import { useSubscription } from '@/store/subscription'
import type { UpgradePreview, OrderForm } from './types'
import { UnitWrapper } from '@/views/Package'
import corporateImg from '@/assets/images/order/corporate.svg'
import { useUser } from '@/store/user'
import { beginCheckout, isDefiniteRejection, markPending, pendingOrder } from './submission'

const sectionClass = 'rb:overflow-hidden rb:rounded-[14px] rb:border rb:border-[#e5e7eb] rb:bg-white'
const headingClass = 'rb:flex rb:items-center rb:gap-2.5 rb:m-0 rb:px-5 rb:py-4 rb:bg-[#f8f9fc] rb:text-[15px] rb:font-semibold rb:border-b rb:border-[#eee]'
const stepClass = 'rb:grid rb:place-items-center rb:size-5 rb:rounded-full rb:bg-[#171719] rb:text-white rb:text-xs'
const bodyClass = 'rb:py-[18px] rb:px-5 rb:max-[861px]:p-3.5 rb:wrap-anywhere'
const entryClass = 'rb:flex rb:max-[861px]:flex-wrap rb:gap-3 rb:justify-between rb:items-center rb:mb-3.5 rb:text-right rb:text-[13px] rb:[&>span:first-child]:text-[#60646c] rb:[&>span:first-child]:text-left rb:[&>span:first-child]:shrink-0'
const lineClass = 'rb:grid rb:grid-cols-2 rb:min-[861px]:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)_102px_112px_minmax(86px,1fr)] rb:gap-2.5 rb:items-center rb:border-b rb:border-[#eee] rb:px-4 rb:wrap-anywhere rb:[&>*:last-child]:text-right rb:max-[861px]:[&>*:last-child]:col-span-full rb:[&_.ant-input-number-affix-wrapper]:w-full rb:[&_.ant-input-number-affix-wrapper]:min-w-0'

const paymentInfo = {
  receivingEntity: '上海算模算样科技有限公司',
  bankName: '交通银行上海同济支行',
  bankAccountNumber: '3100 6634 4013 0082 44111',
}

type Voucher = { pay_txn_id?: string; payer?: string; pay_time?: Dayjs; remarks?: string }
type Selection = Partial<Package> & { cart?: CartItem[]; jumpFrom?: string; package_plan_id?: string }
const date = (value?: number | null) => (value ? dayjs(value).format('YYYY-MM-DD') : '—')

export default function OrderPayment() {
  const location = useLocation()
  const userId = useUser((state) => state.user?.id)
  const checkoutId = 'checkout:' + userId + ':' + location.key
  return <Checkout key={checkoutId} checkoutId={checkoutId} selection={location.state ?? {}} />
}

function Checkout({ selection, checkoutId }: { selection: Selection; checkoutId: string }) {
  const navigate = useNavigate()
  const { t, i18n } = useTranslation()
  const { message } = App.useApp()
  const en = i18n.language.startsWith('en')
  const [cart, setCart] = useState<CartItem[]>(() => (Array.isArray(selection.cart) ? selection.cart : []))
  const isPack = cart.length > 0
  const renewal = !isPack && selection.jumpFrom === 'renewal'
  const upgrading = !isPack && selection.jumpFrom === '/upgrade'
  const business = upgrading ? 'upgrade' : renewal ? 'renewal' : 'purchase'
  const [plan, setPlan] = useState<Package | undefined>(() =>
    !isPack && selection.id && !renewal ? (selection as Package) : undefined
  )
  const [loading, setLoading] = useState(renewal)
  const [multiplier, setMultiplier] = useState(1)
  const [preview, setPreview] = useState<UpgradePreview>()
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  const [saving, setSaving] = useState(false)
  const [unconfirmed, setUnconfirmed] = useState(() => !!pendingOrder(checkoutId))
  const submitting = useRef(false)
  const [idempotencyKey] = useState(() => pendingOrder(checkoutId) ?? beginCheckout())
  const [included, setIncluded] = useState(false)
  const [created] = useState(() => dayjs())
  const fetchSubscription = useSubscription((state) => state.fetchSubscription)

  useEffect(() => {
    if (!renewal) return
    let active = true
    async function loadRenewal() {
      setLoading(true)
      const sub = await fetchSubscription()
      if (!sub?.package_plan_id || !active) return
      const plans = (await getPackageList({ status: true })) as Package[]
      const current = plans.find((item) => item.id === sub.package_plan_id)
      if (current && active) setPlan({ ...current, expired_at: sub.expired_at })
    }
    loadRenewal()
      .catch(() => {
        if (active) setPlan(undefined)
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [renewal, fetchSubscription, retry])

  useEffect(() => {
    if (!upgrading || !plan?.id) return
    let active = true
    const id = plan.id
    setFailed(false)
    setPreview(undefined)
    const timer = window.setTimeout(() => {
      upgradePackagePreview({ target_plan_id: id, multiplier })
        .then((result) => {
          if (!active) return
          const value = result as UpgradePreview
          if (value?.amount_due == null || !Number.isFinite(Number(value.amount_due)) || Number(value.amount_due) < 0) {
            setFailed(true)
            return
          }
          setPreview(value)
        })
        .catch(() => {
          if (active) setFailed(true)
        })
    }, 180)
    return () => {
      active = false
      window.clearTimeout(timer)
    }
  }, [upgrading, plan?.id, multiplier, retry])

  if (loading)
    return (
      <Flex justify="center" className="rb:py-16">
        <Spin />
      </Flex>
    )
  if (!isPack && !plan)
    return (
      <Empty className="rb:my-20!" description={t(renewal ? 'package.missingPlan' : 'package.emptyOrder')}>
        <Flex justify="center" gap={8}>
          {renewal && <Button onClick={() => setRetry((n) => n + 1)}>{t('package.retryLoad')}</Button>}
          <Button type="primary" onClick={() => navigate('/pricing')}>
            {t('package.shop')}
          </Button>
        </Flex>
      </Empty>
    )

  const period = t('package.' + durationUnit(plan?.billing_cycle))
  const subtotal = isPack ? cartPrice(cart) : lineAmount(plan?.price ?? 0, 1, multiplier)
  const due = upgrading ? (preview ? Number(preview.amount_due) : null) : subtotal
  const validOrder = isPack
    ? withinLimits(cart)
    : !!plan?.id && plan.price != null && String(plan.price).trim() !== '' && (Number(plan.price) === 0 || subtotal > 0)
  const freeUpgrade = upgrading && due === 0
  const name = (en ? plan?.name_en : plan?.name) || plan?.name || '—'
  const support = en ? plan?.tech_support_en : plan?.tech_support
  const sla = en ? plan?.sla_compliance_en : plan?.sla_compliance
  const credit = planCredit(plan?.credit_config, t)
  const quotas = billingUnits.filter(({ key }) => plan?.quotas?.[key as keyof Package['quotas']] !== undefined)
  const count = quotas.length + Number(!!support) + Number(!!sla) + Number(!!credit)
  const currentExpiry = preview?.current_expired_at ?? plan?.expired_at
  const targetExpiry = renewal
    ? renewalExpiry(currentExpiry, plan?.billing_cycle, multiplier, created.valueOf())
    : preview?.target_expired_at
  const update = (index: number, patch: Partial<Pick<CartItem, 'quantity' | 'duration'>>) =>
    setCart((rows) => rows.map((row, i) => (index === i ? { ...row, ...patch } : row)))

  async function save(values: Voucher) {
    if (submitting.current || unconfirmed || due == null || !validOrder) return
    const voucher = {
      payment_method: 'bank_transfer' as const,
      pay_txn_id: values.pay_txn_id?.trim() || undefined,
      payer: values.payer?.trim() || undefined,
      pay_time: values.pay_time?.valueOf(),
      remarks: values.remarks?.trim() || undefined,
    }
    const payload: OrderForm = isPack
      ? { ...voucher, source_type: 'resource_pack', business_type: 'purchase', items: orderItems(cart) }
      : { ...voucher, source_type: 'package_plan', package_plan_id: plan!.id, multiplier, business_type: business }
    submitting.current = true
    setSaving(true)
    markPending(checkoutId, idempotencyKey)
    try {
      const result = await submitOrder(payload, idempotencyKey)
      if (!result?.order_no) throw new Error('Order confirmation is missing')
    } catch (error) {
      if (isDefiniteRejection(error)) {
        markPending(checkoutId)
        submitting.current = false
      } else {
        // The order may already exist. Check order history before starting another checkout.
        setUnconfirmed(true)
      }
      setSaving(false)
      return
    }
    markPending(checkoutId)
    message.success(t('package.paymentSubmitted'))
    navigate('/pricing', { replace: true })
  }
  const required = freeUpgrade ? [] : [{ required: true, whitespace: true, message: t('common.pleaseEnter') }]
  const content = isPack
    ? t('package.packsSelected', { count: cart.length, shares: countPacks(cart) })
    : name + ' × ' + multiplier + ' ' + period
  return (
    <Form layout="vertical" disabled={saving || unconfirmed} onFinish={save} scrollToFirstError className="rb:h-full rb:overflow-auto rb:pt-1! rb:pr-1.5! rb:pb-4! rb:pl-0.5! rb:text-[#171719]! rb:tabular-nums">
      {(renewal || upgrading) && (
        <Alert
          type="info"
          showIcon
          className="rb:mb-4!"
          message={
            <Flex wrap gap={14}>
              <strong>
                {t('pricing.' + business)} · {name}
              </strong>
              <span>
                {t('pricing.currentExpiredAt')} {date(currentExpiry)} →{' '}
                {t(renewal ? 'pricing.renewalExpiredAt' : 'pricing.upgradeExpiredAt')} {date(targetExpiry)}
              </span>
            </Flex>
          }
        />
      )}
      <div className="rb:grid rb:grid-cols-1 rb:min-[1280px]:grid-cols-[minmax(0,1fr)_360px] rb:items-start rb:gap-4 rb:[&_small]:block rb:[&_small]:text-[#676b72] rb:[&_small]:text-xs rb:[&_small]:mt-[5px]">
        <div className="rb:grid rb:grid-cols-1 rb:gap-4 rb:min-w-0">
          <section className={sectionClass}>
            <h3 className={headingClass}>
              <b className={stepClass}>1</b>
              {t('pricing.orderInformation')}
            </h3>
            <div className={lineClass + ' rb:max-[861px]:hidden rb:py-2.5 rb:text-xs rb:text-[#646871] rb:bg-[#fafafa]'}>
              {[
                'package.itemName',
                'package.items',
                isPack ? 'pricing.orderQuantity' : 'package.buyQuantity',
                isPack ? 'package.duration' : 'pricing.orderCycle',
                'pricing.orderAmount',
              ].map((key) => (
                <span key={key}>{t(key)}</span>
              ))}
            </div>
            {cart.map((item, index) => {
              const unit = t('package.' + durationUnit(item.tier.billing_cycle))
              const max = maxDuration(item.tier.billing_cycle)
              return (
                <div key={item.pack.id} className={lineClass + ' rb:py-3.5 rb:text-[13px]'}>
                  <div>
                    <strong>{en ? item.pack.name_en : item.pack.name_zh}</strong>
                    <small>
                      {money(Number(item.tier.unit_price))} / {t('package.' + item.tier.billing_cycle, { defaultValue: unit })}
                    </small>
                  </div>
                  <div>
                    {grantLabel(item.tier, 1, t)}
                    <small>{t(item.pack.kind === 'credit' ? 'package.creditUnit' : 'package.perShareQuota')}</small>
                  </div>
                  <InputNumber
                    aria-label={t('package.buyQuantity')}
                    min={1}
                    max={MAX_QUANTITY}
                    precision={0}
                    controls={false}
                    value={item.quantity}
                    suffix={t('package.share')}
                    onChange={(value) => update(index, { quantity: clampCount(value, MAX_QUANTITY) })}
                  />
                  <InputNumber
                    aria-label={t('package.duration')}
                    min={1}
                    max={max}
                    precision={0}
                    controls={false}
                    value={item.duration}
                    suffix={unit}
                    onChange={(value) => update(index, { duration: clampCount(value, max) })}
                  />
                  <strong>{money(itemPrice(item))}</strong>
                </div>
              )
            })}
            {plan && (
              <div className={lineClass + ' rb:py-3.5 rb:text-[13px]'}>
                <div>
                  <strong>{name}</strong>
                  <small>
                    {money(Number(plan.price))} / {t('package.' + plan.billing_cycle)}
                  </small>
                </div>
                <Button
                  type="link"
                  className="rb:p-0! rb:h-auto! rb:whitespace-normal!"
                  onClick={() => setIncluded(true)}
                >
                  {t('package.viewAll', { count })}
                </Button>
                <span>1 {t('package.share')}</span>
                <InputNumber
                  aria-label={t('package.period')}
                  min={1}
                  max={MAX_PLAN_CYCLES}
                  controls={false}
                  precision={0}
                  value={multiplier}
                  suffix={period}
                  onChange={(value) => {
                    const next = clampCount(value, MAX_PLAN_CYCLES)
                    if (next !== multiplier) {
                      setPreview(undefined)
                      setMultiplier(next)
                    }
                  }}
                />
                <strong>{money(subtotal)}</strong>
              </div>
            )}
            <div className="rb:text-right rb:bg-[#fafafa] rb:px-4 rb:py-3 rb:[&_strong]:ml-3 rb:[&_strong]:text-base">
              {t('package.subtotal')} <strong>{money(subtotal)}</strong>
            </div>
          </section>
          <section className={sectionClass}>
            <h3 className={headingClass}>
              <b className={stepClass}>2</b>
              {t('pricing.paymentMethod')}
            </h3>
            <div className={bodyClass}>
              <Flex gap={12} align="center" className="rb:mb-5! rb:p-3.5! rb:bg-[#f5faf2] rb:border rb:border-[#87bc70] rb:rounded-[10px]">
                <img width={30} src={corporateImg} alt="" />
                <div className="rb:flex-1">
                  <strong>{t('pricing.corporateTransfer')}</strong>
                  <small>{t('pricing.corporateTransferDesc')}</small>
                </div>
                <CheckCircleFilled style={{ color: '#369F21' }} />
              </Flex>
              {Object.entries(paymentInfo).map(([key, value]) => (
                <div key={key} className={entryClass}>
                  <span>{t('pricing.' + key)}</span>
                  <Typography.Text copyable={{ text: key === 'bankAccountNumber' ? value.replace(/\s/g, '') : value }}>
                    {value}
                  </Typography.Text>
                </div>
              ))}
            </div>
          </section>
          <section className={sectionClass}>
            <h3 className={headingClass}>{t('pricing.paymentVoucher')}</h3>
            <div className={bodyClass}>
              <Form.Item name="pay_txn_id" label={t('pricing.pay_txn_id')} rules={required}>
                <Input maxLength={128} placeholder={t('pricing.pay_txn_idPlaceholder')} />
              </Form.Item>
              <Form.Item name="payer" label={t('pricing.payer')} rules={required}>
                <Input maxLength={255} placeholder={t('pricing.payerPlaceholder')} />
              </Form.Item>
              <Form.Item
                name="pay_time"
                label={t('pricing.transferDate')}
                rules={freeUpgrade ? [] : [{ required: true, message: t('common.pleaseSelect') }]}
              >
                <DatePicker className="rb:w-full" disabledDate={(value) => value.isAfter(dayjs(), 'day')} />
              </Form.Item>
              <Form.Item name="remarks" label={t('pricing.remark')}>
                <Input.TextArea rows={2} maxLength={500} placeholder={t('pricing.remarkPlaceholder')} />
              </Form.Item>
            </div>
          </section>
        </div>
        <section className={sectionClass + ' rb:min-[1280px]:sticky rb:top-0 rb:[&_hr]:my-[18px] rb:[&_hr]:border-0 rb:[&_hr]:border-t rb:[&_hr]:border-[#eee]'}>
          <h3 className={headingClass}>
            <b className={stepClass}>3</b>
            {t('package.summary')}
          </h3>
          <div className={bodyClass}>
            <div className={entryClass}>
              <span>{t('pricing.business_type')}</span>
              {t('pricing.' + business)}
            </div>
            <div className={entryClass}>
              <span>{t('pricing.creationTime')}</span>
              {created.format('YYYY-MM-DD HH:mm:ss')}
            </div>
            <div className={entryClass}>
              <span>{t('package.contents')}</span>
              {content}
            </div>
            <hr />
            <div className={entryClass}>
              <span>{t('package.subtotal')}</span>
              {money(subtotal)}
            </div>
            {upgrading && due != null && (
              <>
                <div className={entryClass}>
                  <span>{t('package.discount')}</span>− {money(Math.max(0, subtotal - due))}
                </div>
                <div className={entryClass}>
                  <span>{t('package.difference')}</span>
                  {money(due)}
                </div>
              </>
            )}
            <div className={entryClass}>
              <span>{t('pricing.paymentMethod')}</span>
              {t('pricing.corporateTransfer')}
            </div>
            <hr />
            <div className={entryClass}>
              <span>{t('package.due')}</span>
              <strong className="rb:text-[#34861f] rb:text-[28px]">{due == null ? '—' : money(due)}</strong>
            </div>
            {failed && (
              <Alert
                type="error"
                message={t('package.previewFailed')}
                action={<Button onClick={() => setRetry((n) => n + 1)}>{t('package.retryLoad')}</Button>}
              />
            )}
            {!validOrder && <Alert type="error" message={isPack ? t('package.cartLimit', CART_LIMITS) : t('package.missingPlan')} />}
            {unconfirmed && (
              <Alert
                type="warning"
                showIcon
                message={t('package.orderUnconfirmed')}
                action={
                  <Button disabled={false} onClick={() => navigate('/orders', { replace: true })}>
                    {t('pricing.orderHistory')}
                  </Button>
                }
              />
            )}
            <Button
              type="primary"
              htmlType="submit"
              block
              size="large"
              loading={saving || (due == null && !failed)}
              disabled={unconfirmed || saving || due == null || !validOrder}
            >
              {t('pricing.confirm')}
            </Button>
            <small className="rb:bg-[#f7f9fc] rb:p-3 rb:rounded-lg rb:mt-4!">{t('pricing.payInfo')}</small>
          </div>
        </section>
      </div>
      <Drawer title={t('package.included')} width={480} open={included} onClose={() => setIncluded(false)}>
        {plan && (
          <Flex vertical gap={16}>
            {credit && (
              <UnitWrapper titleKey="modelCredit" icon="model" value={credit} theme_color={plan.theme_color} />
            )}
            {quotas.map(({ key, unit, icon }) => (
              <UnitWrapper
                key={key}
                titleKey={key}
                icon={icon}
                unit={unit}
                value={plan.quotas?.[key as keyof Package['quotas']]}
                theme_color={plan.theme_color}
              />
            ))}
            {support && (
              <UnitWrapper
                titleKey="tech_support"
                icon="technical_support"
                value={support}
                theme_color={plan.theme_color}
              />
            )}
            {sla && <UnitWrapper titleKey="sla" icon="sla" value={sla} theme_color={plan.theme_color} />}
          </Flex>
        )}
      </Drawer>
    </Form>
  )
}
