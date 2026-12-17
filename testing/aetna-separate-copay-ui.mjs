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
const { aetnaOfficePlanningCopay } = await load('../frontend/src/features/commercial-estimate/payerReportedPartialCopay.ts')
const { aetnaPriorDateReferenceCopay } = await load('../frontend/src/features/commercial-estimate/aetnaPriorDateReferenceCopay.ts')
const { collectionAtVisitRow } = await load('../frontend/src/features/commercial-estimate/collectionAtVisitRow.ts')
const { commercialAllowedTotalRow } = await load('../frontend/src/features/commercial-estimate/commercialCptRows.ts')
const { deriveCommercialEstimateView } = await load('../frontend/src/features/commercial-estimate/deriveCommercialEstimateView.ts')
const { commercialOopRows } = await load('../frontend/src/features/commercial-estimate/commercialOopRows.ts')
const { default: PayerReportedPlanFigures } = await load('../frontend/src/features/commercial-estimate/PayerReportedPlanFigures.tsx')
const { suggestedDiagnosisRows } = await load('../frontend/src/features/commercial-estimate/suggestedDiagnosisRows.ts')
const { commercialRequirementRows } = await load('../frontend/src/features/commercial-estimate/commercialRequirementStatus.ts')
const { payerOrderRow, referenceCoverageRow, networkRow } = await load('../frontend/src/features/commercial-estimate/referenceCoverageRow.ts')
const { coveragePolicyStatus } = await load('../frontend/src/features/commercial-estimate/coveragePolicyStatus.ts')
const { default: CommercialCostBreakdown } = await load('../frontend/src/features/commercial-estimate/CommercialCostBreakdown.tsx')
const { default: ArrivalAmountSummary } = await load('../frontend/src/features/commercial-estimate/ArrivalAmountSummary.tsx')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')

const terms = { active: true, network_status: 'in_network', service_date_matches: true,
  selected_benefit_ids: ['synthetic-office-copay'], copay_cents: 4000, coinsurance_percent: '0',
  deductible_applies: false, oop_remaining_cents: 0, separate_copay_limit: true,
  copay_remaining_cents: 90000 }
const result = { payer: 'Aetna', service_date: '2026-11-06',
  identity: { status: 'matched', binding: 'synthetic-current-binding', match_version: 2 },
  benefits: { active: true, network_status: 'in_network', network_source: 'payer_participation_message',
    service_date_matches: true, oop_remaining_cents: 0 },
  price_range: { complete: false, mode: 'services', lines: [
    { id: 'office', code: '99213', units: 1, benefits: terms },
  ] },
  collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs',
    positive_advance_policy_missing: true, reason: 'The payer route needs an approved advance policy.' } }
const model = { cash: false, calculating: false, previousEstimate: false, supportedAmount: false }
const aetnaFee = { ...result, price_range: { ...result.price_range,
  lines: [{ ...result.price_range.lines[0], allowed_cents: 7553,
    allowed_basis: 'aetna_fee_schedule' }] } }
assert.equal(commercialAllowedTotalRow(aetnaFee, {
  healthselectZero: false, cardPlanningCopay: null, dsnpOffice: false,
  automaticCashFallback: false, lineAllowedTotal: 7553,
  bluecardDeductible: null, botoxPreview: null,
}).label, 'Clinic Aetna fee reference')
const planning = aetnaOfficePlanningCopay(result, model, result.price_range.lines)
assert.equal(planning, 4000)
assert.equal(aetnaOfficePlanningCopay({ ...result, price_range: { ...result.price_range,
  lines: [{ ...result.price_range.lines[0], benefits: { ...terms, copay_remaining_cents: 1000 } }] } },
model, [{ ...result.price_range.lines[0], benefits: { ...terms, copay_remaining_cents: 1000 } }]), 1000)
assert.equal(aetnaOfficePlanningCopay({ ...result, price_range: { ...result.price_range,
  lines: [{ ...result.price_range.lines[0], benefits: { ...terms, copay_remaining_cents: null } }] } },
model, [{ ...result.price_range.lines[0], benefits: { ...terms, copay_remaining_cents: null } }]), null)
assert.equal(aetnaOfficePlanningCopay({ ...result, identity: { status: 'review' } },
model, result.price_range.lines), null)
assert.equal(aetnaOfficePlanningCopay(result, model, [
  { ...result.price_range.lines[0], benefits: { ...terms, separate_copay_limit: false } },
]), null)

const row = collectionAtVisitRow(result, model, { combinedPlan: null, feeProxy: null,
  aetnaPlanning: null, aetnaCopayPlanning: planning, officeReferenceCopay: null,
  humanaReferenceCopay: null, partialOfficeCopay: null, pendingAetnaCopay: null,
  cardPlanningCopay: null, automaticCashFallback: false, cignaFeeProxy: false,
  proxyFormula: undefined })
