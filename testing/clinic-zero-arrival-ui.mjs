import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { writeFile, unlink } from 'node:fs/promises'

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
const { deriveCommercialEstimateView } = await load('../frontend/src/features/commercial-estimate/deriveCommercialEstimateView.ts')
const { default: ArrivalAmountSummary } = await load('../frontend/src/features/commercial-estimate/ArrivalAmountSummary.tsx')
const { default: CommercialCostBreakdown } = await load('../frontend/src/features/commercial-estimate/CommercialCostBreakdown.tsx')
const { AvailityArrivalAmount } = await load('../frontend/src/features/commercial-estimate/AvailityVisitPlanning.tsx')

const result = {
  payer: 'Aetna', payment_mode: 'insurance', service_date: '2026-12-15',
  codes: [],
  identity: { status: 'matched', binding: 'fictional-binding', match_version: 2,
    differences: [] },
  benefits: { active: true, service_date_matches: false, network_status: 'unknown',
    network_source: null, source_errors: [] },
  price_range: { complete: false, mode: 'services', lines: [{ id: 'office', code: '99213',
    units: 1, allowed_cents: 12000, rate_resolution: { status: 'RESOLVED' },
    benefits: { active: true, copay_cents: 3000, source_errors: [] } }] },
  aetna_office_planning: { status: 'planning_only', collectable: false,
    allowed_cents: 12000, deductible_applies_cents: 12000, patient_share_cents: 12000,
    deductible_remaining_cents: 20000, oop_remaining_cents: 50000 },
  collection_guidance: { amount_cents: 0, status: 'zero_advance', basis: 'claim_after_service',
    collection_rule: { mode: 'clinic_zero_arrival_default' },
    reason: 'Collect $0 at arrival under the clinic default; final patient share is unknown.',
    services: [], patient_actions: [], assumptions: [] },
  encounter_summary: { collect_today_cents: 0, complete: false,
    estimated_total_patient_min_cents: null },
}
const model = deriveCommercialEstimateView({ result, appointments: [], selectedVisit: '',
  busy: null, error: null, readOnly: true, recovering: false })
assert.equal(model.supportedAmount, true)
assert.equal(model.amount, '$0.00')
const dbsResult = { ...result,
  reason: '1st programming', codes: [{ code: '95971', units: 1 }],
  price_range: { complete: false, mode: 'services', lines: [{ id: 'dbs', code: '95971', units: 1,
    allowed_cents: null, benefits: { active: true, service_date_matches: false } }],
    service_issues: ['CPT 95971 is for simple spinal cord or peripheral nerve programming, not DBS; confirm 95983 and documented programming time.'] },
  aetna_office_planning: undefined,
  collection_guidance: { ...result.collection_guidance,
    reason: 'Collect $0 at arrival; confirm the performed DBS code and bill any later share after the claim.' } }
const dbsModel = deriveCommercialEstimateView({ result: dbsResult, appointments: [], selectedVisit: '',
  busy: null, error: null, readOnly: true, recovering: false })
assert.equal(dbsModel.supportedAmount, true)
const dbsTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { result: dbsResult, model: dbsModel }))
assert.match(dbsTable, /Amount to collect at visit.*\$0\.00/s)
const headline = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { result, model, partialCopay: null, visibleAmount: true }))
assert.match(headline, /Amount to collect at visit.*\$0\.00/s)
assert.doesNotMatch(headline, /Verify network|\$120\.00/)
const table = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { result, model }))
assert.match(table, /Amount to collect at visit.*\$0\.00/s)

const expired = {
  ...result, payer: 'Cigna', payment_mode: 'cash', aetna_office_planning: undefined,
  coverage_status: 'EXPIRED', recovery: { state: 'complete', outcome: 'inactive', reason_code: 'expired_policy' },
  benefits: { active: false, coverage_evidence: { status: 'EXPIRED', end: '2026-08-31' } },
  cash_fallback: { kind: 'expired_policy', reason: 'Cigna coverage ended 2026-08-31.' },
  price_range: { ...result.price_range, cash_complete: true, cash_min_cents: 16000, cash_max_cents: 16000 },
  collection_guidance: { amount_cents: 16000, status: 'cash_estimate', basis: 'practice_cash_price',
    services: [], patient_actions: [], assumptions: [] },
  encounter_summary: { collect_today_cents: 16000, complete: true },
}
const expiredModel = deriveCommercialEstimateView({ result: expired, appointments: [], selectedVisit: '',
  busy: null, error: null, readOnly: false, recovering: false })
