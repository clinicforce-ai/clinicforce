// Synthetic browser check. Every API and upload request is intercepted; no email is sent.
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { writeFile } from 'node:fs/promises'

const requireFrontend = createRequire(new URL('../frontend/package.json', import.meta.url))
const { PDFDocument } = requireFrontend('pdf-lib')

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright')
const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_PATH })
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
const issueId = 'de9c5441-af72-489f-9814-aef74d06f8e3'
const fileId = '24343092-1b52-4eba-96bc-d821492526bf'
const pageFileId = '24343092-1b52-4eba-96bc-d821492526bff'
let created = 0
let completed = 0
let submitted = 0
let uploaded = 0
let pagePdf

await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
  const url = new URL(route.request().url())
  let body
  if (url.pathname === '/api/staff/session') {
    body = { staff: { id: 'synthetic-staff', practice_id: 'primary',
      practice_name: 'Example Clinic', display_name: 'Example Staff', role: 'admin' } }
  } else if (url.pathname === '/api/staff/patients/dashboard') {
    body = { patients: [], counts: { all: 0, accounts_with_cards: 0,
      accounts_without_cards: 0, card_only: 0, other: 0 } }
  } else if (url.pathname === '/api/staff/patients/today-appointments') {
    body = { date: '2026-12-11', visits: [] }
  } else if (url.pathname === '/api/staff/intakes/search') {
    body = { intakes: [], has_more: false }
  } else if (url.pathname === '/api/staff/prebooking-estimate/contexts') {
    body = { contexts: [{ id: 'context-1', label: 'Example Clinic · POS 11' }] }
  } else if (url.pathname === '/api/staff/prebooking-issues' && route.request().method() === 'POST') {
    created += 1
    const details = route.request().postDataJSON()
    assert.equal(details.subject, 'Screen failed to load')
    assert.match(details.description, /synthetic/)
    assert.match(details.description, /Synthetic screen error. Support reference: EXAMPLE-123/)
    body = { id: issueId, status: 'draft' }
  } else if (url.pathname === `/api/staff/prebooking-issues/${issueId}/files`) {
    const filename = route.request().postDataJSON().filename
    assert.ok(['example.pdf', 'pre-booking-page.pdf'].includes(filename))
    body = { id: filename === 'example.pdf' ? fileId : pageFileId,
      part_size: 8 * 1024 * 1024, part_count: 1 }
  } else if ([fileId, pageFileId].some((id) =>
    url.pathname === `/api/staff/prebooking-issues/${issueId}/files/${id}/parts/1`)) {
    body = { url: new URL(`/fake-upload?kind=${url.pathname.includes(pageFileId) ? 'page' : 'extra'}`, url).href }
  } else if ([fileId, pageFileId].some((id) =>
    url.pathname === `/api/staff/prebooking-issues/${issueId}/files/${id}/complete`)) {
    completed += 1
    assert.equal(route.request().postDataJSON().parts.length, 1)
    body = { id: fileId, status: 'ready' }
  } else if (url.pathname === `/api/staff/prebooking-issues/${issueId}/submit`) {
    submitted += 1
    body = { id: issueId, status: 'submitted', message: 'Issue submitted for ClinicForce review.' }
  } else {
    throw new Error(`Unexpected API request: ${url.pathname}`)
  }
  await route.fulfill({ json: body })
})

await page.route('**/fake-upload?*', async (route) => {
  uploaded += 1
  assert.equal(route.request().method(), 'PUT')
  if (new URL(route.request().url()).searchParams.get('kind') === 'page') {
    pagePdf = route.request().postDataBuffer()
  }
  await route.fulfill({ status: 200, headers: { ETag: '"0123456789abcdef0123456789abcdef"' }, body: '' })
})

try {
  await page.goto(process.env.UI_URL || 'http://127.0.0.1:5199/?staff')
  await page.getByRole('button', { name: 'Check before booking' }).click()
  await page.evaluate(() => {
    const root = document.querySelector('.staff-narrow')
    const alert = document.createElement('p')
    alert.setAttribute('role', 'alert')
    alert.textContent = 'Synthetic screen error. Support reference: EXAMPLE-123'
    root?.appendChild(alert)
    const tail = document.createElement('div')
    tail.style.height = '1800px'
    tail.style.display = 'flex'
    tail.style.alignItems = 'end'
    tail.textContent = 'End of synthetic pre-booking screen'
    root?.appendChild(tail)
  })
  const trigger = page.getByRole('button', { name: 'Report issue' })
  await trigger.click()
  const dialog = page.getByRole('dialog', { name: 'Report a pre-booking issue' })
  await dialog.getByText('pre-booking-page.pdf').waitFor()
  await dialog.getByLabel('Subject').fill('Screen failed to load')
  await dialog.getByLabel('Description').fill('A synthetic error appeared.')
  await dialog.locator('#prebooking-issue-file-input').setInputFiles([
    { name: 'example.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-synthetic') },
    { name: 'remove.docx', mimeType: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
      buffer: Buffer.from('synthetic') },
  ])
  assert.equal(await dialog.getByRole('list', { name: 'Selected files' }).locator('li').count(), 3)
  await dialog.getByRole('button', { name: 'Remove remove.docx' }).click()
  await page.screenshot({ path: process.env.DESKTOP_SCREENSHOT || '/tmp/prebooking-issue-desktop.png' })
  await dialog.getByRole('button', { name: 'Submit issue' }).click()
  await dialog.getByText('Issue submitted').waitFor()
  assert.equal(created, 1)
  assert.equal(uploaded, 2)
  assert.equal(completed, 2)
  assert.equal(submitted, 1)
  assert.ok(pagePdf)
  assert.ok((await PDFDocument.load(pagePdf)).getPageCount() >= 3)
  if (process.env.CAPTURE_PDF_PATH) await writeFile(process.env.CAPTURE_PDF_PATH, pagePdf)
  assert.match(await dialog.innerText(), /Case ID: de9c5441/)
  await dialog.getByRole('button', { name: 'Done' }).click()
  await page.setViewportSize({ width: 390, height: 844 })
  await page.evaluate(() => {
    HTMLCanvasElement.prototype.toDataURL = () => { throw new Error('Synthetic capture failure') }
  })
  await trigger.click()
  await dialog.getByText('The page PDF could not be captured.').waitFor()
  await dialog.locator('#prebooking-issue-file-input').setInputFiles({
    name: 'extra.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-synthetic'),
  })
  await dialog.getByText('The page PDF could not be captured.').waitFor()
  await page.screenshot({ path: process.env.MOBILE_SCREENSHOT || '/tmp/prebooking-issue-mobile.png' })
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true)
  console.log('Synthetic pre-booking issue dialog, upload and receipt passed; no email sent.')
} finally {
  await browser.close()
}