assert.match(row.label, /pending/i)
assert.match(row.value, /\$40\.00/)
assert.match(row.detail, /\$900\.00/)
assert.match(row.detail, /policy/i)
const paidRow = collectionAtVisitRow({ ...result, encounter_summary: { payments_verified_cents: 1000 } },
  model, { combinedPlan: null, feeProxy: null, aetnaPlanning: null, aetnaCopayPlanning: planning,
    officeReferenceCopay: null, humanaReferenceCopay: null, partialOfficeCopay: null,
    pendingAetnaCopay: null, cardPlanningCopay: null, automaticCashFallback: false,
    cignaFeeProxy: false, proxyFormula: undefined })
assert.match(paidRow.value, /\$30\.00/)

const oopRows = commercialOopRows(result, result, result.benefits, false, false, null)
assert.match(oopRows.find((entry) => entry.label === 'Individual out-of-pocket maximum').detail, /separate copay/i)
assert.match(oopRows.find((entry) => entry.label === 'Separate office copay maximum').value, /\$900\.00/)
const ambiguousResult = { ...result, benefits: { ...result.benefits, oop_annual_cents: 0,
  reported_options: [
    { kind: 'out_of_pocket', service_type_code: '30', plan_association: 'medical',
      coverage_level: 'INDIVIDUAL', network: 'IN_AND_OUT_OF_NETWORK',
      time_period: 'CALENDAR_YEAR', amount_cents: 0, plan_index: 0 },
    { kind: 'out_of_pocket', service_type_code: '30', plan_association: 'medical',
      coverage_level: 'INDIVIDUAL', network: 'IN_AND_OUT_OF_NETWORK',
      time_period: 'REMAINING', amount_cents: 0, plan_index: 0 },
    { kind: 'out_of_pocket', service_type_code: '30', plan_association: 'medical',
      coverage_level: 'FAMILY', network: 'IN_NETWORK',
      time_period: 'REMAINING', amount_cents: 28407, plan_index: 0 },
  ] }, price_range: { ...result.price_range, lines: [{ ...result.price_range.lines[0],
    benefits: { ...terms, separate_copay_limit: false, copay_remaining_cents: null } }] } }
const ambiguousRows = commercialOopRows(ambiguousResult, ambiguousResult,
  ambiguousResult.benefits, false, false, null)
assert.equal(ambiguousRows.find((entry) => entry.label === 'Individual out-of-pocket maximum').value,
  'Not returned for this visit')
assert.match(ambiguousRows.find((entry) => entry.label === 'Individual out-of-pocket maximum').detail,
  /Confirm which limit applies/)
const ambiguousTermsHtml = renderToStaticMarkup(React.createElement(PayerReportedPlanFigures,
  { result: ambiguousResult }))
assert.match(ambiguousTermsHtml, /Confirm combined \$0 rows with payer/)
assert.doesNotMatch(ambiguousTermsHtml, /Individual out-of-pocket remaining/)
const secondaryResult = {
  ...result,
  benefits: { ...result.benefits, has_secondary: true, primary_secondary_order: {
    status: 'verified', primary_payer_id: '60054', secondary_payer: 'Medicare',
    evidence_paths: ['synthetic-secondary-row'],
  } },
  recovery: { reason_code: 'multiple_active_policies', active_policy_count: 2 },
  price_range: { ...result.price_range, lines: [{ ...result.price_range.lines[0],
    benefits: { ...terms, oop_remaining_cents: 80000, separate_copay_limit: false,
      copay_remaining_cents: null } }] },
}
const secondaryCopay = aetnaOfficePlanningCopay(
  secondaryResult, model, secondaryResult.price_range.lines,
)
assert.equal(secondaryCopay, 4000)
const secondaryRow = collectionAtVisitRow(secondaryResult, model, {
  combinedPlan: null, feeProxy: null, aetnaPlanning: null,
  aetnaCopayPlanning: secondaryCopay, officeReferenceCopay: null,
  humanaReferenceCopay: null, partialOfficeCopay: null, pendingAetnaCopay: null,
  cardPlanningCopay: null, automaticCashFallback: false, cignaFeeProxy: false,
  proxyFormula: undefined,
})
assert.match(secondaryRow.label, /pending secondary claim/i)
assert.match(secondaryRow.value, /\$40\.00.*copay/i)
assert.match(secondaryRow.detail, /Medicare.*secondary|secondary.*Medicare/i)
assert.equal(aetnaOfficePlanningCopay({ ...secondaryResult, identity: { status: 'review' } },
  model, secondaryResult.price_range.lines), null)
