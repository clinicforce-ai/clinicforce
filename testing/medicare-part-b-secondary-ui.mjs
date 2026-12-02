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
const { nextStep } = await load('../frontend/src/features/commercial-estimate/arrivalNextStep.ts')
const { firstSelectedCptIssue } = await load('../frontend/src/features/commercial-estimate/selectedCptIssue.ts')
const { deriveCommercialEstimateView } = await load('../frontend/src/features/commercial-estimate/deriveCommercialEstimateView.ts')
const { default: ArrivalAmountSummary } = await load('../frontend/src/features/commercial-estimate/ArrivalAmountSummary.tsx')
const { default: CommercialCostBreakdown } = await load('../frontend/src/features/commercial-estimate/CommercialCostBreakdown.tsx')
const { default: PayerReportedPlanFigures } = await load('../frontend/src/features/commercial-estimate/PayerReportedPlanFigures.tsx')
const { payerOrderRow, networkRow } = await load('../frontend/src/features/commercial-estimate/referenceCoverageRow.ts')
const { coveragePolicyStatus, coveragePolicyTone } = await load('../frontend/src/features/commercial-estimate/coveragePolicyStatus.ts')
const { blockedMedicareCheckCanResume } = await load('../frontend/src/features/staff-workspace/savedVisitRecheck.ts')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')

const rejectedMedicare = {
  payer: 'Medicare of Texas', plan: 'MB', stedi_payer: { id: 'JDNSN' },
  ecw_coverage_active: true, eligibility_request_state: 'rejected',
  eligibility_failure: { kind: 'cms_us_ip_restriction', codes: ['41'],
    action: 'Resolve Medicare request access before checking again.' },
  benefits: { active: null, original_medicare: false, has_secondary: true },
  coverage_records: [
    { id: 'medicare', status: 'active', order: 1, payer: ['Medicare of Texas'] },
    { id: 'secondary', status: 'active', order: 2, payer: ['Blue Cross Blue Shield Tx'] },
  ],
  price_range: { mode: 'services', complete: false, lines: [
    { id: 'office', code: '99203', units: 1, allowed_cents: null, benefits: {} },
  ] },
  collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs', services: [] },
  planning_estimate: { amount_cents: 2392, min_cents: 2392, max_cents: 2392,
    reference_fee_cents: 11960, collectable: false,
    basis: 'medicare_assumed_met_deductible', explanation: 'Clinic assumption', assumptions: [] },
}
const rejectedStatus = coveragePolicyStatus({ result: rejectedMedicare, tooEarly: false,
  readOnly: true, busy: null, patientBenefitsBound: false })
assert.match(rejectedStatus, /Medicare.*access.*unverified/i)
assert.equal(coveragePolicyTone({ policyStatus: rejectedStatus, result: rejectedMedicare,
  tooEarly: false, referenceActive: false }), 'is-review')
assert.equal(nextStep({ cashPrice: null }, rejectedMedicare).title, 'Resolve Medicare eligibility access')
assert.match(networkRow({ networkLabel: 'Provider network tier missing' }, false,
  rejectedMedicare).value, /no plan network tier/i)
assert.match(payerOrderRow(rejectedMedicare, rejectedMedicare.benefits).value,
  /eCW.*Medicare.*first.*Blue Cross.*second.*unverified/i)
const rejectedModel = deriveCommercialEstimateView({ result: rejectedMedicare,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: true, recovering: false })
assert.equal(rejectedModel.networkLabel, 'Original Medicare record · no plan network tier')
assert.equal(rejectedModel.networkTone, 'is-review')
const rejectedTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: rejectedModel, result: rejectedMedicare }))
assert.match(rejectedTable, /Medicare access blocked/)
assert.match(rejectedTable, /Original Medicare record · no plan network tier/)
assert.match(rejectedTable, /eCW order: Medicare first/)
assert.match(rejectedTable, /\$23\.92 clinic-assumed planning share · do not collect yet/)
assert.doesNotMatch(rejectedTable, /Amount to collect at visit<\/th><td>\$0\.00/)

