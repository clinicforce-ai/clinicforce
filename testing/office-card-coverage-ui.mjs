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
const mismatchedCard = {
  ...result, benefits: { active: null }, card_check: { status: 'conflict', conflicts: ['member_id'] },
}
assert.equal(nextStep(model, mismatchedCard).title, 'Check coverage')
const rejectedSubscriber = {
  payment_mode: 'insurance', payer: 'United Healthcare', benefits: { active: null },
  eligibility_failure: { codes: ['71'], action: 'Verify the subscriber birth date.' },
  recovery: { state: 'complete', reason_code: 'no_coverage_found' },
  collection_guidance: { amount_cents: null, reason: 'Verify the subscriber birth date.' },
  price_range: { mode: 'services', lines: [] },
}
assert.equal(nextStep(model, rejectedSubscriber).title, 'Verify subscriber birth date')
const rejectedMember = {
  ...rejectedSubscriber, payer: 'BCBS Texas',
  eligibility_failure: { kind: 'eligibility_rejected', codes: ['72'],
    action: 'Compare the member ID and insurer in eCW with the insurance card.' },
  collection_guidance: { amount_cents: null,
    reason: 'The payer rejected the submitted member ID.' },
}
assert.equal(nextStep(model, rejectedMember).title, 'Verify member ID')
assert.match(nextStep(model, rejectedMember).hint, /Compare the member ID/)
assert.equal(coveragePolicyStatus({ result: { ...rejectedMember, coverage_status: 'NOT_FOUND',
  recovery: { ...rejectedMember.recovery, outcome: 'no_match' } }, tooEarly: false,
  readOnly: true, busy: null, patientBenefitsBound: false }), 'BCBS Texas eligibility rejected · member ID')
assert.equal(coveragePolicyStatus({ result: { ...rejectedSubscriber, coverage_status: 'NOT_FOUND',
  recovery: { ...rejectedSubscriber.recovery, outcome: 'no_match' } }, tooEarly: false,
  readOnly: true, busy: null, patientBenefitsBound: false }), 'United Healthcare eligibility rejected · subscriber birth date')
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