assert.equal(aetnaOfficePlanningCopay({ ...secondaryResult, benefits: {
  ...secondaryResult.benefits, network_status: 'unknown' } },
model, secondaryResult.price_range.lines), null)
assert.match(suggestedDiagnosisRows('Dizziness, prior workup')[0].value, /R42/)
const priorDay = {
  ...secondaryResult,
  service_date: '2026-11-10',
  plan_details: { stedi: { names: ['Aetna Choice POS II'] } },
  requested_service_types: ['98'],
  benefits: { ...secondaryResult.benefits, service_date_matches: false,
    reported_options: [{ kind: 'copay', service_type_code: '98', coverage_level: 'INDIVIDUAL',
      network: 'IN_NETWORK', payer_note: 'Specialist Visit or Evaluation',
      plan_association: 'medical', amount_cents: 4000 }] },
  price_range: { ...secondaryResult.price_range, lines: [{ ...secondaryResult.price_range.lines[0],
    code: '99203', benefits: { ...secondaryResult.price_range.lines[0].benefits,
      service_date_matches: false } }] },
}
assert.equal(aetnaPriorDateReferenceCopay(priorDay, model), 4000)
const priorDayRow = collectionAtVisitRow(priorDay, model, {
  combinedPlan: null, feeProxy: null, aetnaPlanning: null,
  aetnaCopayPlanning: null, officeReferenceCopay: null, priorDateAetnaCopay: 4000,
  humanaReferenceCopay: null, partialOfficeCopay: null, pendingAetnaCopay: null,
  cardPlanningCopay: null, automaticCashFallback: false, cignaFeeProxy: false,
  proxyFormula: undefined,
})
assert.match(priorDayRow.value, /\$40\.00 if Aetna is the only applicable payer/)
assert.match(priorDayRow.value, /\$0\.00 if Medicare is confirmed secondary/)
assert.equal(priorDayRow.label, 'Amount to collect at visit · Aetna / Medicare scenario')
assert.match(priorDayRow.detail, /Medicare.*adjudication/i)
assert.equal(aetnaPriorDateReferenceCopay({ ...priorDay, identity: { status: 'review' } }, model), null)
assert.equal(aetnaPriorDateReferenceCopay({ ...priorDay, benefits: {
  ...priorDay.benefits, network_status: 'unknown' } }, model), null)
const requirementRows = commercialRequirementRows(priorDay, false, false)
assert.match(requirementRows[0].value, /generally needs no referral/i)
assert.match(requirementRows[1].value, /absent from Aetna precert list/i)
const unknownNetworkPriorDay = {
  ...priorDay,
  benefit_source: 'Stedi',
  benefits: { ...priorDay.benefits, has_secondary: false, primary_secondary_order: undefined,
    network_status: 'unknown', network_source: undefined,
    reported_options: [{ ...priorDay.benefits.reported_options[0],
      coverage_level: 'EMPLOYEE_ONLY', amount_cents: 5500 }] },
  recovery: undefined,
  price_range: { ...priorDay.price_range, lines: [{ ...priorDay.price_range.lines[0],
    benefits: { ...priorDay.price_range.lines[0].benefits,
      copay_cents: 5500, copay_id: 'synthetic-stedi-office-copay',
      selected_benefit_ids: ['synthetic-stedi-office-copay'], network_status: 'unknown' } }] },
}
const unknownNetworkReference = aetnaPriorDateReferenceCopay(unknownNetworkPriorDay, model)
const zeroPriorDay = {
  ...unknownNetworkPriorDay,
  benefits: { ...unknownNetworkPriorDay.benefits, reported_options: [{
    ...unknownNetworkPriorDay.benefits.reported_options[0], amount_cents: 0,
  }] },
  price_range: { ...unknownNetworkPriorDay.price_range, lines: [{
    ...unknownNetworkPriorDay.price_range.lines[0], benefits: {
      ...unknownNetworkPriorDay.price_range.lines[0].benefits, copay_cents: 0,
    },
  }] },
}
assert.equal(aetnaPriorDateReferenceCopay(zeroPriorDay, model), null,
  'Wrong-date $0 copay must not become the visit collection headline')
