// Browser-to-FastAPI regression. The fixture never sends patient data to providers.
import assert from 'node:assert/strict'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright')
const fixture = process.env.PREBOOKING_TEST_API || 'http://127.0.0.1:5193'
const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH })
const page = await browser.newPage()
const before = await (await fetch(fixture + '/__fixture/verification')).json()
let checked
let phases = []
await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
  const request = route.request()
  const { pathname } = new URL(request.url())
  if (pathname === '/api/staff/prebooking-estimate/check') {
    checked = request.postDataJSON()
    const response = await route.fetch({ url: fixture + pathname })
    const body = await response.text()
    phases = body.split('\n').filter(Boolean).map((line) => JSON.parse(line))
    await route.fulfill({ response, body })
    return
  }
  const fixtures = {
    '/api/staff/session': { staff: { id: 'staff', practice_id: 'fixture', practice_name: 'Example Clinic', display_name: 'Staff', role: 'admin' } },
    '/api/staff/patients/dashboard': { patients: [], counts: { all: 0, accounts_with_cards: 0, accounts_without_cards: 0, card_only: 0, other: 0 } },
    '/api/staff/patients/today-appointments': { date: '2026-12-17', visits: [] },
    '/api/staff/prebooking-eligibility/options': { payers: [{ id: '60054', name: 'Aetna' }] },
    '/api/staff/prebooking-estimate/contexts': { contexts: [{ id: 'example-office', label: 'Example Clinic · POS 11' }] },
    '/api/staff/prebooking-estimate/plan': { groups: [{ label: 'Office visit', description: 'Planned consultation', selection_mode: 'single',
      codes: [{ code: '99204', label: 'Office consultation', role: 'consultation', selected_by_default: true, default_units: 1 }] }],
    notes: [], planning: { kind: 'office', source: 'office_baseline', assumptions: [] } },
  }
  await route.fulfill({ json: fixtures[pathname] ?? {} })
})
try {
  await page.goto(process.env.UI_URL || 'http://127.0.0.1:5182/?staff')
  await page.getByRole('button', { name: 'Check before booking' }).click()
  await page.getByLabel("Patient's birth date").fill('1980-01-01')
  await page.getByLabel('Insurance company').fill('Aetna')
  await page.getByRole('option', { name: 'Aetna (60054)' }).click()
  await page.getByLabel('Member ID').fill('SYNTHETIC-AETNA')
  await page.getByLabel('Reason for visit').fill('New patient consultation')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByRole('status').filter({ hasText: 'Amount to collect at the visit' })
    .getByText('$5.00', { exact: true }).waitFor()
  assert.equal(Object.hasOwn(checked, 'given_name'), false)
  assert.equal(phases[0].phase, 'starting_agent')
  assert.ok(phases.some((event) => event.phase === 'recovering_eligibility'))
  const result = phases.at(-1).result
  assert.equal(result.collection.amount_cents, 500)
  assert.equal(result.lines[0].rate_basis, 'bcbstx_rate_fallback')
  assert.equal(result.plan_total_cents, 12566)
  assert.equal(result.payer_call, null)
  const trace = await (await fetch(fixture + '/__fixture/verification')).json()
  const tools = trace.model_tools.slice(before.model_tools.length)
  assert.ok(tools.includes('start_estimate') && tools.includes('inspect_raw_271'))
  assert.deepEqual(trace.payer_calls.slice(before.payer_calls.length), ['30', '98'])
  console.log('PASS browser check, Bedrock tool calls, raw Stedi evidence, $5.00, and a disclosed BCBSTX reference')
} finally {
  await browser.close()
}
