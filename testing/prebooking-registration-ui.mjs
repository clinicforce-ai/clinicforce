// All API replies use synthetic data; no payer inquiry leaves the browser.
import assert from 'node:assert/strict'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || '../frontend/node_modules/playwright/index.mjs')
const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_PATH })
const page = await browser.newPage()
let checks = 0
let discoveries = 0
const result = {
  coverage: { status: 'active_today', message: 'Synthetic active coverage.', coverage_start: null, coverage_end: null },
  payer: 'Example Health', checked_at: '2026-12-15T12:00:00Z', checked_on: '2026-12-15', check_ids: ['ec_synthetic'],
  patient_given_name: 'Pat', patient_family_name: 'Example', patient_birth_date: '1980-01-01',
  patient_address: { line1: '100 Example Ave', line2: null, city: 'Albany', state: 'NY', postal_code: '12207', country: null },
  patient_registration: { member_id: 'SYNTHETIC123', gender: 'FEMALE', relationship: 'Self', email: 'pat@example.invalid' },
  network_status: 'in_network', network_evidence: { reason: 'Synthetic contract.' }, original_medicare: false,
  plan_name: 'Example PPO', plan_type: 'PPO', benefits: null, lines: [],
  allowed_total_cents: null, plan_total_cents: null, patient_min_cents: null, patient_max_cents: null,
  collection: { amount_cents: null, basis: 'needs_review', reason: 'Synthetic benefits incomplete.', components: null },
  estimate_status: 'needs_review', issues: [], next_steps: [],
}

await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
  const path = new URL(route.request().url()).pathname
  let body
  if (path === '/api/staff/session') body = { staff: { id: 'staff', practice_id: 'primary', practice_name: 'Example Clinic', display_name: 'Clinician', role: 'admin' } }
  else if (path === '/api/staff/patients/dashboard') body = { patients: [], counts: { all: 0, accounts_with_cards: 0, accounts_without_cards: 0, card_only: 0, other: 0 } }
  else if (path === '/api/staff/patients/today-appointments') body = { date: '2026-12-15', visits: [] }
  else if (path === '/api/staff/prebooking-estimate/contexts') body = { contexts: [{ id: 'context-1', label: 'Example Clinic · POS 11' }] }
  else if (path === '/api/staff/prebooking-eligibility/options') body = { payers: [{ id: 'EXAMPLE', name: 'Example Health' }] }
  else if (path === '/api/staff/prebooking-estimate/discover') { discoveries++; throw new Error('Discovery must not run') }
  else if (path === '/api/staff/prebooking-estimate/plan') {
    assert.equal(route.request().postDataJSON().reason, '')
    body = { groups: [{ label: 'Office visit included in estimate', description: 'Starting scenario', selection_mode: 'single', codes: [{ code: '99204', label: 'Office visit', reason: 'Starting scenario', role: 'consultation', service_type: '98', selected_by_default: true }] }], notes: [], message: 'Starting estimate.' }
  } else if (path === '/api/staff/prebooking-estimate/check') {
    checks++
    const inquiry = route.request().postDataJSON()
    assert.equal(inquiry.payer_id, 'EXAMPLE')
    assert.equal(inquiry.given_name, '')
    assert.equal(inquiry.family_name, '')
    assert.equal(inquiry.birth_date, '1980-01-01')
    assert.equal(inquiry.reason, '')
    body = checks === 1 ? result : { ...result, coverage: { ...result.coverage, status: 'needs_review' }, patient_given_name: '', patient_family_name: '', patient_address: null, patient_registration: null, network_status: 'unknown' }
  } else if (path === '/api/staff/intakes/search') body = { intakes: [], has_more: false }
  else throw new Error(`Unexpected API ${path}`)
  await route.fulfill({ json: body })
})

try {
  await page.goto(process.env.UI_URL || 'http://127.0.0.1:5182/?staff')
  await page.getByRole('button', { name: 'Check before booking' }).click()
  assert.equal(await page.getByLabel("Patient's first name").count(), 0)
  assert.equal(await page.getByLabel("Patient's last name").count(), 0)
  await page.getByLabel("Patient's birth date").fill('1980-01-01')
  await page.getByLabel('Member ID').fill('SYNTHETIC123')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  assert.equal(checks, 0)
  await page.getByLabel('Insurance company').fill('Example')
  await page.getByRole('option', { name: 'Example Health (EXAMPLE)' }).click()
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  const registration = page.getByRole('region', { name: 'Patient registration details' })
  await registration.getByText('Example, Pat').waitFor()
  assert.match(await registration.innerText(), /100 Example Ave.*Albany, NY 12207/s)
  assert.match(await registration.innerText(), /SYNTHETIC123.*pat@example.invalid/s)
  assert.equal(await page.locator('.prebooking-result').evaluate((el) => el.firstElementChild?.className), 'prebooking-registration')
  await page.getByLabel('Member ID').fill('SYNTHETIC456')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await registration.getByText(/Registration details are unavailable/).waitFor()
  assert.equal(await registration.getByText('pat@example.invalid').count(), 0)
  assert.equal(checks, 2)
  assert.equal(discoveries, 0)
  console.log('PASS: member-only form and registration-first identity gating')
} finally {
  await browser.close()
}
