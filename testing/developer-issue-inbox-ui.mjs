// Synthetic browser check; every API request is intercepted and no email is sent.
import assert from 'node:assert/strict'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright')
const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_PATH })
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
const issueId = 'de9c5441-af72-489f-9814-aef74d06f8e3'
const fileId = '24343092-1b52-4eba-96bc-d821492526bf'
let otherApiCalls = 0
let caseStatus = 'submitted'
let deleted = false
let deleteAttempts = 0

await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
  const url = new URL(route.request().url())
  let body
  if (url.pathname === '/api/staff/session') {
    body = { staff: { id: 'synthetic-developer', username: 'reviewer@example.test',
      practice_id: '__clinicforce_developer__', practice_name: 'ClinicForce',
      display_name: 'ClinicForce developer', role: 'developer' } }
  } else if (url.pathname === '/api/staff/prebooking-issues/clinics') {
    body = [{ practice_id: 'clinic-one', practice_name: 'Example Clinic', issue_count: deleted ? 0 : 1 },
      { practice_id: 'clinic-two', practice_name: 'Second Clinic', issue_count: 0 }]
  } else if (url.pathname === '/api/staff/prebooking-issues') {
    body = url.searchParams.get('practice_id') === 'clinic-one' && !deleted
      ? { total: 1, page: 1, issues: [{ id: issueId, subject: 'Estimate failed',
        description: 'Synthetic report details', created_at: '2026-01-01T00:00:00Z',
        submitted_at: '2026-01-01T00:01:00Z', reporter_name: 'Example Staff',
        reporter_login: 'staff@example.test', status: caseStatus, resolved_at: null }] }
      : { total: 0, page: 1, issues: [] }
  } else if (url.pathname === `/api/staff/prebooking-issues/${issueId}` && route.request().method() === 'DELETE') {
    deleteAttempts += 1
    if (deleteAttempts === 1) {
      await route.fulfill({ status: 503, json: { detail: 'File deletion was interrupted. Retry Delete issue.' } })
      return
    }
    deleted = true
    await route.fulfill({ status: 204, body: '' })
    return
  } else if (url.pathname === `/api/staff/prebooking-issues/${issueId}`) {
    body = { id: issueId, practice_id: 'clinic-one', subject: 'Estimate failed',
      description: 'Synthetic report details', created_at: '2026-01-01T00:00:00Z',
      submitted_at: '2026-01-01T00:01:00Z', reporter_name: 'Example Staff',
      reporter_login: 'staff@example.test', status: caseStatus, resolved_at: null, file_count: 1, page: 1,
      files: [{ id: fileId, filename: 'screen.pdf', size_bytes: 1234, content_type: 'application/pdf' }] }
  } else if (url.pathname === `/api/staff/prebooking-issues/${issueId}/status` && route.request().method() === 'PATCH') {
    caseStatus = route.request().postDataJSON().status
    body = { id: issueId, status: caseStatus, resolved_at: null }
  } else if (url.pathname === `/api/staff/prebooking-issues/${issueId}/files/${fileId}/preview`) {
    await route.fulfill({ status: 200, contentType: 'application/pdf', body: '%PDF-synthetic' })
    return
  } else {
    otherApiCalls += 1
    throw new Error(`Unexpected API request: ${url.pathname}`)
  }
  await route.fulfill({ json: body })
})

try {
  await page.goto(process.env.UI_URL || 'http://127.0.0.1:5199/?staff')
  await page.getByRole('heading', { name: 'Reported issues' }).waitFor()
  assert.equal(await page.getByRole('button', { name: 'Clinical patients' }).count(), 0)
  assert.equal(await page.getByRole('button', { name: 'Check before booking' }).count(), 0)
  await page.getByRole('combobox').selectOption('clinic-one')
  await page.getByRole('button', { name: /Estimate failed/ }).click()
  await page.getByRole('heading', { name: 'Issue details' }).waitFor()
  await page.getByText('Synthetic report details').waitFor()
  assert.equal(await page.getByRole('link', { name: 'Download' }).getAttribute('href'),
    `/api/staff/prebooking-issues/${issueId}/files/${fileId}/download`)
  await page.getByRole('button', { name: 'View file' }).click()
  assert.equal(await page.getByTitle('Preview of screen.pdf').getAttribute('src'),
    `/api/staff/prebooking-issues/${issueId}/files/${fileId}/preview`)
  await page.getByRole('button', { name: 'Mark resolved' }).click()
  await page.getByRole('button', { name: 'Reopen case' }).waitFor()
  await page.getByRole('button', { name: 'Reopen case' }).click()
  await page.getByRole('button', { name: 'Mark resolved' }).waitFor()
  await page.getByRole('button', { name: 'Delete issue', exact: true }).click()
  await page.getByRole('button', { name: 'Delete issue and files' }).click()
  await page.getByRole('alert').getByText('File deletion was interrupted. Retry Delete issue.').waitFor()
  await page.getByRole('button', { name: 'Retry deletion' }).click()
  await page.getByRole('button', { name: 'Delete issue and files' }).click()
  await page.getByText('No submitted issues for this clinic.').waitFor()
  assert.equal(deleted, true)
  assert.equal(caseStatus, 'submitted')
  await page.getByRole('combobox').selectOption('clinic-two')
  await page.getByText('No submitted issues for this clinic.').waitFor()
  assert.equal(otherApiCalls, 0)
  console.log('Developer review, inline preview, resolve, reopen, delete and clinic selection passed.')
} finally {
  await browser.close()
}
