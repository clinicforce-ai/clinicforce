import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const { rolldown } = require('rolldown')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')

async function load(path) {
  const bundle = await rolldown({ input: new URL(path, import.meta.url).pathname,
    plugins: [{ name: 'ignore-css', load(id) {
      if (id.endsWith('.css')) return { code: 'export default {}', moduleType: 'js' }
    } }] })
  const compiled = await bundle.generate({ format: 'esm' })
  return import(`data:text/javascript;base64,${Buffer.from(compiled.output[0].code).toString('base64')}`)
}

const { legacyMatchedBenefitsCanResume } = await load('../frontend/src/features/staff-workspace/savedVisitRecheck.ts')
const { deriveCommercialEstimateView } = await load('../frontend/src/features/commercial-estimate/deriveCommercialEstimateView.ts')
const CommercialCostBreakdown = (await load('../frontend/src/features/commercial-estimate/CommercialCostBreakdown.tsx')).default
const ArrivalAmountSummary = (await load('../frontend/src/features/commercial-estimate/ArrivalAmountSummary.tsx')).default

const old = {
  appointment_id: 'synthetic-visit', check_id: 'synthetic-check',
  payment_mode: 'insurance', eligibility_request_state: 'complete',
  service_date: '2026-10-20',
  identity: { status: 'matched', binding: 'old-binding', differences: [] },
  benefits: { active: true, has_secondary: false, service_date_matches: null },
  collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs' },
  price_range: { mode: 'alternatives', lines: [99202, 99203, 99204, 99205]
    .map((code) => ({ code: String(code) })) },
}
assert.equal(legacyMatchedBenefitsCanResume(old), true)
assert.equal(legacyMatchedBenefitsCanResume({ ...old,
  identity: { ...old.identity, status: 'review' } }), false)
assert.equal(legacyMatchedBenefitsCanResume({ ...old,
  identity: { ...old.identity, differences: [{ field: 'member_id' }] } }), false)
assert.equal(legacyMatchedBenefitsCanResume({ ...old,
  identity: { ...old.identity, match_version: 2 } }), false)
assert.equal(legacyMatchedBenefitsCanResume({ ...old,
  identity: { ...old.identity, match_version: 3 } }), false)
assert.equal(legacyMatchedBenefitsCanResume({ ...old,
  benefits: { ...old.benefits, has_secondary: true } }), false)
assert.equal(legacyMatchedBenefitsCanResume({ ...old,
  benefits: { ...old.benefits, service_date_matches: false } }), false)
assert.equal(legacyMatchedBenefitsCanResume({ ...old,
  eligibility_request_state: 'pending' }), false)
assert.equal(legacyMatchedBenefitsCanResume({ ...old,
  recovery: { state: 'indeterminate' } }), false)
assert.equal(legacyMatchedBenefitsCanResume({ ...old,
  price_range: { mode: 'services', lines: [{ code: '99203' }] } }), false)
assert.equal(legacyMatchedBenefitsCanResume({ ...old,
  price_range: { mode: 'alternatives', lines: [{ code: '95907' }] } }), false)

const renewed = {
  ...old,
  payer: 'Example Blue PPO',
  codes: [], selected_ids: [],
  identity: { ...old.identity, match_version: 2 },
  benefits: { ...old.benefits, network_status: 'in_network',
    network_source: 'clinic_library_contract' },
  price_range: { mode: 'alternatives', complete: false, lines: [99202, 99203, 99204, 99205]
    .map((code) => ({ id: String(code), code: String(code), units: 1,
      benefits: { active: true, copay_cents: 2500, copay_period: 'VISIT' } })) },
  collection_guidance: { amount_cents: 2500, basis: 'office_copay', status: 'estimated',
    reason: 'One in-network specialist office copay is due for the visit.', services: [] },
  encounter_summary: { collect_today_cents: 2500, complete: false, payments_verified_cents: 0 },
}
assert.equal(legacyMatchedBenefitsCanResume(renewed), false)
const model = deriveCommercialEstimateView({ result: renewed, appointments: [],
  selectedVisit: '', busy: null, error: '', readOnly: true, recovering: false })
assert.equal(model.supportedAmount, true)
const arrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { result: renewed, model, partialCopay: null, visibleAmount: true }))
assert.match(arrival, /\$25\.00/)
const table = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { result: renewed, model }))
assert.match(table, /Amount to collect at visit/)
assert.match(table, /\$25\.00/)
assert.doesNotMatch(table, /\$100\.00/)
