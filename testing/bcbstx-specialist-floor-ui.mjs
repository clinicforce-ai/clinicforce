import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const { rolldown } = require('rolldown')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')

async function load(path) {
  const bundle = await rolldown({ input: new URL(path, import.meta.url).pathname })
  const output = await bundle.generate({ format: 'esm' })
  return import(`data:text/javascript;base64,${Buffer.from(output.output[0].code).toString('base64')}`)
}

const { deriveCommercialEstimateView } = await load('../frontend/src/features/commercial-estimate/deriveCommercialEstimateView.ts')
const { nextStep } = await load('../frontend/src/features/commercial-estimate/arrivalNextStep.ts')
const { collectionAtVisitRow } = await load('../frontend/src/features/commercial-estimate/collectionAtVisitRow.ts')
const identity = { status: 'matched', match_version: 2, binding: 'synthetic-blue-access-member' }
const result = {
  payer: 'Blue Cross Blue Shield Tx', service_date: '2026-12-16', payment_mode: 'insurance',
  reason: 'Abnormal imaging and headaches', identity, selected_ids: [],
  service_plan: { kind: 'office', method: 'appointment', recommended_ids: [] },
  benefits: { active: true, service_date_matches: true, network_status: 'in_network',
    network_source: 'clinic_group_agreement', identity, oop_remaining_cents: 307424 },
  network_evidence: { decision: 'confirmed_participating' },
  codes: ['99203', '99204', '99205'].map((code) => ({ id: code, code, units: 1 })),
  price_range: { mode: 'alternatives', complete: false,
    lines: [['99203', 10117], ['99204', 15160], ['99205', 20023]].map(([code, allowed_cents]) => ({
      id: code, code, units: 1, allowed_cents, allowed_basis: 'bcbstx_rate_fallback',
      benefits: { active: true, network_status: 'in_network', oop_remaining_cents: 307424 },
    })) },
  collection_guidance: { amount_cents: 5000, status: 'estimated', basis: 'bcbstx_specialist_tier_floor',
    reason: 'Collect the lower of the two specialist copays as a refundable advance; reconcile the claim.',
    collection_rule: { mode: 'bcbstx_specialist_tier_floor' }, services: [] },
  encounter_summary: { collect_today_cents: 5000, complete: false, payments_verified_cents: 0 },
}
const model = deriveCommercialEstimateView({ result, appointments: [], selectedVisit: '',
  busy: null, error: '', readOnly: true, recovering: false })
assert.equal(model.supportedAmount, true)
assert.equal(model.amount, '$50.00')
assert.match(nextStep(model, result).title, /Collect \$50\.00 refundable office advance/)
const row = collectionAtVisitRow(result, model, {
  combinedPlan: null, feeProxy: null, aetnaPlanning: null, aetnaCopayPlanning: null,
  officeReferenceCopay: null, humanaReferenceCopay: null, partialOfficeCopay: null,
  pendingAetnaCopay: null, cardPlanningCopay: null, automaticCashFallback: false,
  cignaFeeProxy: false, proxyFormula: undefined,
})
assert.equal(row.value, '$50.00')
assert.match(row.detail, /refundable advance/)
console.log('Blue Access tier floor: $50 refundable advance shown in model, next step, and cost table')

const deductibleResult = {
  ...result,
  price_range: {
    ...result.price_range,
    complete: true,
    patient_min_cents: 10000,
    patient_max_cents: 20000,
  },
  collection_guidance: {
    amount_cents: 10000,
    status: 'estimated',
    basis: 'bcbstx_refundable_advance',
    reason: 'Collect the lowest priced anticipated office visit as a refundable advance; reconcile the claim.',
    collection_rule: { mode: 'bcbstx_office_alternative_advance' },
    services: [],
  },
  encounter_summary: { collect_today_cents: 10000, complete: true, payments_verified_cents: 0 },
}
const deductibleModel = deriveCommercialEstimateView({ result: deductibleResult, appointments: [],
  selectedVisit: '', busy: null, error: '', readOnly: true, recovering: false })
assert.equal(deductibleModel.supportedAmount, true)
assert.equal(deductibleModel.amount, '$100.00')
assert.match(nextStep(deductibleModel, deductibleResult).title, /Collect \$100\.00 refundable office advance/)
const deductibleRow = collectionAtVisitRow(deductibleResult, deductibleModel, {
  combinedPlan: null, feeProxy: null, aetnaPlanning: null, aetnaCopayPlanning: null,
  officeReferenceCopay: null, humanaReferenceCopay: null, partialOfficeCopay: null,
  pendingAetnaCopay: null, cardPlanningCopay: null, automaticCashFallback: false,
  cignaFeeProxy: false, proxyFormula: undefined,
})
assert.equal(deductibleRow.value, '$100.00')
assert.equal(deductibleRow.detail, deductibleResult.collection_guidance.reason)
console.log('BCBSTX deductible office alternatives: numeric refundable advance in model, next step, and cost table')
