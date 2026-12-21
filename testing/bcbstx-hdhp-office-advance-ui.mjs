import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const { rolldown } = require('rolldown')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
async function load(path) {
  const bundle = await rolldown({ input: new URL(path, import.meta.url).pathname,
    plugins: [{ name: 'ignore-css', load(id) { if (id.endsWith('.css')) return { code: 'export default {}', moduleType: 'js' } } }] })
  const output = await bundle.generate({ format: 'esm' })
  return import(`data:text/javascript;base64,${Buffer.from(output.output[0].code).toString('base64')}`)
}
const { deriveCommercialEstimateView } = await load('../frontend/src/features/commercial-estimate/deriveCommercialEstimateView.ts')
const { default: CommercialCostBreakdown } = await load('../frontend/src/features/commercial-estimate/CommercialCostBreakdown.tsx')
const { default: ArrivalAmountSummary } = await load('../frontend/src/features/commercial-estimate/ArrivalAmountSummary.tsx')
const identity = { status: 'matched', binding: 'fictional-hdhp-member', match_version: 2 }
const terms = { active: true, network_status: 'in_network', network_source: 'clinic_library_contract',
  copay_cents: 0, coinsurance_percent: '20.0', deductible_balance_scope: 'family_fallback',
  deductible_default_source: 'bcbstx_heritage_family_deductible', deductible_applies: true,
  deductible_applicability: 'APPLIES', deductible_remaining_cents: 120000, oop_remaining_cents: 240000,
  family_deductible_remaining_cents: 120000, family_oop_remaining_cents: 800000 }
const calculation = { allowed_cents: 8015, patient_cents: 8015, plan_cents: 0,
  deductible_cents: 8015, charged_deductible_cents: 8015, copay_cents: 0, coinsurance_cents: 0,
  coinsurance_percent: '20.0', coinsurance_base_cents: 0, charged_coinsurance_cents: 0,
  charged_copay_cents: 0, oop_adjustment_cents: 0, allowed_cap_adjustment_cents: 0 }
const result = { payer: 'Blue Cross Blue Shield Tx', payment_mode: 'insurance', service_date: '2026-12-23',
  reason: 'Synthetic follow-up', identity, selected_ids: ['office'],
  service_selection_status: 'preview', service_plan: { recommended_ids: ['office'] },
  benefits: { ...terms, deductible_remaining_cents: null, deductible_balance_scope: null, identity },
  network_evidence: { decision: 'confirmed_participating' },
  codes: [{ id: 'office', code: '99213', units: 1 }],
  price_range: { mode: 'services', complete: true, patient_min_cents: 8015, patient_max_cents: 8015,
    lines: [{ id: 'office', code: '99213', units: 1, allowed_cents: 8015,
      allowed_basis: 'bcbstx_rate_fallback', benefits: terms, calculation, rate_resolution: { status: 'RESOLVED' } }] },
  collection_guidance: { amount_cents: 8015, status: 'estimated', basis: 'anticipated_services',
    reason: 'The payer family deductible applies first. This is a refundable advance.', services: [], patient_actions: [], assumptions: [] },
  encounter_summary: { collect_today_cents: 8015, complete: true, payments_verified_cents: 0,
    estimated_total_patient_min_cents: 8015, estimated_total_patient_max_cents: 8015,
    components: { deductible_cents: 8015, copay_cents: 0, coinsurance_cents: 0 },
    coinsurance_base_cents: 0, coinsurance_percent: '20.0' } }
const model = deriveCommercialEstimateView({ result, appointments: [], selectedVisit: '',
  busy: null, error: '', readOnly: true, recovering: false })
assert.equal(model.supportedAmount, true)
assert.equal(model.amount, '$80.15')
const table = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, { model, result }))
const arrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, { model, result, partialCopay: null, visibleAmount: true }))
assert.match(table, /Amount to collect at visit.*\$80\.15/s)
assert.match(arrival, /Recorded recommendation at this visit.*\$80\.15/s)
assert.match(table, /applied before coinsurance under the payer’s family deductible rule/)
assert.doesNotMatch(table, /dollar amount pending/)
console.log('Heritage HDHP: the deductible-first amount appears in both arrival and cost table')