const assumedAdvance = structuredClone(rejectedMedicare)
assumedAdvance.collection_guidance = { amount_cents: 2392,
  status: 'estimated', basis: 'medicare_assumed_office_advance',
  reason: 'Collect a refundable 20% Part B advance with the deductible assumed met.',
  collection_rule: { mode: 'original_medicare_assumed_office_advance' }, services: [] }
assumedAdvance.encounter_summary = { collect_today_cents: 2392, complete: false }
const advanceModel = deriveCommercialEstimateView({ result: assumedAdvance,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: true, recovering: false })
assert.equal(advanceModel.supportedAmount, true)
assert.equal(advanceModel.amountText, '$23.92')
assert.match(nextStep(advanceModel, assumedAdvance).title, /Collect \$23\.92 refundable advance/)
const advanceTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: advanceModel, result: assumedAdvance }))
assert.match(advanceTable, /Amount to collect at visit · refundable Medicare advance/)
assert.match(advanceTable, /\$23\.92/)
assert.doesNotMatch(advanceTable, /do not collect yet/)
const advanceSummary = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { model: advanceModel, result: assumedAdvance, partialCopay: null, visibleAmount: true }))
assert.match(advanceSummary, /Amount to collect at visit · refundable Medicare advance/)
assert.match(advanceSummary, /\$23\.92/)

const blocked = { check_id: 'synthetic-check', appointment_id: 'synthetic-visit',
  payment_mode: 'insurance', eligibility_request_state: 'not_requested',
  eligibility_failure: { kind: 'provider_enrollment' },
  benefits: { original_medicare: true } }
assert.equal(blockedMedicareCheckCanResume(blocked), true)
assert.equal(blockedMedicareCheckCanResume({ ...blocked,
  benefits: {}, plan: 'MB', payer: 'Medicare of Texas', stedi_payer: { id: 'CMS' } }), true)
assert.equal(blockedMedicareCheckCanResume({ ...blocked,
  eligibility_request_state: 'indeterminate' }), false)
assert.equal(blockedMedicareCheckCanResume({ ...blocked,
  recovery: { state: 'pending' } }), false)
assert.equal(blockedMedicareCheckCanResume({ ...blocked,
  recovery: { state: 'indeterminate' } }), false)
assert.equal(blockedMedicareCheckCanResume({ ...blocked,
  eligibility_failure: { kind: 'member_inactive' } }), false)
assert.equal(blockedMedicareCheckCanResume({ ...blocked,
  payment_mode: 'cash' }), false)

const result = {
  payer: 'Blue Cross Blue Shield Tx', service_date: '2026-11-17',
  benefits: { active: true, has_secondary: true, network_status: 'unknown',
    copay_cents: 6000, deductible_annual_cents: 120000,
    deductible_remaining_cents: 120000, oop_annual_cents: 450000,
    oop_remaining_cents: 443428, medicare_part_b_secondary: {
      status: 'reported', payer: 'Original Medicare Part B', evidence_paths: ['synthetic-row'],
    }, reported_options: [] },
  identity: { status: 'warning', match_version: 2, binding: 'synthetic',
    reconciliation_rule: 'payer_matched_patient' },
  recovery: { reason_code: 'multiple_active_policies', active_policy_count: 3 },
  price_range: { mode: 'services', complete: false, lines: [{ id: 'office', code: '99203',
    units: 1, allowed_cents: null, benefits: { active: true, copay_cents: 6000,
      deductible_applies: false } }] },
  collection_guidance: { amount_cents: 0, status: 'zero_advance', basis: 'claim_after_service',
    reason: 'Collect no office copay at check-in; submit the claims.',
    collection_rule: { mode: 'cms_msp_part_b_deferral', reference: 'CMS MSP manual' } },
  encounter_summary: { collect_today_cents: 0, complete: false },
}
const model = { cash: false, previousEstimate: false, calculating: false,
  supportedAmount: false, amountText: 'Insured amount unavailable',
  networkLabel: 'Provider network tier missing', cashPrice: '$250.00' }
