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
  const result = {
    service_date: '2026-10-29', payer: 'Synthetic Blue Plan', reason: 'Botox received from pharmacy',
    benefits: { active: true, network_status: 'in_network', reported_options: [] },
    service_plan: { kind: 'botox', recommended_ids: [] }, service_selection_status: 'preview',
    suggestions: { groups: [{ codes: [{ code: '64612' }, { code: '64613' }] }] },
    available_codes: [{ code: '64612', id: 'candidate' }],
    candidate_requirements: [{ code: '64612', id: 'candidate',
      referral: { status: 'Not required' }, authorization: { status: 'Not required' } }],
    price_range: { complete: false, lines: [] },
    botox_preview: { status: 'provisional', code: '64612', units: 1,
      allowed_cents: 13114, coinsurance_percent: '20', family_deductible_remaining_cents: 0,
      family_oop_remaining_cents: 128382, patient_share_cents: 2623,
      rate_source: 'Synthetic clinic fee row', benefit_source: 'Stedi office-injection benefit' },
  }
  const model = { cash: false, previousEstimate: false, networkLabel: 'In network',
    planName: 'Synthetic PPO', policyStatus: 'Active', supportedAmount: false,
    amountText: 'Insured amount unavailable' }
  const markup = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, { model, result }))
  for (const phrase of ['Coding assistant candidates', 'CPT 64612', '$131.14', '20%', '$26.23',
    'provisional', 'Synthetic clinic fee row', 'candidate: not required', 'No CPTs selected',
    'Planned CPTs']) assert(markup.includes(phrase), phrase)
  assert(!markup.includes('CPT 64613'))
  assert(!markup.includes('Payer allowance not returned'))
  const summary = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
    model, result, partialCopay: null, visibleAmount: true,
  }))
  assert(summary.includes('$26.23') && summary.includes('Confirm the coding'))

  const zeroResult = {
    ...result, botox_preview: null, price_range: { mode: 'services', complete: false,
      lines: [], service_issues: ['No billable CPT is selected.'] },
    identity: { status: 'matched', binding: 'synthetic-binding', match_version: 2 },
    benefits: { ...result.benefits, network_source: 'clinic_group_agreement',
      service_date_matches: null, family_oop_remaining_cents: 0 },
    collection_guidance: { amount_cents: 0, status: 'zero_advance', basis: 'claim_after_service',
      reason: 'Collect $0.00 at check-in for the planned office injection; final responsibility follows the processed claim.',
      collection_rule: { mode: 'bcbstx_botox_family_oop_deferral' }, services: [] },
    encounter_summary: { collect_today_cents: 0 },
    payment_explanation: { sentence: 'Collect $0.00 at check-in for the planned office injection.',
      reason_code: 'collection_deferred' },
  }
  const zeroModel = deriveCommercialEstimateView({ result: zeroResult, appointments: [],
    selectedVisit: null, busy: false, error: null, readOnly: false, recovering: false })
  assert.equal(zeroModel.supportedAmount, true)
  assert.equal(zeroModel.amountText, '$0.00')
  const zeroMarkup = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
    { model: zeroModel, result: zeroResult }))
  assert(zeroMarkup.includes('Amount to collect at visit'))
  assert(zeroMarkup.includes('$0.00'))
  assert(zeroMarkup.includes('No CPTs selected'))
  const zeroSummary = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
    { model: zeroModel, result: zeroResult, partialCopay: null, visibleAmount: true }))
  assert(zeroSummary.includes('Amount to collect at visit') && zeroSummary.includes('$0.00'))

  const cignaResult = {
    ...zeroResult, payer: 'Cigna', plan_details: { stedi: { names: ['Open Access Plus'] } },
    service_selection_status: 'selected', codes: [{ code: '64612', id: 'candidate', units: 1 }],
    price_range: { mode: 'services', complete: false,
      lines: [{ id: 'candidate', code: '64612', units: 1, allowed_cents: 10000, benefits: {} }],
      service_issues: ['Confirm the Botox chart evidence reference before pricing the selected care.'] },
    collection_guidance: { ...zeroResult.collection_guidance,
      reason: 'Collect $0 at check-in. Final patient responsibility follows the processed claim.',
      collection_rule: { mode: 'cigna_cost_estimate_deferral' } },
  }
  const cignaModel = deriveCommercialEstimateView({ result: cignaResult, appointments: [],
    selectedVisit: null, busy: false, error: null, readOnly: false, recovering: false })
  assert.equal(cignaModel.supportedAmount, true)
  const cignaArrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary,
    { model: cignaModel, result: cignaResult, partialCopay: null, visibleAmount: true }))
  const cignaCosts = renderToStaticMarkup(React.createElement(CommercialCostBreakdown,
    { model: cignaModel, result: cignaResult }))
  assert(cignaArrival.includes('Amount to collect now') && cignaArrival.includes('$0.00'))
  assert(cignaCosts.includes('Amount to collect at visit') && cignaCosts.includes('$0.00'))
  assert(cignaCosts.includes('Not fully calculated'))
  console.log('Botox provisional collection UI: passed')
} finally {
  await server.close()
}
