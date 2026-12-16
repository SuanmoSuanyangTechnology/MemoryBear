import test from 'node:test'
import assert from 'node:assert/strict'
import { cartPrice, clampCount, durationUnit, grantLabel, lineAmount, maxDuration, orderItems, planCredit, withinLimits } from '../src/views/Package/billing.ts'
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
  const values = (_, params) => params
  assert.deepEqual(planCredit({calc_type: 'ratio',ratio: '0.145'}, values), {percent:14.5})
  assert.deepEqual(planCredit({calc_type: 'fixed',fixed_amount: '0'}, values), {amount:'0.00'})
  assert.equal(planCredit(null, values), '')
})

test('grouped order display handles cycle multipliers, old periods and missing snapshots', () => {
  const yearly = {source_type:'resource_pack', multiplier:2, package_snapshot:{name_zh:'年包',tier_snapshot:{billing_cycle:'yearly'}}}
  const group = {orders:[{...yearly, duration_multiplier:3},{...yearly,periods:24}, {source_type:'resource_pack',package_snapshot:null}]}
  assert.equal(productName(group, key=>key.split('.')[1],false),
    '年包 × 2 packShares · 3 years / 年包 × 2 packShares · 2 years / resource_pack × 1 packShares · 1 cycles')
  assert.equal(productName({package_snapshot:null}, key=>key,false), '- × 1')
})