assert.equal(expiredModel.policyStatus, 'Coverage expired · Self-pay')
assert.equal(expiredModel.amount, '$160.00')
const expiredCashTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { result: expired, model: expiredModel }))
assert.match(expiredCashTable, /Cigna coverage ended.*Clinic cash price.*Amount to collect at visit.*\$160\.00/s)
assert.doesNotMatch(expiredCashTable, /Provider network tier missing|Not returned for this visit/)

const dateWindow = {
  ...result,
  payer: 'Blue Cross Blue Shield Tx',
  service_date: '2026-12-01',
  ecw_coverage_active: true,
  eligibility_request_state: 'rejected',
  eligibility_failure: { kind: 'eligibility_rejected', codes: ['62'],
    title: 'Payer date window', action: 'Recheck in December.' },
  benefits: { active: null, network_status: 'unknown', source_errors: [] },
  price_range: { complete: false, mode: 'services', lines: [{
    id: 'office', code: '99214', units: 1, allowed_cents: null,
    rate_resolution: { status: 'RATE_UNAVAILABLE' }, benefits: { active: null } }] },
  collection_guidance: { ...result.collection_guidance,
    reason: 'Collect $0 at check-in while the December payer date window is closed; recheck after December 1.' },
}
const dateWindowModel = deriveCommercialEstimateView({ result: dateWindow, appointments: [],
  selectedVisit: '', busy: null, error: null, readOnly: true, recovering: false })
assert.equal(dateWindowModel.policyStatus, 'Payer date window · staff review')
for (const day of ['02', '03']) {
  const model = deriveCommercialEstimateView({
    result: { ...dateWindow, service_date: `2026-12-${day}` }, appointments: [],
    selectedVisit: '', busy: null, error: null, readOnly: true, recovering: false,
  })
  assert.equal(model.policyStatus, day === '02'
    ? 'Payer date window · staff review'
    : 'Payer date window · recheck in visit month')
}
assert.equal(dateWindowModel.networkLabel, 'Network not checked')
assert.equal(dateWindowModel.amount, '$0.00')
const dateWindowHeadline = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { result: dateWindow, model: dateWindowModel, partialCopay: null, visibleAmount: true }))
assert.match(dateWindowHeadline, /Amount to collect at visit.*\$0\.00.*December payer date window/s)
const dateWindowTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { result: dateWindow, model: dateWindowModel }))
assert.match(dateWindowTable, /Amount to collect at visit.*\$0\.00/s)
assert.doesNotMatch(dateWindowTable, /eCW policy · payer check needed|Contract match unavailable/)