const zeroPriorDayView = deriveCommercialEstimateView({ result: {
  ...zeroPriorDay,
  collection_guidance: { ...zeroPriorDay.collection_guidance, services: [] },
}, appointments: [], selectedVisit: null, busy: null, error: null, readOnly: true,
recovering: false })
const zeroArrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { model: zeroPriorDayView, result: zeroPriorDay }))
const zeroTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: zeroPriorDayView, result: zeroPriorDay }))
assert.doesNotMatch(zeroArrival, /Payer-reported office copay/)
assert.doesNotMatch(zeroArrival, /<strong[^>]*role="status"[^>]*>US\$0\.00<\/strong>/)
assert.doesNotMatch(zeroTable, /Amount to collect at visit[^<]*office copay reference/)
const cappedOffice = {
  ...zeroPriorDay, service_date: '2026-11-18', reason: 'Six-week follow-up',
  visit_type: 'established',
  insurance_details: { member_id: 'SYNTHETIC', group_number: 'SYNTHETIC-GROUP' },
  benefits: { ...zeroPriorDay.benefits, oop_remaining_cents: 0,
    oop_annual_cents: 400000, deductible_remaining_cents: 0,
    network_status: 'in_network', network_source: 'clinic_attested_aetna_office',
    returned_service_dates: { start: '2026-11-17' },
    reported_options: [
      { kind: 'copay', service_type_code: '98', network: 'IN_NETWORK',
        coverage_level: 'EMPLOYEE_ONLY', amount_cents: 0 },
      { kind: 'coinsurance', service_type_code: '98', network: 'IN_NETWORK',
        coverage_level: 'EMPLOYEE_ONLY', percent: '20.0' },
      { kind: 'out_of_pocket', service_type_code: '30', network: 'IN_NETWORK',
        coverage_level: 'INDIVIDUAL', time_period: 'CALENDAR_YEAR', amount_cents: 400000,
        plan_association: 'medical' },
      { kind: 'out_of_pocket', service_type_code: '30', network: 'IN_NETWORK',
        coverage_level: 'INDIVIDUAL', time_period: 'REMAINING', amount_cents: 0,
        plan_association: 'medical' },
    ] },
  price_range: { ...zeroPriorDay.price_range, lines: [{
    ...zeroPriorDay.price_range.lines[0], code: '99213', units: 1,
  }] },
  aetna_office_planning: { status: 'planning_only', code: '99213', allowed_cents: 7553,
    gross_coinsurance_cents: 1511, deductible_applies_cents: 0,
    deductible_waived_cents: 0, deductible_remaining_cents: 0,
    oop_remaining_cents: 0, coinsurance_percent: '20.0', collectable: false,
    payer_response_date: '2026-11-17', service_date: '2026-11-18' },
  collection_guidance: { amount_cents: 0, status: 'zero_advance', basis: 'claim_after_service',
    reason: 'Collect $0 at check-in for covered in-network care.',
    collection_rule: { mode: 'aetna_office_individual_oop_deferral' }, services: [] },
  encounter_summary: { collect_today_cents: 0, payments_verified_cents: 0 },
}
const cappedView = deriveCommercialEstimateView({ result: cappedOffice,
  appointments: [], selectedVisit: null, busy: null, error: null, readOnly: true,
  recovering: false })
assert.equal(cappedView.supportedAmount, true)
assert.match(cappedView.networkLabel, /In network/)
assert.equal(cappedView.policyStatus, 'Aetna office benefits · $0 check-in')
assert.equal(cappedView.networkTone, 'is-confirmed')
assert.equal(cappedView.coverageTone, 'is-confirmed')
const cappedArrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { model: cappedView, result: cappedOffice, partialCopay: null, visibleAmount: true }))
const cappedTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: cappedView, result: cappedOffice }))
assert.match(cappedArrival, /\$75\.53 clinic Aetna fee reference/)
assert.match(cappedArrival, /20(?:\.0)?% × \$75\.53 = \$15\.11/)
assert.match(cappedArrival, /\$0\.00/)
assert.match(cappedTable, /Clinic Aetna fee reference.*\$75\.53/)
assert.match(cappedTable, /Member and group.*SYNTHETIC-GROUP/)
assert.match(cappedTable, /Network.*In network/)
assert.match(cappedTable, /Conditional patient share.*\$0\.00/)
assert.match(cappedTable, /Gross coinsurance.*\$15\.11/)
assert.match(cappedTable, /Estimated Aetna share.*\$75\.53/)
assert.match(cappedTable, /Amount to collect at visit.*\$0\.00/)
assert.doesNotMatch(cappedTable, /verification pending|do not collect yet/i)
const teleCapped = {
  ...cappedOffice,
  aetna_office_planning: { ...cappedOffice.aetna_office_planning,
    coinsurance_scope: 'telemedicine_reference' },
  benefits: { ...cappedOffice.benefits, reported_options:
    cappedOffice.benefits.reported_options.map((row) =>
      ['copay', 'coinsurance'].includes(row.kind)
        ? { ...row, id: `tele-${row.kind}`, payer_note: 'Telemedicine Specialist Visit or Evaluation' }
        : row) },
  price_range: { ...cappedOffice.price_range, lines: [
    { ...cappedOffice.price_range.lines[0], benefits: {
      ...cappedOffice.price_range.lines[0].benefits,
      copay_id: 'tele-copay', coinsurance_id: 'tele-coinsurance' } }] },
}
const teleView = deriveCommercialEstimateView({ result: teleCapped,
  appointments: [], selectedVisit: null, busy: null, error: null, readOnly: true,
  recovering: false })
const teleTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: teleView, result: teleCapped }))
const teleFigures = renderToStaticMarkup(React.createElement(PayerReportedPlanFigures,
  { result: teleCapped }))
