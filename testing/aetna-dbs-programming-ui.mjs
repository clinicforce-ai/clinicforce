import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const { rolldown } = require('rolldown')
const entry = new URL('../frontend/src/features/commercial-estimate/arrivalNextStep.ts', import.meta.url).pathname
const bundle = await rolldown({ input: entry })
const compiled = await bundle.generate({ format: 'esm' })
const { nextStep } = await import(`data:text/javascript;base64,${Buffer.from(compiled.output[0].code).toString('base64')}`)

const result = {
  payer: 'Aetna', benefits: { active: true, service_date_matches: false, network_status: 'in_network' },
  identity: { status: 'matched', binding: 'synthetic', match_version: 2 },
  price_range: { mode: 'services', lines: [{ code: '95971' }],
    service_issues: ['CPT 95971 is for simple spinal cord or peripheral nerve programming, not DBS; confirm 95983 and documented programming time.'] },
  collection_guidance: { amount_cents: null, basis: 'missing_collection_inputs' },
}
const action = nextStep({ supportedAmount: false }, result)
assert.equal(action.title, 'Confirm DBS programming code')
assert.match(action.hint, /95983/)
assert.equal(nextStep({ supportedAmount: false }, { ...result,
  price_range: { ...result.price_range, service_issues: [] } }).title, 'Choose check-in policy')
const noAdvance = { ...result,
  price_range: { mode: 'services', lines: [{ code: '95983' }], service_issues: [] },
  collection_guidance: { amount_cents: 0, basis: 'claim_after_service',
    reason: 'Collect $0 at arrival; the claim sets any later liability.',
    collection_rule: { mode: 'clinic_zero_arrival_default' } } }
assert.equal(nextStep({ supportedAmount: true }, noAdvance).title, 'Collect $0 at check-in')
console.log('DBS coding issue takes priority over the payer date reference')