const conditionalCases = []
for (const scenario of [
  { amount: 3000, code: '99213', issues: [{ code: 'medicare_protection_unknown' }],
    expected: /\$30\.00.*QMB billing-protection status is unknown/s },
  { amount: 3000, code: '99203', issues: [
    { code: 'identity_difference', field: 'first_name', ecw: 'Morgan', payer: 'Megan' },
    { code: 'identity_difference', field: 'member_id', ecw: 'A123', payer: 'B456' },
    { code: 'identity_difference', field: 'subscriber_first', ecw: 'Morgan', payer: 'Megan' }],
    expected: /eCW patient first name.*Morgan.*Megan.*eCW member ID.*A123.*B456.*eCW subscriber first name/s },
  { amount: 8000, code: '99203', issues: [
    { code: 'office_not_selected', office_code: '99203' },
    { code: 'other_service_unpriced', codes: ['70552'],
      services: [{ code: '70552', description: 'Brain MRI without contrast' }], selection_status: 'preview' },
    { code: 'mri_contrast_code_mismatch', reported_cpt: '70552', expected_code: '70551' }],
    expected: /\$80\.00.*CPT 99203 is a proposal.*CPT 70552.*no resolved price.*70552 means brain MRI with contrast/s },
]) {
  const conditional = { ...result,
    benefits: { ...result.benefits,
      historical_only: scenario.code === '99213' },
    identity: scenario.issues.some(issue => issue.code === 'identity_difference')
      ? { status: 'review', binding: null, match_version: 2,
        differences: scenario.issues.filter(issue => issue.code === 'identity_difference') }
      : result.identity,
    price_range: { ...result.price_range, lines: [{ ...result.price_range.lines[0],
      code: scenario.code, benefits: { ...result.price_range.lines[0].benefits,
        copay_cents: scenario.amount } }] },
    collection_guidance: { ...result.collection_guidance, amount_cents: null,
    status: 'action_required', basis: 'identity_recheck_required', collection_rule: null,
    potential_office_collection: { amount_cents: scenario.amount,
      copay_cents: scenario.amount, allowed_cents: scenario.amount + 1325,
      oop_remaining_cents: 100000, verified_payments_cents: 0,
      office_code: scenario.code, other_codes: scenario.amount === 8000 ? ['70552'] : [],
      source: 'Stedi STC 98 office copay', issues: scenario.issues } } }
  const conditionalModel = deriveCommercialEstimateView({ result: conditional,
    appointments: [], selectedVisit: '', busy: null, error: null, readOnly: true,
    recovering: false })
  const conditionalHeadline = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
    { result: conditional, model: conditionalModel, partialCopay: null, visibleAmount: true }))
  assert.match(conditionalHeadline, /Potential office amount.*Amount to collect now:.*Check copay conditions below/s)
  assert.match(conditionalHeadline, scenario.expected)
  assert.match(conditionalHeadline, /Review before collecting:/)
  assert.doesNotMatch(conditionalHeadline.split('<details')[0], /max\(\$0\.00, min\(/)
  conditionalCases.push({ result: conditional, model: conditionalModel, amount: scenario.amount })
  const conditionalTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
    { result: conditional, model: conditionalModel }))
  assert.match(conditionalTable, /Amount to collect at visit.*Check copay conditions/s)
}

const returnedDate = { ...result,
  network_evidence: { source: 'clinic_product_roster', match_kind: 'shared_product_word',
    matched_words: ['gold'] },
  benefits: { ...result.benefits, network_status: 'in_network',
    returned_service_dates: { start: '2026-12-13' },
    network_source: 'clinic_product_roster' },
  price_range: { ...result.price_range, lines: [{ ...result.price_range.lines[0],
    benefits: { ...result.price_range.lines[0].benefits, copay_cents: 3000, service_date_matches: false } }] },
  collection_guidance: { amount_cents: 2500, status: 'estimated', basis: 'office_copay',
    payer_response_date: '2026-12-13',
    collection_rule: { mode: 'nmct_stedi_provisional_office_copay' },
    reason: 'Provisional office copay from 2026-12-13; refund any excess.', services: [] },
  encounter_summary: { collect_today_cents: 2500, complete: false,
    estimated_total_patient_min_cents: null },
}
const returnedDateModel = deriveCommercialEstimateView({ result: returnedDate,
  appointments: [], selectedVisit: '', busy: null, error: null, readOnly: true,
  recovering: false })
assert.equal(returnedDateModel.supportedAmount, true)
assert.equal(returnedDateModel.amount, '$25.00')
assert.match(returnedDateModel.policyStatus, /provisional office copay/)
assert.match(returnedDateModel.networkSource, /shared plan word: gold/)
const returnedDateHeadline = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { result: returnedDate, model: returnedDateModel, partialCopay: null, visibleAmount: true }))
assert.match(returnedDateHeadline, /Amount to collect at visit.*\$25\.00/s)
assert.match(returnedDateHeadline, /2026-12-13/)
const officeTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { result: returnedDate, model: returnedDateModel }))
assert.match(officeTable, /Amount to collect at visit.*\$25\.00/s)
assert.doesNotMatch(officeTable, /reference estimate only|Payer benefits dated earlier than visit/)
const unmatchedRoster = { ...returnedDate,
  network_evidence: { decision: 'lacking_applicable_network_evidence' },
  benefits: { ...returnedDate.benefits, network_status: 'unknown', network_source: null },
}
const unmatchedRosterModel = deriveCommercialEstimateView({ result: unmatchedRoster,
  appointments: [], selectedVisit: '', busy: null, error: null, readOnly: true,
  recovering: false })