assert.match(teleFigures, /Telemedicine specialist copay/)
assert.doesNotMatch(teleFigures, /Match this plan and rendering provider/i)
assert.match(teleTable, /20(?:\.0)?% telemedicine reference; in-person rate not returned/)
assert.match(teleTable, /Illustrative coinsurance before cap.*\$15\.11/)
assert.match(teleTable, /Amount to collect at visit.*\$0\.00/)
assert.doesNotMatch(teleTable, /verification pending|do not collect yet|Match this plan and rendering provider/i)
const assumedVideo = {
  ...teleCapped, aetna_office_planning: null,
  price_range: { ...teleCapped.price_range, mode: 'services', lines: [{ ...teleCapped.price_range.lines[0],
    allowed_cents: 7553, unit_allowed_cents: 7553, allowed_basis: 'aetna_fee_schedule',
    rate_resolution: { status: 'RESOLVED' } }] },
  appointment_context: { place_of_service: '10' },
  telehealth: { place_of_service: '10', modality: 'audio_video' },
  benefits: { ...teleCapped.benefits, service_date_matches: false,
    network_status: 'unknown', network_source: null, oop_remaining_cents: 761 },
  collection_guidance: { amount_cents: 761, status: 'estimated',
    basis: 'aetna_clinic_assumed_televisit', reference_total_cents: 761,
    assumed_coinsurance_percent: '20', assumed_gross_coinsurance_cents: 1511,
    assumed_copay_cents: 0, reason: 'Clinic-assumed video advance.',
    collection_rule: { mode: 'aetna_clinic_assumed_televisit' }, services: [] },
  encounter_summary: { collect_today_cents: 761, payments_verified_cents: 0 },
}
const assumedView = deriveCommercialEstimateView({ result: assumedVideo,
  appointments: [], selectedVisit: null, busy: null, error: null, readOnly: true,
  recovering: false })
assert.equal(assumedView.supportedAmount, true)
const assumedTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: assumedView, result: assumedVideo }))
assert.match(assumedTable, /Amount to collect at visit.*\$7\.61/)
assert.match(assumedTable, /20% × clinic fee = \$15\.11/)
assert.match(assumedTable, /Clinic Aetna fee reference.*\$75\.53/)
assert.match(assumedTable, /Clinic-assumed patient share.*\$7\.61/)
assert.doesNotMatch(assumedTable, /reference estimate only|ask payer about referral|ask payer about prior authorization/i)
const assumedRequirements = commercialRequirementRows(assumedVideo, false, false)
assert.match(assumedRequirements.find((row) => row.label === 'Referral').value, /no referral hold · clinic assumption/)
assert.match(assumedRequirements.find((row) => row.label === 'Prior authorization').value, /no authorization hold · clinic assumption/)
const assumedArrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { model: assumedView, result: assumedVideo, partialCopay: null, visibleAmount: true }))
assert.match(assumedArrival, /\$7\.61/)
assert.match(assumedArrival, /clinic assumption/i)
assert.doesNotMatch(assumedArrival, /Choose check-in policy/)
assert.equal(assumedView.policyStatus, 'Aetna coverage active · clinic date assumption')
assert.equal(assumedView.coverageTone, 'is-confirmed')
const assumedCoverage = referenceCoverageRow(assumedVideo, assumedView, assumedVideo.benefits)
assert.match(assumedCoverage.detail, /Aetna coverage active for check-in under the clinic rule/)
assert.doesNotMatch(assumedCoverage.detail, /reference estimate only/)
assert.match(networkRow(assumedView, false, assumedVideo).value, /In network · clinic assumption/)
const assumedFigures = renderToStaticMarkup(React.createElement(PayerReportedPlanFigures,
  { result: assumedVideo }))
assert.match(assumedFigures, /treats Aetna as in network/)
assert.match(assumedFigures, /Specialist telemedicine copay · clinic assumption.*\$0\.00/)
assert.match(assumedFigures, /Specialist telemedicine coinsurance · clinic assumption.*20%/)
assert.doesNotMatch(assumedFigures, /Match this plan and rendering provider/)
assert.equal(aetnaPriorDateReferenceCopay({ ...unknownNetworkPriorDay, benefits: {
  ...unknownNetworkPriorDay.benefits, reported_options: [{
    ...priorDay.benefits.reported_options[0], amount_cents: 6500 }] } }, model), null)
assert.equal(aetnaPriorDateReferenceCopay({ ...unknownNetworkPriorDay, benefits: {
  ...unknownNetworkPriorDay.benefits, reported_options: [{
    ...priorDay.benefits.reported_options[0], amount_cents: 5500 }] } }, model), 5500)
assert.equal(unknownNetworkReference, 5500)
assert.equal(aetnaPriorDateReferenceCopay({ ...unknownNetworkPriorDay,
  identity: { status: 'review' } }, model), null)
assert.equal(aetnaPriorDateReferenceCopay({ ...unknownNetworkPriorDay,
  benefit_source: 'eCW saved eligibility' }, model), null)
assert.equal(aetnaPriorDateReferenceCopay({ ...unknownNetworkPriorDay,
  price_range: { ...unknownNetworkPriorDay.price_range, lines: [{
    ...unknownNetworkPriorDay.price_range.lines[0], benefits: {
      ...unknownNetworkPriorDay.price_range.lines[0].benefits, copay_id: null,
    } }] } }, model), null)
