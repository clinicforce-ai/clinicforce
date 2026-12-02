import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const { rolldown } = require('rolldown')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')

async function load(path) {
  const bundle = await rolldown({ input: new URL(path, import.meta.url).pathname,
    plugins: [{ name: 'ignore-css', load(id) {
      if (id.endsWith('.css')) return { code: 'export default {}', moduleType: 'js' }
    } }],
  })
  const compiled = await bundle.generate({ format: 'esm' })
  return import(`data:text/javascript;base64,${Buffer.from(compiled.output[0].code).toString('base64')}`)
}

const { collectionAtVisitRow } = await load('../frontend/src/features/commercial-estimate/collectionAtVisitRow.ts')
const { default: ArrivalAmountSummary } = await load('../frontend/src/features/commercial-estimate/ArrivalAmountSummary.tsx')
const { default: CommercialCostBreakdown } = await load('../frontend/src/features/commercial-estimate/CommercialCostBreakdown.tsx')
const { nextStep } = await load('../frontend/src/features/commercial-estimate/arrivalNextStep.ts')
const share = { basis: 'bcbstx_bluecard_mri_proxy', status: 'provisional',
  patient_share_cents: 5816, message: 'MRI percentage assumed. Do not collect until member-specific verification.' }
const result = { payer: 'Blue Cross Blue Shield Tx',
  benefits: { active: true, network_status: 'in_network' },
  price_range: { mode: 'services', lines: [
    { id: 'office', code: '99203', rate_resolution: { status: 'RATE_UNAVAILABLE' } },
    { id: 'mri', code: '72195', rate_resolution: { status: 'RATE_UNAVAILABLE' } },
  ] }, selected_ids: ['office', 'mri'], fee_proxy_estimate: share,
  collection_guidance: { amount_cents: null, status: 'action_required', basis: 'missing_collection_inputs' },
  encounter_summary: { payments_verified_cents: 0 } }
const model = { cash: false, previousEstimate: false, calculating: false,
  supportedAmount: false, amountText: 'Insured amount unavailable',
  networkLabel: 'In network', amountLabel: 'Amount to collect at visit' }
const row = collectionAtVisitRow(result, model, { feeProxy: share })
assert.match(row.value, /\$58\.16 conditional planning share · do not collect yet/)
assert.match(row.detail, /MRI percentage assumed/)
assert.equal(nextStep(model, result).title, 'Conditional planning share')
const arrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
  result, model, partialCopay: null, visibleAmount: false,
}))
assert.match(arrival, /\$58\.16/)
assert.match(arrival, /collection pending/)
assert.match(arrival, /Do not collect/)
assert.doesNotMatch(arrival, /Visit amount unavailable/)
const table = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, { result, model }))
assert.match(table, /Not returned for this visit/)
assert.match(table, /MRI assumed/)
assert.match(table, /do not collect yet/)
assert.doesNotMatch(table, /\$0\.00 diagnostic copay/)
const approved = { ...result, collection_guidance: { amount_cents: 5816,
  status: 'estimated', basis: 'bcbstx_refundable_advance',
  collection_rule: { mode: 'bluecard_mri_refundable_deposit' },
  reason: 'Collect a refundable clinic deposit and refund any excess after the claim.' },
  encounter_summary: { collect_today_cents: 5816, payments_verified_cents: 0 } }
const approvedRow = collectionAtVisitRow(approved, { ...model, supportedAmount: true }, { feeProxy: share })
assert.equal(approvedRow.value, '$58.16')
assert.equal(approvedRow.label, 'Refundable deposit to collect at visit')
assert.equal(nextStep(model, approved).title, 'Collect refundable deposit')
const approvedArrival = renderToStaticMarkup(React.createElement(ArrivalAmountSummary, {
  result: approved, model: { ...model, supportedAmount: true }, partialCopay: null, visibleAmount: true,
}))
assert.match(approvedArrival, /Refundable deposit to collect at visit/)
assert.match(approvedArrival, /\$58\.16/)
assert.doesNotMatch(approvedArrival, /collection pending/)
const approvedTable = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, {
  result: approved, model: { ...model, supportedAmount: true },
}))
assert.match(approvedTable, /Refundable deposit to collect at visit/)
assert.match(approvedTable, /\$58\.16/)
console.log('BlueCard MRI planning and approved $58.16 refundable deposit: pass')