assert.equal(unmatchedRosterModel.supportedAmount, true)
assert.equal(unmatchedRosterModel.amount, '$25.00')

const cashResult = { ...result, payment_mode: 'cash',
  price_range: { ...result.price_range, cash_complete: false, cash_min_cents: null,
    cash_max_cents: null },
  collection_guidance: { ...result.collection_guidance, basis: 'cash_price_pending',
    reason: 'Collect $0 at arrival under the clinic default; the cash quote is pending.' },
}
const cashModel = deriveCommercialEstimateView({ result: cashResult, appointments: [],
  selectedVisit: '', busy: null, error: null, readOnly: true, recovering: false })
assert.equal(cashModel.supportedAmount, true)
assert.equal(cashModel.amount, '$0.00')
const cashHeadline = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { result: cashResult, model: cashModel, partialCopay: null, visibleAmount: true }))
assert.match(cashHeadline, /Amount to collect at visit.*\$0\.00/s)
assert.doesNotMatch(cashHeadline, /Confirm clinic price/)
const cashTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { result: cashResult, model: cashModel }))
assert.match(cashTable, /Amount to collect at visit.*\$0\.00/s)

const waitingActions = { result: null, appointments: [],
  selectedVisit: '', busy: 'visits', error: '',
  readOnly: false, recovering: false,
  session: { practice_id: 'synthetic-nmct', arrival_collection_default_cents: 0 },
  patient: null, loaded: false, onBack() {}, load() {}, estimate() {} }
const waiting = deriveCommercialEstimateView(waitingActions)
const viewPath = new URL('../frontend/src/features/commercial-estimate/CommercialEstimateView.tsx', import.meta.url).pathname
const staffViewPath = new URL('../frontend/src/features/staff-workspace/StaffWorkspaceView.tsx', import.meta.url).pathname
const prebookingPath = new URL('../frontend/src/features/staff-workspace/StaffPrebookingScreen.tsx', import.meta.url).pathname
const entry = 'virtual:waiting-visit-render'
const viewBundle = await rolldown({ input: entry, external: [/^react(?:$|\/)/, /^react-dom(?:$|\/)/], plugins: [{ name: 'waiting-view',
  resolveId(id) { if (id === entry) return entry },
  load(id) { if (id === entry) return `import React from 'react'; import { renderToStaticMarkup } from 'react-dom/server'; import View from '${viewPath}'; import StaffView from '${staffViewPath}'; import Prebooking from '${prebookingPath}'; export const render = model => renderToStaticMarkup(React.createElement(View, { model })); export const renderStaff = model => renderToStaticMarkup(React.createElement(StaffView, { model })); export const renderPrebooking = practiceId => renderToStaticMarkup(React.createElement(Prebooking, { practiceId, onBack() {} }));` },
}, { name: 'ignore-assets', load(id) {
  if (id.endsWith('.css')) return { code: 'export default {}', moduleType: 'js' }
  if (id.endsWith('?url')) return { code: 'export default ""', moduleType: 'js' }
} }] })
const viewModule = await viewBundle.generate({ format: 'esm', codeSplitting: false })
const renderFile = new URL('../frontend/.clinic-zero-arrival-ssr.mjs', import.meta.url)
await writeFile(renderFile, viewModule.output[0].code)
let renderView, renderStaff, renderPrebooking
try { ({ render: renderView, renderStaff, renderPrebooking } = await import(renderFile.href)) }
finally { await unlink(renderFile) }
for (const scenario of conditionalCases) {
  const screen = renderView({ appointments: [], selectedVisit: '', busy: null,
    error: null, readOnly: true, recovering: false, ...scenario.model,
    result: scenario.result })
  assert.match(screen, /Payer response source rows.*Payer-reported benefit terms/s)
  assert.match(screen, new RegExp(`Office visit copay.*\\$${(scenario.amount / 100).toFixed(2)}`, 's'))
}
const waitingScreen = renderView({ ...waitingActions, ...waiting })
assert.doesNotMatch(waitingScreen, /Amount to collect at visit.*\$0\.00/s)
const failedVisitScreen = renderView({ ...waitingActions, busy: null, error: 'eCW unavailable',
  ...deriveCommercialEstimateView({ ...waitingActions, busy: null, error: 'eCW unavailable' }) })
