import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const { rolldown } = require('rolldown')
const { createServer } = require('vite')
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
assert.equal(action.title, 'Confirm programming details')
assert.doesNotMatch(action.hint, /95971|95983/)
assert.equal(nextStep({ supportedAmount: false }, { ...result,
  price_range: { ...result.price_range, service_issues: [] } }).title, 'Recheck on the visit date')
const noAdvance = { ...result,
  price_range: { mode: 'services', lines: [{ code: '95983' }], service_issues: [] },
  collection_guidance: { amount_cents: 0, status: 'zero_advance', basis: 'claim_after_service',
    services: [], patient_actions: [], assumptions: [],
    reason: 'Collect $0 at arrival; the claim sets any later liability.',
    collection_rule: { mode: 'clinic_zero_arrival_default',
      reference: 'NMCT Aetna Signature PPO DBS no-advance rule' } } }
assert.equal(nextStep({ supportedAmount: true }, noAdvance).title, 'Collect $0 at check-in')
assert.equal(nextStep({ supportedAmount: false }, {
  ...result, collection_guidance: noAdvance.collection_guidance,
}).title, 'Collect $0 at check-in')
const { default: PayerReportedPlanFigures } = await load('../frontend/src/features/commercial-estimate/PayerReportedPlanFigures.tsx')
const { coveragePolicyStatus } = await load('../frontend/src/features/commercial-estimate/coveragePolicyStatus.ts')
const { commercialCptRows } = await load('../frontend/src/features/commercial-estimate/commercialCptRows.ts')
const { default: CommercialCostBreakdown } = await load('../frontend/src/features/commercial-estimate/CommercialCostBreakdown.tsx')
const { default: ArrivalAmountSummary } = await load('../frontend/src/features/commercial-estimate/ArrivalAmountSummary.tsx')
const { commercialRequirementRows } = await load('../frontend/src/features/commercial-estimate/commercialRequirementStatus.ts')
const { deriveCommercialEstimateView } = await load('../frontend/src/features/commercial-estimate/deriveCommercialEstimateView.ts')
const { isDbsZeroArrivalDecision } = await load('../frontend/src/features/commercial-estimate/isClinicZeroArrival.ts')
const { priorDateBenefitsRecheckAvailable, priorDateBenefitsCanResume } = await load('../frontend/src/features/staff-workspace/savedVisitRecheck.ts')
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
assert.doesNotMatch(html, /95971 does not describe DBS/)
assert.doesNotMatch(html, /Individual deductible · CPT 95971|Coinsurance · CPT 95971|0% · telemedicine source/)
assert.equal(coveragePolicyStatus({ result: saved, tooEarly: false, readOnly: true,
  busy: null, patientBenefitsBound: true }), 'Payer benefits dated earlier than visit')
const cpt = commercialCptRows(saved, [], null)
assert.equal(cpt.cpt.label, 'Planned programming service')
assert.doesNotMatch(cpt.cpt.value + cpt.cpt.detail, /95971|rejected|not a DBS programming code/i)
assert.equal(cpt.unpriced.value, 'DBS programming code and price pending')
assert.equal(priorDateBenefitsRecheckAvailable(saved, new Date('2026-11-30T14:00:00Z')), true)
assert.equal(priorDateBenefitsRecheckAvailable(saved, new Date('2026-11-29T14:00:00Z')), false)
const visit = {
  ...saved, payment_mode: 'insurance', appointment_id: 'visit', check_id: 'check',
  checked_at: '2026-11-30T02:00:00Z', eligibility_request_state: 'complete',
  appointment_context: { timezone: 'America/New_York' },
  benefits: { ...saved.benefits, coverage_evidence: { status: 'ACTIVE' },
    returned_service_dates: { start: '2026-11-29' } },
}
const today = new Date('2026-11-30T14:00:00Z')
assert.equal(priorDateBenefitsCanResume(visit, today), true)
assert.equal(priorDateBenefitsCanResume(visit, new Date('2026-11-30T03:00:00Z')), false)
assert.equal(priorDateBenefitsCanResume(visit, new Date('2026-12-01T14:00:00Z')), false)
for (const changes of [
  { checked_at: '2026-11-30T13:00:00Z' }, { identity: null }, { payment_mode: 'cash' },
  { eligibility_request_state: 'pending' }, { recovery: { state: 'indeterminate' } },
  { benefits: { ...visit.benefits, coverage_evidence: { status: 'EXPIRED' } } },
  { benefits: { ...visit.benefits, returned_service_dates: { start: '2026-12-01' } } },
  { benefits: { ...visit.benefits, service_date_matches: true } },
]) assert.equal(priorDateBenefitsCanResume({ ...visit, ...changes }, today), false)
const table = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
  result: saved, model: { cash: false, calculating: false, previousEstimate: false,
    supportedAmount: false, anticipatedService: 'DBS Initial Programming' },
}))
assert.match(table, /Planned programming service/)
assert.match(table, /DBS programming code and price pending/)
assert.doesNotMatch(table, /CPT 95971 is for simple spinal cord|Rejected CPT proposal/)
assert.doesNotMatch(table, /Coinsurance · CPT 95971|Individual deductible · CPT 95971/)
const requirementRows = commercialRequirementRows(saved, false, false)
assert.ok(requirementRows.some((row) => row.label === 'Referral'))
assert.doesNotMatch(requirementRows.map((row) => `${row.value} ${row.detail}`).join(' '), /95971/)
const zeroSaved = { ...saved, collection_guidance: noAdvance.collection_guidance,
  encounter_summary: { collect_today_cents: 0 },
  payment_explanation: { sentence: 'CPT 95971 is for simple spinal cord programming.' } }
