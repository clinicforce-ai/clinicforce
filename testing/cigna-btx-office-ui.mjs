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
const { collectionAtVisitRow } = await load('../frontend/src/features/commercial-estimate/collectionAtVisitRow.ts')
const { deriveCommercialEstimateView } = await load('../frontend/src/features/commercial-estimate/deriveCommercialEstimateView.ts')

const result = {
  payer: 'Cigna', reason: 'BTX', service_date: '2026-11-17',
  service_plan: { kind: 'botox', recommended_ids: [] },
  identity: { status: 'warning', binding: 'synthetic-member', match_version: 2,
    reconciliation_rule: 'cigna_member_suffix' },
  benefits: {
    active: true, service_date_matches: true, network_status: 'unknown',
    deductible_remaining_cents: 0, oop_remaining_cents: 90000,
    reported_options: [
      { kind: 'copay', service_type_code: '98', coverage_level: 'INDIVIDUAL',
        network: 'IN_NETWORK', places_of_service: ['11'], payer_note: "Specialist Benefit does apply to member's out-of-pocket maximum",
        amount_cents: 4000 },
      { kind: 'coinsurance', service_type_code: '98', coverage_level: 'INDIVIDUAL',
        network: 'IN_NETWORK', places_of_service: [], percent: '0' },
    ],
  },
  network_evidence: { place_of_service: '11' },
  recovery: { reason_code: 'multiple_active_policies', active_policy_count: 2 },
  collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs' },
  price_range: { mode: 'services', lines: [] },
}
const model = { cash: false, calculating: false, previousEstimate: false, supportedAmount: false }
const values = {
  combinedPlan: null, feeProxy: null, aetnaPlanning: null, aetnaCopayPlanning: null,
  officeReferenceCopay: null, humanaReferenceCopay: null, partialOfficeCopay: null,
  pendingAetnaCopay: null, priorDateAetnaCopay: null, pendingBluecardCopay: null,
  cardPlanningCopay: null, cignaCard: null, automaticCashFallback: false,
  cignaFeeProxy: false, proxyFormula: undefined, bluecardDeductible: null,
}
const row = collectionAtVisitRow(result, model, values)
const { nextStep } = await load('../frontend/src/features/commercial-estimate/arrivalNextStep.ts')
assert.equal(nextStep(model, result).title, 'Visit amount pending')
assert.doesNotMatch(nextStep(model, result).hint, /select services/i)
assert.match(row.value, /\$40\.00/)
assert.match(row.label, /refundable office advance/i)
assert.match(row.detail, /\$900\.00/)
assert.match(row.detail, /0%/)
assert.match(row.detail, /BTX/i)
assert.equal(result.collection_guidance.amount_cents, null)
for (const changed of [
  { benefits: { ...result.benefits, oop_remaining_cents: 0 } },
  { benefits: { ...result.benefits, deductible_remaining_cents: 5000 } },
  { benefits: { ...result.benefits, network_status: 'out_of_network' } },
  { codes: [{ code: '64612' }] },
  { price_range: { mode: 'services', lines: [{ code: '64612' }] } },
  { payer: 'United Healthcare' },
]) {
  const blocked = collectionAtVisitRow({ ...result, ...changed }, model, values)
  assert.notEqual(blocked.value, '$40.00')
}
const { default: CommercialCostBreakdown } = await load('../frontend/src/features/commercial-estimate/CommercialCostBreakdown.tsx')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const html = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, { result, model }))
assert.match(html, /Amount to collect at visit · refundable office advance/)
assert.match(html, /\$40\.00/)
assert.match(html, /Conditional office-only share/)
assert.match(html, /\$40\.00 specialist office scenario; full BTX share unknown/)
assert.match(html, /\$900\.00/)
const { default: ArrivalAmountSummary } = await load('../frontend/src/features/commercial-estimate/ArrivalAmountSummary.tsx')
const arrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
  result, model: { ...model, amountText: 'Insured amount unavailable', amountLabel: 'Collection decision needed' },
  partialCopay: null, visibleAmount: false,
}))
assert.match(arrival, /Amount to collect at visit · refundable office advance/)
assert.match(arrival, /\$40\.00/)
const injection = {
  ...result,
  payer: 'Blue Cross Blue Shield Tx',
  recovery: { state: 'complete', outcome: 'recovered', active_policy_count: 1 },
  benefits: { ...result.benefits, network_status: 'in_network', network_source: 'clinic_group_agreement' },
  service_selection_status: 'preview',
  price_range: { mode: 'services', lines: [], service_issues: [
    'Confirm the Botox chart evidence reference before pricing the selected care.',
    'Confirm the Botox planned or performed status before pricing the selected care.',
  ] },
  collection_guidance: {
    amount_cents: 5000, status: 'estimate', basis: 'injection_copay_advance', scope: 'injection_only',
    services: [], assumptions: [], patient_actions: [],
    reason: 'Collect $50.00 as a refundable injection advance; final share follows the claim.',
    collection_rule: { mode: 'bcbstx_botox_injection_copay_advance' },
  },
  encounter_summary: { collect_today_cents: 5000 },
}
const injectionView = deriveCommercialEstimateView({ result: injection, appointments: [],
  selectedVisit: '', busy: null, error: '', readOnly: false, recovering: false })
assert.equal(injectionView.supportedAmount, true)
assert.equal(injectionView.amount, '$50.00')
assert.equal(deriveCommercialEstimateView({ result: { ...injection, collection_guidance: {
  ...injection.collection_guidance, scope: 'office_only' } }, appointments: [], selectedVisit: '',
  busy: null, error: '', readOnly: false, recovering: false }).supportedAmount, false)
assert.equal(deriveCommercialEstimateView({ result: { ...injection, encounter_summary: {
  collect_today_cents: null } }, appointments: [], selectedVisit: '', busy: null, error: '',
  readOnly: false, recovering: false }).supportedAmount, false)
const injectionModel = { ...model, ...injectionView }
const injectionArrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
  result: injection, model: injectionModel, partialCopay: null, visibleAmount: true,
}))
assert.match(injectionArrival, /refundable injection advance/)
assert.match(injectionArrival, /\$50\.00/)
assert.doesNotMatch(injectionArrival, /Select services/)
const injectionRow = collectionAtVisitRow(injection, injectionModel, values)
assert.match(injectionRow.label, /refundable injection advance/)
assert.match(injectionRow.value, /\$50\.00/)
const injectionTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
  result: { ...injection, benefits: { ...injection.benefits, reported_options: [
    { kind: 'copay', service_type_code: 'BY', network: 'OUT_OF_NETWORK', payer_note: 'INJECTIONS - PROFESSIONAL', amount_cents: 9000 },
    { kind: 'copay', service_type_code: 'BY', network: 'IN_NETWORK', plan_association: 'medical', coverage_level: 'INDIVIDUAL', places_of_service: ['11'], payer_note: 'INJECTIONS - PROFESSIONAL', amount_cents: 5000 },
  ] } }, model: injectionModel,
}))
assert.match(injectionTable, /\$50\.00 professional injection/)
assert.doesNotMatch(injectionTable, /\$90\.00 professional injection/)
assert.match(injectionTable, /refundable injection advance/)
assert.doesNotMatch(injectionTable, /Select services/)
console.log('Cigna BTX refundable office advance shown with office-only limits')
