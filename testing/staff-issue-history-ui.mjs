// Synthetic browser check. All API calls are intercepted; no patient or reviewer account is used.
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const requireFrontend = createRequire(new URL('../frontend/package.json', import.meta.url))
const { PDFDocument } = requireFrontend('pdf-lib')

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright')
const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_PATH })
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
const issueId = 'de9c5441-af72-489f-9814-aef74d06f8e3'
const visitIssueId = 'f19c37f4-5357-4bfe-85b4-625bb3cc0de1'
const profileIssueId = 'f19c37f4-5357-4bfe-85b4-625bb3cc0de2'
const visitPageFileId = '6d2df478-7298-456d-997e-c38f12c5a59e'
const profilePageFileId = '6d2df478-7298-456d-997e-c38f12c5a59f'
let status = 'resolved'
let deleted = false
let update = ''
let deleteCalls = 0
let visitSubmitted = false
let profileSubmitted = false
let visitPagePdf
let profilePagePdf
const patient = {
  id: 'patient-one', clinic_patient_id: 'patient-one', given_name: 'Example', family_name: 'Person',
  birth_date: '2000-01-01', ecw_account_number: 'EXAMPLE-001', ecw_linked: true,
  identity_status: 'confirmed', account_status: 'clinic', card_status: 'missing',
  latest_intake_id: null, intakes: [], intake_ids: [], intake_count: 0,
}
function issue() {
  return { id: issueId, subject: 'Synthetic visit issue', description: 'Original issue description',
    created_at: '2026-12-01T10:00:00Z', submitted_at: '2026-12-01T10:01:00Z',
    reporter_name: 'Example Staff', reporter_login: 'staff@example.test', status,
    resolved_at: status === 'resolved' ? '2026-12-02T10:00:00Z' : null,
    patient_name: 'Example Person', account_number: 'EXAMPLE-001', visit_at: '2026-11-30T15:00:00Z' }
}

await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
  const url = new URL(route.request().url())
  const path = url.pathname
  const method = route.request().method()
  let body
  if (path === '/api/staff/session') {
    body = { staff: { id: 'staff-one', practice_id: 'clinic-one', practice_name: 'Example Clinic',
      display_name: 'Example Staff', role: 'staff' } }
  } else if (path === '/api/staff/patients/dashboard') {
    body = { patients: [patient], counts: { all: 1, accounts_with_cards: 0,
      accounts_without_cards: 1, card_only: 0, other: 0 } }
  } else if (path === '/api/staff/patients/today-appointments') {
    body = { date: '2026-12-14', visits: [] }
  } else if (path === '/api/staff/intakes/search') {
    body = { intakes: [], has_more: false }
  } else if (path === '/api/staff/patients/patient-one/appointments') {
    body = { ecw_status: 'complete', ecw_account_number: 'EXAMPLE-001', appointments: [
      { id: 'ecw:visit-one', appointment_id: 'visit-one', date: '2026-11-30',
        start: '2026-11-30T15:00:00Z', status: 'finished', from_ecw: true, checks: [] },
    ] }
  } else if (path === '/api/staff/prebooking-issues/mine') {
    body = { total: deleted ? 0 : 1, page: 1, issues: deleted ? [] : [issue()] }
  } else if (path === `/api/staff/prebooking-issues/${issueId}` && method === 'GET') {
    body = { ...issue(), practice_id: 'clinic-one', file_count: 0, page: 1, files: [],
      updates: update ? [{ id: issueId, body: update, author_name: 'Example Staff',
        created_at: '2026-12-03T10:00:00Z' }] : [] }
  } else if (path === `/api/staff/prebooking-issues/${issueId}/status` && method === 'PATCH') {
    status = route.request().postDataJSON().status
    body = { id: issueId, status, resolved_at: null }
  } else if (path === `/api/staff/prebooking-issues/${issueId}/updates` && method === 'POST') {
    update = route.request().postDataJSON().body
    body = { id: issueId, body: update, author_name: 'Example Staff', created_at: '2026-12-03T10:00:00Z' }
  } else if (path === `/api/staff/prebooking-issues/${issueId}` && method === 'DELETE') {
    deleteCalls += 1
    deleted = true
    await route.fulfill({ status: 204, body: '' })
    return
  } else if (path === '/api/staff/prebooking-issues' && method === 'POST') {
    const value = route.request().postDataJSON()
    assert.equal(value.patient_id, 'patient-one')
    if (value.appointment_id) assert.equal(value.appointment_id, 'visit-one')
    body = { id: value.appointment_id ? visitIssueId : profileIssueId, status: 'draft' }
  } else if ([visitIssueId, profileIssueId].some((id) => path === `/api/staff/prebooking-issues/${id}/files`)) {
    assert.equal(route.request().postDataJSON().filename, 'patient-profile.pdf')
    body = { id: path.includes(visitIssueId) ? visitPageFileId : profilePageFileId,
      part_size: 8 * 1024 * 1024, part_count: 1 }
  } else if ([visitPageFileId, profilePageFileId].some((id) => path.endsWith(`/files/${id}/parts/1`))) {
    body = { url: new URL(`/fake-visit-upload?kind=${path.includes(visitPageFileId) ? 'visit' : 'profile'}`, url).href }
  } else if ([visitPageFileId, profilePageFileId].some((id) => path.endsWith(`/files/${id}/complete`))) {
    body = { id: path.includes(visitPageFileId) ? visitPageFileId : profilePageFileId, status: 'ready' }
  } else if (path === `/api/staff/prebooking-issues/${visitIssueId}/submit` && method === 'POST') {
    visitSubmitted = true
    body = { id: visitIssueId, status: 'submitted' }
  } else if (path === `/api/staff/prebooking-issues/${profileIssueId}/submit` && method === 'POST') {
    profileSubmitted = true
    body = { id: profileIssueId, status: 'submitted' }
  } else {
    throw new Error(`Unexpected API request: ${method} ${path}`)
  }
  await route.fulfill({ json: body })
})