const unknownNetworkRow = collectionAtVisitRow(unknownNetworkPriorDay, model, {
  combinedPlan: null, feeProxy: null, aetnaPlanning: null, aetnaCopayPlanning: null,
  officeReferenceCopay: null, priorDateAetnaCopay: unknownNetworkReference,
  humanaReferenceCopay: null, partialOfficeCopay: null, pendingAetnaCopay: null,
  cardPlanningCopay: null, automaticCashFallback: false, cignaFeeProxy: false,
  proxyFormula: undefined,
})
assert.equal(unknownNetworkRow.value, '$55.00')
assert.equal(unknownNetworkRow.label, 'Amount to collect at visit · office copay reference')
assert.match(unknownNetworkRow.detail, /saved response covers another date/i)
const unknownNetworkView = deriveCommercialEstimateView({ result: {
  ...unknownNetworkPriorDay,
  collection_guidance: { ...unknownNetworkPriorDay.collection_guidance, services: [] },
},
  appointments: [], selectedVisit: null, busy: null, error: null, readOnly: false,
  recovering: false })
assert.equal(unknownNetworkView.coverageTone, 'is-review')

const videoDeferral = { ...unknownNetworkPriorDay, service_date: '2026-11-17',
  reason: 'Televisit', telehealth: { place_of_service: '10', modality: 'audio_video' },
  benefits: { ...unknownNetworkPriorDay.benefits, oop_remaining_cents: 0 },
  price_range: { complete: false, mode: 'services', allowed_min_cents: 7553,
    allowed_max_cents: 7553, lines: [{
    id: 'office', code: '99213', units: 1, modifiers: [],
    allowed_cents: 7553, unit_allowed_cents: 7553, allowed_basis: 'aetna_fee_schedule',
    rate_resolution: { status: 'RESOLVED' },
    benefits: { active: true, service_date_matches: false },
  }] },
  collection_guidance: { amount_cents: 0, status: 'zero_advance',
    basis: 'claim_after_service', reason: 'Collect $0 at check-in; submit the claim.',
    collection_rule: { mode: 'aetna_televisit_oop_deferral' }, services: [] },
  encounter_summary: { collect_today_cents: 0, payments_verified_cents: 0 },
}
const videoView = deriveCommercialEstimateView({ result: videoDeferral,
  appointments: [], selectedVisit: null, busy: null, error: null, readOnly: true,
  recovering: false })
assert.equal(videoView.supportedAmount, true)
const videoTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: videoView, result: videoDeferral }))
assert.match(videoTable, /Amount to collect at visit.*\$0\.00/)
assert.match(videoTable, /Not confirmed for telehealth.*\$75\.53 clinic Aetna fee reference/)

const sharedOfficeMedicare = {
  ...unknownNetworkPriorDay,
  benefits: { ...unknownNetworkPriorDay.benefits, has_secondary: true,
    reported_secondary_payer: { status: 'reported', payer: 'MEDICARE',
      evidence_paths: ['synthetic-other-payer'] },
    reported_options: [{ ...unknownNetworkPriorDay.benefits.reported_options[0],
      id: 'synthetic-stedi-office-copay', coverage_level: 'EMPLOYEE_AND_SPOUSE',
      amount_cents: 6000 }] },
  recovery: { reason_code: 'multiple_active_policies', active_policy_count: 2 },
  price_range: { ...unknownNetworkPriorDay.price_range, lines: [{
    ...unknownNetworkPriorDay.price_range.lines[0], benefits: {
      ...unknownNetworkPriorDay.price_range.lines[0].benefits, copay_cents: 6000,
    } }] },
}
assert.equal(aetnaPriorDateReferenceCopay(sharedOfficeMedicare, model), 6000)
const sharedOfficeRow = collectionAtVisitRow(sharedOfficeMedicare, model, {
  combinedPlan: null, feeProxy: null, aetnaPlanning: null, aetnaCopayPlanning: null,
  officeReferenceCopay: null, priorDateAetnaCopay: 6000,
  humanaReferenceCopay: null, partialOfficeCopay: null, pendingAetnaCopay: null,
  cardPlanningCopay: null, automaticCashFallback: false, cignaFeeProxy: false,
  proxyFormula: undefined,
})
assert.match(sharedOfficeRow.value, /\$60\.00 if Aetna is the only applicable payer/)
assert.match(sharedOfficeRow.value, /\$0\.00 if Medicare is confirmed secondary/)
assert.match(sharedOfficeRow.detail, /Medicare.*adjudication/i)
const sharedPayerOrder = payerOrderRow(sharedOfficeMedicare, sharedOfficeMedicare.benefits)
assert.match(sharedPayerOrder.value, /Aetna 271 lists MEDICARE as secondary/)
assert.match(sharedPayerOrder.detail, /not been independently verified/)
const reportedCob = { ...sharedOfficeMedicare,
  benefits: { ...sharedOfficeMedicare.benefits, reported_secondary_payer: null },
  coordination: { status: 'primacy_reported', primacy_determined: true,
    payer_roles: [{ role: 'Secondary Payer', payer_name: 'SYNTHETIC OTHER PLAN' }] },
  recovery: { reason_code: 'multiple_active_policies' },
}
assert.match(payerOrderRow(reportedCob, reportedCob.benefits).value,
  /Stedi COB: SYNTHETIC OTHER PLAN secondary/)