assert.doesNotMatch(failedVisitScreen, /Amount to collect at visit.*\$0\.00/s)
const otherPracticeScreen = renderView({ ...waitingActions,
  session: { arrival_collection_default_cents: null }, ...waiting })
assert.doesNotMatch(otherPracticeScreen, /Amount to collect at visit.*\$0\.00/s)

const staleResult = { ...result, collection_guidance: { amount_cents: null,
  basis: 'missing_collection_inputs', reason: 'Previous result is stale.', services: [] } }
const stale = { ...deriveCommercialEstimateView({ result: staleResult, appointments: [],
  selectedVisit: '', busy: null, error: null, readOnly: true, recovering: false }),
  previousEstimate: true, supportedAmount: false }
const staleHeadline = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { result: staleResult, model: stale, partialCopay: null, visibleAmount: false }))
assert.doesNotMatch(staleHeadline, /Amount to collect at visit.*\$0\.00/s)
const staleTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { result: staleResult, model: stale }))
assert.doesNotMatch(staleTable, /Amount to collect at visit.*\$0\.00/s)

const availity = renderToStaticMarkup(React.createElement(AvailityArrivalAmount,
  { result: { ...result, availity_visit_reference: { copay_cents: 3000,
    oop_remaining_cents: 10000 } } }))
assert.match(availity, /Amount to collect at visit.*\$0\.00/s)
assert.doesNotMatch(availity, /pending verification/)
const lookupScreen = renderStaff({
  restoring: false, busy: 'lookup', lookupDetails: { given_name: 'Pat', family_name: 'Example',
    birth_date: '1980-01-15' }, session: { practice_name: 'NMCT',
    arrival_collection_default_cents: 0 },
})
assert.doesNotMatch(lookupScreen, /Amount to collect at visit.*\$0\.00/s)
const otherLookupScreen = renderStaff({ restoring: false, busy: 'lookup',
  lookupDetails: { given_name: 'Pat', family_name: 'Example', birth_date: '1980-01-15' },
  session: { practice_name: 'Other clinic', arrival_collection_default_cents: null } })
assert.doesNotMatch(otherLookupScreen, /Amount to collect at visit.*\$0\.00/s)
const unresolvedPatientModel = { restoring: false, busy: null, screen: 'lookup',
  session: { practice_id: 'primary', practice_name: 'NMCT', arrival_collection_default_cents: 0,
    role: 'staff' },
  lookupDetails: { given_name: '', middle_initial: '', family_name: '', birth_date: '',
    ecw_account_number: '' }, ecwSuggestions: [], ecwSelection: '', ecwConfirmed: false,
  selectedEcwPatient: null, navigate() {}, changeEcwSearch() {}, startEcwLookup() {},
  lookupEcwPatient() {} }
const unresolvedPatientScreen = renderStaff(unresolvedPatientModel)
assert.doesNotMatch(unresolvedPatientScreen, /Amount to collect at visit.*\$0\.00/s)
assert.doesNotMatch(renderStaff({ ...unresolvedPatientModel,
  session: { practice_id: 'other', practice_name: 'Other clinic',
    arrival_collection_default_cents: null, role: 'staff' } }),
  /Amount to collect at visit.*\$0\.00/s)
assert.doesNotMatch(renderPrebooking('primary'), /Collect on arrival.*\$0\.00/s)
assert.doesNotMatch(renderPrebooking('synthetic-practice'), /Collect on arrival.*\$0\.00/s)
console.log('Clinic zero arrival: insured, cash, lookup, waiting, stale and Availity views')
