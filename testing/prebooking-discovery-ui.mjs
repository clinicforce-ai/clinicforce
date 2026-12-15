// Synthetic browser check: demographic discovery and estimate stay inside mocked API routes.
import assert from 'node:assert/strict'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright')
const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_PATH })
const page = await browser.newPage()
let discovery = 'matched'
let checks = 0

await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
  const url = new URL(route.request().url())
  let body
  if (url.pathname === '/api/staff/session') {
    body = { staff: { id: 'staff', practice_id: 'primary', practice_name: 'Example Clinic', display_name: 'Clinician', role: 'admin' } }
  } else if (url.pathname === '/api/staff/patients/dashboard') {
    body = { patients: [], counts: { all: 0, accounts_with_cards: 0, accounts_without_cards: 0, card_only: 0, other: 0 } }
  } else if (url.pathname === '/api/staff/patients/today-appointments') {
    body = { date: '2026-12-10', visits: [] }
  } else if (url.pathname === '/api/staff/prebooking-estimate/contexts') {
    body = { contexts: [{ id: 'context-1', label: 'Example Clinic · office · provider 1234567893 · POS 11' }] }
  } else if (url.pathname === '/api/staff/prebooking-estimate/plan') {
    body = { groups: [{ label: 'Office visit included in estimate', description: 'Starting visit.', selection_mode: 'single',
      codes: ['99202', '99203', '99204', '99205'].map((code) => ({ code, label: 'Office visit', reason: 'Starting level.',
        role: 'consultation', service_type: '98', selected_by_default: code === '99204' })) }], notes: [], message: 'Starting estimate.' }
  } else if (url.pathname === '/api/staff/prebooking-estimate/discover') {
    const request = route.request().postDataJSON()
    assert.equal(request.given_name, 'Pat')
    assert.equal(request.family_name, 'Example')
    assert.equal(request.birth_date, '1980-01-01')
    assert.equal(request.member_id, 'SYNTHETIC-1')
    body = discovery === 'multiple' ? { status: 'multiple', message: 'Stedi found more than one active policy.' }
      : { status: 'matched', message: 'One active policy matched.', payer_id: 'EXAMPLE',
        payer_name: 'Example Health', member_id: 'SYNTHETIC-1', relationship: discovery === 'dependent' ? 'dependent' : 'self',
        subscriber_given_name: discovery === 'dependent' ? 'Parent' : null,
        subscriber_family_name: discovery === 'dependent' ? 'Example' : null,
        subscriber_birth_date: null }
  } else if (url.pathname === '/api/staff/prebooking-estimate/check') {
    checks++
    const request = route.request().postDataJSON()
    assert.equal(request.payer_id, discovery === 'multiple' ? '' : 'EXAMPLE')
    assert.equal(request.member_id, 'SYNTHETIC-1')
    assert.equal(request.given_name, 'Pat')
    assert.equal(request.selected_services[0].code, '99204')
    if (discovery === 'dependent') {
      assert.equal(request.relationship, 'dependent')
      assert.equal(request.subscriber_given_name, 'Parent')
      assert.equal(request.subscriber_family_name, 'Example')
      assert.equal(request.subscriber_birth_date, null)
    }
    body = { coverage: { status: 'needs_review', message: 'The insurer check is incomplete.', coverage_start: null, coverage_end: null },
      payer: discovery === 'multiple' ? 'No insurer entered' : 'Example Health', checked_at: '2026-12-10T12:00:00Z', checked_on: '2026-12-10', check_ids: [],
      patient_given_name: 'Pat', patient_family_name: 'Example', patient_birth_date: '1980-01-01', patient_address: null,
      network_status: 'unknown', network_evidence: null, plan_name: null, plan_type: null, benefits: null, lines: [],
      allowed_total_cents: null, plan_total_cents: null, patient_min_cents: null, patient_max_cents: null,
      collection: { amount_cents: 25000, basis: 'refundable_clinic_deposit', reason: 'Synthetic refundable clinic deposit.', components: null },
      cash_reference: { amount_cents: 25000, source: 'Synthetic clinic schedule', basis: 'clinic_cash_schedule', scope: 'full_visit' },
      estimate_status: 'needs_review', issues: ['Insured share unverified.'], next_steps: [] }
  } else if (url.pathname === '/api/staff/intakes/search') {
    body = { intakes: [], has_more: false }
  } else {
    throw new Error(`Unexpected API ${url.pathname}`)
  }
  await route.fulfill({ json: body })
})

try {
  await page.goto(process.env.UI_URL || 'http://127.0.0.1:5182/?staff')
  await page.getByRole('button', { name: 'Check before booking' }).click()
  await page.getByLabel("Patient's first name").fill('Pat')
  await page.getByLabel("Patient's last name").fill('Example')
  await page.getByLabel("Patient's birth date").fill('1980-01-01')
  await page.getByLabel('Member ID').fill('SYNTHETIC-1')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('Refundable clinic deposit', { exact: true }).waitFor()
  assert.equal(await page.getByLabel('Member ID').inputValue(), 'SYNTHETIC-1')
  assert.match(await page.getByLabel('Insurance company').inputValue(), /Example Health/)
  assert.equal(checks, 1)
  discovery = 'multiple'
  await page.reload()
  await page.getByRole('button', { name: 'Check before booking' }).click()
  await page.getByLabel("Patient's first name").fill('Pat')
  await page.getByLabel("Patient's last name").fill('Example')
  await page.getByLabel("Patient's birth date").fill('1980-01-01')
  await page.getByLabel('Member ID').fill('SYNTHETIC-1')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByRole('alert').getByText(/more than one active policy/).waitFor()
  await page.getByText('Refundable clinic deposit', { exact: true }).waitFor()
  assert.equal(checks, 2)
  assert.match(await page.locator('.prebooking-status-row').innerText(), /No insurer checked/)
  discovery = 'dependent'
  await page.reload()
  await page.getByRole('button', { name: 'Check before booking' }).click()
  await page.getByLabel("Patient's first name").fill('Pat')
  await page.getByLabel("Patient's last name").fill('Example')
  await page.getByLabel("Patient's birth date").fill('1980-01-01')
  await page.getByLabel('Member ID').fill('SYNTHETIC-1')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('Refundable clinic deposit', { exact: true }).waitFor()
  assert.equal(checks, 3)
  assert.equal(await page.getByLabel('Member ID').inputValue(), 'SYNTHETIC-1')
  console.log('PASS: name and DOB discover insurer/member; dependent without policyholder DOB continues; ambiguous discovery stays on clinic deposit')
} finally {
  await browser.close()
}
