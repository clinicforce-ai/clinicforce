import assert from 'node:assert/strict'
import { createServer } from '../frontend/node_modules/vite/dist/node/index.js'

const vite = await createServer({ root: new URL('../frontend/', import.meta.url).pathname,
  configFile: false, server: { middlewareMode: true } })
try {
  const { nextStep } = await vite.ssrLoadModule('/src/features/commercial-estimate/arrivalNextStep.ts')
  const { cardOfficeCollectionRow } = await vite.ssrLoadModule('/src/features/commercial-estimate/cardOfficeCollectionRow.ts')
  const { coveragePolicyStatus } = await vite.ssrLoadModule('/src/features/commercial-estimate/coveragePolicyStatus.ts')
  const result = {
    payment_mode: 'insurance', payer: 'phcs', benefits: { active: null },
    eligibility_failure: { kind: 'payer_routing_unresolved' },
    recovery: { state: 'complete', outcome: 'review_needed', active_policy_count: 0 },
    coverage_records: [{ id: 'synthetic-1', status: 'active' }],
    price_range: { cash_complete: true, cash_min_cents: 25000, cash_max_cents: 25000, service_issues: [] },
    encounter_summary: { payments_verified_cents: 0 },
  }
  const model = { cashPrice: '$250.00' }
  assert.equal(nextStep(model, result).title, 'Identify plan administrator')
  assert.match(nextStep(model, result).hint, /cash option is \$250\.00/)
  assert.equal(cardOfficeCollectionRow(result).value, '$250.00')
  assert.match(cardOfficeCollectionRow(result).label, /select Cash/)
  assert.equal(coveragePolicyStatus({ result, tooEarly: false, readOnly: false, busy: null,
    candidateStatus: 'EXPIRED', patientBenefitsBound: false }),
  'Payer not identified · coverage unverified')
  result.recovery.active_policy_count = 1
  assert.equal(cardOfficeCollectionRow(result), null)
  result.recovery.active_policy_count = 0
  result.coverage_records.push({ id: 'synthetic-2', status: 'active' })
  assert.equal(cardOfficeCollectionRow(result), null)
  result.coverage_records.pop()
  result.price_range.cash_complete = false
  assert.equal(cardOfficeCollectionRow(result), null)
  console.log('PHCS unresolved Cash option: passed')
} finally {
  await vite.close()
}
