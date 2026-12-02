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
console.log('BlueCard MRI planning: $58.16 visible, collection pending')
