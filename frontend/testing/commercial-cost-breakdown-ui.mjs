import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

const server = await createServer({ server: { middlewareMode: true }, appType: 'custom' })
try {
  const { default: CommercialCostBreakdown } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/CommercialCostBreakdown.tsx',
  )
  const { default: ArrivalAmountSummary } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/ArrivalAmountSummary.tsx',
  )
  const { deriveCommercialEstimateView } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/deriveCommercialEstimateView.ts',
  )
  const { nextStep } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/arrivalNextStep.ts',
  )
  const { default: TemporaryRateReference } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/TemporaryRateReference.tsx',
  )
  const { publishedHumanaOfficeCopay, cardOfficePlanningCopay } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/payerReportedPartialCopay.ts',
  )
  const { default: PublishedPlanBenefit } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/PublishedPlanBenefit.tsx',
  )
  const { payerPlanDisplay } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/payerPlanDisplay.ts',
  )
  const { aetnaReferenceRequirement } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/aetnaReferenceRequirements.ts',
  )
  const hmoReference = {
    payer: 'Aetna',
    reference_only: true,
    reference_benefits: { active: true, plan_details: { names: ['Synthetic Network-Only HMO'] } },
  }
  assert(aetnaReferenceRequirement(hmoReference, 'referral', '99203')?.startsWith('required'))
  assert(aetnaReferenceRequirement(hmoReference, 'authorization', '64615')?.startsWith('required'))
  assert.equal(
    aetnaReferenceRequirement(hmoReference, 'authorization', '99203'),
    'not required under clinic Aetna rule',
  )
  assert.deepEqual(
    payerPlanDisplay({
      reference_only: true,
      reference_benefits: { active: true, plan_details: { names: ['Synthetic Medicare PPO'] } },
      plan_details: { ecw: { plan: ['Synthetic HMO'] } },
    }),
    {
      planName: 'Synthetic Medicare PPO',
      planSource: 'Stedi payer reference; verify applicability to the appointment date',
    },
  )
  const option = (amount_cents, coverage_level, time_period, payer_note = '') => ({
    kind: 'out_of_pocket',
    service_type_code: '30',
    coverage_level,
    time_period,
    network: 'IN_NETWORK',
    plan_index: 0,
    plan_association: 'medical',
    payer_note,
    amount_cents,
  })
  const result = {
    payer: 'Aetna',
    reason: 'Specialist visit and nerve study',
    benefits: {
      active: true,
      service_date_matches: true,
      network_status: 'in_network',
      reported_options: [
        option(400000, 'INDIVIDUAL', 'CALENDAR_YEAR', 'INT MED AND RX'),
        option(349608, 'INDIVIDUAL', 'REMAINING'),
        option(800000, 'FAMILY', 'CALENDAR_YEAR', 'INT MED AND RX'),
        option(704135, 'FAMILY', 'REMAINING'),
      ],
    },
    price_range: {
      mode: 'services',
      complete: false,
      cash_complete: false,
      allowed_min_cents: 19815,
      allowed_max_cents: 19815,
      lines: [
        {
          id: 'office',
          code: '99203',
          units: 1,
          cash_cents: 15000,
          allowed_cents: 9325,
          allowed_basis: 'clinic_contract',
          rate_resolution: { status: 'RESOLVED' },
        },
        {
          id: 'ncs',
          code: '95908',
          units: 1,
          cash_cents: null,
          allowed_cents: 10490,
          allowed_basis: 'clinic_contract',
          rate_resolution: { status: 'RESOLVED' },
        },
      ],
    },
  }
  const model = {
    cash: false,
    planName: 'Open Access MC',
    networkLabel: 'In network',
    policyStatus: 'Active',
    supportedAmount: false,
  }
  const epoResult = {
    payer: 'Blue Cross Blue Shield Tx', payment_mode: 'insurance',
    service_date: '2026-12-03', eligibility_request_state: 'complete',
    identity: { status: 'matched', binding: 'synthetic-member', match_version: 2 },
    benefits: { active: true, service_date_matches: true, network_status: 'in_network',
      network_source: 'clinic_library_contract' },
    codes: [{ id: 'office', code: '99203', units: 1 }],
    price_range: { mode: 'services', complete: true, patient_min_cents: 10117,
      patient_max_cents: 10117, allowed_min_cents: 10117, allowed_max_cents: 10117,
      lines: [{ id: 'office', code: '99203', units: 1, allowed_cents: 10117,
        allowed_basis: 'clinic_contract', rate_resolution: { status: 'RESOLVED' },
        benefits: { active: true, network_status: 'in_network',
          deductible_remaining_cents: 100000, oop_remaining_cents: 78417,
          deductible_applies: true, coinsurance_percent: '15.00' },
        calculation: { patient_cents: 10117, deductible_cents: 10117,
          coinsurance_cents: 0, coinsurance_percent: '15.00', coinsurance_base_cents: 0 } }] },
    collection_guidance: { amount_cents: 10117, status: 'estimated',
      basis: 'anticipated_services', reason: 'Deductible first, then EPO coinsurance.', services: [] },
    encounter_summary: { collect_today_cents: 10117 },
  }
  const epoModel = deriveCommercialEstimateView({ result: epoResult,
    appointments: [], selectedVisit: '', busy: null, error: null,
    readOnly: false, recovering: false })
  assert.equal(epoModel.supportedAmount, true)
  const epoTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
    { model: epoModel, result: epoResult }))
  assert(epoTable.includes('Amount to collect at visit</th><td><span>$101.17'))
  assert(!epoTable.includes('Confirm the missing rate or benefit'))
  for (const amount of [4000, 0]) {
    const multiplePolicies = {
      payer: 'Example Payer', payment_mode: 'insurance', service_date: '2026-12-03',
      eligibility_request_state: 'complete',
      identity: { status: 'matched', binding: 'synthetic-member', match_version: 2 },
      benefits: { active: true, has_secondary: true, service_date_matches: true,
        network_status: 'in_network', network_source: 'clinic_library_contract' },
      recovery: { reason_code: 'multiple_active_policies' },
      selected_ids: ['office'],
      codes: [{ id: 'office', code: '99213', units: 1 }],
      price_range: { mode: 'services', complete: false,
        lines: [{ id: 'office', code: '99213', units: 1, benefits: { active: true,
          has_secondary: true, network_status: 'in_network' } }] },
      collection_guidance: { amount_cents: amount, status: amount ? 'estimated' : 'zero_advance',
        basis: amount ? 'payer_reported_copay' : 'claim_after_service',
        services: [],
        collection_rule: { mode: amount ? 'multiple_policy_payer_copay' : 'multiple_policy_no_copay' },
        reason: 'Reconcile all claims and refund any excess.' },
      encounter_summary: { collect_today_cents: amount },
    }
    const derived = deriveCommercialEstimateView({ result: multiplePolicies,
      appointments: [], selectedVisit: '', busy: null, error: null,
      readOnly: false, recovering: false })
    assert.equal(derived.supportedAmount, true)
    assert.equal(derived.amount, amount ? '$40.00' : '$0.00')
    assert.equal(nextStep(derived, multiplePolicies).title,
      amount ? 'Collect $40.00 at check-in' : 'Collect $0.00 at check-in')
    const headline = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
      model: derived,
      result: multiplePolicies, partialCopay: null, visibleAmount: false,
    }))
    assert(headline.includes(amount ? '$40.00' : '$0.00'), headline)
    assert(!headline.includes('collection on hold'), headline)
    assert(!headline.includes('Confirm payer order'))
  }
  const biopsyPreview = {
    payer: 'Medicare', payment_mode: 'insurance', service_date: '2026-10-27',
    reason: 'Synthetic four-lesion punch biopsy', eligibility_request_state: 'complete',
    identity: { status: 'matched', binding: 'synthetic-member', match_version: 2 },
    benefits: { active: true, original_medicare: true, has_secondary: true,
      service_date_matches: true, deductible_remaining_cents: 0, coinsurance_percent: 20 },
    selected_ids: ['em', 'base1', 'add1', 'base2', 'add2'],
    codes: ['99214', '11104', '11105', '11104', '11105'].map((code, index) => ({
      id: ['em', 'base1', 'add1', 'base2', 'add2'][index], code, units: 1,
    })),
    price_range: { mode: 'services', complete: false,
      lines: ['99214', '11104', '11105', '11104', '11105'].map((code, index) => ({
        id: ['em', 'base1', 'add1', 'base2', 'add2'][index], code, units: 1,
        allowed_cents: null, benefits: {},
      })) },
    medicare_biopsy_reference: { basis: 'cms_q4_2026_houston_punch_biopsy',
      source_url: 'https://www.cms.gov/medicare/payment/fee-schedules/physician/pfs-relative-value-files/rvu26d',
      biopsy_allowed_cents: 30540, with_em_allowed_cents: 44281,
      biopsy_share_cents: 6108, with_em_share_cents: 8856,
      fee_99214_cents: 13741, fee_11104_cents: 12195, fee_11105_cents: 6115,
      collectable: false },
    collection_guidance: { amount_cents: 0, status: 'zero_advance', basis: 'claim_after_service', services: [],
      collection_rule: { mode: 'multiple_policy_no_copay' }, reason: 'Submit both claims.' },
    encounter_summary: { collect_today_cents: 0 },
  }
  const biopsyModel = deriveCommercialEstimateView({ result: biopsyPreview,
    appointments: [], selectedVisit: '', busy: null, error: null,
    readOnly: false, recovering: false })
  const biopsyTable = renderToStaticMarkup(React.createElement(
    CommercialCostBreakdown, { model: biopsyModel, result: biopsyPreview },
  ))
  assert(biopsyTable.includes('Estimated Medicare-side share before other coverage'))
  assert(biopsyTable.includes('$61.08–$88.56 provisional'))
  assert(biopsyTable.includes('Amount to collect at visit</th><td><span>$0.00'))
  assert(!biopsyTable.includes('Confirm payer order'))
  const cardResult = {
    payer: 'phcs', service_date: '2026-10-30', reason: 'Transient cerebral ischemia',
    card_check: { status: 'matched', office_copay_cents: 4500, conflicts: [], differences: [] },
    temporary_rate_reference: {
      source: 'Synthetic BCBS Texas fee schedule', complete: false,
      message: 'BCBS Texas reference, not an HPI allowance.',
      lines: [{ id: 'office', code: '99214', units: 1, modifiers: [], unit_reference_cents: 11156 }],
    },
    price_range: { mode: 'services', complete: false, lines: [
      { id: 'office', code: '99214', units: 1, allowed_cents: null, description: 'Office follow-up' },
      { id: 'head', code: '70496', units: 1, allowed_cents: null, description: 'CTA head' },
      { id: 'neck', code: '70498', units: 1, allowed_cents: null, description: 'CTA neck' },
    ] },
  }
  const cardMarkup = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, { model, result: cardResult }))
  assert(cardMarkup.includes('$111.56 BCBS Texas reference'))
  assert(cardMarkup.includes('Payer allowance pending'))
  assert(cardMarkup.includes('$45.00 specialist office visit · printed on card'))
  assert(cardMarkup.includes('$45.00 office-only card suggestion'))
  assert(cardMarkup.includes('CTA head') && cardMarkup.includes('CTA neck'))
  const cardHeadline = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
    model: { ...model, amountText: 'Insured amount unavailable' }, result: cardResult,
    partialCopay: null, cardPlanningCopay: 4500, visibleAmount: true,
  }))
  assert(cardHeadline.includes('Card-based office suggestion') && cardHeadline.includes('$45.00'))
  assert.equal(cardOfficePlanningCopay({ ...cardResult, encounter_summary: { payments_verified_cents: 4500 } }, model), null)
  assert.equal(cardOfficePlanningCopay({ ...cardResult, collection_guidance: { amount_cents: 0 } }, model), null)
  assert.equal(cardOfficePlanningCopay({ ...cardResult, card_check: { ...cardResult.card_check, status: 'conflict' } }, model), null)
  const markup = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, { model, result }),
  )
  for (const value of [
    '$198.15',
    '$4,000.00 annual',
    '$3,496.08 remaining',
    '$8,000.00 annual',
    '$7,041.35 remaining',
  ]) {
    assert(markup.includes(value), `Missing ${value}`)
  }
  assert(!markup.includes('Cash alternative'))
  assert(markup.includes('not used as a verified calculation input'))
  assert(markup.includes('Review the listed estimate items before collection'))

  const ehrReferenceMarkup = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model,
      result: {
        ...result,
        payer: 'Synthetic Blue Plan',
        benefits: {
          ...result.benefits,
          oop_annual_cents: null,
          oop_remaining_cents: 1015085,
          reported_options: [],
        },
        ecw_eligibility_reference: {
          report_date: '2026-11-03',
          individual_oop_annual_cents: 1060000,
          individual_oop_remaining_cents: 1015085,
          family_oop_annual_cents: 2120000,
          family_oop_remaining_cents: 2019362,
        },
      },
    }),
  )
  assert(ehrReferenceMarkup.includes('$10,600.00 annual'))
  assert(ehrReferenceMarkup.includes('$20,193.62 remaining'))
  assert(ehrReferenceMarkup.includes('EHR eligibility report dated'))
  const conflictingEhrMarkup = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model,
      result: {
        ...result,
        ecw_eligibility_reference: {
          report_date: '2026-11-03',
          individual_oop_annual_cents: 1060000,
          individual_oop_remaining_cents: 1015085,
          family_oop_annual_cents: 2120000,
          family_oop_remaining_cents: 2019362,
        },
      },
    }),
  )
  assert(conflictingEhrMarkup.includes('Saved payer evidence and the dated EHR report disagree'))
  assert(conflictingEhrMarkup.includes('$8,000.00 annual'))


  const pendingCigna = {
    payer: 'Cigna', service_date: '2026-10-30', reason: 'Office consultation',
    benefits: { active: true, network_status: 'in_network' },
    price_range: { mode: 'services', complete: false, lines: [{
      id: 'office', code: '99204', units: 1, allowed_cents: null,
      rate_resolution: { status: 'RATE_UNAVAILABLE' },
      benefits: { copay_cents: 6000 },
    }] },
    collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs' },
  }
  const pendingCignaTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
    model: { ...model, policyStatus: 'eCW policy · payer check needed' }, result: pendingCigna,
  }))
  assert(pendingCignaTable.includes('Pending · $60.00 office copay if verified'))
  assert(pendingCignaTable.includes('Full patient share remains unresolved'))
  const pendingCignaHeadline = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
    model: { ...model, amountText: 'Insured amount unavailable' }, result: pendingCigna,
    partialCopay: null, visibleAmount: false,
  }))
  assert(pendingCignaHeadline.includes('Amount to collect at visit · pending verification'))
  assert(pendingCignaHeadline.includes('Pending · $60.00'))
  assert(pendingCignaHeadline.includes('full patient share remain unknown'))
  assert(!pendingCignaHeadline.includes('Check CPT prices'))
  const cignaCardReference = {
    payer: 'Cigna', service_date: '2026-11-03', reason: 'Upper-extremity EMG/NCS evaluation',
    established_for_planning: true,
    card_check: { status: 'unverified', reference_only: true, conflicts: [], differences: [],
      cigna_card_reference: { tier1_specialist_copay_cents: 6500,
        nontier1_specialist_copay_cents: 8000,
        in_network_coinsurance_split: '70%/30%',
        specialist_referral_note: 'No Referral Required' } },
    identity: { status: 'warning' },
    benefits: { active: true, network_status: 'in_network', deductible_annual_cents: 85000,
      deductible_remaining_cents: 0, oop_annual_cents: 870000, oop_remaining_cents: 612242 },
    price_range: { mode: 'services', complete: false, lines: [
      { id: 'ncs', code: '95908', units: 1, description: 'Nerve conduction, 3–4 studies' },
      { id: 'emg', code: '95886', units: 1, description: 'Complete needle EMG' },
    ] },
    temporary_rate_reference: { source: 'BCBS Texas reference', complete: true,
      message: 'BCBS Texas, not Cigna allowance', lines: [
        { id: 'ncs', code: '95908', units: 1, modifiers: [], unit_reference_cents: 10511 },
        { id: 'emg', code: '95886', units: 1, modifiers: [], unit_reference_cents: 8918 },
      ] },
    collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs' },
  }
  const cignaCardTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
    model: { ...model, planName: 'Open Access Plus In-Network', networkLabel: 'Provider network tier missing',
      policyStatus: 'eCW policy · payer check needed' }, result: cignaCardReference,
  }))
  for (const value of ['$80.00 non-Tier-1', '$65.00 Tier 1', '70%/30%',
    '$850.00 annual', '$0.00 remaining', '$6,122.42 remaining',
    'Pending · $80.00 non-Tier-1 office-only reference; diagnostic CPT amount requires verification']) {
    assert(cignaCardTable.includes(value), `Missing Cigna card reference ${value}`)
  }
  assert(cignaCardTable.includes('Diagnostic CPT share remains unknown'))
  assert(!cignaCardTable.includes('Amount to collect at visit</th><td><span>$0.00'))
  assert(!renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
    model, result: { ...cignaCardReference, card_check: { status: 'conflict', conflicts: ['member_id'],
      differences: [], cigna_card_reference: cignaCardReference.card_check.cigna_card_reference } },
  })).includes('Pending · $80.00 non-Tier-1'))
  assert(!renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
    model, result: { ...cignaCardReference, benefits: { ...cignaCardReference.benefits,
      coverage_status_conflict: true } },
  })).includes('Pending · $80.00 non-Tier-1'))
  const aetnaPending = {
    payer: 'Aetna', service_date: '2026-10-30', reason: 'Synthetic office consultation',
    benefit_source: 'Stedi',
    plan_details: { stedi: { names: ['Oxy PPO with Rx'] } },
    identity: { status: 'matched', binding: 'synthetic', match_version: 2 },
    benefits: { active: true, service_date_matches: true, network_status: 'in_network',
      network_source: 'payer_participation_message', copay_cents: 4000,
      deductible_remaining_cents: null, oop_remaining_cents: null, coinsurance_percent: '0' },
    price_range: { mode: 'services', complete: false, lines: [{
      id: 'office', code: '99204', units: 1, allowed_cents: null,
      benefits: { active: true, service_date_matches: true, network_status: 'in_network',
        copay_cents: 4000, coinsurance_percent: '0', deductible_applies: null,
        oop_remaining_cents: null, selected_benefit_ids: ['payer-copay'],
        reported_options: [{ id: 'payer-copay', kind: 'copay', service_type_code: '98',
          coverage_level: 'INDIVIDUAL', network: 'IN_AND_OUT_OF_NETWORK',
          places_of_service: ['11'], payer_note: 'Specialist Visit or Evaluation',
          plan_association: 'unassigned', amount_cents: 4000 }] },
    }] },
    collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs' },
  }
  const { aetnaPendingOfficeCopay } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/payerReportedPartialCopay.ts',
  )
  assert.equal(aetnaPendingOfficeCopay(aetnaPending, model), 4000)
  const aetnaPendingTable = renderToStaticMarkup(React.createElement(
    CommercialCostBreakdown, { model, result: aetnaPending },
  ))
  assert(aetnaPendingTable.includes('Pending · $40.00 office copay if verified'))
  const aetnaPendingHeadline = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
    model: { ...model, amountText: 'Insured amount unavailable' }, result: aetnaPending,
    partialCopay: null, visibleAmount: true,
  }))
  assert(aetnaPendingHeadline.includes('Pending · $40.00'))
  assert.equal(aetnaPendingOfficeCopay({ ...aetnaPending,
    encounter_summary: { payments_verified_cents: 1000 } }, model), 3000)
  for (const changed of [
    { benefits: { ...aetnaPending.benefits, service_date_matches: false } },
    { benefits: { ...aetnaPending.benefits, oop_remaining_cents: 0 } },
    { plan_details: { stedi: { names: ['Other PPO'] } } },
    { price_range: { ...aetnaPending.price_range,
      lines: [...aetnaPending.price_range.lines, { code: '95908', units: 1 }] } },
    { encounter_summary: { payments_verified_cents: 4000 } },
  ]) assert.equal(aetnaPendingOfficeCopay({ ...aetnaPending, ...changed }, model), null)
  const paidCignaTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
    model, result: { ...pendingCigna, encounter_summary: { payments_verified_cents: 1500 } },
  }))
  assert(paidCignaTable.includes('Pending · $45.00 office copay if verified'))
  const paidCignaHeadline = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
    model: { ...model, amountText: 'Insured amount unavailable' },
    result: { ...pendingCigna, encounter_summary: { payments_verified_cents: 1500 } },
    partialCopay: null, visibleAmount: false,
  }))
  assert(paidCignaHeadline.includes('Pending · $45.00'))
  const inactiveCignaTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
    model, result: { ...pendingCigna, benefits: { active: false, network_status: 'in_network' } },
  }))
  assert(!inactiveCignaTable.includes('office copay if verified'))
  for (const terms of [{ deductible_applies: true, deductible_remaining_cents: 10000 },
    { oop_remaining_cents: 0 }]) {
    const blocked = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
      model, result: { ...pendingCigna, price_range: { ...pendingCigna.price_range,
        lines: [{ ...pendingCigna.price_range.lines[0], benefits: { copay_cents: 6000, ...terms } }] } },
    }))
    assert(!blocked.includes('office copay if verified'))
  }

  const unpricedAetna = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model,
      result: {
        payer: 'Aetna',
        reason: 'Memory consultation',
        benefits: {
          active: true, network_status: 'in_network', network_source: 'payer_participation_message',
          service_date_matches: true,
        },
        price_range: {
          mode: 'services',
          complete: false,
          lines: [{
            id: 'office', code: '99204', units: 1, modifiers: [], allowed_cents: null,
            benefits: {
              active: true, network_status: 'in_network', selected_benefit_ids: ['synthetic office copay'],
              copay_cents: 6000, coinsurance_percent: '0', deductible_applies: false,
              deductible_remaining_cents: 0, oop_remaining_cents: 639000,
            },
          }],
        },
        collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs' },
      },
    }),
  )
  assert(unpricedAetna.includes('Allowed amount unavailable'))
  assert(!unpricedAetna.includes('BCBS Texas reference'))
  assert(!unpricedAetna.includes('Blue Cross fee reference'))
  assert.match(renderToStaticMarkup(React.createElement(TemporaryRateReference, {
    result: { payer: 'Aetna', temporary_rate_reference: {
      source: 'Synthetic Blue Cross schedule', lines: [{ code: '99204', unit_reference_cents: 15160 }],
    } },
  })), /Temporary CPT price reference/)
  assert(unpricedAetna.includes('$60.00 provisional office copay'))
  assert(unpricedAetna.includes('$60.00 copay + $0.00 deductible + 0%'))
  assert(unpricedAetna.includes('$60.00 planning estimate'))
  assert(!unpricedAetna.includes('$0.00 now'))
  const officeOnlyResult = {
    payer: 'Aetna',
    benefits: { active: true, network_status: 'in_network', network_source: 'payer_participation_message' },
    price_range: { mode: 'services', lines: [{
      id: 'office', code: '99204', units: 1,
      benefits: { active: true, network_status: 'in_network', selected_benefit_ids: ['office'],
        copay_cents: 6000, coinsurance_percent: '0', deductible_applies: false,
        oop_remaining_cents: 639000 },
    }] },
    collection_guidance: { amount_cents: null },
  }
  const officeOnlySummary = renderToStaticMarkup(
    React.createElement(ArrivalAmountSummary, {
      model: { ...model, amountText: 'Insured amount unavailable', amountLabel: 'Arrival collection' },
      result: officeOnlyResult,
      partialCopay: null,
      visibleAmount: true,
    }),
  )
  assert(officeOnlySummary.includes('$60.00'))
  assert(officeOnlySummary.includes('Planned amount to collect at visit'))
  const paidOfficeSummary = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
    model,
    result: { ...officeOnlyResult, encounter_summary: { payments_verified_cents: 2000 } },
    partialCopay: null, visibleAmount: true,
  }))
  assert(paidOfficeSummary.includes('$40.00'))
  const { aetnaOfficePlanningCopay } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/payerReportedPartialCopay.ts',
  )
  assert.equal(aetnaOfficePlanningCopay({ ...officeOnlyResult,
    billing_protection: { status: 'qmb' } }, model, officeOnlyResult.price_range.lines), null)
  const signatureOffice = {
    ...officeOnlyResult,
    service_date: '2026-11-03',
    reason: 'Headache visit',
    service_selection_status: 'preview',
    service_plan: { method: 'llm' },
    plan_details: {
      stedi: {
        names: ['Aetna Medicare Signature (PPO)'],
        group_number: '000003-TX',
        plan_number: '000003-TX000047',
      },
    },
    benefits: {
      ...officeOnlyResult.benefits,
      service_date_matches: true,
      deductible_annual_cents: 75000,
      deductible_remaining_cents: 75000,
    },
    price_range: {
      ...officeOnlyResult.price_range,
      lines: [
        {
          ...officeOnlyResult.price_range.lines[0],
          code: '99203',
          benefits: {
            ...officeOnlyResult.price_range.lines[0].benefits,
            deductible_applies: undefined,
            deductible_remaining_cents: 75000,
            copay_cents: 7000,
            service_date_matches: true,
          },
        },
      ],
    },
    temporary_rate_reference: {
      source: 'Aetna MEPPO portal table values supplied by clinic',
      message: 'Dated fee reference, not an active allowance.',
      complete: true,
      lines: [
        {
          id: 'office',
          code: '99203',
          units: 1,
          modifiers: [],
          unit_reference_cents: 11960,
          source_reference: 'Synthetic Aetna screen',
        },
      ],
    },
  }
  const signatureTable = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model: { ...model, networkLabel: 'In network' },
      result: signatureOffice,
    }),
  )
  for (const value of [
    'CPT 99203 × 1',
    '$119.60 Aetna fee reference',
    '$0.00 for in-network specialist office visit',
    '$70.00 provisional office copay',
    '$70.00 planning estimate',
  ])
    assert(signatureTable.includes(value), value)
  assert(!signatureTable.includes('LLM-proposed CPTs'))
  assert(!signatureTable.includes('Model proposal used for this estimate'))
  assert.equal(
    aetnaOfficePlanningCopay(
      {
        ...signatureOffice,
        plan_details: {
          stedi: { ...signatureOffice.plan_details.stedi, plan_number: 'different-plan' },
        },
      },
      model,
      signatureOffice.price_range.lines,
    ),
    null,
  )

  const priorDateSignature = {
    ...signatureOffice,
    benefits: {
      ...signatureOffice.benefits,
      service_date_matches: false,
      network_status: 'unknown',
      reported_options: [{ kind: 'copay', service_type_code: '98', amount_cents: 7000,
        coverage_level: 'INDIVIDUAL', network: 'IN_AND_OUT_OF_NETWORK',
        places_of_service: ['11'], payer_note: 'Specialist Visit or Evaluation' }],
    },
    price_range: { ...signatureOffice.price_range, complete: false,
      lines: [{ ...signatureOffice.price_range.lines[0],
        benefits: { ...signatureOffice.price_range.lines[0].benefits,
          service_date_matches: false, network_status: 'unknown' } }] },
  }
  const priorDateTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
    model: { ...model, networkLabel: 'Provider network tier missing', policyStatus: 'Coverage dates differ from visit' },
    result: priorDateSignature,
  }))
  assert(priorDateTable.includes('$119.60 Aetna fee reference'))
  assert(priorDateTable.includes('Estimated patient share</th><td><span>Not fully calculated'))
  assert(priorDateTable.includes('Amount to collect at visit</th><td><span>Review the listed estimate items before collection'))
  assert(priorDateTable.includes('published PPO says no PCP referral; verify member plan'))
  assert(priorDateTable.includes('absent from Aetna precert list; verify member terms'))
  const payerRequirementTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
    model, result: { ...priorDateSignature, price_range: { ...priorDateSignature.price_range,
      lines: [{ ...priorDateSignature.price_range.lines[0],
        benefits: { ...priorDateSignature.price_range.lines[0].benefits,
          requirements: { referral: { required: 'required' }, authorization: { required: 'required' } } } }] } },
  }))
  assert(payerRequirementTable.includes('CPT 99203: required; referral status unresolved'))
  assert(payerRequirementTable.includes('CPT 99203: required; approval status unresolved'))
  assert(!payerRequirementTable.includes('published PPO says no PCP referral'))
  const paidPriorDateTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
    model, result: { ...priorDateSignature, encounter_summary: { payments_verified_cents: 2000 } },
  }))
  assert(paidPriorDateTable.includes('Estimated patient share</th><td><span>Not fully calculated'))
  assert(paidPriorDateTable.includes('Amount to collect at visit</th><td><span>Review the listed estimate items before collection'))
  const paidPriorDateHeadline = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
    model, result: { ...priorDateSignature, encounter_summary: { payments_verified_cents: 2000 } },
    partialCopay: null, visibleAmount: false,
  }))
  assert(!paidPriorDateHeadline.includes('Collect $50.00'))
  const priorDateQmbTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
    model, result: { ...priorDateSignature, billing_protection: { status: 'qmb' } },
  }))
  assert(!priorDateQmbTable.includes('Amount to collect at visit · pending verification</th><td><span>$70.00'))


  const aetna = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model: {
        ...model,
        cash: true,
        cashPrice: '$250.00',
        patientPrice: '$250.00',
        policyStatus: 'Coverage dates differ from visit',
        planName: 'ESA PPO',
        networkLabel: 'Provider network tier missing',
      },
      result: {
        payer: 'Aetna',
        service_date: '2026-10-27',
        reason: 'Headache consultation',
        payment_mode: 'cash',
        cash_fallback: { reason: 'Payer response requires review.' },
        temporary_rate_reference: {
          source: 'Synthetic Blue Cross schedule',
          message: 'Blue Cross reference only; not an Aetna allowed amount.',
          complete: false,
          lines: [{ code: '99204', unit_reference_cents: 15160 }],
        },
        benefits: {
          active: true,
          service_date_matches: false,
          returned_service_dates: { start: '2026-10-26' },
          network_status: 'unknown',
          deductible_annual_cents: 10000,
          deductible_remaining_cents: 0,
          oop_annual_cents: 400000,
          oop_remaining_cents: 268357,
          coinsurance_percent: '0',
          reported_options: [
            {
              kind: 'coinsurance',
              service_type_code: '98',
              percent: '0',
              coverage_level: 'INDIVIDUAL',
              network: 'IN_AND_OUT_OF_NETWORK',
              places_of_service: ['11'],
            },
            {
              kind: 'copay',
              service_type_code: '98',
              amount_cents: 4000,
              coverage_level: 'INDIVIDUAL',
              network: 'IN_AND_OUT_OF_NETWORK',
              places_of_service: ['11'],
              payer_note: 'Specialist Visit or Evaluation',
            },
            {
              kind: 'copay',
              service_type_code: '98',
              amount_cents: 4000,
              coverage_level: 'INDIVIDUAL',
              network: 'IN_AND_OUT_OF_NETWORK',
              places_of_service: ['02'],
              payer_note: 'Telemedicine Visit by Specialist',
            },
          ],
        },
        price_range: { mode: 'alternatives', lines: [], complete: false },
        collection_guidance: { amount_cents: null },
      },
    }),
  )
  for (const label of [
    'Coverage',
    'Network',
    'CPTs',
    'Copay',
    'Individual deductible',
    'Coinsurance',
    'Individual out-of-pocket maximum',
    'Family deductible',
    'Amount to collect at visit',
  ]) {
    assert(aetna.includes(`${label}</th>`), `Missing ${label} in automatic cash fallback`)
  }
  for (const value of [
    '$40.00',
    '$100.00 annual',
    '$0.00 remaining',
    '0% reported',
    '$4,000.00 annual',
    '$2,683.57 remaining',
    'Oct 27, 2026',
    '$40.00 office-only reference',
  ]) {
    assert(aetna.includes(value), `Missing payer-reported value ${value}`)
  }
  assert(!aetna.includes('Blue Cross fee reference'))
  assert(!aetna.includes('$151.60 per unit'))
  assert(
    /Amount to collect at visit<\/th><td><span>\$40\.00 office-only reference<\/span>/.test(aetna),
  )
  assert(aetna.includes('Network</th><td><span>Provider network tier missing'))
  assert(!aetna.includes('Estimated patient share</th><td><span>$250.00'))

  const uhcOfficeLine = {
    id: 'office', code: '99213', units: 1, cash_cents: 15000, allowed_cents: null,
    benefits: { active: true, network_status: 'in_network', copay_id: 'copay-1',
      copay_cents: 1000, copay_period: 'VISIT', network_independent: false },
  }
  const uhcOffice = {
    payer: 'United Healthcare', reason: 'DBS Follow Up', service_date: '2026-10-29',
    identity: { match_version: 2, status: 'matched', binding: 'synthetic-binding' },
    plan_details: { stedi: { names: ['LPPO-UNITEDHEALTHCARE GROUP MEDICARE ADVANTAGE (PPO)'] } },
    benefits: { active: true, service_date_matches: true, network_status: 'in_network',
      network_source: 'clinic_group_agreement' },
    price_range: { mode: 'services', complete: false, cash_complete: true,
      cash_min_cents: 15000, cash_max_cents: 15000, lines: [uhcOfficeLine] },
    collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs' },
    encounter_summary: { payments_verified_cents: 0 },
  }
  const uhcOfficeModel = { ...model, officeCopayLine: uhcOfficeLine,
    amountText: 'Insured amount unavailable' }
  const uhcTable = renderToStaticMarkup(React.createElement(
    CommercialCostBreakdown, { model: uhcOfficeModel, result: uhcOffice },
  ))
  assert(uhcTable.includes('Estimated patient share</th><td><span>$10.00 office-only planning estimate'))
  assert(uhcTable.includes('Suggested amount to collect at visit</th><td><span>$10.00'))
  const uhcHeadline = renderToStaticMarkup(React.createElement(
    ArrivalAmountSummary, { model: uhcOfficeModel, result: uhcOffice,
      partialCopay: 1000, visibleAmount: true },
  ))
  assert(uhcHeadline.includes('Suggested amount to collect at visit'))
  assert(uhcHeadline.includes('$10.00'))
  const uhcPaid = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
    model: uhcOfficeModel,
    result: { ...uhcOffice, encounter_summary: { payments_verified_cents: 400 } },
  }))
  assert(uhcPaid.includes('Suggested amount to collect at visit</th><td><span>$6.00'))
  assert(uhcPaid.includes('Estimated patient share</th><td><span>$10.00 office-only planning estimate'))
  const uhcQmb = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
    model: uhcOfficeModel,
    result: { ...uhcOffice, billing_protection: { status: 'qmb' },
      collection_guidance: { amount_cents: 0, basis: 'qmb_protection' } },
  }))
  assert(uhcQmb.includes('Amount to collect at visit</th><td><span>$0.00'))

  const aarpLine = { ...uhcOfficeLine, code: '99203', benefits: {
    ...uhcOfficeLine.benefits, copay_cents: 5000,
  } }
  const aarp = {
    ...uhcOffice,
    reason: 'New patient',
    service_date: '2026-11-04',
    insurance_details: { member_id: 'SYNTHETIC', group_number: '00000' },
    plan_details: { stedi: { names: ['LPPO-AARP MEDICARE ADVANTAGE FROM UHC TX-0006 (PPO'] } },
    benefits: {
      ...uhcOffice.benefits,
      reported_options: [
        option(670000, 'INDIVIDUAL', 'CALENDAR_YEAR'),
        option(604000, 'INDIVIDUAL', 'REMAINING'),
        { ...option(1010000, 'INDIVIDUAL', 'CALENDAR_YEAR'), network: 'IN_AND_OUT_OF_NETWORK' },
        { ...option(944000, 'INDIVIDUAL', 'REMAINING'), network: 'IN_AND_OUT_OF_NETWORK' },
      ],
    },
    price_range: { ...uhcOffice.price_range, lines: [aarpLine] },
    requirement_evidence: { procedures: [{ id: 'office', code: '99203',
      referral: { status: 'Not required', reason: 'PPO specialist access' },
      authorization: { status: 'Not required', reason: 'Routine office E/M' },
    }] },
  }
  const aarpTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
    model: { ...uhcOfficeModel, officeCopayLine: aarpLine }, result: aarp,
  }))
  assert(aarpTable.includes('Individual combined in/out-of-network out-of-pocket maximum'))
  assert(aarpTable.includes('Member SYNTHETIC · Group 00000'))
  assert(aarpTable.includes('$10,100.00 annual'))
  assert(aarpTable.includes('$9,440.00 remaining'))
  assert(aarpTable.includes('$6,700.00 annual'))
  assert(aarpTable.includes('$6,040.00 remaining'))
  assert(aarpTable.includes('CPT 99203: not required'))
  assert(aarpTable.includes('Routine office E/M'))

  const attachedReference = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model: {
        ...model,
        cash: true,
        cashPrice: '$250.00',
        patientPrice: '$250.00',
        policyStatus: 'Coverage not verified',
        networkLabel: 'Provider network tier missing',
      },
      result: {
        payer: 'Aetna',
        service_date: '2026-10-27',
        payment_mode: 'cash',
        cash_fallback: { reason: 'eCW subscriber differs from Aetna.' },
        benefits: { active: null, network_status: 'unknown', reported_options: [] },
        reference_only: true,
        reference_subscriber: {
          first_name: 'Bonnie',
          last_name: 'Mccann',
          member_id: 'SYNTHETIC1234',
        },
        reference_benefits: {
          active: true,
          service_date_matches: false,
          plan_details: { names: ['Synthetic Medicare PPO'] },
          returned_service_dates: { start: '2026-10-26' },
          network_status: 'unknown',
          deductible_annual_cents: 10000,
          deductible_remaining_cents: 0,
          coinsurance_percent: '0',
          oop_annual_cents: 400000,
          oop_remaining_cents: 268357,
          reported_options: [
            {
              kind: 'coinsurance',
              service_type_code: '98',
              percent: '0',
              coverage_level: 'INDIVIDUAL',
              network: 'IN_AND_OUT_OF_NETWORK',
              places_of_service: ['11'],
            },
            {
              kind: 'copay',
              service_type_code: '98',
              amount_cents: 4000,
              coverage_level: 'INDIVIDUAL',
              network: 'IN_AND_OUT_OF_NETWORK',
              places_of_service: ['11'],
              payer_note: 'Specialist Visit or Evaluation',
            },
          ],
        },
        price_range: { mode: 'services', lines: [{ code: '99203', units: 1 }], complete: false },
        collection_guidance: { amount_cents: 25000, basis: 'cash_estimate' },
      },
    }),
  )
  for (const value of [
    '$40.00 specialist office visit',
    '$100.00 annual',
    '$0.00 remaining',
    '0% reported',
    '$4,000.00 annual',
    '$2,683.57 remaining',
    'Oct 27, 2026',
    '$40.00 office-only reference',
    'Stedi subscriber Bonnie Mccann',
    'member ID ending 1234',
    'eCW identity differs',
    'CPT 99203: not required under clinic Aetna rule',
  ]) {
    assert(attachedReference.includes(value), `Missing attached reference value ${value}`)
  }
  assert(!attachedReference.includes('Amount to collect at visit</th><td><span>$250.00'))

  const rejected = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model: { ...model, cash: true, cashPrice: '$250.00', supportedAmount: true },
      result: {
        payer: 'Aetna',
        payment_mode: 'cash',
        cash_fallback: { reason: 'Eligibility could not be matched.' },
        benefits: { active: null, reported_options: [] },
        collection_guidance: { amount_cents: 25000, basis: 'practice_cash_price' },
      },
    }),
  )
  assert(rejected.includes('Coverage</th>') && rejected.includes('Coinsurance</th>'))
  assert(rejected.includes('Amount to collect at visit</th><td><span>Review the listed estimate items before collection'))
  assert(!rejected.includes('$40.00 specialist office visit'))

  const conflictingCopay = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model,
      result: {
        ...result,
        price_range: { mode: 'alternatives', lines: [] },
        benefits: {
          active: true,
          reported_options: [4000, 6000].map((amount_cents) => ({
            kind: 'copay',
            service_type_code: '98',
            amount_cents,
            coverage_level: 'INDIVIDUAL',
            network: 'IN_NETWORK',
            places_of_service: ['11'],
            payer_note: 'Specialist Visit or Evaluation',
          })),
        },
      },
    }),
  )
  assert(conflictingCopay.includes('Copay</th><td><span>Not returned for this visit'))

  const cignaDeferred = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model: { ...model, planName: 'Open Access Plus' },
      result: {
        ...result,
        payer: 'Cigna',
        price_range: { mode: 'services', lines: [{ id: 'ncs', code: '95908', units: 1 }] },
        fee_proxy_estimate: {
          basis: 'bcbstx_cigna_fee_proxy',
          patient_share_cents: 5669,
          reference_total_cents: 28347,
          coinsurance_percent: '20',
          coinsurance_cents: 5669,
          copay_cents: 0,
          deductible_cents: 0,
          oop_reduction_cents: 0,
        },
        collection_guidance: {
          amount_cents: 0,
          basis: 'claim_after_service',
          reason: 'Cigna Cost of Care Estimator required before collecting coinsurance.',
        },
      },
    }),
  )
  assert(cignaDeferred.includes('Amount to collect at visit</th><td><span>$0.00'))
  assert(cignaDeferred.includes('Cigna Cost of Care Estimator required'))

  const cignaPending = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model: { ...model, planName: 'Open Access Plus' },
      result: {
        ...result,
        payer: 'Cigna',
        price_range: { mode: 'services', lines: [{ id: 'ncs', code: '95908', units: 1 }] },
        fee_proxy_estimate: {
          basis: 'bcbstx_cigna_fee_proxy',
          patient_share_cents: 5669,
          reference_total_cents: 28347,
          coinsurance_percent: '20',
          coinsurance_cents: 5669,
          copay_cents: 0,
          deductible_cents: 0,
          oop_reduction_cents: 0,
        },
        collection_guidance: {
          amount_cents: null,
          basis: 'missing_collection_inputs',
          reason: 'Cigna Explanation of Estimate needed to set a check-in amount.',
        },
      },
    }),
  )
  assert(
    cignaPending.includes(
      'Planned amount to collect at visit</th><td><span>$56.69 planning estimate',
    ),
  )
  assert(cignaPending.includes('Cigna Explanation of Estimate needed'))

  const cignaOfficeScenario = {
    ...result,
    payer: 'Cigna',
    plan: 'Open Access Plus',
    benefits: { ...result.benefits, deductible_remaining_cents: 0, coinsurance_percent: '0' },
    price_range: {
      mode: 'services',
      complete: false,
      lines: [
        { id: 'ncs', code: '95908', units: 1 },
        { id: 'emg', code: '95886', units: 1 },
      ],
    },
    temporary_rate_reference: {
      complete: true,
      lines: [
        { id: 'ncs', code: '95908', units: 1, modifiers: [], unit_reference_cents: 10511 },
        { id: 'emg', code: '95886', units: 1, modifiers: [], unit_reference_cents: 8918 },
      ],
    },
    fee_proxy_estimate: {
      basis: 'bcbstx_cigna_fee_proxy',
      scenario_kind: 'oap_office_copay_general_coinsurance',
      status: 'provisional',
      reference_total_cents: 19429,
      copay_cents: 4000,
      deductible_cents: 0,
      coinsurance_percent: '0',
      coinsurance_cents: 0,
      oop_reduction_cents: 0,
      patient_share_cents: 4000,
      lines: [
        { code: '95908', units: 1, reference_cents: 10511, coinsurance_cents: 0 },
        { code: '95886', units: 1, reference_cents: 8918, coinsurance_cents: 0 },
      ],
      message: 'Conditional planning scenario; obtain Cigna’s Explanation of Estimate.',
    },
    collection_guidance: {
      amount_cents: null,
      basis: 'missing_collection_inputs',
      reason: 'Cigna estimate required before collection.',
    },
  }
  const cignaOfficeTable = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model: { ...model, planName: 'Open Access Plus' },
      result: cignaOfficeScenario,
    }),
  )
  for (const value of [
    'Visit cost and collection · planning scenario',
    'Formula or source',
    '95908 × 1',
    '95886 × 1',
    'Reference total',
    'Individual deductible applied',
    'Specialist office copay',
    'Diagnostic coinsurance in this scenario',
    '$105.11 BCBS Texas reference',
    '$89.18 BCBS Texas reference',
    '$194.29',
    '$40.00 specialist office visit',
    '$40.00 planning estimate',
    '$105.11 × 0% = $0.00',
    '$89.18 × 0% = $0.00',
  ]) {
    assert(cignaOfficeTable.includes(value), `Missing Cigna scenario value ${value}`)
  }
  const cignaDiagnosticScenario = structuredClone(cignaOfficeScenario)
  cignaDiagnosticScenario.benefits.coinsurance_percent = '30'
  cignaDiagnosticScenario.fee_proxy_estimate.scenario_kind = 'oap_diagnostic_office_copay'
  cignaDiagnosticScenario.fee_proxy_estimate.copay_cents = 8000
  cignaDiagnosticScenario.fee_proxy_estimate.patient_share_cents = 8000
  cignaDiagnosticScenario.card_check = structuredClone(cignaCardReference.card_check)
  cignaDiagnosticScenario.identity = { status: 'warning' }
  const diagnosticTable = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model: { ...model, planName: 'Open Access Plus' },
      result: cignaDiagnosticScenario,
    }),
  )
  assert(diagnosticTable.includes('$80.00 planning estimate'))
  assert(diagnosticTable.includes('Cigna diagnostic office benefit row'))
  assert(diagnosticTable.includes('One payer-reported diagnostic specialist copay'))
  assert(diagnosticTable.includes('Explanation of Estimate before collection'))
  assert(diagnosticTable.includes('Insurance card specialist office copays'))
  assert(diagnosticTable.includes('$65.00 Tier 1; $80.00 non-Tier-1'))
  assert(diagnosticTable.includes('70%/30% printed card reference'))
  const singleCpt = structuredClone(cignaOfficeScenario)
  singleCpt.price_range.lines.pop()
  singleCpt.temporary_rate_reference.lines.pop()
  singleCpt.fee_proxy_estimate.lines.pop()
  singleCpt.fee_proxy_estimate.reference_total_cents = 10511
  const singleCptTable = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model: { ...model, planName: 'Open Access Plus' },
      result: singleCpt,
    }),
  )
  assert(singleCptTable.includes('95908 × 1'))
  assert(!singleCptTable.includes('95886 × 1'))
  assert(singleCptTable.includes('$105.11'))
  assert(!singleCptTable.includes('$194.29'))
  const cignaHeadline = renderToStaticMarkup(
    React.createElement(ArrivalAmountSummary, {
      model: { ...model, amountText: 'Insured amount unavailable' },
      result: cignaOfficeScenario,
      partialCopay: null,
      visibleAmount: false,
    }),
  )
  assert(cignaHeadline.includes('Cigna planning estimate'))
  assert(cignaHeadline.includes('$40.00'))
  const deferredHeadline = renderToStaticMarkup(
    React.createElement(ArrivalAmountSummary, {
      model: { ...model, amountText: '$0.00', amountLabel: 'Amount to collect at visit' },
      result: {
        ...cignaOfficeScenario,
        collection_guidance: { amount_cents: 0, basis: 'claim_after_service' },
      },
      partialCopay: null,
      visibleAmount: true,
    }),
  )
  assert(!deferredHeadline.includes('Cigna planning estimate'))

  const aetnaDiagnosticResult = {
    payer: 'Aetna', reason: 'Synthetic EMG/NCS evaluation',
    benefits: { active: true, network_status: 'in_network',
      deductible_annual_cents: 0, deductible_remaining_cents: 0,
      oop_annual_cents: 675000, oop_remaining_cents: 639000 },
    price_range: { mode: 'services', complete: false, lines: [
      { id: 'ncs', code: '95908', units: 1, modifiers: [], allowed_cents: null },
      { id: 'emg', code: '95886', units: 1, modifiers: [], allowed_cents: null },
    ] },
    temporary_rate_reference: { source: 'Aetna MEPPO portal table values supplied by clinic',
      complete: true, message: 'Aetna planning reference', lines: [
        { id: 'ncs', code: '95908', units: 1, modifiers: [], unit_reference_cents: 11879 },
        { id: 'emg', code: '95886', units: 1, modifiers: [], unit_reference_cents: 9997 },
      ] },
    // A legacy per-test reference cannot become a visit collection quote.
    aetna_diagnostic_reference: { estimated_allowed_cents: 21876, copay_cents: 10000,
      deductible_cents: 0, coinsurance_cents: 0, coinsurance_percent: '0',
      oop_reduction_cents: 0, oop_remaining_cents: 639000,
      patient_share_cents: 10000, payer_share_cents: 11876,
      benefit_source: { label: '2026 Aetna diagnostic plan document' },
      message: 'Verify fee scope and QMB before collection.' },
    collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs' },
  }
  const aetnaDiagnosticTable = renderToStaticMarkup(React.createElement(
    CommercialCostBreakdown, { model, result: aetnaDiagnosticResult },
  ))
  assert(!aetnaDiagnosticTable.includes('$100.00 planning estimate'))
  const aetnaVisitResult = { ...aetnaDiagnosticResult,
    aetna_diagnostic_reference: { ...aetnaDiagnosticResult.aetna_diagnostic_reference,
      copay_application: 'visit', copay_cents: 5000, patient_share_cents: 5000,
      payer_share_cents: 16876 } }
  const aetnaVisitTable = renderToStaticMarkup(React.createElement(
    CommercialCostBreakdown, { model, result: aetnaVisitResult },
  ))
  for (const value of ['$118.79 Aetna fee reference', '$99.97 Aetna fee reference',
    '$218.76 total reference', '$50.00 once for the visit',
    'Estimated patient share</th><td><span>$50.00 planning estimate',
    'Planned amount to collect at visit</th><td><span>$50.00 planning estimate']) {
    assert(aetnaVisitTable.includes(value), `Missing Aetna diagnostic value ${value}`)
  }
  assert(!aetnaDiagnosticTable.includes('BCBS Texas reference'))
  const humana = {
    payer: 'Humana Health Plan', reason: 'Six week follow-up', service_date: '2026-10-29',
    identity: { status: 'matched', binding: 'synthetic', match_version: 2 },
    plan_details: { stedi: { identified_product: 'Humana Value Choice PPO H7617-057' } },
    benefits: { active: true, service_date_matches: true, network_status: 'in_network',
      deductible_applies: false, deductible_remaining_cents: 0,
      published_preferred_office_copay_cents: 3000,
      published_plan_rule: { url: 'https://example.invalid/synthetic-plan' } },
    price_range: { mode: 'services', complete: false, lines: [
      { id: 'office', code: '99214', units: 1, modifiers: [], allowed_cents: null,
        benefits: { active: true, network_status: 'in_network' },
        rate_resolution: { status: 'UNRESOLVED' } },
    ] },
  }
  assert.equal(payerPlanDisplay(humana).planName, 'Humana Value Choice PPO H7617-057')
  assert.equal(publishedHumanaOfficeCopay(humana, model), 3000)
  assert.equal(publishedHumanaOfficeCopay({ ...humana, plan_details: { stedi: { identified_product: null } } }, model), null)
  assert.equal(publishedHumanaOfficeCopay({ ...humana, benefits: { ...humana.benefits, network_status: 'out_of_network' } }, model), null)
  const humanaTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, { model, result: humana }))
  for (const value of ['$30.00 in-network specialist office visit', '$0.00 annual',
    '$6,800.00 in-network annual', 'conditional in-network office copay',
    'Pending · $30.00 office copay if confirmed']) {
    assert(humanaTable.includes(value), `Missing Humana reference ${value}`)
  }
  const humanaConflict = { ...humana, reason: 'Hand symptoms',
    card_check: { status: 'conflict', conflicts: ['member_id'], differences: [],
      patient_name_matches: true, cms_plan_id: 'H7617-057', plan_name: 'Humana Value Choice (PPO)',
      published_office_copay_cents: 3000 },
    plan_details: { stedi: { names: ['Humana Value Choice'] } },
    benefits: { ...humana.benefits, published_preferred_office_copay_cents: undefined,
      published_plan_rule: undefined, deductible_applies: undefined },
    price_range: { ...humana.price_range, lines: [{ ...humana.price_range.lines[0], code: '99203' }] },
  }
  assert.equal(publishedHumanaOfficeCopay(humanaConflict, model), 3000)
  const humanaConflictTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
    { model, result: humanaConflict }))
  for (const value of ['$30.00 in-network specialist office visit',
    'Pending · $30.00 office copay if confirmed', 'card member number differs']) {
    assert(humanaConflictTable.includes(value), `Missing conflicting card reference ${value}`)
  }
  const humanaPending = { ...humanaConflict,
    card_check: { ...humanaConflict.card_check, status: 'unverified', reference_only: true,
      conflicts: [] },
    temporary_rate_reference: { source: 'NMCT Clinical Library Blue Cross fee schedule',
      lines: [{ id: 'office', code: '99203', units: 1, modifiers: [], unit_reference_cents: 10117 }],
      message: 'Blue Cross planning reference' },
  }
  assert.equal(publishedHumanaOfficeCopay(humanaPending, model), 3000)
  const humanaPendingTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
    { model, result: humanaPending }))
  for (const value of ['$30.00 in-network specialist office visit',
    'Pending · $30.00 office copay if confirmed', 'upload awaiting staff confirmation',
    'Total payer allowed</th><td><span>Payer allowance not returned']) {
    assert(humanaPendingTable.includes(value), `Missing pending card reference ${value}`)
  }
  assert(!humanaPendingTable.includes('BCBS Texas reference'))
  assert(!humanaPendingTable.includes('Blue Cross fee reference'))
  assert(renderToStaticMarkup(React.createElement(PublishedPlanBenefit, { result: humana, show: true })).includes('Humana plan source'))
  assert(aetnaVisitTable.includes('min(($50.00 once per visit) + $0.00 deductible + $0.00 coinsurance, $218.76 Aetna fee reference, $6,390.00 remaining out-of-pocket) = $50.00'))
  const aetnaDiagnosticHeadline = renderToStaticMarkup(React.createElement(
    ArrivalAmountSummary, { model: { ...model, amountText: 'Insured amount unavailable' },
      result: aetnaVisitResult, partialCopay: null, visibleAmount: false },
  ))
  assert(aetnaDiagnosticHeadline.includes('Planned amount to collect at visit'))
  assert(aetnaDiagnosticHeadline.includes('$50.00'))
  const paidResult = { ...aetnaVisitResult,
    encounter_summary: { payments_verified_cents: 2500 } }
  const paidTable = renderToStaticMarkup(React.createElement(
    CommercialCostBreakdown, { model, result: paidResult },
  ))
  const paidHeadline = renderToStaticMarkup(React.createElement(
    ArrivalAmountSummary, { model: { ...model, amountText: 'Insured amount unavailable' },
      result: paidResult, partialCopay: null, visibleAmount: false },
  ))
  assert(paidTable.includes('Planned amount to collect at visit</th><td><span>$25.00 planning estimate'))
  assert(paidTable.includes('less $25.00 already paid = $25.00'))
  assert(paidHeadline.includes('<strong role="status">$25.00</strong>'))
  const diagnosticCopayResult = {
    payer: 'Blue Cross Blue Shield Texas', service_date: '2026-10-30',
    reason: 'Synthetic EMG/NCS evaluation',
    benefits: { active: true, network_status: 'in_network' },
    price_range: { mode: 'services', complete: false, lines: [
      { id: 'ncs', code: '95908', units: 1, allowed_cents: 10511,
        allowed_basis: 'clinic_contract', rate_resolution: { status: 'RESOLVED' },
        benefits: { copay_cents: 5000 } },
      { id: 'emg', code: '95886', units: 1, allowed_cents: 8918,
        allowed_basis: 'clinic_contract', rate_resolution: { status: 'RESOLVED' },
        benefits: { copay_cents: 5000 } },
    ] },
    collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs',
      positive_advance_policy_missing: true, diagnostic_copay_reference_cents: 5000 },
  }
  const bcbsDiagnosticTable = renderToStaticMarkup(React.createElement(
    CommercialCostBreakdown, { model, result: diagnosticCopayResult },
  ))
  assert(bcbsDiagnosticTable.includes('Copay</th><td><span>$50.00 once per visit'))
  assert(bcbsDiagnosticTable.includes('Diagnostic copay · collection pending</th><td><span>$50.00 once per visit · verify before charging'))
  assert(bcbsDiagnosticTable.includes('Estimated patient share</th><td><span>Not fully calculated'))
  const diagnosticHeadline = renderToStaticMarkup(React.createElement(
    ArrivalAmountSummary, { model: { ...model, amountText: 'Insured amount unavailable' },
      result: diagnosticCopayResult, partialCopay: null, visibleAmount: false },
  ))
  assert(diagnosticHeadline.includes('Diagnostic copay · collection pending'))
  assert(diagnosticHeadline.includes('$50.00'))
  const qmbResult = { ...aetnaDiagnosticResult,
    collection_guidance: { amount_cents: 0, basis: 'qmb_protection' } }
  const qmbTable = renderToStaticMarkup(React.createElement(
    CommercialCostBreakdown, { model, result: qmbResult },
  ))
  assert(qmbTable.includes('Amount to collect at visit</th><td><span>$0.00'))
  assert(!qmbTable.includes('Planned amount to collect at visit'))
  assert.equal(aetnaReferenceRequirement({ ...aetnaDiagnosticResult, reference_only: true,
    reference_benefits: { active: true, plan_details: { names: ['Aetna Medicare Signature (PPO)'] } } },
    'authorization', '95908'), null)

  const explicitCash = renderToStaticMarkup(
    React.createElement(CommercialCostBreakdown, {
      model: { ...model, cash: true, cashPrice: '$250.00' },
      result: { ...result, payment_mode: 'cash' },
    }),
  )
  assert(explicitCash.includes('Payment method</th><td><span>Self-pay'))
  assert(!explicitCash.includes('Coinsurance</th>'))
} finally {
  await server.close()
}