assert.equal(isDbsZeroArrivalDecision(zeroSaved), true)
assert.equal(isDbsZeroArrivalDecision({ ...zeroSaved,
  identity: { status: 'review' } }), false)
const arrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
  result: zeroSaved, model: { supportedAmount: false, previousEstimate: false,
    calculating: false, amountText: 'Insured amount unavailable' },
  partialCopay: null, visibleAmount: false,
}))
assert.match(arrival, /Amount to collect at visit.*\$0\.00/)
assert.doesNotMatch(arrival, /Confirm DBS programming code|95971/)
const model = deriveCommercialEstimateView({ result: zeroSaved, appointments: [],
  selectedVisit: null, busy: null, error: null, readOnly: true, recovering: false })
assert.doesNotMatch(model.summaryExplanation || '', /95971/)

const uncodedDbs = {
  ...noAdvance,
  service_date: '2026-12-19', payment_mode: 'insurance', codes: [],
  encounter_summary: { collect_today_cents: 0, complete: false },
  payer: 'United Healthcare',
  reason: 'DBS',
  benefits: { ...result.benefits, service_date_matches: null,
    network_status: 'in_network', network_source: 'clinic_library_contract',
    family_oop_remaining_cents: 0, family_oop_zero_applies: true },
  aetna_office_planning: undefined,
  selected_ids: [],
  available_codes: [{ id: 'programming', code: '95983' }, { id: 'analysis', code: '95970' }],
  suggestions: { groups: [{ codes: [{ code: '95983' }, { code: '95970' }] }] },
  service_selection_status: 'preview',
  price_range: { complete: false, mode: 'services', lines: [] },
  collection_guidance: { ...noAdvance.collection_guidance,
    reason: 'Collect $0 at check-in. The payer reports $0 remaining on the applicable in-network family out-of-pocket maximum.',
    collection_rule: { mode: 'clinic_zero_arrival_default', reference: 'NMCT booked visit provisional CPT no-advance rule' } },
}
const uncodedModel = deriveCommercialEstimateView({ result: uncodedDbs, appointments: [],
  selectedVisit: '', busy: null, error: null, readOnly: true, recovering: false })
assert.equal(uncodedModel.supportedAmount, true)
const uncodedHeadline = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { result: uncodedDbs, model: uncodedModel, partialCopay: null, visibleAmount: true }))
assert.match(uncodedHeadline, /Amount to collect at visit.*\$0\.00/s)
const uncodedTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { result: uncodedDbs, model: uncodedModel }))
assert.match(uncodedTable, /Amount to collect at visit.*\$0\.00/s)
assert.match(uncodedTable, /95983.*95970/s)
assert.doesNotMatch(uncodedTable + uncodedHeadline, /Visit amount pending|No CPTs selected|No priced CPTs selected/)

const server = await createServer({ root: new URL('../frontend/', import.meta.url).pathname,
  server: { middlewareMode: true }, appType: 'custom' })
try {
  const { RequirementCards } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/EstimatePanels.tsx')
  const cards = renderToStaticMarkup(React.createElement(RequirementCards, {
    result: saved, readOnly: true, payerName: 'Aetna',
  }))
  assert.match(cards, /Document the planned CPT in eCW/)
  assert.doesNotMatch(cards, /95971/)
  const uncodedCards = renderToStaticMarkup(React.createElement(RequirementCards, {
    result: { ...uncodedDbs, requirement_evidence: {
      referral: { status: 'Verification required' }, authorization: { status: 'Verification required' },
    } }, readOnly: true, payerName: 'United Healthcare',
  }))
  assert.match(uncodedCards, /Check procedure requirements when the anticipated CPT is known/)
  assert.doesNotMatch(uncodedCards, /Document the planned CPT in eCW/)
} finally {
  await server.close()
}
console.log('DBS saved view excludes invalid CPT terms and identifies earlier-date benefit reference')
