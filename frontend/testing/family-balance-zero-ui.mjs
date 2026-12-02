import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

const server = await createServer({ server: { middlewareMode: true }, appType: 'custom' })
try {
  const { deriveCommercialEstimateView } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/deriveCommercialEstimateView.ts',
  )
  const { default: Table } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/CommercialCostBreakdown.tsx',
  )
  const { default: Headline } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/ArrivalAmountSummary.tsx',
  )
  const identity = { status: 'warning', match_version: 2, binding: 'synthetic-member' }
  const reason = 'Collect $0 at check-in; final responsibility follows the claim.'
  const result = {
    payer: 'Example Commercial', service_date: '2026-12-02', reason: 'Synthetic office evaluation',
    payment_mode: 'insurance', identity,
    benefits: { active: true, identity, service_date_matches: true,
      network_status: 'in_network', network_source: 'clinic_library_contract' },
    codes: [{ id: 'office', code: '99203', units: 1 }], selected_ids: ['office'],
    price_range: { mode: 'services', complete: false, lines: [{
      id: 'office', code: '99203', units: 1, allowed_cents: 10036,
      allowed_basis: 'payer_fee_schedule', rate_resolution: { status: 'RESOLVED' },
      issues: ["Review the payer's benefit limits before estimating patient cost."],
      benefits: { active: true, network_status: 'in_network', copay_cents: 0,
        coinsurance_percent: '0', deductible_remaining_cents: 0,
        deductible_balance_scope: 'family_fallback', oop_remaining_cents: 180550,
        oop_balance_scope: 'family_fallback', requirements: {
          referral: { required: 'unknown', cleared: false },
          authorization: { required: 'unknown', cleared: false },
        } },
    }] },
    collection_guidance: { amount_cents: 0, status: 'zero_advance', basis: 'claim_after_service',
      reason, collection_rule: { mode: 'family_balance_zero_cost_share_deferral' }, services: [] },
    encounter_summary: { collect_today_cents: 0, complete: false },
  }
  const model = deriveCommercialEstimateView({ result, appointments: [], selectedVisit: '',
    busy: null, error: '', readOnly: true, recovering: false })
  const table = renderToStaticMarkup(React.createElement(Table, { model, result }))
  const headline = renderToStaticMarkup(React.createElement(Headline, {
    model, result, partialCopay: null, visibleAmount: true,
  }))
  assert.equal(model.amount, '$0.00')
  assert.match(table, /Amount to collect at visit<\/th><td><span>\$0\.00/)
  assert.match(headline, /Amount to collect at visit/)
  assert.match(headline, /\$0\.00/)
  assert.doesNotMatch(headline, /Review estimate|Insured amount unavailable/)
} finally {
  await server.close()
}
