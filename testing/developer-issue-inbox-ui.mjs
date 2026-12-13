// Synthetic browser check; every API request is intercepted and no email is sent.
import assert from 'node:assert/strict'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright')
const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_PATH })
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
const issueId = 'de9c5441-af72-489f-9814-aef74d06f8e3'
const fileId = '24343092-1b52-4eba-96bc-d821492526bf'
const filename = 'synthetic-pre-booking-issue-with-a-very-long-unbroken-filename-that-must-wrap-inside-the-card-and-remain-readable-in-the-expanded-view-2026.pdf'

function samplePdf() {
  const objects = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 7 0 R >> >> >>',
    '<< /Length 58 >>\nstream\nBT /F1 24 Tf 72 700 Td (Synthetic issue page one) Tj ET\nendstream',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 6 0 R /Resources << /Font << /F1 7 0 R >> >> >>',
    '<< /Length 58 >>\nstream\nBT /F1 24 Tf 72 700 Td (Synthetic issue page two) Tj ET\nendstream',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
  ]
  let pdf = '%PDF-1.4\n'
  const offsets = [0]
  objects.forEach((object, index) => {
    offsets.push(Buffer.byteLength(pdf))
    pdf += `${index + 1} 0 obj\n${object}\nendobj\n`
  })
  const start = Buffer.byteLength(pdf)
  pdf += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n`
  offsets.slice(1).forEach((offset) => { pdf += `${String(offset).padStart(10, '0')} 00000 n \n` })
  pdf += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${start}\n%%EOF`
  return Buffer.from(pdf)
}
const pdf = samplePdf()
let otherApiCalls = 0
let caseStatus = 'submitted'
let deleted = false
let deleteAttempts = 0
let previewCalls = 0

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
      files: [{ id: fileId, filename, size_bytes: pdf.length, content_type: 'application/pdf' }] }
  } else if (url.pathname === `/api/staff/prebooking-issues/${issueId}/status` && route.request().method() === 'PATCH') {
    caseStatus = route.request().postDataJSON().status
    body = { id: issueId, status: caseStatus, resolved_at: null }
  } else if (url.pathname === `/api/staff/prebooking-issues/${issueId}/files/${fileId}/preview`) {
    previewCalls += 1
    await route.fulfill({ status: 200, contentType: 'application/pdf', body: pdf })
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
  assert.equal(await page.locator('.developer-issue-files > li').evaluate((item) => getComputedStyle(item).display), 'block')
  await page.getByRole('img', { name: 'Page 1 of 2' }).waitFor()
  await page.waitForFunction(() => Number.parseFloat(document.querySelector('.issue-viewer-stage canvas')?.style.width || '0') > 0)
  const fittedWidth = await page.locator('.issue-viewer-stage canvas').evaluate((canvas) => Number.parseFloat(canvas.style.width))
  assert(fittedWidth > 600, `inline PDF width was only ${fittedWidth}px`)
  await page.getByRole('button', { name: 'Zoom in' }).click()
  await page.getByText('125%', { exact: true }).waitFor()
  await page.waitForFunction((width) => Number.parseFloat(document.querySelector('.issue-viewer-stage canvas')?.style.width || '0') > width * 1.2, fittedWidth)
  await page.getByRole('button', { name: 'Next page' }).click()
  await page.getByRole('img', { name: 'Page 2 of 2' }).waitFor()
  await page.getByRole('button', { name: 'Maximize preview' }).click()
  await page.getByRole('dialog').waitFor()
  assert.equal(await page.getByRole('dialog').getByRole('img', { name: 'Page 2 of 2' }).count(), 1)
  await page.waitForFunction((width) => Number.parseFloat(document.querySelector('.issue-viewer-dialog canvas')?.style.width || '0') > width * 1.4, fittedWidth)
  const dialogBox = await page.getByRole('dialog').boundingBox()
  assert(dialogBox && dialogBox.width > 1100 && dialogBox.height > 800)
  await page.screenshot({ path: '/home/mustansir/clinicforce/contextforcodex/issue-preview-expanded-2026-12-13.png' })
  await page.getByRole('button', { name: 'Exit expanded view' }).click()
  await page.getByRole('dialog').waitFor({ state: 'hidden' })
  await page.locator('.issue-viewer-stage').scrollIntoViewIfNeeded()
  await page.screenshot({ path: '/home/mustansir/clinicforce/contextforcodex/issue-preview-desktop-2026-12-13.png' })
  await page.setViewportSize({ width: 390, height: 844 })
  assert.equal(await page.locator('.developer-issue-file-name').innerText(), filename)
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
  await page.locator('.developer-issue-file-row').scrollIntoViewIfNeeded()
  await page.screenshot({ path: '/home/mustansir/clinicforce/contextforcodex/issue-preview-mobile-card-2026-12-13.png' })
  await page.getByRole('button', { name: 'Maximize preview' }).click()
  await page.getByRole('dialog').waitFor()
  await page.waitForFunction(() => Number.parseFloat(document.querySelector('.issue-viewer-dialog canvas')?.style.width || '0') > 0)
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
  await page.screenshot({ path: '/home/mustansir/clinicforce/contextforcodex/issue-preview-mobile-2026-12-13.png' })
  await page.getByRole('button', { name: 'Close expanded view' }).click()
  await page.getByRole('button', { name: 'Close preview' }).click()
  assert.equal(previewCalls, 1)
  await page.setViewportSize({ width: 1280, height: 900 })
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