const row = collectionAtVisitRow(result, model, {
  combinedPlan: null, feeProxy: null, aetnaPlanning: null, aetnaCopayPlanning: null,
  officeReferenceCopay: null, humanaReferenceCopay: null, partialOfficeCopay: null,
  pendingAetnaCopay: null, priorDateAetnaCopay: null, pendingBluecardCopay: null,
  cardPlanningCopay: null, cignaCard: null, automaticCashFallback: false,
  cignaFeeProxy: false, proxyFormula: undefined,
})
assert.equal(row.label, 'Amount to collect at visit')
assert.equal(row.value, '$0.00')
assert.match(row.detail, /no office copay/i)
const summary = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
  model, result, partialCopay: null, visibleAmount: true,
}))
assert.match(summary, /Amount to collect at visit/)
assert.match(summary, /\$0\.00/)
assert.doesNotMatch(summary, /Confirm payer order/)
const table = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, { model, result }))
assert.match(table, /Amount to collect at visit/)
assert.match(table, /\$0\.00/)
assert.match(table, /\$60\.00/)
assert.match(table, /\$1,200\.00/)
assert.match(table, /\$4,434\.28/)

const primary = structuredClone(result)
primary.payer = 'Medicare of Texas'
primary.stedi_payer = { id: 'JDNSN', name: 'National Centers for Medicare & Medicaid Services' }
primary.recovery = {}
primary.benefits.has_secondary = false
primary.benefits.medicare_part_b_secondary = null
primary.benefits.copay_cents = null
primary.benefits.original_medicare = true
primary.benefits.deductible_annual_cents = 28300
primary.benefits.deductible_remaining_cents = 0
primary.benefits.coinsurance_percent = '20'
primary.benefits.has_secondary = false
primary.price_range = { mode: 'services', complete: true,
  patient_min_cents: 2392, patient_max_cents: 2392,
  lines: [{ id: 'office', code: '99203', units: 1, allowed_cents: 11960,
    allowed_basis: 'medicare_fee_schedule', calculation: { patient_cents: 2392,
      plan_cents: 9568 }, benefits: { active: true, deductible_remaining_cents: 0,
      coinsurance_percent: '20' } }] }
primary.collection_guidance = { amount_cents: 2392, status: 'estimated', basis: 'anticipated_services',
  services: [],
  reason: 'Estimated 20% of the clinic-approved Medicare office fee after a met deductible.',
  collection_rule: { mode: 'original_medicare_office_coinsurance', reference: 'Clinic Medicare schedule' } }
primary.encounter_summary = { collect_today_cents: 2392, complete: true,
  estimated_total_patient_min_cents: 2392, estimated_total_patient_max_cents: 2392 }
const primaryModel = deriveCommercialEstimateView({ result: primary,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: false, recovering: false })
assert.equal(primaryModel.supportedAmount, true)
assert.equal(primaryModel.amountText, '$23.92')
const primaryTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: primaryModel, result: primary }))
assert.match(primaryTable, /Amount to collect at visit/)
assert.match(primaryTable, /\$23\.92/)
assert.match(primaryTable, /20%/)
assert.match(primaryTable, /Provider billing status/)
assert.match(primaryTable, /Original Medicare has no plan network tier/)

const ncs = structuredClone(primary)
ncs.benefits.deductible_remaining_cents = null
ncs.benefits.qmb_status = 'unknown'
ncs.price_range = { mode: 'services', complete: false, lines: [{
  id: 'ncs', code: '95907', units: 1, allowed_cents: null,
  benefits: { active: true, deductible_annual_cents: 28300,
    deductible_remaining_cents: null, coinsurance_percent: '20.0' },
}] }
ncs.collection_guidance = { amount_cents: 0, status: 'zero_advance',
  basis: 'claim_after_service', services: [],
  reason: 'Collect $0 at arrival for CPT 95907: the clinic has no approved Medicare fee and Medicare did not report the remaining Part B deductible. Final balance follows the claim.',
  collection_rule: { mode: 'original_medicare_ncs_deferral', reference: 'Clinic Original Medicare collection policy' },
}
ncs.encounter_summary = { collect_today_cents: 0, complete: false }
const ncsModel = deriveCommercialEstimateView({ result: ncs, appointments: [],
  selectedVisit: null, busy: false, error: null, readOnly: false, recovering: false })
