// Intercept every private API call. Tests browser controls and scoped requests, not payer facts.
import assert from 'node:assert/strict'
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright')
const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_PATH })
const page = await browser.newPage(process.env.PREBOOKING_MOBILE === '1'
  ? { viewport: { width: 375, height: 812 }, isMobile: true, hasTouch: true }
  : { viewport: { width: 1280, height: 900 } })
let releaseCheck, releasePoll, releaseInjection
const initialCheck = new Promise(resolve => { releaseCheck = resolve })
const firstRecovery = new Promise(resolve => { releasePoll = resolve })
const injectionCheck = new Promise(resolve => { releaseInjection = resolve })
const checks = []; let plans = 0; const jobs = new Map(); let polls = 0
const day = '2026-12-22'
function candidate(code, label, selected = false, units = 1, serviceType = '73') {
  return { code, label, reason: 'Synthetic clinical planning option', role: 'procedure', service_type: serviceType, selected_by_default: selected, default_units: units }
}
function group(label, codes, selection_mode = 'single') { return { label, description: '', codes, selection_mode } }
function plan(reason) {
  const emg = reason.includes('EMG')
  if (reason === 'migraine') return {
    groups: [group('Office visit', [candidate('99204', 'Office visit', true)]),
      group('EEG testing', [candidate('95816', 'Routine EEG · awake and drowsy')])],
    notes: [], message: 'Office baseline', planning: {kind:'office',source:'office_baseline'},
  }
  if (reason.includes('office consultation')) return { groups: [group('Office visit', [candidate('99203','Office visit'), candidate('99204','Office visit',true)])], notes: [], message: 'Office baseline', planning: {kind:'office',source:'office_baseline'} }
  return {
    groups: emg ? [
      group('Nerve-conduction study count', [candidate('95907', 'NCS 1–2', true), candidate('95909', 'NCS 5–6')]),
      group('Needle examination complexity', [candidate('95885', 'Limited EMG'), candidate('95886', 'Complete EMG', true)]),
    ] : [
      group('Injection complexity', [candidate('64642', 'One extremity, 1–4 muscles', true), candidate('64644', 'One extremity, 5 or more muscles')]),
      group('Medication', [candidate('J0585', 'OnabotulinumtoxinA', true, 100, '1')], 'multiple'),
    ], notes: [], message: 'Provisional scope from reason.', planning: {
      kind: emg ? 'emg_ncs' : 'other', source: 'bedrock_provisional', question: 'Can the clinician confirm the planned scope?', assumptions: [],
    },
  }
}
function result(inquiry, id) {
  const ready = inquiry.planning_source === 'front_desk_correction'
  const estimate = {
    coverage: { status: 'active_today', message: 'Synthetic coverage', coverage_start: null, coverage_end: null },
    payer: 'Example Health', checked_on: day, checked_at: `${day}T12:00:00Z`, check_ids: [],
    patient_given_name: '', patient_family_name: '', patient_birth_date: '1980-01-01',
    network_status: 'in_network', plan_type: 'PPO', plan_name: 'Example PPO',
    benefits: { copay_cents: 2500 }, lines: inquiry.selected_services.map(({ code, units }) => ({ code, units,
      role: 'procedure', service_type: '73', allowed_cents: 5000 * units, patient_cents: null,
      rate_source: 'Synthetic procedure reference', benefits: {}, issues: [], conditions: [] })),
    allowed_total_cents: inquiry.selected_services.reduce((sum, row) => sum + 5000 * row.units, 0),
    plan_total_cents: null, patient_min_cents: null, patient_max_cents: null,
    collection: { amount_cents: ready ? 2500 : 0, decision: ready ? 'partial' : 'deferred', basis: ready ? 'office_copay' : 'provisional_service_plan', reason: 'Synthetic scoped result.', estimated_patient_responsibility_cents: null },
    estimate_status: 'conditional', eligibility_verification: 'verified_active', issues: [], financial_gaps: [],
    planning_provisional: !ready, planning_resume_job_id: id,
    visit_classification: { requested: inquiry.visit_type, effective: inquiry.visit_type, correction: null, history_status: inquiry.reason.includes('office consultation') ? 'unavailable' : null, selected_services: inquiry.selected_services },
    booking_readiness: { status: 'ready', reasons: ['Synthetic service requirements satisfied.'] },
  }
  if (inquiry.reason === 'migraine') {
    const eeg = estimate.lines.find(line => line.code === '95816')
    const office = estimate.lines.find(line => line.code === '99204')
    Object.assign(office, { role: 'visit', service_type: '98', allowed_cents: 15160,
      rate_basis: 'bcbstx_rate_fallback', benefits: { copay_cents: 4000, copay_scope: 'office',
        coinsurance_percent: '0', oop_remaining_cents: null, oop_balance_scope: 'family_rule_unverified',
        accumulator_evidence: { oop: { in_network: {
          individual: { annual_cents: 400000, remaining_cents: 384316, conflict: false },
          family: { annual_cents: 800000, remaining_cents: 760072, conflict: false },
        } } } } })
    estimate.planning_provisional = false
    estimate.collection = { ...estimate.collection, amount_cents: 4000, decision: 'partial',
      basis: eeg ? 'independent_component' : 'office_copay', reason: 'Collect the supported office copay once.' }
    if (eeg) {
      Object.assign(eeg, { service_type: '98', allowed_cents: null, rate_source: null })
      estimate.allowed_total_cents = null
      estimate.financial_gaps = ['clinic_rate', 'cost_sharing']
      estimate.booking_readiness = {status: 'verification_required', reasons: ['Confirm EEG authorization.']}
    }
  }
  return estimate
}
await page.route(url => url.pathname.startsWith('/api/'), async route => {
  const path = new URL(route.request().url()).pathname; let value
  if (path === '/api/staff/session') value = { staff: { id: 'staff', practice_id: 'primary', practice_name: 'Example Clinic', display_name: 'Clinician', role: 'admin' } }
  else if (path === '/api/staff/patients/dashboard') value = { patients: [], counts: { all: 0, accounts_with_cards: 0, accounts_without_cards: 0, card_only: 0, other: 0 } }
  else if (path === '/api/staff/patients/today-appointments') value = { date: day, visits: [] }
  else if (path === '/api/staff/prebooking-eligibility/options') value = { payers: [{ id: 'EXAMPLE', name: 'Example Health' }] }
  else if (path === '/api/staff/prebooking-estimate/contexts') value = { contexts: [{ id: 'clinic-context', label: 'Example Clinic · POS11' }] }
  else if (path === '/api/staff/prebooking-estimate/plan') { plans++; value = plan(route.request().postDataJSON().reason) }
  else if (path === '/api/staff/prebooking-estimate/check') {
    const request = route.request().postDataJSON(); checks.push(request)
    const id = `synthetic-clinical-${checks.length}`
    value = result(request, id)
    if (checks.length === 1) await initialCheck
    if (checks.length === 5) await injectionCheck
    if (checks.length === 1 || request.planning_resume_job_id) {
      jobs.set(id, value)
      value = { recovery_pending: true, recovery_job_id: id, recovery_reason: 'recovery_in_progress', collection: { amount_cents: null, basis: 'recovery_in_progress', decision: 'pending', reason: 'ClinicForce is continuing this estimate in the background.' } }
    }
  } else if (path.startsWith('/api/staff/prebooking-estimate/recovery/')) {
    polls++
    if (polls === 1) await firstRecovery
    value = { state: 'complete', phase: 'calculating_collection', result: jobs.get(path.split('/').at(-1)) }
  } else if (path === '/api/staff/intakes/search') value = { intakes: [], has_more: false }
  else if (path === '/api/staff/intakes/ecw-lookup') return route.fulfill({ status: 404, json: { detail: 'Synthetic no chart' } })
  else throw new Error(`Unexpected API ${path}`)
  await route.fulfill({ json: value })
})
const codes = index => checks[index].selected_services.map(({code,units}) => [code,units]).sort(([a],[b]) => a.localeCompare(b))
async function complete(count) {
  await page.locator('.prebooking-result').waitFor()
  assert.equal(checks.length, count)
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), true)
}
try {
  await page.goto(process.env.UI_URL || 'http://127.0.0.1:5182/?staff')
  await page.getByRole('button', { name: 'Check before booking' }).click()
  await page.getByLabel("Patient's birth date").fill('1980-01-01')
  await page.getByLabel('Member ID').fill('SYNTHETIC-CLINICAL')
  await page.getByLabel('Insurance company').fill('Example Health')
  await page.getByRole('option', { name: 'Example Health (EXAMPLE)' }).click()
  await page.getByLabel('Patient visit type').selectOption('established')
  await page.getByLabel('Reason for visit').fill('EMG planned for hand numbness')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('Checking with insurer…').waitFor()
  assert.equal(await page.getByLabel('Number of nerve conduction studies').isEnabled(), true)
  await page.getByLabel(/Limited muscle examination/).check()
  releaseCheck()
  await page.getByText('Estimate in progress…').waitFor()
  assert.equal(await page.getByLabel("Patient's birth date").isEnabled(), false)
  await page.getByLabel(/Complete muscle examination/).check()
  await page.getByRole('button', { name: 'Increase 95886 quantity' }).click()
  await page.getByRole('button', { name: 'Decrease 95886 quantity' }).click()
  await page.getByText(/Your changes are queued/).waitFor()
  await page.waitForTimeout(800)
  assert.equal(checks.length, 1, 'no overlapping eligibility inquiries')
  assert.deepEqual(codes(0), [['95886', 1], ['95907', 1]])
  assert.equal(checks[0].planning_source, 'bedrock_provisional')
  await page.getByLabel('Number of nerve conduction studies').fill('6')
  assert.equal(await page.locator('.prebooking-result').count(), 0)
  releasePoll()
  await complete(2); assert.deepEqual(codes(1), [['95886', 1], ['95909', 1]])
  assert.equal(await page.getByLabel('Number of nerve conduction studies').inputValue(), '6')
  assert.equal(checks[1].planning_resume_job_id, 'synthetic-clinical-1')
  assert.equal(checks[1].service_date, day)
  assert.equal(checks[1].planning_source, 'bedrock_provisional')
  await page.getByLabel(/Limited muscle examination/).check()
  await page.getByRole('button', { name: 'Increase 95885 quantity' }).click()
  await complete(3); assert.deepEqual(codes(2), [['95885', 2], ['95909', 1]])
  assert.equal(checks[2].planning_resume_job_id, 'synthetic-clinical-2')
  assert.equal(checks[2].planning_source, 'bedrock_provisional')
  assert.equal(await page.getByRole('button', { name: 'Confirm selected procedures and quantities' }).count(), 0)
  assert.equal(plans, 1, 'clinical edits preserve chosen services rather than rebuilding the plan')
  await page.getByLabel('Reason for visit').fill('Botulinum toxin injection planned for limb spasticity')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await complete(4); assert.deepEqual(codes(3), [['64642', 1], ['J0585', 100]])
  await page.getByLabel(/One extremity, 5 or more muscles/).check()
  await page.getByText('Checking with insurer…').waitFor()
  await page.getByRole('button', { name: 'Increase J0585 by 10 units' }).click()
  await page.getByRole('button', { name: 'Increase J0585 quantity' }).click()
  assert.equal(checks.length, 5)
  assert.deepEqual(codes(4), [['64644', 1], ['J0585', 100]])
  releaseInjection()
  await complete(6); assert.deepEqual(codes(5), [['64644', 1], ['J0585', 111]])
  assert.equal(checks[4].planning_resume_job_id, 'synthetic-clinical-4')
  assert.equal(checks[5].planning_resume_job_id, 'synthetic-clinical-5')
  assert.equal(checks[4].planning_source, 'bedrock_provisional')
  await page.getByRole('button', { name: 'Confirm selected procedures and quantities' }).click()
  await complete(7); assert.deepEqual(codes(6), [['64644', 1], ['J0585', 111]])
  assert.equal(checks[6].planning_resume_job_id, 'synthetic-clinical-6')
  assert.equal(checks[6].planning_source, 'front_desk_correction')
  assert.equal(plans, 2); assert.equal(polls, 7)
  await page.getByLabel('Patient visit type').selectOption('new')
  await page.getByLabel('Reason for visit').fill('office consultation')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await complete(8); assert.deepEqual(codes(7), [['99204', 1]])
  await page.getByText('Clinic visit history unavailable. The selected visit type was retained.').waitFor()
  assert.equal(await page.getByLabel('Patient visit type').inputValue(), 'new')
  await page.getByLabel('Office visit CPT for this estimate').selectOption('99203')
  await complete(9); assert.deepEqual(codes(8), [['99203', 1]])
  assert.equal(checks[8].planning_source,'front_desk_correction')
  assert.equal(checks[8].planning_resume_job_id,'synthetic-clinical-8')
  assert.equal(plans, 3); assert.equal(polls, 9)
  await page.getByLabel('Reason for visit').fill('migraine')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await complete(10)
  await page.getByRole('checkbox', { name: /Routine EEG/ }).check()
  await complete(11)
  assert.match(await page.locator('.prebooking-arrival-card').innerText(), /\$40\.00/)
  const limitation = await page.locator('.prebooking-unavailable').innerText()
  assert.match(limitation, /95816/)
  assert.doesNotMatch(limitation, /99204/)
  const benefits = await page.locator('.prebooking-benefit-section').first().innerText()
  for (const value of ['$4,000.00', '$3,843.16', '$8,000.00', '$7,600.72']) {
    assert.ok(benefits.includes('CPT 99204: ' + value), value)
    assert.ok(!benefits.includes('CPT 95816: ' + value), value)
  }
  if (process.env.PREBOOKING_SCREENSHOT) await page.screenshot({ path: process.env.PREBOOKING_SCREENSHOT, fullPage: true })
  console.log('PASS optional defaults, EMG count/limbs, injection complexity and medication units, debounced automatic re-estimation and scoped continuation')
} finally { releaseCheck(); releasePoll(); releaseInjection(); await browser.close() }
