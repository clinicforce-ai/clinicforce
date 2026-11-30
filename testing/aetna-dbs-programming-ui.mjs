import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const { rolldown } = require('rolldown')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
async function load(path) {
  const bundle = await rolldown({ input: new URL(path, import.meta.url).pathname,
    plugins: [{ name: 'ignore-css', load(id) { if (id.endsWith('.css')) return { code: 'export default {}', moduleType: 'js' } } }] })
  const compiled = await bundle.generate({ format: 'esm' })
  return import(`data:text/javascript;base64,${Buffer.from(compiled.output[0].code).toString('base64')}`)
}
const entry = new URL('../frontend/src/features/commercial-estimate/arrivalNextStep.ts', import.meta.url).pathname
const bundle = await rolldown({ input: entry })
const compiled = await bundle.generate({ format: 'esm' })
const { nextStep } = await import(`data:text/javascript;base64,${Buffer.from(compiled.output[0].code).toString('base64')}`)

const result = {
  payer: 'Aetna', benefits: { active: true, service_date_matches: false, network_status: 'in_network' },
  identity: { status: 'matched', binding: 'synthetic', match_version: 2 },
  price_range: { mode: 'services', lines: [{ code: '95971' }],
    service_issues: ['CPT 95971 is for simple spinal cord or peripheral nerve programming, not DBS; confirm 95983 and documented programming time.'] },
  collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs' },
}
const action = nextStep({ supportedAmount: false }, result)
assert.equal(action.title, 'Confirm DBS programming code')
assert.match(action.hint, /95983/)
assert.equal(nextStep({ supportedAmount: false }, { ...result,
  price_range: { ...result.price_range, service_issues: [] } }).title, 'Recheck on the visit date')
const noAdvance = { ...result,
  price_range: { mode: 'services', lines: [{ code: '95983' }], service_issues: [] },
  collection_guidance: { amount_cents: 0, basis: 'claim_after_service',
    reason: 'Collect $0 at arrival; the claim sets any later liability.',
    collection_rule: { mode: 'clinic_zero_arrival_default' } } }
assert.equal(nextStep({ supportedAmount: true }, noAdvance).title, 'Collect $0 at check-in')
const { default: PayerReportedPlanFigures } = await load('../frontend/src/features/commercial-estimate/PayerReportedPlanFigures.tsx')
const { coveragePolicyStatus } = await load('../frontend/src/features/commercial-estimate/coveragePolicyStatus.ts')
const { commercialCptRows } = await load('../frontend/src/features/commercial-estimate/commercialCptRows.ts')
const { default: CommercialCostBreakdown } = await load('../frontend/src/features/commercial-estimate/CommercialCostBreakdown.tsx')
const { priorDateBenefitsRecheckAvailable } = await load('../frontend/src/features/staff-workspace/savedVisitRecheck.ts')
const saved = { ...result, service_date: '2026-11-30', reason: '1st programming',
  benefits: { ...result.benefits, deductible_annual_cents: 75000,
    oop_annual_cents: 675000, coinsurance_percent: '0' },
  price_range: { ...result.price_range, lines: [{ code: '95971', units: 1,
    benefits: { active: true, deductible_annual_cents: 75000,
      coinsurance_percent: '0', coinsurance_id: 'telemedicine' } }] },
}
const html = renderToStaticMarkup(React.createElement(PayerReportedPlanFigures, { result: saved }))
assert.match(html, /plan reference only/)
assert.match(html, /DBS applicability unresolved/)
assert.doesNotMatch(html, /Individual deductible · CPT 95971|Coinsurance · CPT 95971|0% · telemedicine source/)
assert.equal(coveragePolicyStatus({ result: saved, tooEarly: false, readOnly: true,
  busy: null, patientBenefitsBound: true }), 'Payer benefits dated earlier than visit')
const cpt = commercialCptRows(saved, [], null)
assert.equal(cpt.cpt.label, 'Rejected CPT proposal')
assert.equal(cpt.unpriced.value, 'DBS programming code and price pending')
assert.equal(priorDateBenefitsRecheckAvailable(saved, new Date('2026-11-30T14:00:00Z')), true)
assert.equal(priorDateBenefitsRecheckAvailable(saved, new Date('2026-11-29T14:00:00Z')), false)
const table = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
  result: saved, model: { cash: false, calculating: false, previousEstimate: false,
    supportedAmount: false, anticipatedService: 'DBS Initial Programming' },
}))
assert.match(table, /Rejected CPT proposal/)
assert.match(table, /DBS programming code and price pending/)
assert.doesNotMatch(table, /Coinsurance · CPT 95971|Individual deductible · CPT 95971/)
console.log('DBS saved view excludes invalid CPT terms and identifies earlier-date benefit reference')
