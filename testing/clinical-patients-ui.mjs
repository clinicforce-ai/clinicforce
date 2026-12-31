// Synthetic browser regression; every API request is intercepted.
import assert from 'node:assert/strict'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright')
const cardPreviewCase = process.env.CARD_PREVIEW_CASE === '1'
const insuranceRecheckCase = process.env.INSURANCE_RECHECK_CASE === '1'
const priorBenefitsCase = process.env.PRIOR_BENEFITS_CASE === '1'
const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_PATH })
const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } })
const errors = []
page.on('pageerror', (error) => errors.push(error.message))

async function waitForSingleSearchResult(expected) {
  await page.waitForFunction((name) => {
    const group = document.querySelector('.clinical-visit-group[open]')
    if (group?.querySelector('.clinical-visit-date')?.textContent?.trim() !== 'Search results') return false
    const rows = [...group.querySelectorAll('.clinical-patient-open strong')]
    return rows.length === 1 && rows[0].textContent?.trim() === name
  }, expected)
}

function day(offset) {
  const now = new Date()
  const date = new Date(now.getFullYear(), now.getMonth(), now.getDate() + offset)
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
}

const future = day(2)
const past = day(-3)
const today = day(0)
const savedCheck = {
  id: 'saved-estimate', intake_id: 'synthetic-intake', source_mode: 'commercial_previsit',
  service_date: today, created_at: `${today}T12:00:00Z`, label: 'Visit estimate', pending: false,
}
const olderCheck = { ...savedCheck, id: 'older-estimate', created_at: `${past}T12:00:00Z` }
let savedAmount = insuranceRecheckCase ? 15000 : 5000
let projectedAmount = savedAmount
let savedResult
let paymentMode = insuranceRecheckCase ? 'cash' : 'insurance'
let identityStatus = insuranceRecheckCase ? 'review' : 'matched'
let payerCalls = 0
let reviewCalls = 0
let dashboardReads = 0
let appointmentReads = 0
let todayReads = 0
let exactDateReads = 0
const visitRequestOrder = []
const cardReads = []
let cardStatusReads = 0
let releaseCardStatus
const cardStatusHeld = new Promise((resolve) => { releaseCardStatus = resolve })
let useCache = false
let releaseAppointments
const appointmentsHeld = new Promise((resolve) => { releaseAppointments = resolve })
const patients = Array.from({ length: process.env.LARGE_DIRECTORY ? 10_000 : process.env.SELF_PAY_WARNING_CASE ? 8 : 6 }, (_, index) => ({
  id: String(index + 1),
  clinic_patient_id: String(index + 1),
  given_name: 'Patient',
  family_name: String(index + 1).padStart(2, '0'),
  birth_date: '2000-01-01',
  account_status: 'portal',
  card_status: process.env.CARD_STATUS_CASE && index === 1 ? 'available'
    : process.env.CARD_STATUS_CASE && index === 4 ? 'not_checked'
      : (cardPreviewCase && index === 5) || index % 2 === 0 ? 'received' : 'missing',
  identity_status: 'confirmed',
  ecw_linked: index !== 3,
  intakes: [],
  intake_ids: [],
  latest_intake_id: index === 5 ? (cardPreviewCase ? 'current-card-intake' : 'synthetic-intake') : null,
}))

