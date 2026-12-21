// Browser to real local FastAPI and disposable recovery database; Stedi is synthetic.
import assert from 'node:assert/strict'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright')
const fixture = process.env.PREBOOKING_TEST_API || 'http://127.0.0.1:5194'
const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH })
const page = await browser.newPage()
const before = await (await fetch(fixture + '/__fixture/verification')).json()
const checks = []
await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
  const request = route.request()
  const { pathname } = new URL(request.url())
  if (pathname === '/api/staff/prebooking-estimate/check' || pathname === '/api/staff/prebooking-estimate/plan' || pathname.includes('/prebooking-estimate/recovery/')) {
    if (pathname.endsWith('/check')) checks.push(request.postDataJSON())
    const response = await route.fetch({ url: fixture + pathname })
    await route.fulfill({ response })
    return
  }
  const fixtures = {
    '/api/staff/session': { staff: { id: 'staff', practice_id: 'fixture', practice_name: 'Example Clinic', display_name: 'Staff', role: 'admin' } },
    '/api/staff/patients/dashboard': { patients: [], counts: { all: 0, accounts_with_cards: 0, accounts_without_cards: 0, card_only: 0, other: 0 } },
    '/api/staff/patients/today-appointments': { date: '2026-12-17', visits: [] },
    '/api/staff/prebooking-eligibility/options': { payers: [{ id: '60054', name: 'Aetna' }] },
    '/api/staff/prebooking-estimate/contexts': { contexts: [{ id: 'example-office', label: 'Example Clinic · POS 11' }] },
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
  await page.getByLabel('Reason for visit').fill('Treatment')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('Patient responsibility is unknown.', { exact: false }).first().waitFor()
  assert.deepEqual(checks[0].selected_services, [])
  await page.getByLabel('Which specific treatment is planned?').fill('Office consultation')
  await page.getByRole('button', { name: 'Use answer and recheck' }).click()
  await page.getByText('$5.00', { exact: true }).first().waitFor()
  assert.equal(checks.length, 2)
  assert.ok(checks[1].planning_resume_job_id)
  assert.deepEqual(checks[1].selected_services, [{ code: '99204', units: 1 }])
  const trace = await (await fetch(fixture + '/__fixture/verification')).json()
  assert.deepEqual(trace.payer_calls.slice(before.payer_calls.length), ['30', '98'])
  console.log('PASS planning question, independent coverage, exact durable journal continuation, $5.00 calculated, only one general inquiry')
} finally {
  await browser.close()
}