assert.equal(ncsModel.supportedAmount, true)
assert.equal(ncsModel.amountText, '$0.00')
const ncsTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: ncsModel, result: ncs }))
assert.match(ncsTable, /Amount to collect at visit/)
assert.match(ncsTable, /\$0\.00/)
assert.match(ncsTable, /no approved Medicare fee/)
assert.doesNotMatch(ncsTable, /link the exact plan/)
assert.doesNotMatch(ncsTable, /clinic Medicare fee supports this estimate/)

const uncodedEmg = structuredClone(ncs)
uncodedEmg.service_plan = { kind: 'emg_ncs', method: 'unavailable', recommended_ids: [] }
uncodedEmg.selected_ids = []
uncodedEmg.codes = Array.from({ length: 7 }, (_, index) => ({
  id: `ncs-option:${95907 + index}`, code: String(95907 + index), units: 1,
  source: 'conditional NCS alternative',
}))
uncodedEmg.price_range = { mode: 'alternatives', complete: false, lines: uncodedEmg.codes.map((row) => ({
  ...row, allowed_cents: null, benefits: uncodedEmg.benefits,
})) }
uncodedEmg.collection_guidance = { amount_cents: 0, status: 'zero_advance',
  basis: 'claim_after_service', services: [],
  reason: 'Collect $0 at arrival while the clinical order and billable CPT are unconfirmed.',
  collection_rule: { mode: 'original_medicare_uncoded_emg_deferral', reference: 'Clinic Original Medicare collection policy' },
}
const uncodedEmgModel = deriveCommercialEstimateView({ result: uncodedEmg, appointments: [],
  selectedVisit: null, busy: false, error: null, readOnly: false, recovering: false })
assert.equal(uncodedEmgModel.amountText, '$0.00')
assert.equal(nextStep(uncodedEmgModel, uncodedEmg).title, 'Collect $0 at check-in')
const uncodedEmgTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: uncodedEmgModel, result: uncodedEmg }))
assert.match(uncodedEmgTable, /Amount to collect at visit[^]*?\$0\.00/)
assert.match(uncodedEmgTable, /billable CPT are unconfirmed/)

const qmbPrimary = structuredClone(primary)
qmbPrimary.benefits.qmb_status = 'protected'
qmbPrimary.collection_guidance = { amount_cents: 0, status: 'zero_advance',
  basis: 'qmb_protection', services: [],
  reason: 'Confirmed QMB protection prohibits collecting Medicare cost sharing.' }
qmbPrimary.encounter_summary.collect_today_cents = 0
const qmbModel = deriveCommercialEstimateView({ result: qmbPrimary,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: false, recovering: false })
const qmbTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: qmbModel, result: qmbPrimary }))
assert.match(qmbTable, /Confirmed QMB protection makes Medicare cost sharing \$0/)
assert.match(qmbTable, /Amount to collect at visit/)
assert.match(qmbTable, /\$0\.00/)

const qmbWithAdditionalCoverage = structuredClone(qmbPrimary)
qmbWithAdditionalCoverage.benefits.has_secondary = true
qmbWithAdditionalCoverage.price_range.lines[0].benefits.has_secondary = true
qmbWithAdditionalCoverage.coverage_records = [{ status: 'active', order: 1 }]
assert.equal(payerOrderRow(qmbWithAdditionalCoverage, qmbWithAdditionalCoverage.benefits)?.value,
  'Other coverage reported · claim order not verified')