assert.match(payerOrderRow(reportedCob, reportedCob.benefits).detail,
  /other active policies/)
assert.equal(coveragePolicyStatus({ result: reportedCob, tooEarly: false, readOnly: false,
  busy: null, patientBenefitsBound: true }), 'Stedi COB reports payer roles · reconcile policies')
assert.equal(coveragePolicyStatus({ result: { ...reportedCob, coordination: undefined,
  benefits: { ...reportedCob.benefits, active: true, service_date_matches: true } },
  tooEarly: false, readOnly: false, busy: null, patientBenefitsBound: true }),
  'Aetna coverage active · payer order unverified')
const savedModel = { ...model, networkLabel: 'Provider network tier missing', anticipatedService: 'Office visit',
  amountText: 'Confirm payer order', planName: 'Aetna Choice POS II',
  policyStatus: 'Coverage dates differ from visit' }
const savedResult = { ...sharedOfficeMedicare, reason: 'Dizziness', visit_type: 'new',
  collection_guidance: { ...sharedOfficeMedicare.collection_guidance, services: [] } }
const savedTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: savedModel, result: savedResult }))
assert.match(savedTable, /Payer order.*Aetna 271 lists MEDICARE as secondary/)
assert.match(savedTable, /Calculated Aetna share for this office visit.*\$60\.00 before any Medicare secondary payment/)
assert.match(savedTable, /Amount to collect at visit.*\$60\.00 if Aetna is the only applicable payer/)
assert.match(savedTable, /\$0\.00 if Medicare is confirmed secondary/)
assert.doesNotMatch(savedTable, /Cash alternative/)
const savedSummary = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { model: savedModel, result: savedResult, partialCopay: null, visibleAmount: true }))
assert.match(savedSummary, /Aetna office copay · Medicare review/)
assert.match(savedSummary, /\$60\.00/)
assert.doesNotMatch(savedSummary, /Confirm payer order/)
const officeScenario = {
  ...unknownNetworkPriorDay,
  reference_only: true,
  reference_benefits: { ...unknownNetworkPriorDay.benefits,
    deductible_remaining_cents: 454704, oop_remaining_cents: 754704 },
  codes: [{ id: 'office', code: '99203', units: 1 }],
  aetna_office_planning: { status: 'planning_only', code: '99203', allowed_cents: 9325,
    deductible_remaining_cents: 454704, oop_remaining_cents: 754704,
    coinsurance_percent: '30.0', deductible_applies_cents: 9325,
    deductible_waived_cents: 2798, payer_response_date: '2026-11-09',
    service_date: '2026-11-10', collectable: false },
  collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs', services: [] },
}
const officeView = deriveCommercialEstimateView({ result: officeScenario,
  appointments: [], selectedVisit: null, busy: null, error: null, readOnly: true,
  recovering: false })
assert.equal(officeView.provisionalAmount, 9325)
assert.match(officeView.amountLabel, /do not collect yet/i)
const officeModel = { ...savedModel, ...officeView, cash: false, supportedAmount: false,
  previousEstimate: false, calculating: false }
const officeSummary = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { model: officeModel, result: officeScenario, partialCopay: null, visibleAmount: true }))
assert.match(officeSummary, /\$93\.25/)
assert.match(officeSummary, /do not collect yet/i)
assert.match(officeSummary, /\$27\.98/)
const officeTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: officeModel, result: officeScenario }))
assert.match(officeTable, /Clinic Aetna fee reference.*\$93\.25/)
assert.match(officeTable, /Conditional patient share.*\$93\.25.*\$27\.98/)
assert.match(officeTable, /Amount to collect at visit.*do not collect yet/)
const medicareOffice = {
  ...officeScenario,
  plan_details: { stedi: { names: ['Aetna Medicare Value Plus (PPO)'] } },
  aetna_office_planning: { status: 'planning_only', code: '99213', allowed_cents: 9633,
    copay_cents: 5000, plan_share_cents: 4633, deductible_remaining_cents: 0,
    oop_remaining_cents: 530265, coinsurance_percent: '0',
    deductible_applies_cents: 5000, deductible_waived_cents: 5000,
    payer_response_date: '2026-11-15', service_date: '2026-11-16', collectable: false },
}
const medicareView = deriveCommercialEstimateView({ result: medicareOffice,
  appointments: [], selectedVisit: null, busy: null, error: null, readOnly: true,
  recovering: false })
