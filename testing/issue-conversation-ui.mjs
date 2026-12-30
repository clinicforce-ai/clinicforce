// Synthetic shared thread: all API and multipart requests are intercepted.
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const requireFrontend = createRequire(new URL('../frontend/package.json', import.meta.url))
const { PDFDocument } = requireFrontend('pdf-lib')
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright')
const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_PATH })
const issueId = 'de9c5441-af72-489f-9814-aef74d06f8e3'
const root = `/api/staff/prebooking-issues/${issueId}`
const issue = {
  id: issueId, practice_id: 'clinic-one', subject: 'Synthetic issue', description: 'Original report',
  created_at: '2026-12-01T10:00:00Z', submitted_at: '2026-12-01T10:01:00Z',
  reporter_name: 'Example Clinician', reporter_login: 'clinician@example.test', status: 'submitted',
  resolved_at: null,
}
const updates = []
const files = new Map()
const pdf = await PDFDocument.create()
pdf.addPage()
const pdfBytes = Buffer.from(await pdf.save())
let uploads = 0

async function open(role, viewport) {
  const page = await browser.newPage({ viewport })
  const displayName = role === 'developer' ? 'Example Reviewer' : 'Example Clinician'
  await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
    const url = new URL(route.request().url())
    const path = url.pathname
    let body
    if (path === '/api/staff/session') {
      body = { staff: { id: role, role, display_name: displayName, username: `${role}@example.test`,
        practice_id: role === 'developer' ? '__clinicforce_developer__' : 'clinic-one', practice_name: 'Example Clinic' } }
    } else if (path === '/api/staff/patients/dashboard') {
      body = { patients: [], counts: { all: 0, accounts_with_cards: 0, accounts_without_cards: 0, card_only: 0, other: 0 } }
    } else if (path === '/api/staff/patients/today-appointments') {
      body = { date: '2026-12-21', visits: [] }
    } else if (path === '/api/staff/intakes/search') {
      body = { intakes: [], has_more: false }
    } else if (path === '/api/staff/prebooking-issues/clinics') {
      body = [{ practice_id: 'clinic-one', practice_name: 'Example Clinic', issue_count: 1 }]
    } else if (path === '/api/staff/prebooking-issues/mine' || path === '/api/staff/prebooking-issues') {
      body = { total: 1, page: 1, issues: [issue] }
    } else if (path === root) {
      body = { ...issue, file_count: 0, page: 1, files: [], updates }
    } else if (path === `${root}/files`) {
      const value = route.request().postDataJSON()
      assert.equal(value.for_update, true)
      const id = crypto.randomUUID()
      files.set(id, { id, filename: value.filename, size_bytes: value.size_bytes, content_type: 'application/pdf', role, ready: false })
      body = { id, part_count: 1, part_size: 8 * 1024 * 1024 }
    } else if (path.endsWith('/parts/1')) {
      body = { url: new URL('/synthetic-comment-upload', url).href }
    } else if (path.endsWith('/complete')) {
      const id = path.split('/').at(-2)
      assert.equal(files.get(id).role, role)
      files.get(id).ready = true
      body = { id, status: 'ready' }
    } else if (path === `${root}/updates`) {
      const value = route.request().postDataJSON()
      assert.ok(value.comment_id)
      const attachments = value.file_ids.map((id) => {
        const file = files.get(id)
        assert.equal(file.role, role)
        assert.equal(file.ready, true)
        return file
      })
      body = { id: value.comment_id, body: value.body, author_name: displayName, author_role: role,
        created_at: new Date().toISOString(), files: attachments }
      updates.push(body)
    } else if (path.endsWith('/preview')) {
      await route.fulfill({ status: 200, contentType: 'application/pdf', body: pdfBytes })
      return
    } else {
      throw new Error(`Unexpected API request: ${path}`)
    }
    await route.fulfill({ json: body })
  })
  await page.route('**/synthetic-comment-upload', async (route) => {
    assert.deepEqual(route.request().postDataBuffer(), pdfBytes)
    uploads++
    await route.fulfill({ status: 200, headers: { ETag: '"0123456789abcdef0123456789abcdef"' }, body: '' })
  })
  await page.goto(process.env.UI_URL || 'http://127.0.0.1:5199/?staff')
  if (role === 'staff') await page.getByRole('button', { name: 'My reported issues' }).click()
  await page.getByRole('button', { name: /Synthetic issue/ }).click()
  await page.getByRole('heading', { name: 'Conversation' }).waitFor()
  return page
}

async function comment(page, body, filename) {
  await page.getByLabel('Write a comment').fill(body)
  await page.getByLabel('Attach files').setInputFiles({ name: filename, mimeType: 'application/pdf', buffer: pdfBytes })
  await page.getByRole('button', { name: 'Post comment' }).click()
  await page.locator('.staff-issue-update').getByText(filename, { exact: true }).waitFor()
}

try {
  const reviewer = await open('developer', { width: 1280, height: 900 })
  await comment(reviewer, 'Please check the attachment.', 'reviewer.pdf')
  const clinician = await open('staff', { width: 390, height: 844 })
  await clinician.getByText('Please check the attachment.').waitFor()
  await clinician.getByRole('button', { name: 'View file' }).click()
  await clinician.getByRole('img', { name: 'Page 1 of 1' }).waitFor()
  await clinician.getByRole('button', { name: 'Close preview' }).click()
  await comment(clinician, '', 'clinician.pdf')
  assert(await clinician.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  await reviewer.getByRole('button', { name: 'Refresh reports' }).click()
  const reply = reviewer.locator('.staff-issue-update').filter({ hasText: 'clinician.pdf' })
  await reply.getByText('Example Clinician · Clinic team').waitFor()
  assert.equal(await reply.getByRole('link', { name: 'Download' }).getAttribute('href'),
    `${root}/files/${updates[1].files[0].id}/download`)
  assert.equal(uploads, 2)
  console.log('Reviewer and clinician can exchange comments and files, preview them, and see the same thread on desktop and mobile.')
} finally {
  await browser.close()
}