assert.equal(firstSelectedCptIssue(qmbWithAdditionalCoverage), null)
const nonQmbAdditionalCoverage = structuredClone(qmbWithAdditionalCoverage)
nonQmbAdditionalCoverage.collection_guidance.basis = 'anticipated_services'
assert.match(firstSelectedCptIssue(nonQmbAdditionalCoverage), /other coverage/)
const qmbAdditionalModel = deriveCommercialEstimateView({ result: qmbWithAdditionalCoverage,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: false, recovering: false })
assert.equal(qmbAdditionalModel.supportedAmount, true)
assert.equal(qmbAdditionalModel.amountText, '$0.00')
assert.equal(qmbAdditionalModel.networkLabel, 'Original Medicare · no plan network tier')
assert.equal(qmbAdditionalModel.networkTone, 'is-reported')
const qmbArrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
  model: qmbAdditionalModel, result: qmbWithAdditionalCoverage,
  partialCopay: null, visibleAmount: true,
}))
assert.match(qmbArrival, /Amount to collect (?:now|at visit)/)
assert.match(qmbArrival, /\$0\.00/)
assert.doesNotMatch(qmbArrival, /Confirm payer order/)
const qmbSourceRows = renderToStaticMarkup(React.createElement(PayerReportedPlanFigures,
  { result: qmbWithAdditionalCoverage }))
assert.doesNotMatch(qmbSourceRows, /network tier before using these figures/)
const qmbWithMultiplePolicies = structuredClone(qmbWithAdditionalCoverage)
qmbWithMultiplePolicies.recovery = { reason_code: 'multiple_active_policies', active_policy_count: 2 }
assert.equal(deriveCommercialEstimateView({ result: qmbWithMultiplePolicies,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: false, recovering: false }).supportedAmount, true)
const staleQmb = structuredClone(qmbWithAdditionalCoverage)
staleQmb.benefits.service_date_matches = false
assert.equal(deriveCommercialEstimateView({ result: staleQmb,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: false, recovering: false }).supportedAmount, false)
const inactiveQmbLine = structuredClone(qmbWithAdditionalCoverage)
inactiveQmbLine.price_range.lines[0].benefits.active = false
assert.equal(deriveCommercialEstimateView({ result: inactiveQmbLine,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: false, recovering: false }).supportedAmount, false)

const medicareWithSecondary = structuredClone(primary)
medicareWithSecondary.benefits.has_secondary = true
medicareWithSecondary.price_range.complete = false
medicareWithSecondary.price_range.lines[0].calculation = null
medicareWithSecondary.price_range.lines[0].benefits.has_secondary = true
medicareWithSecondary.price_range.lines[0].rate_resolution = { status: 'RESOLVED' }
medicareWithSecondary.recovery = { reason_code: 'multiple_active_policies', active_policy_count: 2 }
medicareWithSecondary.coverage_records = [
  { id: 'primary', status: 'active', order: 1, payer: ['Medicare of Texas'] },
  { id: 'secondary', status: 'active', order: 2, payer: ['Supplement'] },
]
medicareWithSecondary.insurance_details = { coverage_id: 'primary' }
medicareWithSecondary.collection_guidance = {
  amount_cents: 0, status: 'zero_advance', basis: 'claim_after_service',
  reason: 'No advance while Medicare and the secondary claim coordinate.', services: [],
  collection_rule: { mode: 'original_medicare_office_deferral', reference: 'Clinic policy' },
}
medicareWithSecondary.encounter_summary = { collect_today_cents: 0, complete: false }
const secondaryModel = deriveCommercialEstimateView({ result: medicareWithSecondary,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: false, recovering: false })
assert.equal(secondaryModel.supportedAmount, true)
assert.equal(secondaryModel.amountText, '$0.00')
const secondaryTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: secondaryModel, result: medicareWithSecondary }))
assert.match(secondaryTable, /\$0\.00/)
assert.match(secondaryTable, /Multiple active policies · order not verified/)
assert.doesNotMatch(secondaryTable, /provisional Medicare share before secondary payment/)
assert.match(secondaryTable, /No Original Medicare annual maximum/)

