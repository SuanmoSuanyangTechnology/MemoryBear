import test from 'node:test'
import assert from 'node:assert/strict'
import i18next from 'i18next'
import { detail as en } from '../src/i18n/en/detail.ts'
import { detail as zh } from '../src/i18n/zh/detail.ts'
import { beginCheckout, isDefiniteRejection, markPending, pendingOrder } from '../src/views/OrderPayment/submission.ts'
import { cartPrice, money, orderDuration, renewalExpiry, clampCount, durationUnit, grantLabel, lineAmount, maxDuration, orderItems, planCredit, withinLimits } from '../src/views/Package/billing.ts'
import { productName } from '../src/views/OrderHistory/productName.ts'

const monthly = {
  pack: { id: 'space', kind: 'quota' },
  tier: { tier_id: 'm', unit_price: '680', billing_cycle: 'monthly', quota_grants: { workspace_quota: '12' } },
  quantity: 2,
  duration: 3,
}
const annual = { ...monthly, tier: { ...monthly.tier, tier_id: 'y', unit_price: '4800', billing_cycle: 'yearly' } }
const credit = {
  ...monthly,
  pack: { id: 'credit', kind: 'credit' },
  tier: { tier_id: 'c', unit_price: '200', billing_cycle: 'monthly', credit_amount: '250' },
}
const translate = key => key.split('.')[1]

test('duration affects cost, never the granted amount', () => {
  assert.equal(cartPrice([monthly]), 4080)
  assert.equal(cartPrice([annual]), 28800)
  assert.equal(cartPrice([annual, credit]), 30000)
  assert.equal(grantLabel(credit.tier, credit.quantity, translate), '¥500.00')
  assert.equal(grantLabel(monthly.tier, monthly.quantity, translate), 'workspace_quota 24 pcs')
  assert.equal(lineAmount('0.105', 3, 1), 0.32)
  assert.equal(lineAmount('0.29', 100, 7), 203)
})

test('order items carry billing cycles and no plan, snapshot or price fields', () => {
  assert.deepEqual(orderItems([annual, credit]), [
    { resource_pack_id: 'space', tier_id: 'y', quantity: 2, duration_multiplier: 3 },
    { resource_pack_id: 'credit', tier_id: 'c', quantity: 2, duration_multiplier: 3 },
  ])
})

test('invalid quantities and unsupported cart combinations are blocked', () => {
  for (const quantity of [0, 1.5, 101]) assert.equal(withinLimits([{ ...monthly, quantity }]), false)
  assert.equal(withinLimits([]), false)
  assert.equal(withinLimits([monthly, annual]), false)
  assert.equal(withinLimits([{ ...monthly, quantity: 100 }, { ...credit, quantity: 20 }]), true)
  assert.equal(withinLimits([{ ...monthly, quantity: 100 }, { ...credit, quantity: 21 }]), false)
  const items = Array.from({length: 51}, (_, i) => ({ ...monthly, pack: { id: String(i) } }))
  assert.equal(withinLimits(items.slice(1)), true)
  assert.equal(withinLimits(items), false)
  assert.equal(withinLimits([{ ...credit, tier: { ...credit.tier, credit_amount: null } }]), false)
})

test('duration bounds follow the billing cycle', () => {
  for (const [billing_cycle, max] of [['monthly',120], ['quarterly',40], ['yearly',10]]) {
    const row = { ...monthly, tier: { ...monthly.tier, billing_cycle }, duration: max }
    assert.equal(maxDuration(billing_cycle), max)
    assert.equal(withinLimits([row]), true)
    assert.equal(withinLimits([{ ...row, duration: max + 1 }]), false)
    assert.equal(clampCount(null, max), 1)
    assert.equal(clampCount(999, max), max)
  }
  assert.equal(durationUnit(undefined), 'cycles')
})

test('plan ratios, zero fixed grants and missing legacy values remain distinct', () => {
  const values = (key, params) => ({ key, ...params })
  assert.deepEqual(planCredit({calc_type: 'ratio',ratio: '0.145'}, values), {key:'package.percentOfPaid',percent:14.5})
  assert.deepEqual(planCredit({calc_type: 'fixed',fixed_amount: '0'}, values), {key:'package.perCycle',amount:'0.00'})
  assert.equal(planCredit(null, values), '')
})

