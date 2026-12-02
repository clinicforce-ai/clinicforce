import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { join } from 'node:path'
import { text as readStreamText } from 'node:stream/consumers'
import { existsSync } from 'node:fs'

const root = fileURLToPath(new URL('..', import.meta.url))
const basic = process.argv.includes('--basic')
let result
if (process.argv.includes('--stdin')) {
  result = JSON.parse(await readStreamText(process.stdin))
} else {
  const pythonCommand = join(root, '.venv/bin/python')
  const python = spawnSync(existsSync(pythonCommand) ? pythonCommand : 'python3', ['-c',
    basic
      ? "import json; from test_fep_pshb_recovery import evidence, finish; payload, inputs, source = evidence(); inputs['lines'] = [{'code': '99214', 'units': 1, 'service_status': 'scheduled'}]; print(json.dumps(finish(payload, inputs, source, policy_mode='collect_supported_advance')))"
      : 'import json; from test_fep_pshb_recovery import standard_evidence, finish; print(json.dumps(finish(*standard_evidence())))',
  ], { cwd: root, encoding: 'utf8', env: {
    ...process.env, PYTHONPATH: [join(root, 'backend'), join(root, 'testing')].join(':'),
  } })
  assert.equal(python.status, 0, python.stderr)
  result = JSON.parse(python.stdout)
}
const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const { rolldown } = require('rolldown')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
async function bundle(input) {
  const built = await rolldown({ input: join(root, 'frontend/src/features/commercial-estimate', input),
    plugins: [{ name: 'ignore-styles',
      resolveId(source) { if (source.endsWith('.css')) return '\0empty-style' },
      load(id) { if (id === '\0empty-style') return '' },
    }],
  })
  const compiled = await built.generate({ format: 'esm' })
  return import(`data:text/javascript;base64,${Buffer.from(compiled.output[0].code).toString('base64')}`)
}
const { deriveCommercialEstimateView } = await bundle('deriveCommercialEstimateView.ts')
const { default: CommercialCostBreakdown } = await bundle('CommercialCostBreakdown.tsx')
const { default: PublishedPlanBenefit } = await bundle('PublishedPlanBenefit.tsx')
const model = deriveCommercialEstimateView({ result, appointments: [], selectedVisit: null,
  busy: null, error: null, readOnly: false, recovering: false })
const copay = basic ? '$50.00' : '$40.00'
assert.equal(model.amountText, copay)
const table = renderToStaticMarkup(React.createElement(CommercialCostBreakdown, { result, model }))
const published = renderToStaticMarkup(React.createElement(PublishedPlanBenefit, { result, show: true }))
for (const fragment of ['Estimated patient share', `${copay} office copay advance`,
  'Amount to collect at visit', basic ? 'FEP Blue Basic PSHB' : 'FEP Blue Standard FEHB',
  ...(basic ? ['99214'] : ['$264.24'])]) {
  assert.ok((table + published).includes(fragment), `Missing office result: ${fragment}`)
}
assert.match(published, basic ? /no annual medical deductible/ : /office copay has no deductible/)
assert.doesNotMatch(table, /Agreement mismatch/)
assert.doesNotMatch(table, /Check CPT prices|Review selected CPT/)
console.log(`FEP ${basic ? 'Basic' : 'Standard'} office UI: ${copay} copay and collection`)