const verifiedOffice = structuredClone(medicareWithSecondary)
verifiedOffice.coverage_records[1].payer = ['Blue Cross Blue Shield Tx']
verifiedOffice.collection_guidance = {
  amount_cents: 2392, status: 'estimated', basis: 'medicare_verified_office_advance',
  primary_medicare_share_cents: 2392, reference_fee_cents: 11960,
  reason: 'Collect the refundable 20% Medicare Part B share; reconcile Blue Cross and refund any excess.',
  collection_rule: { mode: 'original_medicare_verified_office_advance' }, services: [],
}
verifiedOffice.encounter_summary.collect_today_cents = 2392
const verifiedOfficeModel = deriveCommercialEstimateView({ result: verifiedOffice,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: false, recovering: false })
assert.equal(verifiedOfficeModel.supportedAmount, true)
assert.equal(verifiedOfficeModel.amountText, '$23.92')
assert.match(nextStep(verifiedOfficeModel, verifiedOffice).title, /Collect \$23\.92 refundable advance/)
const verifiedOfficeTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: verifiedOfficeModel, result: verifiedOffice }))
assert.match(verifiedOfficeTable, /Amount to collect at visit · refundable Medicare advance/)
assert.match(verifiedOfficeTable, /\$23\.92/)
assert.match(verifiedOfficeTable, /20% × \$119\.60/)
const verifiedOfficeArrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { model: verifiedOfficeModel, result: verifiedOffice,
    partialCopay: null, visibleAmount: true }))
assert.match(verifiedOfficeArrival, /Amount to collect at visit · refundable Medicare advance/)
assert.match(verifiedOfficeArrival, /\$23\.92/)
assert.doesNotMatch(verifiedOfficeArrival, /Confirm payer order/)

const dbsWithSecondary = structuredClone(medicareWithSecondary)
dbsWithSecondary.price_range.lines = [
  { id: 'office', code: '99214', units: null, allowed_cents: null,
    benefits: dbsWithSecondary.benefits },
  { id: 'device', code: '95970', units: null, allowed_cents: null,
    benefits: dbsWithSecondary.benefits },
]
dbsWithSecondary.codes = [
  { id: 'office', code: '99214', units: null, source: 'eCW scheduled service' },
  { id: 'device', code: '95970', units: null, source: 'eCW scheduled service' },
]
dbsWithSecondary.selected_ids = ['office', 'device']
dbsWithSecondary.collection_guidance = {
  amount_cents: 3151, status: 'estimated', basis: 'medicare_dbs_refundable_advance',
  reason: 'A refundable Medicare Part B advance; reconcile both claims.', services: [],
  primary_medicare_share_cents: 3151, reference_total_cents: 15754,
  reference_lines: [
    { code: '99214', allowed_cents: 13741, primary_coinsurance_cents: 2748, assumed_units: 1 },
    { code: '95970', allowed_cents: 2013, primary_coinsurance_cents: 403, assumed_units: 1 },
  ],
  collection_rule: { mode: 'original_medicare_dbs_refundable_advance', reference: 'CMS October Houston' },
}
dbsWithSecondary.encounter_summary.collect_today_cents = 3151
const dbsModel = deriveCommercialEstimateView({ result: dbsWithSecondary,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: false, recovering: false })
assert.equal(dbsModel.amountText, '$31.51')
const dbsArrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
  model: dbsModel, result: dbsWithSecondary, partialCopay: null, visibleAmount: true,
}))
assert.match(dbsArrival, /\$31\.51/)
assert.doesNotMatch(dbsArrival, /Check coverage/i)
const dbsTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: dbsModel, result: dbsWithSecondary }))
assert.match(dbsTable, /CPT 99214/)
assert.match(dbsTable, /CPT 95970/)
assert.match(dbsTable, /Amount to collect at visit[^]*?\$31\.51/)
assert.match(dbsTable, /\$137\.41 × 20% = \$27\.48/)
assert.match(dbsTable, /\$20\.13 × 20% = \$4\.03/)
assert.doesNotMatch(dbsTable, /self-pay price|Check coverage/i)

const pendingMedicare = structuredClone(medicareWithSecondary)
pendingMedicare.eligibility_request_state = 'pending'
pendingMedicare.collection_guidance.amount_cents = null
pendingMedicare.encounter_summary.collect_today_cents = null
const pendingModel = deriveCommercialEstimateView({ result: pendingMedicare,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: false, recovering: false })
assert.equal(pendingModel.calculating, true)
assert.notEqual(pendingModel.amountText, '$0.00')

