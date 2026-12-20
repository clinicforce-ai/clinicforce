// All API replies use synthetic data; no payer inquiry leaves the browser.
import assert from 'node:assert/strict'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || '../frontend/node_modules/playwright/index.mjs')
const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_PATH })
const page = await browser.newPage()
let checks = 0
let discoveries = 0
let cardEmails = 0
let ecwLookups = 0
const result = {
  coverage: { status: 'active_today', message: 'Synthetic active coverage.', coverage_start: null, coverage_end: null },
  payer: 'Example Health', checked_at: '2026-12-15T12:00:00Z', checked_on: '2026-12-15', check_ids: ['ec_synthetic'],
  patient_given_name: 'Pat', patient_family_name: 'Example', patient_birth_date: '1980-01-01',
  patient_address: { line1: '100 Example Ave', line2: null, city: 'Albany', state: 'NY', postal_code: '12207', country: null },
  patient_registration: { member_id: 'SYNTHETIC123', gender: 'FEMALE', relationship: 'Self', email: 'pat@example.invalid' },
  network_status: 'in_network', network_evidence: { reason: 'Synthetic contract.' }, original_medicare: false,
  plan_name: 'Example PPO', plan_type: 'PPO', benefits: null, lines: [],
  allowed_total_cents: null, plan_total_cents: null, patient_min_cents: null, patient_max_cents: null,
  collection: { amount_cents: 0, basis: 'needs_review', reason: 'Synthetic benefits incomplete.', components: null },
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
  else if (path === '/api/staff/prebooking-estimate/discover') {
    discoveries++
    assert.equal(route.request().postDataJSON().member_id, '')
    body = { status: 'matched', payer_id: 'NEW', payer_name: 'Other Health', member_id: 'SYNTHETIC789', relationship: 'self', message: 'One policy found.' }
  }
  else if (path === '/api/staff/intakes/ecw-lookup') {
    ecwLookups++
    body = { id: 'intake-1', status: 'needs_confirmation', source: 'ecw_lookup', patient: null,
      fields: { given_name: 'Pat', family_name: 'Example', birth_date: '1980-01-01', ecw_patient_id: 'ecw-1' },
      documents: [], ecw_match: { patient: { given_name: 'Pat', family_name: 'Example', birth_date: '1980-01-01' }, appointments: [] } }
  }
  else if (path === '/api/staff/intakes/intake-1/cards') body = { cards: [], message: '', retryable: false }
  else if (path === '/api/staff/intakes/intake-1/ecw-cards/status') body = { status: 'ready', cards: [{ id: 'card-1', title: 'Synthetic card', source: 'ecw_current', content_type: 'image/png', url: '/api/staff/intakes/intake-1/ecw-card?document_id=card-1' }], checked_at: '2026-12-15T12:00:00Z', message: '', retryable: false, next_retry_at: null }
  else if (path === '/api/staff/intakes/intake-1/ecw-card') {
    await route.fulfill({ body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScL/nwAAAABJRU5ErkJggg==', 'base64'), contentType: 'image/png' })
    return
  }
  else if (path === '/api/staff/prebooking/request-insurance-card') {
    cardEmails++
    const request = route.request().postDataJSON()
    if (cardEmails === 1) assert.equal(request.intake_id, 'intake-1')
    else assert.equal(request.recipient, 'caller@example.invalid')
    body = { status: 'accepted', recipient: cardEmails === 1 ? 'pat@example.invalid' : 'caller@example.invalid', link_id: 'link-1', detail: 'SES accepted.' }
  }
  else if (path === '/api/staff/upload-links/link-1') body = { status: 'pending', intake_id: null }
  else if (path === '/api/staff/prebooking-estimate/plan') {
    const reason = route.request().postDataJSON().reason
    body = reason ? { groups: [{ label: 'Office visit included in estimate', description: 'Starting scenario', selection_mode: 'single', codes: [{ code: '99204', label: 'Office visit', reason: 'Starting scenario', role: 'consultation', service_type: '98', selected_by_default: true, default_units: 1 }] }], notes: [], message: 'Starting estimate.', planning: { kind: 'other', source: 'reason', question: '', assumptions: [] } }
      : { groups: [], notes: [], message: 'Describe the planned visit.', planning: { kind: 'unknown', source: 'question', question: 'What service is planned for this visit?', assumptions: [] } }
  } else if (path === '/api/staff/prebooking-estimate/check') {
    checks++
    const inquiry = route.request().postDataJSON()
    assert.equal(inquiry.payer_id, checks === 3 ? 'NEW' : 'EXAMPLE')
    assert.equal(Object.hasOwn(inquiry, 'given_name'), false)
    assert.equal(Object.hasOwn(inquiry, 'family_name'), false)
    assert.equal(inquiry.birth_date, '1980-01-01')
    assert.equal(inquiry.reason, 'Office consultation')
    body = checks === 1 ? result : checks === 3 ? { ...result, patient_registration: { ...result.patient_registration, member_id: 'SYNTHETIC789' } }
      : { ...result, coverage: { ...result.coverage, status: 'needs_review' }, patient_given_name: '', patient_family_name: '', patient_address: null, patient_registration: null, network_status: 'unknown' }
  } else if (path === '/api/staff/intakes/search') body = { intakes: [], has_more: false }
  else throw new Error(`Unexpected API ${path}`)
  await route.fulfill({ json: body })
})

try {
  await page.goto(process.env.UI_URL || 'http://127.0.0.1:5182/?staff')
  await page.getByRole('button', { name: 'Check before booking' }).click()
  await page.getByLabel("Patient's birth date").fill('1980-01-01')
  await page.getByLabel('Member ID').fill('SYNTHETIC123')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByLabel('What service is planned for this visit?').waitFor()
  assert.equal(checks, 0)
  await page.getByLabel('Insurance company').fill('Example')
  await page.getByRole('option', { name: 'Example Health (EXAMPLE)' }).click()
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  assert.equal(checks, 0)
  await page.getByLabel('What service is planned for this visit?').fill('Office consultation')
  await page.getByRole('button', { name: 'Use answer and recheck' }).click()
  const registration = page.getByRole('region', { name: 'Patient registration details' })
  await registration.getByText('Example, Pat').waitFor()
  assert.match(await registration.innerText(), /100 Example Ave.*Albany, NY 12207/s)
  assert.match(await registration.innerText(), /SYNTHETIC123.*pat@example.invalid/s)
  const amount = page.getByText('Amount to collect at the visit').locator('..')
  assert.equal(await amount.evaluate((el) => Boolean(document.querySelector('form')?.compareDocumentPosition(
    el,
  ) & Node.DOCUMENT_POSITION_FOLLOWING)), true)
  assert.equal(await amount.evaluate((el) => Boolean(el.compareDocumentPosition(
    document.querySelector('[aria-label="Patient registration details"]'),
  ) & Node.DOCUMENT_POSITION_FOLLOWING)), true)
  await page.getByText('Synthetic card').waitFor()
  assert.equal(ecwLookups, 1)
  assert.equal(cardEmails, 0)
  await page.getByRole('button', { name: 'Request insurance card' }).click()
  await page.getByRole('button', { name: 'Email upload link' }).click()
  await page.getByText(/SES accepted the card request/).waitFor()
  assert.equal(cardEmails, 1)
  await page.getByLabel('Member ID').fill('SYNTHETIC456')
  assert.equal(await page.getByText(/SES accepted the card request/).count(), 0)
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await registration.getByText(/Registration details are unavailable/).waitFor()
  assert.equal(await registration.getByText('pat@example.invalid').count(), 0)
  assert.equal(checks, 2)
  assert.equal(discoveries, 0)
  await page.getByRole('button', { name: 'Request insurance card' }).click()
  await page.getByLabel('Email address confirmed with caller').fill('caller@example.invalid')
  await page.getByRole('button', { name: 'Email upload link' }).click()
  await page.getByText(/SES accepted the card request to caller@example.invalid/).waitFor()
  assert.equal(cardEmails, 2)
  assert.equal(await page.getByRole('button', { name: 'Recover coverage' }).count(), 0)
  console.log('PASS: patient registration stays separate from card availability')
} finally {
  await browser.close()
}
