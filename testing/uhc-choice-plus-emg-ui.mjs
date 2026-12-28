import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const { rolldown } = require('rolldown')
async function load(path) {
  const bundle = await rolldown({ input: new URL(path, import.meta.url).pathname,
    plugins: [{ name: 'ignore-css', load(id) { if (id.endsWith('.css')) return { code: 'export default {}', moduleType: 'js' } } }] })
  const compiled = await bundle.generate({ format: 'esm' })
  return import(`data:text/javascript;base64,${Buffer.from(compiled.output[0].code).toString('base64')}`)
}
const { default: CommercialCostBreakdown } = await load('../frontend/src/features/commercial-estimate/CommercialCostBreakdown.tsx')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const codes = [['ncs', '95908', 10511], ['emg', '95886', 8918]]
const procedures = codes.map(([id, code]) => ({ id, code,
  referral: { status: 'Not required', reason: 'UHC Choice Plus specialist access' },
  authorization: { status: 'Not required', reason: 'Current UHC commercial list' } }))
const result = {
  payer: 'UnitedHealthcare', service_date: '2026-11-09', reason: 'R Hand EMG',
  identity: { status: 'matched', match_version: 2, binding: 'synthetic' },
  plan_details: { stedi: { names: ['UNITEDHEALTHCARE CHOICE PLUS'] } },
  benefits: { active: true, service_date_matches: true, network_status: 'in_network',
    network_source: 'clinic_library_contract', deductible_remaining_cents: 330309,
    oop_remaining_cents: 455369, coinsurance_percent: '20', copay_cents: 0 },
  codes: codes.map(([id, code]) => ({ id, code, units: 1, modifiers: [] })),
  price_range: { mode: 'services', lines: codes.map(([id, code]) => ({ id, code, units: 1,
    modifiers: [], benefits: { active: true, network_status: 'in_network',
      copay_cents: 0, coinsurance_percent: '20', deductible_remaining_cents: 330309 } })) },
  temporary_rate_reference: { complete: true, source: 'NMCT Clinical Library Blue Cross fee schedule',
    lines: codes.map(([id, code, cents]) => ({ id, code, units: 1, modifiers: [],
      unit_reference_cents: cents, source_reference: 'library:synthetic' })) },
  fee_proxy_estimate: { basis: 'bcbstx_uhc_choice_plus_fee_proxy', status: 'provisional',
    reference_total_cents: 19429, copay_cents: 0, deductible_cents: 19429,
    coinsurance_percent: '20', coinsurance_cents: 0, oop_reduction_cents: 0,
    patient_share_cents: 19429, oop_remaining_cents: 455369,
    deductible_source: 'Payer-reported individual remaining deductible; CPT applicability assumed',
    lines: codes.map(([, code, cents]) => ({ code, units: 1, reference_cents: cents,
      coinsurance_base_cents: 0, coinsurance_cents: 0 })), message: 'Provisional BCBSTX fee reference.' },
  requirement_evidence: { procedures },
  collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs' },
}
const model = { cash: false, calculating: false, previousEstimate: false,
  supportedAmount: false, networkLabel: 'In network', estimatedShare: null,
  amountText: '$194.29', provisionalAmount: 19429 }
const html = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, { model, result }))
for (const expected of ['CPT 95908', 'CPT 95886', '$105.11', '$89.18', '$194.29',
  'CPT 95908: not required; CPT 95886: not required',
  'Deductible applied to this scenario', '20% · $0.00']) {
  assert.ok(html.includes(expected), `Missing ${expected}`)
}
assert.match(html, /Amount to collect at visit|Planned amount to collect at visit/)
assert.doesNotMatch(html, /Review selected CPT, benefits and clinic rate before collecting/)
console.log('Choice Plus EMG table rendered the two CPTs, requirements, and $194.29 planning amount')

