// Synthetic browser check; every API request is intercepted and no email is sent.
import assert from 'node:assert/strict'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright')
const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_PATH })
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
const issueId = 'de9c5441-af72-489f-9814-aef74d06f8e3'
const fileId = '24343092-1b52-4eba-96bc-d821492526bf'
let otherApiCalls = 0

await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
  const url = new URL(route.request().url())
  let body
  if (url.pathname === '/api/staff/session') {
    body = { staff: { id: 'synthetic-developer', username: 'reviewer@example.test',
      practice_id: '__clinicforce_developer__', practice_name: 'ClinicForce',
      display_name: 'ClinicForce developer', role: 'developer' } }
  } else if (url.pathname === '/api/staff/prebooking-issues/clinics') {
    body = [{ practice_id: 'clinic-one', practice_name: 'Example Clinic', issue_count: 1 },
      { practice_id: 'clinic-two', practice_name: 'Second Clinic', issue_count: 0 }]
  } else if (url.pathname === '/api/staff/prebooking-issues') {
    body = url.searchParams.get('practice_id') === 'clinic-one'
      ? { total: 1, page: 1, issues: [{ id: issueId, subject: 'Estimate failed',
        description: 'Synthetic report details', created_at: '2026-01-01T00:00:00Z',
        submitted_at: '2026-01-01T00:01:00Z', reporter_name: 'Example Staff',
        reporter_login: 'staff@example.test' }] }
      : { total: 0, page: 1, issues: [] }
  } else if (url.pathname === `/api/staff/prebooking-issues/${issueId}`) {
    body = { id: issueId, practice_id: 'clinic-one', subject: 'Estimate failed',
      description: 'Synthetic report details', created_at: '2026-01-01T00:00:00Z',
      submitted_at: '2026-01-01T00:01:00Z', reporter_name: 'Example Staff',
      reporter_login: 'staff@example.test', file_count: 1, page: 1,
      files: [{ id: fileId, filename: 'screen.pdf', size_bytes: 1234, content_type: 'application/pdf' }] }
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
  await page.getByRole('button', { name: /Back to Example Clinic/ }).click()
  await page.getByRole('combobox').selectOption('clinic-two')
  await page.getByText('No submitted issues for this clinic.').waitFor()
  assert.equal(otherApiCalls, 0)
  console.log('Developer clinic selection, case details, file link and issue-only navigation passed.')
} finally {
  await browser.close()
}