await page.route('**/fake-visit-upload?*', async (route) => {
  if (new URL(route.request().url()).searchParams.get('kind') === 'visit') {
    visitPagePdf = route.request().postDataBuffer()
  } else {
    profilePagePdf = route.request().postDataBuffer()
  }
  await route.fulfill({ status: 200, headers: { ETag: '"0123456789abcdef0123456789abcdef"' }, body: '' })
})

try {
  await page.goto(process.env.UI_URL || 'http://127.0.0.1:5199/?staff')
  await page.getByRole('button', { name: 'My reported issues' }).click()
  await page.getByRole('button', { name: /Synthetic visit issue/ }).click()
  await page.getByText('EXAMPLE-001').waitFor()
  assert.equal(await page.getByRole('button', { name: 'Add information' }).count(), 0)
  await page.getByRole('button', { name: 'Change to pending' }).click()
  await page.getByRole('button', { name: 'Mark resolved' }).waitFor()
  await page.getByLabel('Add information').fill('A new detail for the reviewer.')
  await page.getByRole('button', { name: 'Add information' }).click()
  await page.locator('.staff-issue-update').getByText('A new detail for the reviewer.').waitFor()
  assert.equal(await page.locator('.staff-issue-update').count(), 1)
  await page.screenshot({ path: '/home/mustansir/clinicforce/contextforcodex/staff-issue-history-desktop-2026-12-14.png' })
  await page.setViewportSize({ width: 390, height: 844 })
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
  await page.screenshot({ path: '/home/mustansir/clinicforce/contextforcodex/staff-issue-history-mobile-2026-12-14.png' })
  await page.getByRole('button', { name: 'Delete issue', exact: true }).click()
  assert.equal(deleteCalls, 0)
  await page.getByRole('button', { name: 'Cancel' }).click()
  assert.equal(deleteCalls, 0)
  await page.getByRole('button', { name: 'Delete issue', exact: true }).click()
  await page.getByRole('button', { name: 'Delete issue and files' }).click()
  await page.getByText('You have not submitted any issues yet.').waitFor()
  assert.equal(deleteCalls, 1)
  await page.getByRole('button', { name: 'Back to clinical patients' }).click()
  await page.getByLabel('Find a clinical patient').fill('Example Person')
  await page.locator('.clinical-patient-open').filter({ hasText: 'Example Person' }).click()
  await page.evaluate(() => {
    const embedded = document.createElement('iframe')
    embedded.title = 'Synthetic insurance-card preview'
    embedded.srcdoc = '<p>Synthetic embedded document</p>'
    document.querySelector('.staff-narrow')?.appendChild(embedded)
    const tail = document.createElement('div')
    tail.style.height = '1600px'
    tail.textContent = 'End of synthetic patient profile'
    document.querySelector('.staff-narrow')?.appendChild(tail)
  })
  await page.getByRole('button', { name: 'Report issue', exact: true }).click()
  const profileDialog = page.getByRole('dialog', { name: 'Report a patient profile issue' })
  await profileDialog.getByText('patient-profile.pdf').waitFor()
  await profileDialog.getByLabel('Subject').fill('Synthetic profile issue')
  await profileDialog.getByLabel('Description').fill('A synthetic profile report.')
  await profileDialog.getByRole('button', { name: 'Submit issue' }).click()
  await profileDialog.getByText('Issue submitted').waitFor()
  await profileDialog.getByRole('button', { name: 'Done' }).click()
  await page.getByRole('button', { name: 'Report visit issue' }).click()
  const dialog = page.getByRole('dialog', { name: 'Report a visit issue' })
  await dialog.getByText('patient-profile.pdf').waitFor()
  await dialog.getByText('EXAMPLE-001').waitFor()
  await dialog.getByLabel('Subject').fill('Synthetic completed visit issue')
  await dialog.getByLabel('Description').fill('A synthetic visit report.')
  await dialog.getByRole('button', { name: 'Submit issue' }).click()
  await dialog.getByText('Issue submitted').waitFor()
  assert.equal(visitSubmitted, true)
  assert.equal(profileSubmitted, true)
  assert.ok(profilePagePdf)
  assert.ok(visitPagePdf)
  assert.ok((await PDFDocument.load(profilePagePdf)).getPageCount() >= 3)
  assert.ok((await PDFDocument.load(visitPagePdf)).getPageCount() >= 3)
  console.log('Staff history, pending update, confirmation, removal, mobile layout and completed-visit report passed.')
} finally {
  await browser.close()
}