test('grouped order display handles cycle multipliers, old periods and missing snapshots', () => {
  const yearly = {source_type:'resource_pack', multiplier:2, package_snapshot:{name_zh:'年包',tier_snapshot:{billing_cycle:'yearly'}}}
  const group = {orders:[{...yearly, duration_multiplier:3},{...yearly,periods:24}, {source_type:'resource_pack',package_snapshot:null}]}
  assert.equal(productName(group, key=>key.split('.')[1],false),
    '年包 × 2 packShares · 3 years / 年包 × 2 packShares · 2 years / resource_pack × 1 packShares · 1 cycles')
  assert.equal(productName({package_snapshot:null}, key=>key,false), '- × 1')
})

test('decimal amounts handle fractional prices, scientific notation, floats and invalid inputs', () => {
  assert.equal(lineAmount(0.1 + 0.2, 100, 1), 30)
  assert.equal(lineAmount(1e-7, 100, 120), 0)
  assert.equal(lineAmount('1e-3', 100, 1), 0.1)
  assert.equal(lineAmount('0.105', 3, 1), 0.32)
  for (const value of ['abc', '', 'Infinity', NaN, Infinity, null]) assert.equal(lineAmount(value, 1, 1), 0)
  assert.equal(lineAmount('9007199254740992', 1, 1), 0)
  assert.equal(money(null), '—')
  assert.equal(money(undefined), '—')
  assert.equal(money(0), '¥0.00')
})

test('old month counts remain consistent with their display unit', () => {
  assert.deepEqual(orderDuration(undefined, null, 24), { duration: 24, unit: 'months' })
  assert.deepEqual(orderDuration('quarterly', null, 12), { duration: 4, unit: 'quarters' })
  assert.deepEqual(orderDuration('yearly', null, 18), { duration: 18, unit: 'months' })
  assert.deepEqual(orderDuration('yearly', 3, 12), { duration: 3, unit: 'years' })
  const old = { source_type: 'resource_pack', periods: 24, package_snapshot: null }
  assert.match(productName(old, translate, true), /24 months$/)
})

test('renewals add complete months from the later of now and expiry', () => {
  const now = new Date(2026, 0, 15, 12).getTime()
  const expired = new Date(2025, 0, 15, 12).getTime()
  assert.equal(renewalExpiry(expired, 'quarterly', 2, now), new Date(2026, 6, 15, 12).getTime())
  const later = new Date(2026, 2, 15, 12).getTime()
  assert.equal(renewalExpiry(later, 'yearly', 1, now), new Date(2027, 2, 15, 12).getTime())
  assert.equal(renewalExpiry(later, 'unsupported', 1, now), undefined)
})

test('real translations render ratios, limits and unlimited values in both languages', async () => {
  const instance = i18next.createInstance()
  await instance.init({lng:'en',resources:{en:{translation:en},zh:{translation:zh}}})
  for (const lng of ['en','zh']) {
    const t = instance.getFixedT(lng)
    const result = planCredit({calc_type:'ratio',ratio:'0.145'},t)
    assert.match(result, /14.5%/)
    assert.ok(!result.includes('package.'))
    assert.ok(t('package.cartLimit', {items:51,packs:121}).includes('51'))
    assert.ok(t('package.cartLimit', {items:51,packs:121}).includes('121'))
    assert.ok(t('package.periodLimit', {years:11}).includes('11'))
    assert.ok(!t('package.unlimited').includes('package.'))
    assert.ok(!t('package.quarterly').includes('package.'))
  }
})

test('only definite rejections allow submission to be retried', () => {
  assert.equal(beginCheckout().length,32)
  assert.notEqual(beginCheckout(),beginCheckout())
  for (const status of [400,401,403,404,422]) assert.equal(isDefiniteRejection({response:{status}}),true)
  for (const status of [408,409,500,502,504]) assert.equal(isDefiniteRejection({response:{status}}),false)
  assert.equal(isDefiniteRejection(new Error('network failed')),false)
  assert.equal(isDefiniteRejection({code:10001}),true)
  assert.equal(isDefiniteRejection({code:500}),false)
  assert.equal(isDefiniteRejection({code:50001}),false)
})

test('pending order protection isolates checkouts and works without session storage', () => {
  const key = beginCheckout()
  markPending('first', key)
  assert.equal(pendingOrder('first'), key)
  assert.equal(pendingOrder('second'), undefined)
  markPending('first')
  assert.equal(pendingOrder('first'), undefined)
})
