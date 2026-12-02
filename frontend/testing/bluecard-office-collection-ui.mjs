import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

const server = await createServer({ server: { middlewareMode: true }, appType: 'custom' })
try {
  const { default: ArrivalAmountSummary } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/ArrivalAmountSummary.tsx',
  )
  const { bluecardOfficeDeductibleScenario } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/bluecardOfficeDeductibleScenario.ts',
  )
  const { collectionAtVisitRow } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/collectionAtVisitRow.ts',
  )
  const { commercialAllowedTotalRow, commercialPricedCptRows } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/commercialCptRows.ts',
  )
  const { deriveCommercialEstimateView } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/deriveCommercialEstimateView.ts',
  )
  const { nextStep } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/arrivalNextStep.ts',
  )
  const { commercialRequirementRows } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/commercialRequirementStatus.ts',
  )
  const { networkRow } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/referenceCoverageRow.ts',
  )
  const { default: CommercialCostTables } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/CommercialCostTables.tsx',
  )
  const result = {
    payer: 'Blue Cross Blue Shield Tx',
    plan_details: { stedi: { names: ['Preferred Provider Organization'] } },
    identity: { status: 'matched', binding: 'synthetic-current-policy', match_version: 2 },
    benefits: { active: true, network_status: 'unknown', oop_remaining_cents: 429053 },
    collection_guidance: { amount_cents: null, positive_advance_policy_missing: true },
    price_range: { mode: 'services', lines: [{ code: '99203', units: 1, modifiers: [],
      benefits: { active: true, network_status: 'unknown', copay_cents: 6000,
        copay_period: '27', deductible_applies: false, coinsurance_percent: '0',
        oop_remaining_cents: 429053 } }] },
  }
  const model = { cash: false, calculating: false, previousEstimate: false,
    amount: null, requirementIssue: true, networkLabel: 'Contract match unavailable',
    amountText: 'Insured amount unavailable', guidance: result.collection_guidance }
  const html = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
    { result, model, partialCopay: null, visibleAmount: false }))
  assert.match(html, /Pending · \$60\.00/)
  assert.match(html, /Confirm BlueCard provider participation/)
  assert.doesNotMatch(html, /Approve collection policy/)
  const unpriced = { ...result, benefits: { ...result.benefits, network_status: 'in_network', copay_cents: null },
    collection_guidance: { amount_cents: null, policy_setup_required: true },
    price_range: { mode: 'services', lines: [{ ...result.price_range.lines[0],
      benefits: { ...result.price_range.lines[0].benefits, network_status: 'in_network', copay_cents: null },
      rate_resolution: { status: 'RATE_UNAVAILABLE' } }] } }
  const unpricedHtml = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
    { result: unpriced, model: { ...model, networkLabel: 'In network', requirementIssue: false,
      guidance: unpriced.collection_guidance }, partialCopay: null, visibleAmount: false }))
  assert.match(unpricedHtml, /Confirm missing rate or benefit/)
  assert.doesNotMatch(unpricedHtml, /Approve collection policy/)
  const blocked = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
    { result: { ...result, identity: { status: 'review' } }, model,
      partialCopay: null, visibleAmount: false }))
  assert.match(blocked, /Reconcile patient and policy/)
  const metLimit = { ...result, price_range: { ...result.price_range,
    lines: [{ ...result.price_range.lines[0], benefits: {
      ...result.price_range.lines[0].benefits, oop_remaining_cents: 0,
    } }] } }
  const metHtml = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
    { result: metLimit, model, partialCopay: null, visibleAmount: false }))
  assert.doesNotMatch(metHtml, /Pending · \$60\.00/)
  const familyCase = {
    payer: 'Blue Cross Blue Shield Tx', service_date: '2026-11-19',
    selected_ids: ['synthetic-office'],
    codes: [{ id: 'synthetic-office', code: '99203', units: 1, modifiers: [] }],
    identity: { status: 'matched', binding: 'synthetic-family-binding', match_version: 2 },
    cpt_authorization: { state: 'complete', pos: '11', network: 'in_network',
      patient_binding: 'synthetic-family-binding' },
    benefits: { active: true, service_date_matches: true, network_status: 'in_network',
      network_source: 'clinic_library_contract', oop_remaining_cents: 450000,
      reported_options: [
        { kind: 'deductible', service_type_code: '30', coverage_level: 'FAMILY',
          network: 'IN_NETWORK', plan_association: 'medical', plan_index: 0,
          time_period: 'REMAINING', amount_cents: 210000 },
        { kind: 'coinsurance', service_type_code: '98', coverage_level: 'INDIVIDUAL',
          network: 'IN_NETWORK', plan_association: 'medical', plan_index: 0,
          percent: '20.0', payer_note: 'BENEFITCLASS-SPECIALIST' },
        { kind: 'copay', service_type_code: '98', coverage_level: 'INDIVIDUAL',
          network: 'IN_NETWORK', plan_association: 'medical', plan_index: 0,
          amount_cents: 0, payer_note: '' },
        { kind: 'deductible', service_type_code: '98', coverage_level: 'INDIVIDUAL',
          network: 'IN_NETWORK', amount_cents: 0,
          payer_note: 'BENEFITCLASS-NUTRITIONAL THERAPY DEDUCTIBLE DOES NOT APPLY' },
      ] },
    collection_guidance: { amount_cents: null },
    price_range: { mode: 'services', service_issues: [], lines: [
      { id: 'synthetic-office', code: '99203', units: 1, modifiers: [], allowed_cents: null,
        benefits: { active: true, network_status: 'in_network', copay_cents: 0,
          coinsurance_percent: '20.0', deductible_applies: null } },
    ] },
    temporary_rate_reference: { complete: true, source: 'NMCT Clinical Library Blue Cross fee schedule',
      lines: [{ id: 'synthetic-office', code: '99203', units: 1, modifiers: [],
        unit_reference_cents: 12345, source_reference: 'library:synthetic-fee' }] },
  }
  assert.equal(bluecardOfficeDeductibleScenario(familyCase)?.collect, 12345)
  const familyHtml = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
    { result: familyCase, model: { ...model, guidance: familyCase.collection_guidance },
      partialCopay: null, visibleAmount: false }))
  assert.match(familyHtml, /\$123\.45/)
  assert.match(familyHtml, /provisional target/)
  assert.match(familyHtml, /clinic proxy collection rule before charging/)
  const approvedFamilyDeposit = { ...familyCase, collection_guidance: {
    amount_cents: 12345, status: 'estimated', basis: 'bcbstx_refundable_advance',
    reason: 'Collect a refundable BlueCard office deposit; refund excess after the claim.',
    collection_rule: { mode: 'bluecard_family_office_refundable_deposit' } },
    encounter_summary: { collect_today_cents: 12345, payments_verified_cents: 0 } }
  const approvedScenario = bluecardOfficeDeductibleScenario(approvedFamilyDeposit)
  assert.equal(approvedScenario?.collect, 12345)
  const approvedModel = { ...model, supportedAmount: true,
    guidance: approvedFamilyDeposit.collection_guidance }
  const approvedHtml = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
    { result: approvedFamilyDeposit, model: approvedModel,
      partialCopay: null, visibleAmount: true }))
  assert.match(approvedHtml, /Refundable deposit to collect at visit/)
  assert.match(approvedHtml, /\$123\.45/)
  assert.doesNotMatch(approvedHtml, /Check CPT prices/)
  const approvedRow = collectionAtVisitRow(approvedFamilyDeposit, approvedModel, {
    combinedPlan: null, feeProxy: null, aetnaPlanning: null, aetnaCopayPlanning: null,
    officeReferenceCopay: null, humanaReferenceCopay: null, partialOfficeCopay: null,
    pendingAetnaCopay: null, priorDateAetnaCopay: null, pendingBluecardCopay: null,
    cardPlanningCopay: null, cignaCard: null, automaticCashFallback: false,
    cignaFeeProxy: false, proxyFormula: undefined, bluecardDeductible: approvedScenario })
  assert.equal(approvedRow.label, 'Refundable deposit at visit')
  assert.equal(approvedRow.value, '$123.45')
  assert.match(approvedRow.detail, /Deductible: min/)
  assert.match(approvedRow.detail, /refund excess after the claim/)
  familyCase.benefits.reported_options.push({ kind: 'copay', service_type_code: '98',
    network: 'IN_NETWORK', plan_association: 'medical', plan_index: 0,
    amount_cents: 3000, payer_note: 'BENEFITCLASS-SPECIALIST' })
  assert.equal(bluecardOfficeDeductibleScenario(familyCase), null)
  familyCase.benefits.reported_options.pop()
  familyCase.benefits.reported_options[3].payer_note = 'BENEFITCLASS-SPECIALIST DEDUCTIBLE DOES NOT APPLY'
  assert.equal(bluecardOfficeDeductibleScenario(familyCase), null)
  const deposit = { ...familyCase, collection_guidance: {
    amount_cents: 10117, status: 'estimated', basis: 'bcbstx_refundable_advance',
    services: [],
    reason: 'Refundable clinic CPT fee deposit; final patient share remains unknown.',
    collection_rule: { mode: 'trs_hd_office_refundable_deposit' } },
    encounter_summary: { collect_today_cents: 10117, payments_verified_cents: 0 } }
  const row = collectionAtVisitRow(deposit, { ...model, supportedAmount: true }, {
    combinedPlan: null, feeProxy: null, aetnaPlanning: null, aetnaCopayPlanning: null,
    officeReferenceCopay: null, humanaReferenceCopay: null, partialOfficeCopay: null,
    pendingAetnaCopay: null, priorDateAetnaCopay: null, pendingBluecardCopay: null,
    cardPlanningCopay: null, cignaCard: null, automaticCashFallback: false,
    cignaFeeProxy: false, proxyFormula: undefined, bluecardDeductible: null })
  assert.equal(row.label, 'Refundable deposit at visit')
  assert.equal(row.value, '$101.17')
  assert.match(row.detail, /final patient share remains unknown/)
  const pricedDeposit = { ...deposit, price_range: { ...deposit.price_range,
    allowed_min_cents: 10117, allowed_max_cents: 10117, lines: [{
      ...deposit.price_range.lines[0], allowed_cents: 10117,
      allowed_basis: 'clinic_contract', rate_resolution: { status: 'RESOLVED' },
      unit_allowed_cents: 10117 }] }, collection_guidance: {
        ...deposit.collection_guidance, reference_total_cents: 10117 } }
  const allowed = commercialAllowedTotalRow(pricedDeposit, {
    healthselectZero: false, cardPlanningCopay: null, dsnpOffice: false,
    automaticCashFallback: false, lineAllowedTotal: 10117, bluecardDeductible: null,
    botoxPreview: null })
  assert.match(allowed.value, /Payer allowance not returned.*clinic fee reference/)
  const [pricedLine] = commercialPricedCptRows({ result: pricedDeposit,
    lines: pricedDeposit.price_range.lines, fallback: row,
    temporaryRateReference: null, aetnaRateReference: false,
    bluecardDeductible: null, automaticCashFallback: false, anticipatedService: null })
  assert.match(pricedLine.value, /clinic fee reference/)
  const derived = deriveCommercialEstimateView({ result: pricedDeposit,
    appointments: [], selectedVisit: null, busy: null, error: null,
    readOnly: false, recovering: false })
  assert.equal(derived.supportedAmount, true)
  assert.equal(derived.amount, '$101.17')

  const ppoVisit = {
    payer: 'Blue Cross Blue Shield Tx', service_date: '2026-11-18',
    plan_details: { stedi: { names: ['PREFERRED PROVIDER OPTION PLUS MEDICAL'] } },
    identity: { status: 'warning', binding: 'synthetic-member-binding', match_version: 2 },
    benefits: { active: true, service_date_matches: null, network_status: 'in_network',
      network_source: 'clinic_group_agreement', copay_cents: 6000 },
    network_evidence: { decision: 'in_network_contract_supported' },
    codes: [{ id: 'office', code: '99214', units: 1 }],
    price_range: { mode: 'services', lines: [{ id: 'office', code: '99214', units: 1,
      allowed_cents: null, benefits: { copay_cents: 6000, network_status: 'in_network' } }] },
    requirement_evidence: { procedures: [{ id: 'office', code: '99214',
      referral: { status: 'Not required' }, authorization: { status: 'Not required' } }] },
    collection_guidance: { amount_cents: 6000, status: 'estimated', basis: 'office_copay', services: [],
      reason: 'Collect the reported office copay; final responsibility follows the claim.' },
    encounter_summary: { collect_today_cents: 6000, payments_verified_cents: 0 },
  }
  const ppoModel = deriveCommercialEstimateView({ result: ppoVisit,
    appointments: [], selectedVisit: null, busy: null, error: null,
    readOnly: true, recovering: false })
  assert.equal(ppoModel.networkLabel, 'In network · clinic agreement')
  assert.equal(ppoModel.amount, '$60.00')
  const rosterVisit = {
    ...ppoVisit,
    benefits: { ...ppoVisit.benefits, network_source: 'clinic_product_roster' },
    network_evidence: { decision: 'in_network_by_clinic_attestation', source: 'clinic_product_roster' },
    collection_guidance: { amount_cents: null, services: [] },
  }
  const rosterModel = deriveCommercialEstimateView({ result: rosterVisit,
    appointments: [], selectedVisit: null, busy: null, error: null,
    readOnly: true, recovering: false })
  assert.equal(rosterModel.networkLabel, 'In network')
  assert.equal(rosterModel.networkSource, 'NMCT confirmed product list · not payer confirmed')
  assert.notEqual(nextStep(rosterModel, rosterVisit).title, 'Verify network')
  const conflictedRosterVisit = { ...rosterVisit,
    benefits: { ...rosterVisit.benefits, network_conflict: true } }
  const conflictedRosterModel = deriveCommercialEstimateView({ result: conflictedRosterVisit,
    appointments: [], selectedVisit: null, busy: null, error: null,
    readOnly: true, recovering: false })
  assert.equal(conflictedRosterModel.networkLabel, 'Provider network tier missing')
  assert.equal(nextStep(conflictedRosterModel, conflictedRosterVisit).title, 'Verify network')
  const priorDateVisit = { ...rosterVisit,
    benefits: { ...rosterVisit.benefits, network_status: 'unknown', network_source: null,
      service_date_matches: false } }
  assert.equal(nextStep({ ...rosterModel, networkLabel: 'Provider network tier missing' }, priorDateVisit).title,
    'Recheck on the visit date')
  const identityReviewVisit = { ...priorDateVisit, identity: { status: 'review' } }
  assert.equal(nextStep({ ...rosterModel, networkLabel: 'Provider network tier missing' }, identityReviewVisit).title,
    'Reconcile patient and policy')
  const ppoRequirements = commercialRequirementRows(ppoVisit, false, false)
  assert.equal(ppoRequirements.find((row) => row.label === 'Referral').value, 'CPT 99214: not required')
  assert.equal(ppoRequirements.find((row) => row.label === 'Prior authorization').value, 'CPT 99214: not required')
  const ppoCollection = collectionAtVisitRow(ppoVisit, ppoModel, {
    combinedPlan: null, feeProxy: null, aetnaPlanning: null, aetnaCopayPlanning: null,
    officeReferenceCopay: null, humanaReferenceCopay: null, partialOfficeCopay: null,
    pendingAetnaCopay: null, priorDateAetnaCopay: null, pendingBluecardCopay: null,
    cardPlanningCopay: null, cignaCard: null, automaticCashFallback: false,
    cignaFeeProxy: false, proxyFormula: undefined, bluecardDeductible: null })
  assert.equal(ppoCollection.value, '$60.00')
  const ppoTable = renderToStaticMarkup(React.createElement(CommercialCostTables,
    { result: ppoVisit, model: ppoModel,
      rows: [networkRow(ppoModel, false, ppoVisit), ...ppoRequirements, ppoCollection] }))
  assert.match(ppoTable, /In network · clinic agreement/)
  assert.match(ppoTable, /CPT 99214: not required/)
  assert.match(ppoTable, /\$60\.00/)
} finally {
  await server.close()
}