const texasPartB = structuredClone(primary)
texasPartB.stedi_payer.id = '04412'
texasPartB.benefits.original_medicare = true
texasPartB.benefits.deductible_annual_cents = 28300
texasPartB.benefits.deductible_remaining_cents = 0
texasPartB.price_range = { mode: 'services', complete: false, lines: [{
  id: 'office', code: '99203', units: 1, allowed_cents: null,
  benefits: { active: true, deductible_remaining_cents: 0, coinsurance_percent: '20' },
}] }
texasPartB.collection_guidance = { amount_cents: null, status: 'action_required',
  basis: 'missing_collection_inputs', services: [], reason: 'The Medicare fee is unavailable.' }
texasPartB.encounter_summary = { collect_today_cents: null, complete: false }
const texasModel = deriveCommercialEstimateView({ result: texasPartB,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: false, recovering: false })
assert.notEqual(nextStep(texasModel, texasPartB).title, 'Verify network')
const texasTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: texasModel, result: texasPartB }))
assert.match(texasTable, /Provider billing status/)
assert.match(texasTable, /Original Medicare has no plan network tier/)
assert.match(texasTable, /Amount to collect at visit/)
assert.doesNotMatch(texasTable, /Amount to collect at visit[^]*?\$0\.00/)
assert.doesNotMatch(texasTable, /cash option|self-pay price/i)

const injectionVisit = structuredClone(texasPartB)
injectionVisit.price_range.lines = [
  { id: 'office', code: '99212', units: 1, allowed_cents: null,
    rate_resolution: { status: 'MISSING' }, benefits: { active: true } },
  { id: 'injection', code: '96372', units: 1, allowed_cents: 1547,
    allowed_basis: 'medicare_fee_schedule', benefits: { active: true } },
]
injectionVisit.collection_guidance = { amount_cents: 0, status: 'zero_advance',
  basis: 'claim_after_service', reason: 'No advance for the injection visit while coding and the claim price remain unconfirmed.',
  services: [],
  collection_rule: { mode: 'original_medicare_injection_deferral', reference: 'Clinic Medicare policy' } }
injectionVisit.encounter_summary.collect_today_cents = 0
const injectionModel = deriveCommercialEstimateView({ result: injectionVisit,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: false, recovering: false })
assert.equal(injectionModel.supportedAmount, true)
assert.notEqual(nextStep(injectionModel, injectionVisit).title, 'Verify network')
const injectionTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: injectionModel, result: injectionVisit }))
assert.match(injectionTable, /Visit cost and collection[^]*?open=""/)
assert.match(injectionTable, /Provider billing status/)
assert.match(injectionTable, /96372-only illustration/)
assert.match(injectionTable, /\$3\.09 before other coverage/)
assert.match(injectionTable, /Amount to collect at visit/)
assert.match(injectionTable, /\$0\.00/)
assert.match(injectionTable, /No advance for the injection visit/)

const texasAlternatives = structuredClone(texasPartB)
texasAlternatives.service_date = '2026-10-13'
texasAlternatives.benefits.has_secondary = true
texasAlternatives.recovery = { reason_code: 'multiple_active_policies', active_policy_count: 2 }
texasAlternatives.price_range = { mode: 'alternatives', complete: false,
  lines: ['99202', '99203', '99204', '99205'].map(code => ({
    id: code, code, units: 1, allowed_cents: null, benefits: { active: true },
  })) }
texasAlternatives.encounter_summary = { collect_today_cents: 0, complete: false }
texasAlternatives.collection_guidance = { amount_cents: 0, status: 'zero_advance',
  basis: 'claim_after_service', services: [],
  reason: 'Multiple active policies need claim coordination.',
  collection_rule: { mode: 'original_medicare_office_deferral', reference: 'Clinic policy' } }
texasAlternatives.codes = []
const alternativesModel = deriveCommercialEstimateView({ result: texasAlternatives,
  appointments: [], selectedVisit: null, busy: false, error: null,
  readOnly: false, recovering: false })
assert.equal(alternativesModel.supportedAmount, true)
assert.equal(alternativesModel.amountText, '$0.00')
const alternativesTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: alternativesModel, result: texasAlternatives }))
assert.match(alternativesTable, /Amount to collect at visit/)
assert.match(alternativesTable, /\$0\.00/)
assert.doesNotMatch(alternativesTable, /cash option|self-pay price/i)
