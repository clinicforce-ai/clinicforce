import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const { rolldown } = require('rolldown')
const root = new URL('../frontend/src/features/commercial-estimate/', import.meta.url).pathname
const bundle = await rolldown({
  input: 'virtual:card-office',
  plugins: [{
    name: 'card-office-entry',
    resolveId(id) { if (id === 'virtual:card-office') return id },
    load(id) {
      if (id === 'virtual:card-office') return [
        `export { nextStep } from ${JSON.stringify(root + 'arrivalNextStep.ts')}`,
        `export { coveragePolicyStatus } from ${JSON.stringify(root + 'coveragePolicyStatus.ts')}`,
        `export { collectionAtVisitRow } from ${JSON.stringify(root + 'collectionAtVisitRow.ts')}`,
      ].join('\n')
    },
  }],
})
const compiled = await bundle.generate({ format: 'es' })
const { nextStep, coveragePolicyStatus, collectionAtVisitRow } = await import(
  `data:text/javascript;base64,${Buffer.from(compiled.output[0].code).toString('base64')}`
)
const result = {
  payment_mode: 'insurance', checked_at: '2026-11-29T12:00:00Z',
  benefits: { active: false },
  card_check: { status: 'read', office_visit_copay_pair: '$25/$35' },
  price_range: { mode: 'services', lines: [{ code: '99214', units: 1 }] },
  collection_guidance: { amount_cents: null },
}
const model = { supportedAmount: false, previousEstimate: false, calculating: false }
assert.equal(nextStep(model, result).title, 'Card office visit $25/$35')
const row = collectionAtVisitRow(result, model, {})
assert.equal(row.value, '$0 authorized now')
assert.match(row.detail, /Confirm eligibility and the specialist copay before collecting/)
assert.equal(nextStep(model, { ...result, card_check: undefined }).title, 'Coverage inactive for visit')
const rejected = {
  payment_mode: 'insurance', benefits: { active: null },
  eligibility_failure: { codes: ['71'] },
  recovery: { state: 'complete', outcome: 'no_match', reason_code: 'subscriber_identity_review' },
  coverage_status: 'REVIEW_REQUIRED', price_range: { mode: 'services', lines: [] },
  collection_guidance: { amount_cents: null },
}
assert.equal(nextStep(model, rejected).title, 'Verify subscriber identity')
assert.match(coveragePolicyStatus({ result: rejected, tooEarly: false, readOnly: true,
  busy: null, patientBenefitsBound: false }), /Payer rejected subscriber details/)
const active = {
  ...result,
  benefits: { active: true, network_status: 'in_network' },
  collection_guidance: { amount_cents: 3500, basis: 'office_copay', status: 'estimated',
    reason: 'Collect the sourced office copay.' },
}
assert.equal(collectionAtVisitRow(active, { ...model, supportedAmount: true }, {}).value, '$35.00')
const metOop = { ...active, collection_guidance: { amount_cents: 0,
  basis: 'out_of_pocket_limit', status: 'zero_advance', reason: 'Individual OOP met.' } }
assert.equal(collectionAtVisitRow(metOop, { ...model, supportedAmount: true }, {}).value, '$0.00')
console.log('Card office reference with inactive coverage: representative cases passed')
