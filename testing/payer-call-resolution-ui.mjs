import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const { rolldown } = require('rolldown')
const bundle = await rolldown({
  input: new URL('../frontend/src/features/commercial-estimate/TemporaryRateReference.tsx', import.meta.url).pathname,
})
const compiled = await bundle.generate({ format: 'esm' })
const { default: TemporaryRateReference } = await import(
  `data:text/javascript;base64,${Buffer.from(compiled.output[0].code).toString('base64')}`)
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')

const result = {
  payer: 'Synthetic Payer',
  payer_call_resolution: {
    payer: 'Synthetic Payer', planned_cpts: ['99213'], place_of_service: '10',
    missing: ['visit-specific copay or coinsurance'],
    contact: { phone: '888-555-1234', source: 'patient_card', source_label: 'Patient-linked insurance card' },
    questions: ['What amount may the clinic collect at check-in?'],
  },
}
const html = renderToStaticMarkup(React.createElement(TemporaryRateReference, { result }))
assert.match(html, /call Synthetic Payer about this visit/)
assert.match(html, /tel:888-555-1234/)
assert.match(html, /What amount may the clinic collect at check-in/)
assert.doesNotMatch(renderToStaticMarkup(React.createElement(TemporaryRateReference,
  { result: { payer: 'Synthetic Payer' } })), /Payer call plan/)