const booked = structuredClone(result)
delete booked.fee_proxy_estimate
delete booked.temporary_rate_reference
booked.price_range = { mode: 'services', complete: true, patient_min_cents: 0, patient_max_cents: 0,
  lines: codes.map(([id, code, cents]) => ({ id, code, units: 1, modifiers: [],
    allowed_cents: cents, unit_allowed_cents: cents, allowed_basis: 'bcbstx_rate_fallback',
    benefits: { active: true, network_status: 'in_network', copay_cents: 0,
      deductible_applies: false, coinsurance_percent: '0', oop_remaining_cents: 10000 } })) }
booked.collection_guidance = { amount_cents: 3500, basis: 'visit_copay_advance', status: 'estimated',
  copay_type: 'Specialist office visit',
  collection_rule: { mode: 'visit_copay_advance' }, reason: 'One refundable visit copay.',
  visit_copay_evidence: { amount_cents: 3500, copay_cents: 3500, evidence_ids: ['synthetic'],
    payments_cents: 0, scope: 'office_encounter' } }
booked.encounter_summary = { collect_today_cents: 3500, complete: true,
  estimated_total_patient_min_cents: 0, estimated_total_patient_max_cents: 0,
  components: { copay_cents: 0, deductible_cents: 0, coinsurance_cents: 0 } }
const bookedHtml = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
  result: booked, model: { ...model, supportedAmount: true, amountText: '$35.00',
    patientPrice: '$0.00', provisionalAmount: null },
}))
for (const expected of ['$35.00 once for the visit', 'Estimated selected CPT patient share',
  'Amount to collect at visit · Specialist office visit copay', 'One refundable visit copay.']) {
  assert.ok(bookedHtml.includes(expected), `Missing ${expected}`)
}
console.log('Booked EMG renders the positive visit copay separately from zero diagnostic cost sharing')

const planning = structuredClone(booked)
planning.collection_guidance = { amount_cents: 0, basis: 'claim_after_service', status: 'zero_advance' }
planning.encounter_summary = { collect_today_cents: 0, complete: false }
planning.price_range.complete = false
planning.benefits = { ...planning.benefits, copay_cents: 0, deductible_applies: false, deductible_remaining_cents: null }
planning.price_range.lines = planning.price_range.lines.map(line => ({
  ...line, allowed_cents: null, unit_allowed_cents: null, benefits: planning.benefits,
}))
planning.emg_fee_estimate = {
  lines: [
    { id: 'ncs', code: '95908', units: 1, fee_cents: 10511, source: 'BCBSTX clinic reference', percent: '20.0', coinsurance_cents: 2102 },
    { id: 'emg', code: '95886', units: 1, fee_cents: 8918, source: 'UHC clinic schedule', percent: '20.0', coinsurance_cents: 1784 },
  ],
  fee_cents: 19429, coinsurance_cents: 3886, date_unconfirmed: true, oop_unconfirmed: true,
}
planning.visit_fee_estimate = { ...planning.emg_fee_estimate, patient_share_cents: 3886,
  remaining_cents: 3886, payments_cents: 0, oop_reduction_cents: 0 }
const planningHtml = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
  result: planning, model: { ...model, supportedAmount: true, amountText: '$0.00', provisionalAmount: null },
}))
for (const expected of ['20% × $105.11 = $21.02', '20% × $89.18 = $17.84', '$38.86 before out-of-pocket limits',
  'BCBSTX clinic reference', 'UHC clinic schedule', 'UnitedHealthcare did not confirm the visit date', '$0.00']) {
  assert.ok(planningHtml.includes(expected), `Missing ${expected}`)
}
assert.doesNotMatch(planningHtml, /dollar amount pending|Allowed amount unavailable/)

const { earlyArrival } = await load('../frontend/src/features/commercial-estimate/EarlyArrival.tsx')
const headline = renderToStaticMarkup(earlyArrival(planning, { ...model, supportedAmount: true }))
assert.match(headline, /Estimated patient share/)
assert.match(headline, /<strong role="status">\$38.86<\/strong>/)
assert.match(headline, /Due at check-in \$0.00/)
