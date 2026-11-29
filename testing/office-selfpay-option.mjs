import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const { rolldown } = require('rolldown')
const root = new URL('../frontend/src/features/commercial-estimate/', import.meta.url).pathname
const bundle = await rolldown({
  input: 'virtual:office-option',
  plugins: [{
    name: 'office-option-entry',
    resolveId(id) { if (id === 'virtual:office-option') return id },
    load(id) {
      if (id === 'virtual:office-option') return [
        `export { selfPayOption } from ${JSON.stringify(root + 'selfPayOption.ts')}`,
        `export { nextStep } from ${JSON.stringify(root + 'arrivalNextStep.ts')}`,
        `export { collectionAtVisitRow } from ${JSON.stringify(root + 'collectionAtVisitRow.ts')}`,
      ].join('\n')
    },
  }],
})
const compiled = await bundle.generate({ format: 'es' })
const { selfPayOption, nextStep, collectionAtVisitRow } = await import(
  `data:text/javascript;base64,${Buffer.from(compiled.output[0].code).toString('base64')}`
)
const result = {
  payment_mode: 'insurance', payer: 'Blue Cross Blue Shield TX', checked_at: '2026-11-29T12:00:00Z',
  benefits: { active: false },
  price_range: { mode: 'services', lines: [{ code: '99214', units: 1 }], service_issues: [],
    cash_complete: true, cash_min_cents: 15000, cash_max_cents: 15000 },
  cash_quote: { complete: true, source: 'Clinic cash schedule' },
  collection_guidance: { amount_cents: null },
  encounter_summary: { payments_verified_cents: 0 },
}
const model = { supportedAmount: false, previousEstimate: false, calculating: false }
assert.equal(selfPayOption(result), 15000)
assert.match(nextStep(model, result).title, /\$150\.00 self-pay option/)
const row = collectionAtVisitRow(result, model, {})
assert.match(row.value, /\$150\.00 if Cash is selected/)
assert.match(row.detail, /not the insured patient share/)
assert.equal(selfPayOption({ ...result, benefits: { active: true } }), null)
assert.equal(selfPayOption({ ...result, payment_mode: 'cash' }), null)
assert.equal(nextStep(model, { ...result, cash_quote: { complete: false } }).title, 'Coverage inactive for visit')
assert.equal(nextStep(model, { ...result, payment_mode: 'cash', collection_guidance: { amount_cents: 15000 } }).title, 'Review self-pay amount')
assert.equal(selfPayOption({ ...result, price_range: { ...result.price_range, lines: [{ code: '99214' }, { code: '95910' }] } }), null)
assert.equal(selfPayOption({ ...result, payer: 'Original Medicare' }), null)
console.log('Office self-pay option: representative cases passed')