await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
  const path = new URL(route.request().url()).pathname
  let body
  if (path === '/api/staff/session') {
    body = {
      staff: {
        id: 'staff',
        practice_id: 'clinic',
        practice_name: 'Example Clinic',
        display_name: 'Clinician',
        role: 'admin',
      },
    }
  } else if (path === '/api/staff/intakes/search') {
    body = { intakes: [], has_more: false }
  } else if (path === '/api/staff/intakes/synthetic-intake') {
    body = { id: 'synthetic-intake', patient: { ...patients[5], ecw_patient_id: 'ecw-6' }, fields: {}, status: 'reviewed' }
  } else if (path === '/api/staff/intakes/current-card-intake') {
    body = { id: 'current-card-intake', patient: { ...patients[5], ecw_patient_id: 'ecw-6' }, fields: {}, status: 'reviewed' }
  } else if (path === '/api/doctor/insurance/commercial/appointments') {
    body = { appointments: [] }
  } else if (path === '/api/staff/patients/today-appointments') {
    todayReads += 1
    visitRequestOrder.push('today')
    if (process.env.FAIL_TODAY) {
      await route.fulfill({ status: 503, json: { detail: 'Today unavailable' } })
      return
    }
    body = { date: today, visits: [
      { clinic_patient_id: '6', date: today, start: `${today}T09:00:00-05:00`, status: 'booked' },
      { clinic_patient_id: '6', date: today, start: `${today}T10:00:00-05:00`, status: 'booked' },
      ...(process.env.SELF_PAY_WARNING_CASE ? ['1', '2', '3', '5', '7', '8'].map((id) => ({
        clinic_patient_id: id, date: today, start: `${today}T11:00:00-05:00`, status: 'booked',
      })) : []),
    ] }
  } else if (path === '/api/staff/patients/ecw-coverage-status') {
    const ids = route.request().postDataJSON().patient_ids
    assert(!ids.includes('4'), 'Unlinked patients must not be sent for a Coverage read.')
    const statuses = { '1': 'on_file', '2': 'unavailable', '3': 'empty', '5': 'empty', '6': 'empty', '7': 'on_file', '8': 'empty' }
    const selfPayDeclared = { '1': false, '2': false, '3': true, '5': null, '6': false, '7': true }
    body = {
      statuses: Object.fromEntries(ids.map((id) => [id, statuses[id] || 'on_file'])),
      self_pay_declared: Object.fromEntries(ids.filter((id) => id in selfPayDeclared).map((id) => [id, selfPayDeclared[id]])),
    }
  } else if (path === '/api/staff/patients/appointment-date') {
    exactDateReads += 1
    const selectedDate = new URL(route.request().url()).searchParams.get('day')
    body = { date: selectedDate, visits: selectedDate === past ? [
      { clinic_patient_id: '1', date: past, start: `${past}T09:00:00-05:00`, status: 'finished' },
      { clinic_patient_id: '3', date: past, start: `${past}T11:00:00-05:00`, status: 'finished' },
      { clinic_patient_id: '6', date: past, start: `${past}T12:00:00-05:00`, status: 'finished' },
    ] : [] }
  } else if (path === '/api/staff/patients/dashboard') {
    dashboardReads += 1
    body = {
      patients: patients.map((patient) => useCache ? {
        ...patient,
        ecw_visit_cached_at: new Date().toISOString(),
        ecw_visit_cache: patient.id === '1'
          ? [{ date: future, start: `${future}T15:00:00-04:00`, status: 'planned' }, { date: past, start: null, status: 'finished' }]
          : patient.id === '2' ? [{ date: future, start: `${future}T09:00:00-04:00`, status: 'booked' }]
            : patient.id === '3' ? Array.from({ length: 6 }, (_, index) => ({ date: day(-3 - index), start: null, status: 'planned' }))
              : patient.id === '6' ? [{ date: today, start: null, status: 'booked' }] : [],
      } : patient),
      counts: { all: 6, accounts_with_cards: 3, accounts_without_cards: 3, card_only: 0, other: 0 },
    }
  } else if (path.endsWith('/appointments')) {
    appointmentReads += 1
    visitRequestOrder.push('history')
    if ((process.env.HOLD_APPOINTMENTS || process.env.PAUSE_ON_ESTIMATE) &&
        new URL(route.request().url()).searchParams.get('include_ecw') === 'true') await appointmentsHeld
    const patientId = path.split('/')[4]
    body = {
      ecw_status: patientId === '5' ? 'incomplete' : 'complete',
      appointments:
        patientId === '1'
          ? [
              { id: 'future-1', from_ecw: true, status: 'planned', date: future, start: `${future}T15:00:00-04:00` },
              { id: 'past-1', from_ecw: true, status: 'finished', date: past },
            ]
          : patientId === '2'
            ? [{ id: 'future-2', from_ecw: true, status: 'booked', date: future, start: `${future}T09:00:00-04:00` }]
            : patientId === '3'
              ? [{ id: 'past-planned', from_ecw: true, status: 'planned', date: past }]
              : patientId === '6'
              ? [{ id: 'today-6', from_ecw: true, status: 'booked', date: today, checks: [olderCheck, savedCheck] }]
              : [],
    }
  } else if (path === '/api/staff/intakes/synthetic-intake/checks/saved-estimate') {
    body = { snapshots: [{
      saved_at: `${today}T12:30:00Z`, stage: 'previsit-complete', patient: patients[5],
      result: {
        check_id: 'saved-estimate', appointment_id: 'today-6', service_date: today,
        revision: 2, visit_type: 'new', reason: 'Synthetic visit review',
        payer: 'Example Health', plan: 'Example PPO', benefit_source: 'synthetic payer response',
        checked_at: `${today}T12:25:00Z`, issues: [], suggestions: null,
        patient_details: { ecw_account_number: '0006', address: { city: 'Example City', state: 'TX' } },
        identity: { match_version: 2, status: identityStatus, binding: identityStatus === 'review' ? null : 'synthetic identity match', can_confirm: true, differences: [] },
        payment_mode: paymentMode,
        codes: [{ id: '99204', code: '99204', units: 1, source: 'synthetic visit' }],
        service_plan: { kind: 'office', groups: [], recommended_ids: ['99204'], selection_source: 'clinician', recommendation_basis: 'Synthetic visit', history_count: 0, assumptions: [] },
        insurance_details: { member_id: 'SYNTHETIC', payer_subscriber: { firstName: 'Patient', lastName: '06' }, payer_patient: { firstName: 'Patient', lastName: '06', dateOfBirth: '2000-01-01' }, payer_relationship: 'SELF' },
        benefits: { active: true, network_status: 'in_network', network_source: 'clinic_library_contract', service_date_matches: true, copay_cents: 5000, deductible_remaining_cents: 10000, oop_remaining_cents: 20000, has_secondary: false, review_reasons: [] },
        price_range: { complete: false, mode: 'services', lines: [], scenarios: [] },
        collection_guidance: { amount_cents: savedAmount, status: 'estimated', basis: 'office_copay', reason: 'Synthetic office copay.', patient_message: 'Final responsibility follows the claim.', network: 'Example PPO', requirements: { referral: 'Not required', authorization: 'Not required' }, assumptions: [], patient_actions: [], services: [] },
        appointment_context: { rendering_provider: { name: 'Dr. Example' }, timezone: 'America/Chicago' },
        audit_trail: [],
      },
    }] }
    body.snapshots.push({
      ...body.snapshots[0], saved_at: `${past}T12:30:00Z`, stage: 'earlier-review',
      result: { ...body.snapshots[0].result, revision: 1, collection_guidance: { ...body.snapshots[0].result.collection_guidance, amount_cents: 2500 } },
    })
    savedResult = body.snapshots[0].result
    if (priorBenefitsCase) {
      savedResult.eligibility_request_state = 'complete'
      savedResult.checked_at = `${payerCalls ? today : past}T12:25:00Z`
      savedResult.benefits = {
        ...savedResult.benefits, service_date_matches: false,
        coverage_evidence: { status: 'ACTIVE' }, returned_service_dates: { start: past },
      }
    }
  } else if (path === '/api/staff/intakes/synthetic-intake/checks/older-estimate') {
    body = { snapshots: [{ saved_at: `${past}T12:30:00Z`, stage: 'previsit-complete', patient: patients[5], result: { service_date: past, collection_guidance: { amount_cents: 2500, status: 'estimated' } } }] }
  } else if (path === '/api/doctor/insurance/commercial/cases/saved-estimate/previsit') {
    body = {
      ...savedResult,
      collection_guidance: { ...savedResult.collection_guidance, amount_cents: projectedAmount },
      encounter_summary: { collect_today_cents: projectedAmount },
    }
  } else if (priorBenefitsCase && path === '/api/doctor/insurance/commercial/appointments/previsit') {
    assert.equal(route.request().postDataJSON().appointment_id, 'today-6')
    assert.equal(route.request().postDataJSON().refresh_benefits, false)
    payerCalls += 1
    body = { ...savedResult, checked_at: `${today}T12:25:00Z` }
  } else if (insuranceRecheckCase && path === '/api/doctor/insurance/commercial/appointments/previsit') {
    const request = route.request().postDataJSON()
    assert.equal(request.appointment_id, 'today-6')
    assert.equal(request.refresh_benefits, true)
    payerCalls += 1
    identityStatus = 'reconciled'
    body = { ...savedResult, payment_mode: 'cash', identity: { ...savedResult.identity, status: identityStatus, binding: 'synthetic identity match' } }
  } else if (insuranceRecheckCase && path === '/api/doctor/insurance/commercial/cases/saved-estimate/visit-review') {
    assert.equal(route.request().postDataJSON().payment_mode, 'insurance')
    assert.equal(payerCalls, 1)
    reviewCalls += 1
    paymentMode = 'insurance'
    projectedAmount = 5000
    body = { ...savedResult, payment_mode: paymentMode, identity: { ...savedResult.identity, status: identityStatus, binding: 'synthetic identity match' }, collection_guidance: { ...savedResult.collection_guidance, amount_cents: projectedAmount } }
  } else if (path === '/api/staff/intakes/current-card-intake/cards') {
    cardReads.push(route.request().url())
    body = { cards: [{ id: 'synthetic-card', intake_id: 'current-card-intake', title: 'synthetic-card.pdf', content_type: 'application/pdf', source: 'clinicforce_upload', url: '/api/staff/intakes/current-card-intake/documents/synthetic-card' }], message: '' }
  } else if (path === '/api/staff/intakes/current-card-intake/ecw-cards/status') {
    if (cardPreviewCase) await cardStatusHeld
    cardStatusReads += 1
    body = cardPreviewCase && cardStatusReads < 3
      ? { cards: [], status: cardStatusReads === 1 ? 'queued' : 'running', checked_at: null, message: 'eCW card search is running.', retryable: false }
      : cardPreviewCase
        ? { cards: [{ id: 'ecw-card:0', title: 'eCW insurance card', content_type: 'application/pdf', source: 'ecw_current', url: '/api/staff/intakes/current-card-intake/ecw-card?document_id=ecw-card%3A0' }], status: 'ready', checked_at: '2026-11-23T12:00:00Z', message: '', retryable: false }
        : { cards: [], status: 'unavailable', checked_at: null, message: '', retryable: false }
  } else if (path === '/api/staff/intakes/synthetic-intake/ecw-cards/status') {
    body = { cards: [], status: 'unavailable', checked_at: null, message: '', retryable: false }
  } else if (path === '/api/staff/intakes/synthetic-intake/cards') {
    if (cardPreviewCase) {
      cardReads.push(path)
      return route.fulfill({ status: 502, json: { detail: 'Older card lookup failed' } })
    }
    body = { cards: [], message: 'No synthetic card preview.' }
  } else if (path === '/api/staff/intakes/current-card-intake/documents/synthetic-card') {
    return route.fulfill({ status: 200, body: '%PDF-1.4\n%%EOF', headers: { 'Content-Type': 'application/pdf' } })
  } else if (path === '/api/staff/intakes/current-card-intake/ecw-card') {
    return route.fulfill({ status: 200, body: '%PDF-1.4\n%%EOF', headers: { 'Content-Type': 'application/pdf' } })
  } else {
    throw new Error(`Unexpected API ${path}`)
  }
  if (path.endsWith('/appointments')) body.appointments = body.appointments.map((visit) => ({ checks: [], ...visit }))
  await route.fulfill({ json: body })
})

