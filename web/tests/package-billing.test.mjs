import test from 'node:test'
import assert from 'node:assert/strict'
import i18next from 'i18next'
import { detail as en } from '../src/i18n/en/detail.ts'
import { detail as zh } from '../src/i18n/zh/detail.ts'
import { cartPrice, money, orderDuration, clampCount, durationUnit, grantLabel, lineAmount, selectedPacks, planCredit, withinLimits } from '../src/views/Package/billing.ts'
import { productName } from '../src/views/OrderHistory/productName.ts'

const monthly = {
  pack: { id: 'space', kind: 'quota' },
  tier: { tier_id: 'm', unit_price: '680', billing_cycle: 'monthly', quota_grants: { workspace_quota: '12' } },
  quantity: 2,
  duration: 1,
}
const annual = { ...monthly, tier: { ...monthly.tier, tier_id: 'y', unit_price: '4800', billing_cycle: 'yearly' } }
const credit = {
  ...monthly,
  pack: { id: 'credit', kind: 'credit' },
  tier: { tier_id: 'c', unit_price: '200', billing_cycle: 'monthly', credit_amount: '250' },
}
const translate = key => key.split('.')[1]

test('cart totals and quota grants use the selected tier and quantity', () => {
  assert.equal(cartPrice([monthly]), 1360)
  assert.equal(cartPrice([annual]), 9600)
  assert.equal(cartPrice([annual, credit]), 10000)
  assert.equal(grantLabel(credit.tier, credit.quantity, translate), '¥500.00')
  assert.equal(grantLabel(monthly.tier, monthly.quantity, translate), 'workspace_quota 24 pcs')
  assert.equal(lineAmount('0.105', 3), 0.32)
  assert.equal(lineAmount('0.29', 99), 28.71)
})

test('the original resource pack route receives one selected tier with its quantity', () => {
  const [pack, grant] = selectedPacks([annual, credit])
  assert.deepEqual(pack.tiers, [{ ...annual.tier, amount: 2, duration_multiplier: 1 }])
  assert.equal(grant.tiers[0].tier_id, 'c')
  assert.equal(grant.tiers[0].amount, 2)
  assert.equal(grant.tiers[0].quota_grants[grant.billing_units[0]], '¥250.00')
  assert.equal(credit.tier.amount, undefined)
  assert.equal([pack, grant].reduce((sum, row) => sum + Number(row.tiers[0].unit_price) * row.tiers[0].amount, 0), cartPrice([annual, credit]))
})

test('duration reaches the payment page without multiplying the credit grant', () => {
  const items = [{ ...credit, quantity: 2, duration: 3 }]
  const [selected] = selectedPacks(items)
  assert.equal(selected.tiers[0].duration_multiplier, 3)
  assert.equal(selected.tiers[0].amount, 2)
  assert.equal(cartPrice(items), 1200)
  assert.equal(grantLabel(credit.tier, 2, translate), '¥500.00')
  for (const duration of [0, 1.5, 121]) assert.equal(withinLimits([{ ...credit, duration }]), false)
})

test('invalid quantities and unsupported cart combinations are blocked', () => {
  for (const quantity of [0, 1.5, 121]) assert.equal(withinLimits([{ ...monthly, quantity }]), false)
  assert.equal(withinLimits([]), false)
  assert.equal(withinLimits([monthly, annual]), false)
  assert.equal(withinLimits([{ ...monthly, quantity: 99 }, { ...credit, quantity: 21 }]), true)
  assert.equal(withinLimits([{ ...monthly, quantity: 99 }, { ...credit, quantity: 22 }]), false)
  const items = Array.from({length: 51}, (_, i) => ({ ...monthly, pack: { id: String(i) } }))
  assert.equal(withinLimits(items.slice(1)), true)
  assert.equal(withinLimits(items), false)
  assert.equal(withinLimits([{ ...credit, tier: { ...credit.tier, credit_amount: null } }]), false)
})

test('quantities stay within the payment page limits', () => {
  assert.equal(clampCount(null, 120), 1)
  assert.equal(clampCount(999, 120), 120)
  assert.equal(withinLimits([{ ...credit, quantity: 120, duration: 120 }]), true)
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
  assert.equal(lineAmount(0.1 + 0.2, 100), 30)
  assert.equal(lineAmount(1e-7, 100), 0)
  assert.equal(lineAmount('1e-3', 100), 0.1)
  assert.equal(lineAmount('0.105', 3), 0.32)
  for (const value of ['abc', '', 'Infinity', NaN, Infinity, null]) assert.equal(lineAmount(value, 1), 0)
  assert.equal(lineAmount('9007199254740992', 1), 0)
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
    assert.ok(!t('package.unlimited').includes('package.'))
    assert.ok(!t('package.quarterly').includes('package.'))
  }
})