assert.equal(medicareView.provisionalAmount, 5000)
const medicareModel = { ...officeModel, ...medicareView, supportedAmount: false }
const medicareSummary = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { model: medicareModel, result: medicareOffice, partialCopay: null, visibleAmount: true }))
assert.match(medicareSummary, /\$50\.00 estimated patient copay/)
assert.match(medicareSummary, /\$46\.33 estimated Aetna share/)
const medicareTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: medicareModel, result: medicareOffice }))
assert.match(medicareTable, /Clinic Aetna fee reference.*\$96\.33/)
assert.match(medicareTable, /Conditional patient share.*\$50\.00/)
assert.match(medicareTable, /Estimated Aetna share.*\$46\.33/)
assert.match(medicareTable, /Amount to collect at visit.*\$50\.00 conditional planning amount/)
assert.doesNotMatch(medicareTable, /\$46\.33 conditional planning amount/)
const esaZero = {
  ...medicareOffice,
  plan_details: { stedi: { names: ['Medicare (V01) ESA PPO Plan'] } },
  aetna_office_planning: null,
  benefits: { ...medicareOffice.benefits, network_status: 'unknown',
    service_date_matches: false, oop_remaining_cents: 0 },
  collection_guidance: { amount_cents: 0, status: 'zero_advance',
    basis: 'claim_after_service', reason: 'Collect $0 at check-in; submit the claim.', services: [] },
  encounter_summary: { collect_today_cents: 0, payments_verified_cents: 0 },
}
const esaView = deriveCommercialEstimateView({ result: esaZero,
  appointments: [], selectedVisit: null, busy: null, error: null, readOnly: true,
  recovering: false })
const esaTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: { ...medicareModel, ...esaView }, result: esaZero }))
assert.match(esaTable, /Amount to collect at visit.*\$0\.00/)
assert.doesNotMatch(esaTable, /\$50\.00 conditional planning amount/)
const savedMedicare = { ...medicareOffice,
  aetna_office_planning: { ...medicareOffice.aetna_office_planning, coinsurance_percent: null } }
const savedMedicareTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: medicareModel, result: savedMedicare }))
const savedMedicareSummary = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { model: medicareModel, result: savedMedicare, partialCopay: null, visibleAmount: true }))
assert.match(savedMedicareSummary, /\$50\.00/)
assert.match(savedMedicareSummary, /\$46\.33 estimated Aetna share/)
assert.match(savedMedicareTable, /Clinic Aetna fee reference.*\$96\.33/)
assert.match(savedMedicareTable, /Conditional patient share.*\$50\.00/)
assert.match(savedMedicareTable, /Estimated Aetna share.*\$46\.33/)
assert.match(savedMedicareTable, /Not returned for the in-person specialist visit/)
const commonOffice = {
  ...cappedOffice, service_date: '2026-12-17', visit_type: 'new',
  aetna_office_planning: null, selected_ids: [], codes: [],
  service_plan: { kind: 'office', alternatives: ['99202', '99203', '99204', '99205'] },
  benefits: { ...cappedOffice.benefits, service_date_matches: true,
    network_source: 'clinic_library_contract', oop_remaining_cents: 535110,
    reported_options: [{ id: 'office-copay', kind: 'copay', service_type_code: '98',
      network: 'IN_NETWORK', coverage_level: 'EMPLOYEE_ONLY', amount_cents: 3000,
      payer_note: 'Specialist Visit or Evaluation', places_of_service: ['11'] }] },
  price_range: { mode: 'alternatives', complete: true, conditional: false,
    allowed_min_cents: 9325, allowed_max_cents: 18375,
    patient_min_cents: 3000, patient_max_cents: 3000,
    lines: [99203, 99204, 99205].map((code, index) => ({
      id: String(code), code: String(code), units: 1,
      allowed_basis: 'aetna_fee_schedule', allowed_cents: [9325, 13895, 18375][index],
      rate_resolution: { status: 'RESOLVED' },
      benefits: { active: true, copay_cents: 3000, copay_id: 'office-copay',
        deductible_applies: false, coinsurance_percent: '0', oop_remaining_cents: 535110 },
      calculation: { patient_cents: 3000 },
    })) },
  collection_guidance: { amount_cents: 3000, status: 'estimated', basis: 'office_copay',
    payer_reported_office_copay_cents: 3000,
    reason: 'Collect one specialist office copay.',
    collection_rule: { mode: 'aetna_common_office_copay_advance', reference: 'Synthetic source' },
    services: [] },
  encounter_summary: { collect_today_cents: 3000, complete: true,
    conditional: true, payments_verified_cents: 0 },
}
const commonView = deriveCommercialEstimateView({ result: commonOffice,
  appointments: [], selectedVisit: null, busy: null, error: null, readOnly: true,
  recovering: false })
assert.equal(commonView.supportedAmount, true)
const commonArrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
  { model: commonView, result: commonOffice, partialCopay: null, visibleAmount: true }))
const commonTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
  { model: commonView, result: commonOffice }))
assert.match(commonArrival, /Collect office copay at visit.*\$30\.00/s)
assert.match(commonTable, /Clinic Aetna fee reference.*\$93\.25.*\$183\.75/s)
assert.match(commonTable, /Copay.*\$30\.00 specialist office visit/s)
assert.match(commonTable, /Amount to collect at visit.*\$30\.00/s)
assert.doesNotMatch(commonTable, /<th scope="row">Copay<\/th><td><span>Not returned/)
assert.match(commonTable, /0% specialist office coinsurance/)
console.log('Aetna separate copay: $40 office reference; $0 general OOP does not erase the separate cap')