try {
  await page.goto(process.env.UI_URL || 'http://127.0.0.1:5182/?staff')
  if (process.env.SELF_PAY_WARNING_CASE) {
    const rows = page.locator('.clinical-visit-group[open] .clinical-patient-row')
    const warning = 'No insurance on file in eCW. Coverage unverified.'
    await rows.filter({ hasText: 'Patient 06' }).locator('.staff-status-attention').getByText(warning).waitFor({ timeout: 8_000 })
    await rows.filter({ hasText: 'Patient 02' }).getByText('Could not check eCW coverage.').waitFor()
    for (const patient of ['Patient 01', 'Patient 02', 'Patient 03', 'Patient 05', 'Patient 07', 'Patient 08']) {
      assert.equal(await rows.filter({ hasText: patient }).count(), 1, `${patient} missing from visible rows`)
      assert.equal(await rows.filter({ hasText: patient }).getByText(warning).count(), 0, `${patient} must not have the warning`)
    }
    assert.equal(await rows.getByText(warning).count(), 1)
    await page.getByLabel('Find a clinical patient').fill('Patient 04')
    await waitForSingleSearchResult('Patient 04')
    assert.equal(await rows.getByText(warning).count(), 0)
    assert.deepEqual(errors, [])
    console.log('PASS: only a complete empty eCW Coverage read with the Self Pay checkbox explicitly unchecked shows the amber warning')
  } else if (process.env.CARD_STATUS_CASE) {
    const filter = page.getByLabel('Insurance card status')
    await filter.selectOption('available')
    await waitForSingleSearchResult('Patient 02')
    assert.match(await page.locator('.clinical-patient-open').innerText(), /Card available in eCW/)
    await filter.selectOption('not_checked')
    await waitForSingleSearchResult('Patient 05')
    assert.match(await page.locator('.clinical-patient-open').innerText(), /Card not checked/)
    assert.deepEqual(errors, [])
    console.log('PASS: eCW card availability and unchecked status render and filter correctly')
  } else if (priorBenefitsCase) {
    await page.locator('#clinical-today-title + .clinical-visit-group .clinical-patient-open')
      .filter({ hasText: 'Patient 06' }).click()
    const summary = page.getByRole('region', { name: 'Latest saved collection estimate' })
    await summary.getByRole('button', { name: 'Recheck payer for today’s visit' }).waitFor()
    assert.equal(payerCalls, 1)
    assert.deepEqual(errors, [])
    console.log('PASS: earlier payer snapshot rechecked once, repeated date mismatch held for review')
  } else if (insuranceRecheckCase) {
    await page.locator('#clinical-today-title + .clinical-visit-group .clinical-patient-open')
      .filter({ hasText: 'Patient 06' }).click()
    const summary = page.getByRole('region', { name: 'Latest saved collection estimate' })
    await summary.getByRole('button', { name: 'Use insurance and check this visit' }).waitFor()
    assert.equal(payerCalls, 0)
    await summary.getByRole('button', { name: 'Use insurance and check this visit' }).click()
    await summary.locator('.arrival-total > strong').getByText('$50.00').waitFor()
    assert.equal(payerCalls, 1)
    assert.equal(reviewCalls, 1)
    assert.equal(await summary.getByRole('button', { name: 'Use insurance and check this visit' }).count(), 0)
    assert.deepEqual(errors, [])
    console.log('PASS: saved active PPO identity difference triggers one payer check, switches to insurance, and displays the office copay')
  } else if (process.env.PAUSE_ON_ESTIMATE) {
    await page.locator('#clinical-today-title + .clinical-visit-group .clinical-patient-open')
      .filter({ hasText: 'Patient 06' }).click()
    await page.getByRole('button', { name: 'Open insurance review' }).first().click()
    await page.locator('section[aria-labelledby="visit-estimate-title"]').waitFor()
    const readsAtNavigation = appointmentReads
    releaseAppointments()
    await new Promise((resolve) => setTimeout(resolve, 350))
    assert.equal(appointmentReads, readsAtNavigation)
    assert.deepEqual(errors, [])
    console.log('PASS: hidden patient dashboard stops background eCW appointment reads')
    process.exitCode = 0
  } else if (process.env.LARGE_DIRECTORY) {
    await page.getByRole('button', { name: 'Previous patients' }).waitFor({ timeout: 10_000 })
    await page.locator('#clinical-today-title + .clinical-visit-group .clinical-patient-open strong').getByText('Patient 06').waitFor()
    assert.equal(todayReads, 1)
    assert.equal(visitRequestOrder[0], 'today')
    assert((await page.getByLabel('Patients awaiting appointment dates').locator('.clinical-patient-open').count()) <= 50)
    await page.getByRole('button', { name: 'Check appointment dates for 25 more patients' }).waitFor({ timeout: 10_000 })
    assert.equal(appointmentReads, 25)
    await page.getByRole('button', { name: 'Check appointment dates for 25 more patients' }).click()
    for (let attempt = 0; attempt < 200 && appointmentReads < 50; attempt += 1) {
      await new Promise((resolve) => setTimeout(resolve, 50))
    }
    assert.equal(appointmentReads, 50)
    await page.getByLabel('Find a clinical patient').fill('Patient 10000')
    await waitForSingleSearchResult('Patient 10000')
    assert.deepEqual(await page.locator('.clinical-patient-open strong').allTextContents(), ['Patient 10000'])
    assert.deepEqual(errors, [])
    console.log('PASS: 10,000 patients remain searchable and only 25 date checks start automatically')
    process.exitCode = 0
  } else {
  if (process.env.HOLD_APPOINTMENTS) {
    await page.getByRole('button', { name: 'Previous patients' }).waitFor({ timeout: 2000 })
    assert.equal(await page.getByText('Loading appointment dates for').count(), 0)
    if (process.env.FAIL_TODAY)
      await page.getByRole('heading', { name: 'Today’s patients' }).waitFor()
    else
      await page.locator('#clinical-today-title + .clinical-visit-group .clinical-patient-open strong').getByText('Patient 06').waitFor()
    assert.equal(todayReads, 1)
    assert.equal(visitRequestOrder[0], 'today')
    await page.getByLabel('Find a clinical patient').fill(process.env.FAIL_TODAY ? 'Patient 06' : 'Patient 01')
    const expected = process.env.FAIL_TODAY ? 'Patient 06' : 'Patient 01'
    await waitForSingleSearchResult(expected)
    assert.deepEqual(await page.locator('.clinical-patient-open strong').allTextContents(), [expected])
    await page.getByLabel('Find a clinical patient').fill('')
    await page.getByRole('button', { name: 'Previous patients' }).click()
    await page.getByLabel('Previous appointment date').fill(past)
    await page.getByRole('button', { name: 'Load this date from eCW' }).click()
    const exactPast = page.locator('section[aria-labelledby="clinical-selected-period-title"] .clinical-visit-group').first()
    await exactPast.locator('.clinical-patient-open').filter({ hasText: 'Patient 01' }).waitFor()
    assert.equal(appointmentReads, 3)
    assert(exactDateReads >= 2)
    await page.getByRole('button', { name: 'Today’s patients' }).click()
    releaseAppointments()
  }
  for (let attempt = 0; attempt < 200 && appointmentReads < 5; attempt += 1) {
    await new Promise((resolve) => setTimeout(resolve, 50))
  }
  assert.equal(appointmentReads, 5)
  assert.equal(await page.getByText('No verified appointments for today yet.').count(), 0)
  assert.equal(await page.getByText('eCW visit checks finished for').count(), 0)
  const groups = page.locator('.clinical-visit-group')
  assert.equal(await page.locator('.clinical-cohorts').count(), 0)
  assert.equal(await page.getByText('See more').count(), 0)
  assert.equal(await page.locator('.clinical-period-links button').count(), 2)
  assert.equal(await groups.count(), 2)
  assert.deepEqual(await page.locator('.clinical-period-title').allTextContents(), ['Today’s patients'])
  assert.equal(await groups.first().getAttribute('open'), '')
  assert.deepEqual(await groups.first().locator('.clinical-patient-open strong').allTextContents(), [
    'Patient 06',
  ])

  await page.getByLabel('Find a clinical patient').fill('04, Patient O')
  await waitForSingleSearchResult('Patient 04')
  assert.deepEqual(await page.locator('.clinical-patient-open strong').allTextContents(), ['Patient 04'])
  await page.locator('.clinical-patient-open').click()
  await page.getByRole('heading', { name: 'Patient 04' }).waitFor()
  await page.locator('.staff-narrow > button').first().click()
  await waitForSingleSearchResult('Patient 04')
  assert.deepEqual(await page.locator('.clinical-patient-open strong').allTextContents(), ['Patient 04'])
  await page.getByLabel('Find a clinical patient').fill('')

  await page.getByRole('button', { name: 'Upcoming patients' }).click()
  assert.equal(await groups.count(), 1)
  const futureGroup = page.locator('section[aria-labelledby="clinical-selected-period-title"] .clinical-visit-group')
  assert.match(await futureGroup.locator('summary').innerText(), /2 patients/)
  await futureGroup.locator('summary').click()
  assert.deepEqual(await futureGroup.locator('.clinical-patient-open strong').allTextContents(), [
    'Patient 02',
    'Patient 01',
  ])
  await futureGroup.locator('.clinical-patient-open').filter({ hasText: 'Patient 01' }).click()
  await page.getByRole('heading', { name: 'Patient 01' }).waitFor()
  await page.locator('.staff-narrow > button').first().click()
  assert.equal(await page.getByRole('heading', { name: 'Upcoming patients' }).count(), 1)
  await page.getByRole('button', { name: 'Today’s patients' }).click()
  await page.getByRole('button', { name: 'Previous patients' }).click()
  await page.getByLabel('Previous appointment date').fill(past)
  await page.getByRole('button', { name: 'Load this date from eCW' }).click()
  const pastGroups = page.locator('section[aria-labelledby="clinical-selected-period-title"] .clinical-visit-group')
  await pastGroups.first().locator('summary').getByText('3 patients').waitFor()
  if (await pastGroups.first().getAttribute('open') === null)
    await pastGroups.first().locator('summary').click()
  assert.deepEqual(await pastGroups.first().locator('.clinical-patient-open strong').allTextContents(), [
    'Patient 01',
    'Patient 03',
    'Patient 06',
  ])
  const readsBeforeDetail = dashboardReads
  if (!(await pastGroups.first().locator('.clinical-patient-open').filter({ hasText: 'Patient 01' }).isVisible()))
    await pastGroups.first().locator('summary').click()
  await pastGroups.first().locator('.clinical-patient-open').filter({ hasText: 'Patient 01' }).click()
  await page.getByRole('heading', { name: 'Patient 01' }).waitFor()
  await page.locator('.staff-narrow > button').first().click()
  assert.equal(await page.getByRole('heading', { name: 'Previous patients' }).count(), 1)
  assert.match(await pastGroups.first().locator('summary').innerText(), /3 patients/)
  assert.equal(dashboardReads, readsBeforeDetail)
  await pastGroups.nth(1).locator('summary').click()
  assert.deepEqual(await pastGroups.nth(1).locator('.clinical-patient-open strong').allTextContents(), [
    'Patient 04',
  ])

  await page.getByRole('button', { name: 'Today’s patients' }).click()
  await page.getByRole('button', { name: 'Upcoming patients' }).click()
  await page.getByLabel('Find a clinical patient').fill('Patient 02')
  assert.match(await page.getByText('Search results').locator('..').innerText(), /1 patient/)
  assert.equal(await groups.count(), 1)
  await page.getByLabel('Find a clinical patient').fill('')
  await page.getByRole('button', { name: 'Today’s patients' }).click()
  await page.getByRole('button', { name: 'Previous patients' }).click()
  if (await pastGroups.first().getAttribute('open') === null)
    await pastGroups.first().locator('summary').click()
  await pastGroups.first().locator('.clinical-patient-open').filter({ hasText: 'Patient 06' }).click()
  const summary = page.getByRole('region', { name: 'Latest saved collection estimate' })
  await summary.locator('.visit-patient-bar').getByText('Patient 06').waitFor()
  assert.match(await summary.locator('.visit-context-facts').innerText(), /Synthetic visit review/)
  assert.match(await summary.locator('.visit-context-facts').innerText(), /Example Health/)
  await summary.getByText('$50.00').first().waitFor()
  assert.match(await summary.locator('.arrival-total').innerText(), /(?:US)?\$50\.00/)
  assert.equal(await summary.getByRole('button', { name: 'Attach to this visit' }).count(), 0)
  await summary.getByText('Visit cost and collection').waitFor()
  assert.match(await summary.innerText(), /In network/)
  assert.equal(await summary.getByText('Detailed benefits, insurance & card').locator('..').getAttribute('open'), '')
  if (cardPreviewCase) {
    const cardPanel = summary.getByText('Detailed benefits, insurance & card').locator('..')
    await cardPanel.locator('iframe[src="/api/staff/intakes/current-card-intake/documents/synthetic-card"]').waitFor()
    releaseCardStatus()
    await cardPanel.locator('iframe[src="/api/staff/intakes/current-card-intake/ecw-card?document_id=ecw-card%3A0"]').waitFor()
    assert.equal(cardStatusReads, 3)
    assert.equal(await cardPanel.getByRole('link', { name: 'Open card' }).count(), 2)
    assert.equal(await cardPanel.getByRole('button', { name: 'Delete insurance card' }).count(), 1)
    assert.equal(await cardPanel.getByRole('button', { name: 'Retry' }).count(), 0)
    assert.equal(await page.locator('.staff-narrow > .insurance-card-preview').count(), 0)
    assert(cardReads.length > 0 && cardReads.every((url) => new URL(url).pathname === '/api/staff/intakes/current-card-intake/cards' && new URL(url).searchParams.get('saved_only') === 'true'))
    assert.deepEqual(errors, [])
    console.log('PASS: current patient card previews inside detailed benefits without an older intake lookup')
  } else {
  assert.equal(await summary.getByText('Saved service plan').locator('..').getAttribute('open'), '')
  assert.match(await summary.getByText('Saved service plan').locator('..').innerText(), /CPT 99204 × 1/)
  assert.equal(await summary.locator('select').count(), 0)
  const readsBeforeEstimate = dashboardReads
  const dateReadsBeforeEstimate = exactDateReads
  await page.getByRole('button', { name: 'Open insurance review' }).first().click()
  await page.getByRole('button', { name: /Back to/i }).first().click()
  await page.getByRole('heading', { name: 'Patient 06' }).waitFor()
  await page.locator('.staff-narrow > button').first().click()
  assert.equal(await page.getByRole('heading', { name: 'Previous patients' }).count(), 1)
  assert.match(await pastGroups.first().locator('summary').innerText(), /3 patients/)
  assert.equal(dashboardReads, readsBeforeEstimate)
  assert.equal(exactDateReads, dateReadsBeforeEstimate)
  await pastGroups.first().locator('.clinical-patient-open').filter({ hasText: 'Patient 06' }).click()
  if (process.env.SCREENSHOT_PATH) await page.screenshot({ path: process.env.SCREENSHOT_PATH, fullPage: true })
  assert.equal(await page.locator('.staff-narrow').evaluate((element) => {
    const summary = element.querySelector('.latest-saved-estimate')
    const history = element.querySelector('.patient-appointment-history')
    return [...element.children].indexOf(summary) < [...element.children].indexOf(history)
  }), true)
  assert.equal(await page.locator('.staff-narrow').evaluate((element) => element.lastElementChild?.classList.contains('patient-appointment-history')), true)
  await page.getByText('View saved estimate results', { exact: true }).click()
  await page.getByLabel('Recorded versions').selectOption('1')
  assert.match(await page.locator('.staff-saved-checks').innerText(), /(?:US)?\$25\.00/)
  assert.match(await summary.locator('.arrival-total').innerText(), /(?:US)?\$50\.00/)
  savedAmount = null
  projectedAmount = 3500
  await summary.getByRole('button', { name: 'Reload saved estimate' }).click()
  await summary.locator('.arrival-total').getByText('$35.00').waitFor()
  assert.equal(await summary.getByText('$0.00').count(), 0)
  for (const width of [320, 375, 768, 1440]) {
    await page.setViewportSize({ width, height: 1000 })
    assert(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
      `No overflow at ${width}`,
    )
  }
  useCache = true
  const readsBeforeReload = appointmentReads
  await page.reload()
  await page.getByRole('button', { name: 'Upcoming patients' }).waitFor()
  assert.equal(appointmentReads, readsBeforeReload)
  await page.getByRole('button', { name: 'Previous patients' }).click()
  await page.getByRole('button', { name: 'Visit date page 2' }).click()
  assert.equal(await page.getByRole('button', { name: 'Visit date page 2' }).getAttribute('aria-current'), 'page')
  await page.locator('.clinical-visit-group').first().locator('summary').click()
  await page.locator('.clinical-visit-group').first().locator('.clinical-patient-open').click()
  await page.locator('.staff-narrow > button').first().click()
  assert.equal(await page.getByRole('button', { name: 'Visit date page 2' }).getAttribute('aria-current'), 'page')
  assert.deepEqual(errors, [])
  console.log('PASS: all visit dates, one profile, return navigation, warm cache, responsive layout')
  }
  }
} finally {
  await browser.close()
}
