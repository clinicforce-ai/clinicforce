import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

const server = await createServer({ server: { middlewareMode: true }, appType: 'custom' })
try {
  const { default: ArrivalAmountSummary } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/ArrivalAmountSummary.tsx',
  )
  const { collectionAtVisitRow } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/collectionAtVisitRow.ts',
  )
  const { nextStep } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/arrivalNextStep.ts',
  )
  const { coveragePolicyStatus } = await server.ssrLoadModule(
    '/src/features/commercial-estimate/coveragePolicyStatus.ts',
  )
  const model = { cash: false, supportedAmount: false, previousEstimate: false, calculating: false }
  const result = {
    payment_mode: 'insurance',
    checked_at: '2026-11-29T15:00:00Z',
    benefits: { active: false },
    card_check: { office_visit_copay_pair: '$25/$35' },
    collection_guidance: {
      amount_cents: null,
      check_in_collection_cents: 0,
      check_in_decision: 'inactive_policy_self_pay_recommended',
      self_pay_recommendation: { amount_cents: 15000, source: 'practice_cash_schedule' },
      reason: 'The payer reports this policy inactive for the 2026-11-30 visit; its eligibility ended 2026-10-31. Collect $0 as an insured copay under this policy. Final patient responsibility is unknown. The clinic cash quote is $150.00 for the planned services; select Cash if no replacement coverage applies.',
    },
  }
  const summary = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
    model, result, partialCopay: null, visibleAmount: false,
  }))
  assert.match(summary, /Recommended self-pay amount at visit/)
  assert.match(summary, /\$150\.00/)
  assert.match(summary, /Final patient responsibility is unknown/)
  assert.equal(collectionAtVisitRow(result, model, {}).value, '$150.00')
  assert.equal(nextStep(model, result).title, 'Use Cash if no new coverage')
  assert.equal(coveragePolicyStatus({ result, tooEarly: false, readOnly: true,
    busy: null, patientBenefitsBound: true }), 'Payer policy inactive for visit · self-pay recommended')
} finally {
  await server.close()
}
