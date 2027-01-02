// Synthetic browser regression; payer and check requests never leave the browser.
import assert from 'node:assert/strict'
import fs from 'node:fs'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright')
const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_PATH })
const page = await browser.newPage(process.env.PREBOOKING_MOBILE === '1' ? { viewport: { width: 375, height: 812 }, isMobile: true, hasTouch: true } : {})
let checks = 0
const dobChecks = []
const implicitDay = '2026-12-21'
let priced = false
let partial = false
let unexplained = false
let copayOnly = false
let protectedVisit = false
let verifiedZero = false
let plans = 0
let multipleContexts = false
let newOfficeCode = '99204'
let recoveredResult
let recoveryPolls = 0
let recoveryHttpError = null
const confirmations = []
let payerAnswerEstimate
let verifyCosts = false
let cardLinkRetries = 0
let cardStatusPolls = 0
let cardStatusError = 401
let cardStatusState = 'awaiting_card'
let cardContinuedResult = null
let identitySubmitError = true
let identitySubmitComplete = false
const identitySubmissions = []
let patientChecks = 0
let dependentPatientChecks = 0

await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
  const url = new URL(route.request().url())
  let body
  if (url.pathname === '/api/patient/prebooking/check') {
    const inquiry = route.request().postDataJSON()
    assert.equal(inquiry.clinic_npi, '1234567893')
    patientChecks++
    if (inquiry.relationship === 'dependent') {
      dependentPatientChecks++
      assert.equal(inquiry.subscriber_given_name, 'Parker')
      assert.equal(inquiry.subscriber_family_name, 'Holder')
      assert.equal(inquiry.subscriber_birth_date, '1965-02-02')
    } else {
      assert.deepEqual(Object.keys(inquiry).sort(), ['clinic_npi', 'insurer', 'member_id', 'reason', 'visit_type'])
    }
    body = inquiry.reason.includes('Five NCS studies')
      ? { clinic: 'Example Clinic', amount_cents: 3000, decision: 'partial', message: 'ClinicForce priced the office visit.' }
      : { clinic: 'Example Clinic', amount_cents: 0, decision: 'deferred', message: 'Collect $0 upfront until the planned testing is confirmed.', question: 'How many nerve conduction studies are listed on your order?' }
  } else if (url.pathname === '/api/patient/prebooking/read-card') {
    body = { insurer: 'Example Health', member_id: 'SYNTHETIC-PATIENT-CORRECTED' }
  } else if (url.pathname === '/api/staff/prebooking/card-recovery/retry/synthetic-card-token') {
    assert.equal(route.request().method(), 'POST')
    cardLinkRetries++
    body = { link_id: 'synthetic-card-link', url: '/1234567893/synthetic-secure-link' }
  } else if (url.pathname === '/api/staff/prebooking/card-recovery/synthetic-card-link/identity') {
    assert.equal(route.request().method(), 'POST')
    identitySubmissions.push(route.request().postDataJSON())
    if (identitySubmitError) {
      identitySubmitError = false
      await route.fulfill({ status: 422, json: { detail: 'Synthetic identity submission error.' } })
      return
    }
    cardStatusState = identitySubmitComplete ? 'complete' : 'checking'
    body = { state: cardStatusState, result: identitySubmitComplete ? cardContinuedResult : null }
  } else if (url.pathname === '/api/staff/prebooking/card-recovery/synthetic-card-link') {
    cardStatusPolls++
    if (cardStatusError) {
      await route.fulfill({ status: cardStatusError, json: { detail: 'Synthetic status failure' } })
      return
    }
    body = { state: cardStatusState, result: cardContinuedResult }
  } else if (url.pathname === '/api/staff/session') {
    body = { staff: { id: 'staff', practice_id: 'primary', practice_name: 'Example Clinic', display_name: 'Clinician', role: 'admin' } }
  } else if (url.pathname === '/api/staff/patients/dashboard') {
    body = { patients: [], counts: { all: 0, accounts_with_cards: 0, accounts_without_cards: 0, card_only: 0, other: 0 } }
  } else if (url.pathname === '/api/staff/patients/today-appointments') {
    body = { date: '2026-10-29', visits: [] }
  } else if (url.pathname === '/api/staff/prebooking-eligibility/options') {
    const query = url.searchParams.get('query') || ''
    body = { payers: /Unlisted|PHCS/i.test(query) ? [] : /SBMA/i.test(query)
      ? [{ id: 'FKZCT', name: 'Example Administrator', eligibility_support: 'NOT_SUPPORTED' }]
      : [{ id: 'EXAMPLE', name: 'Example Health' }] }
  } else if (url.pathname === '/api/staff/prebooking-estimate/contexts') {
    body = { contexts: [
      { id: 'context-1', label: 'Example Clinic · location 1 · provider 1234567893 · POS 11' },
      ...(multipleContexts ? [{ id: 'context-2', label: 'Example Clinic · location 2 · provider 1720615453 · POS 11' }] : []),
    ] }
  } else if (url.pathname === '/api/staff/prebooking-estimate/plan') {
    plans++
    const planRequest = route.request().postDataJSON()
    const planReason = planRequest.reason
    const isEmg = planReason.includes('EMG')
    body = !planReason.trim() ? { groups: [], notes: [], message: 'Describe the planned service.',
      planning: { kind: 'unknown', source: 'question', question: 'What service is planned?', assumptions: [] } }
      : { groups: isEmg ? [
      { label: 'Nerve-conduction study count', description: 'Provisional scope.', selection_mode: 'single', codes: ['95907', '95909'].map((code) => ({ code, label: 'Nerve study', reason: 'Provisional level.', role: 'diagnostic_test', service_type: '73', selected_by_default: code === (planReason.includes('5 NCS studies') ? '95909' : '95907'), default_units: 1 })) },
      { label: 'Planned needle EMG', description: 'Provisional one-limb scope.', selection_mode: 'multiple', codes: [{ code: '95886', label: 'Needle EMG', reason: 'Provisional needle exam.', role: 'diagnostic_test', service_type: '73', selected_by_default: true, default_units: 1 }] },
    ] : [{ label: 'Office visit included in estimate', description: 'Starting visit scenario.', selection_mode: 'single', codes: (planRequest.visit_type === 'established' ? ['99213'] : ['99202', '99203', '99204', '99205']).map((code) => ({ code, label: 'Office visit', reason: 'Office visit planning baseline; the billed level can differ.', role: 'consultation', service_type: '98', selected_by_default: code === (planRequest.visit_type === 'established' ? '99213' : '99204'), default_units: 1 })) }],
      notes: isEmg ? [] : ['No separate test is established.'], message: isEmg ? 'Provisional EMG/NCS plan.' : 'Starting estimate.',
      planning: isEmg ? { kind: 'emg_ncs', source: 'bedrock_provisional', question: '', assumptions: ['Provisional testing scope.'] } : { kind: 'other', source: 'reason', question: '', assumptions: [] } }
  } else if (url.pathname === '/api/staff/prebooking-estimate/recovery/synthetic-job') {
    recoveryPolls++
    if (recoveryHttpError) {
      await route.fulfill({ status: recoveryHttpError, json: { detail: "Synthetic recovery unavailable" } })
      return
    }
    body = recoveryPolls === 1 ? { state: 'running', result: null, copay_preview: { amount_cents: 2500, scope: 'specialist' } } : { state: 'complete', result: recoveredResult }
  } else if (url.pathname === '/api/staff/prebooking-estimate/confirm-insurance') {
    confirmations.push(route.request().postDataJSON())
    body = { status: 'verified' }
  } else if (url.pathname === '/api/staff/prebooking-estimate/payer-answers') {
    assert.deepEqual(route.request().postDataJSON(), verifyCosts ? {
      verification_token: 'synthetic-cost-receipt', reference: 'COST-123', deductible_remaining_cents: 3000,
      deductible_applies: true, copay_cents: 1000, coinsurance_basis_points: 2000, cost_share_sequence: 'copay_first',
    } : {
      verification_token: 'synthetic-balance-receipt', reference: 'ABC-123', deductible_remaining_cents: 1234,
    })
    const recalculated = verifyCosts ? 4700 : 3734
    body = { ...payerAnswerEstimate, payer_call: null, payer_answer_verification: null,
      next_steps: [], estimate_status: 'priced', patient_min_cents: recalculated, patient_max_cents: recalculated,
      collection: { amount_cents: recalculated, decision: 'insured', basis: 'anticipated_services',
        reason: 'Recalculated using the verified remaining deductible.', components: null } }
  } else if (url.pathname === '/api/staff/prebooking-estimate/check') {
    checks++
    const inquiry = route.request().postDataJSON()
    assert.equal(inquiry.member_id.startsWith('SYNTHETIC'), true)
    if (inquiry.member_id.startsWith('SYNTHETIC-DOB-')) dobChecks.push(inquiry)
    for (const key of ['given_name', 'family_name', 'relationship', 'subscriber_given_name',
      'subscriber_family_name', 'subscriber_birth_date', 'payment_preference', 'service_date']) {
      if (key !== 'service_date' || !inquiry.member_id.startsWith('SYNTHETIC-DOB-')) assert.equal(Object.hasOwn(inquiry, key), false, key)
    }
    assert.equal(inquiry.network_context_id, multipleContexts ? null : 'context-1')
    const isEmg = inquiry.reason.includes('EMG')
    const officeCode = inquiry.visit_type === 'established' ? '99213' : newOfficeCode
    const defaultOffice = !inquiry.reason.trim()
    assert.equal(inquiry.selected_services.some((service) => service.code === officeCode && service.units === 1), !isEmg && !defaultOffice)
    const ncsCode = inquiry.selected_services.find((service) => /^959(0[7-9]|1[0-3])$/.test(service.code))?.code
    assert.equal(inquiry.selected_services.length, defaultOffice ? 0 : isEmg ? 2 : 1)
    if (isEmg) {
      assert.ok(ncsCode)
      assert.equal(inquiry.selected_services.find((service) => service.code === '95886')?.units, 1)
      assert.equal(inquiry.planning_source, 'bedrock_provisional', 'a study count alone does not confirm every assumed EMG detail')
    }
    body = inquiry.payer_eligibility_support === 'NOT_SUPPORTED' ? {
      coverage: { status: 'needs_review', message: 'Stedi has no eligibility route.', coverage_start: null, coverage_end: null },
      payer: 'Example Administrator', checked_at: '2026-10-29T12:00:00Z', checked_on: '2026-10-29', check_ids: [],
      patient_given_name: 'Pat', patient_family_name: 'Example', patient_birth_date: '1980-01-01', patient_address: null,
      network_status: 'unknown', network_evidence: null, plan_name: null, plan_type: null, benefits: null, lines: [],
      allowed_total_cents: null, plan_total_cents: null, patient_min_cents: null, patient_max_cents: null,
      collection: { amount_cents: 0, decision: 'hold', basis: 'eligibility_unresolved', reason: 'The administrator has no electronic eligibility route.', components: null },
      stedi_eligibility_support: 'NOT_SUPPORTED', estimate_status: 'needs_review', issues: [],
      next_steps: [{ why: 'Insurance benefit unverified.', action: 'Configure a Stedi route.', value_to_check: 'Insured patient share.' }],
    } : copayOnly ? { booking_readiness: { status: 'verification_required', reasons: ['Confirm a current referral before scheduling.'] }, coverage: { status: 'active_today', message: 'Synthetic active coverage.', coverage_start: null, coverage_end: null },
      payer: 'Example Health', checked_at: '2026-10-29T12:00:00Z', checked_on: '2026-10-29', check_ids: ['ec_synthetic'],
      patient_given_name: 'Pat', patient_family_name: 'Example', patient_birth_date: '1980-01-01', patient_address: null,
      network_status: 'in_network', network_evidence: { source: 'clinic_library_contract', reason: 'Synthetic NMCT contract.' }, plan_name: 'Example PPO', plan_type: 'PPO',
      benefits: { copay_cents: 1500, coinsurance_percent: '0', deductible_annual_cents: null, deductible_remaining_cents: null,
        oop_annual_cents: null, oop_remaining_cents: 100000 },
      lines: [{ code: officeCode, units: 1, role: 'visit', service_type: '98', allowed_cents: null, patient_cents: null,
        rate_source: null, rate_scope_issue: 'The available schedule covers a different plan product.', benefits: { copay_cents: 1500, copay_scope: 'specialist' }, issues: [], conditions: [] }],
      allowed_total_cents: null, plan_total_cents: null, patient_min_cents: null, patient_max_cents: null,
      collection: { amount_cents: 1500, decision: 'partial', basis: 'office_copay', reason: 'The insurer reports a $15 office visit copay under the approved clinic policy.', components: null },
      estimate_status: 'needs_review', financial_gaps: ['clinic_rate'], issues: ['The insurer did not return enough applicable benefit terms to calculate the patient share.', 'The payer reported annual individual out-of-pocket limits (in-network $1,800.00, combined in- and out-of-network $0.00 and $3,000.00). The combined in- and out-of-network figures disagree. The confirmed in-network remaining balance of $1,000.00 supports the office copay.'] }
      : priced ? { coverage: { status: 'active_today', message: 'Synthetic coverage response.', coverage_start: null, coverage_end: null },
      payer: 'Example Health', checked_at: '2026-10-29T12:00:00Z', checked_on: '2026-10-29', check_ids: ['ec_synthetic'],
      patient_given_name: 'Pat', patient_family_name: 'Example', patient_birth_date: '1980-01-01',
      patient_address: { line1: '100 Example Ave', line2: null, city: 'Albany', state: 'NY', postal_code: '12207', country: null },
      network_status: 'in_network', network_evidence: { source: 'clinic_product_roster', reason: 'Synthetic NMCT participation.' }, plan_name: 'Example PPO', plan_type: 'PPO',
      benefits: { copay_cents: 2500, coinsurance_percent: '0', deductible_annual_cents: partial ? null : 100000, deductible_remaining_cents: partial ? null : 40000,
        oop_annual_cents: 300000, oop_remaining_cents: 120000, oop_scope: 'family' },
      lines: isEmg ? [{ code: ncsCode, units: 1, role: 'nerve', service_type: '73', allowed_cents: 20000, patient_cents: 5000,
        rate_source: 'Synthetic NCS rate', benefits: { copay_cents: 5000, copay_scope: 'diagnostic', coinsurance_percent: '0',
          deductible_annual_cents: 150000, deductible_remaining_cents: 150000, deductible_applicability: 'DOES_NOT_APPLY',
          oop_annual_cents: 600000, oop_remaining_cents: null, oop_balance_scope: 'family_rule_unverified',
          accumulator_evidence: { oop: { in_network: { individual: { annual_cents: 600000, remaining_cents: 584000, conflict: false },
            family: { annual_cents: 1800000, remaining_cents: 1784000, conflict: false } } } } }, issues: [], conditions: [] },
        { code: '95886', units: 1, role: 'muscle', service_type: '73', allowed_cents: 10000, patient_cents: 2500,
          rate_source: 'Synthetic EMG rate', benefits: { copay_cents: 0, copay_scope: 'diagnostic', coinsurance_percent: '25',
            deductible_annual_cents: 150000, deductible_remaining_cents: 150000, deductible_applicability: 'DOES_NOT_APPLY',
            oop_annual_cents: 600000, oop_remaining_cents: null, oop_balance_scope: 'family_rule_unverified',
            accumulator_evidence: { oop: { in_network: { individual: { annual_cents: 600000, remaining_cents: 584000, conflict: false },
              family: { annual_cents: 1800000, remaining_cents: 1784000, conflict: false } } } } }, issues: [], conditions: [] }]
        : [{ code: officeCode, units: 1, role: 'visit', service_type: '98', allowed_cents: 10000, patient_cents: partial ? null : 2500,
          rate_source: 'Synthetic signed rate', benefits: { copay_cents: 2500, copay_scope: 'office' }, issues: [], conditions: [] }],
      allowed_total_cents: isEmg ? 30000 : 10000, plan_total_cents: partial ? null : isEmg ? 22500 : 7500,
      patient_min_cents: partial ? null : isEmg ? 7500 : 2500, patient_max_cents: partial ? null : isEmg ? 7500 : 2500,
      collection: { amount_cents: isEmg || partial ? 0 : 2500, decision: isEmg || partial ? 'deferred' : 'insured', basis: isEmg ? 'provisional_service_plan' : partial ? 'needs_review' : 'anticipated_services', reason: isEmg ? 'Do not collect from a provisional scope.' : partial ? 'The amount to collect has not been calculated.' : 'Synthetic approved advance.', components: null },
      planning_provisional: isEmg,
      booking_readiness: partial ? { status: 'ready', reasons: ['Coverage and service requirements are satisfied.'] } : { status: 'verification_required', reasons: ['Verify the planned service requirements.'] },
      estimate_status: partial ? 'needs_review' : 'priced', financial_gaps: partial ? ['deductible'] : [], issues: partial ? ['The insurer did not return enough applicable benefit terms to calculate the patient share.', 'Confirm the remaining individual deductible that applies to this visit.'] : [],
      payer_call: partial ? {
        name: 'Example Health', phone: '800-555-0130', script: 'Can you confirm the remaining deductible for the planned visit?',
        provider_portal: {
          name: 'Availity Essentials', url: 'https://www.aetna.com/health-care-professionals/availity.html',
          instructions: 'With your existing staff access, check Eligibility and Benefits for the planned visit.',
          evidence_to_record: 'Keep the dated response and reference in the secure clinic record.',
        },
      } : null,
      next_steps: partial ? [{ why: 'The office benefit is incomplete.', action: 'Review the Stedi office rows.', value_to_check: 'Remaining individual deductible and out-of-pocket balance.' }] : [] }
      : { coverage: { status: 'payer_rejected', message: unexplained ? 'Insurer rejection code 99. Likely explanation (AI inference): the payer could not match the submitted policy.' : 'The insurer rejected the birth date. Check the subscriber birth date on the policy.', coverage_start: null, coverage_end: null },
      payer: 'Example Health', checked_at: '2026-10-29T12:00:00Z', checked_on: '2026-10-29', check_ids: ['ec_synthetic'],
      patient_given_name: 'Pat', patient_family_name: 'Example', patient_birth_date: '1980-01-01',
      patient_address: { line1: '100 Example Ave', line2: null, city: 'Albany', state: 'NY', postal_code: '12207', country: null },
      network_status: 'unknown', network_evidence: { reason: 'Contract scope unresolved.' }, plan_name: null, plan_type: null, benefits: null,
      lines: [],
      allowed_total_cents: null, plan_total_cents: null,
      patient_min_cents: null, patient_max_cents: null,
      offer_patient_card: true, patient_card_clinic_npi: '1234567893', card_link_retry_token: 'synthetic-card-token',
      eligibility_verification: 'rejected',
      eligibility_recovery: { route: 'verified', provider: 'configured_no_enrollment_required', identity: 'missing', discovery: 'verified_demographics_required' },
      payer_call: { name: 'Example Health', phone: '800-555-0130', script: 'Please tell me the office benefits and provide a call reference number.', question_impacts: [{ question: 'What is the member’s applicable specialist copay?', impact: 'A confirmed copay can establish the amount to collect at arrival.' }] },
      collection: { amount_cents: 0, basis: 'eligibility_unresolved', decision: 'hold', reason: unexplained ? 'The amount to collect has not been calculated. Likely explanation (AI inference): the payer could not match the submitted policy.' : 'The amount to collect has not been calculated.', components: null },
      estimate_status: 'needs_review', issues: [unexplained ? 'Likely explanation (AI inference): the payer could not match the submitted policy.' : 'The insurer rejected the birth date.'],
      next_steps: [{ why: 'Coverage is not confirmed.', action: 'Check the exact member details in Stedi.', value_to_check: 'Active coverage for the planned office visit.' }] }
    if (inquiry.member_id.startsWith('SYNTHETIC-DOB-')) {
      const swap = inquiry.member_id.endsWith('-SWAP')
      const corrected = inquiry.birth_date === (swap ? '1980-11-04' : '1978-12-08')
      body = { ...body, checked_on: inquiry.service_date || implicitDay,
        patient_birth_date: inquiry.birth_date, patient_given_name: corrected ? 'Pat' : '',
        patient_family_name: corrected ? 'Example' : '', patient_address: null,
        offer_patient_card: false, card_recovery: null, payer_call: null, next_steps: [],
        eligibility_verification: corrected ? 'verified_active' : 'rejected',
        coverage: { ...body.coverage, status: corrected ? 'active_today' : 'payer_rejected', message: corrected ? 'Verified coverage.' : 'The insurer rejected the birth date.' },
        collection: corrected ? { ...body.collection, basis: 'anticipated_services', decision: 'insured', amount_cents: 6123, reason: 'Verified benefits for corrected patient.' } : body.collection,
        recovery_reason: corrected ? null : 'birth_date_mismatch',
        eligibility_recovery: corrected ? {} : { birth_date: swap ? 'month_day_swap_verified' : 'confirmation_required' },
      }
    }
    if (inquiry.member_id.startsWith('SYNTHETIC-MEDICARE-NAME')) {
      const surnameOnly = inquiry.member_id.endsWith('-SURNAME')
      const retry = inquiry.member_id.endsWith('-RETRY')
      body = { ...body, payer: 'Medicare', check_ids: [], patient_given_name: surnameOnly ? 'Pat' : '',
        patient_family_name: '', patient_address: null, eligibility_verification: 'unverified',
        coverage: { status: 'needs_review', message: 'Medicare identity is missing.', coverage_start: null, coverage_end: null },
        required_patient_identity_fields: surnameOnly ? ['family_name'] : ['given_name', 'family_name'],
        card_recovery: retry ? null : { link_id: 'synthetic-card-link', url: '/1234567893/synthetic-secure-link' },
        payer_call: null, next_steps: [] }
      cardContinuedResult = { ...body, patient_given_name: 'Pat', patient_family_name: 'Example',
        required_patient_identity_fields: [], offer_patient_card: false, card_recovery: null,
        check_ids: ['ec_synthetic'], eligibility_verification: 'verified_active',
        coverage: { ...body.coverage, status: 'active_today', message: 'Verified coverage.' },
        collection: { ...body.collection, basis: 'anticipated_services', decision: 'insured', amount_cents: 1234, reason: 'Verified benefit.' } }
    }
    if (inquiry.member_id === 'SYNTHETIC-CLASSIFICATION') {
      if (inquiry.visit_type === 'new') assert.equal(inquiry.selected_services[0].code, '99204')
      const actual = process.env.INCIDENT_RESULT ? JSON.parse(fs.readFileSync(process.env.INCIDENT_RESULT, 'utf8')).result : null
      body = { ...body, ...(actual || {}),
        collection: actual?.collection || { ...body.collection, amount_cents: 6000, decision: 'partial', basis: 'office_copay', reason: 'Supported office copay.' },
        lines: actual?.lines || [{ ...body.lines[0], code: '99213' }],
        visit_classification: { requested: inquiry.visit_type, effective: 'established',
          correction: inquiry.visit_type === 'new' ? 'verified_ecw_prior_office_visit' : null,
          selected_services: [{ code: '99213', units: 1, modifiers: [] }] },
      }
    }
    if (inquiry.member_id.startsWith('SYNTHETIC-BACKGROUND')) {
      recoveryPolls = 0
      recoveredResult = { ...body, collection: { ...body.collection, amount_cents: 1390, decision: 'insured',
        basis: 'anticipated_services', reason: 'Recovered in-network coinsurance.' } }
      body = { ...body, recovery_job_id: 'synthetic-job', recovery_pending: true,
        coverage: { status: 'needs_review', message: 'Checking coverage.', coverage_start: null, coverage_end: null },
        patient_given_name: '', patient_family_name: '', eligibility_verification: 'unverified',
        collection: { amount_cents: inquiry.member_id === 'SYNTHETIC-BACKGROUND' ? 0 : null,
          decision: inquiry.member_id === 'SYNTHETIC-BACKGROUND' ? 'deferred' : 'pending', basis: 'recovery_in_progress',
          reason: 'ClinicForce is continuing this estimate in the background.' } }
    }
    if (inquiry.member_id === 'SYNTHETIC-REFERENCE-DEPOSIT') {
      body = { ...body, estimate_status: 'needs_review', patient_min_cents: null, patient_max_cents: null,
        plan_total_cents: null, allowed_total_cents: null, deposit_lines: [],
        pricing_reference_lines: [{ code: '99204', units: 1, amount_cents: 13895,
          source: 'Approved clinic fee reference', basis: 'bcbstx_rate_fallback' }],
        collection: { amount_cents: 2500, decision: 'deposit', basis: 'refundable_reference_advance',
          estimated_patient_responsibility_cents: null, reason: 'One supported copay; reconcile and refund any excess.' } }
    }
    if (protectedVisit || verifiedZero) {
      body.collection = { ...body.collection, amount_cents: 0,
        decision: protectedVisit ? 'protected' : 'insured',
        basis: protectedVisit ? 'qmb_protection' : 'verified_zero_share',
        estimated_patient_responsibility_cents: protectedVisit ? null : 0,
        reason: protectedVisit ? 'Payer reports QMB protection.' : 'Verified covered office benefit.' }
      body.eligibility_verification = 'verified_active'
    }
    if (inquiry.member_id.startsWith('SYNTHETIC-MA-')) {
      const blocked = inquiry.member_id.endsWith('-BLOCKED')
      body.medicare_scheduling = { status: blocked ? 'do_not_schedule' : 'verification_required',
        confirmation_token: 'synthetic-ma', medicare_advantage: { insurer: 'Example Medicare', plan_name: 'Example Advantage',
          plan_type: 'HMO', network_status: blocked ? 'out_of_network' : 'unknown',
          can_confirm: !inquiry.member_id.endsWith('-UNVERIFIED') } }
    }
    if (inquiry.member_id.startsWith('SYNTHETIC-MSP-')) {
      body.medicare_scheduling = { status: 'verification_required', confirmation_token: 'synthetic-msp',
        medicare_secondary: { primary_payer: 'Example Benefits', reason: 'working_aged' } }
    }
    if (partial) {
      body.payer_answer_verification = { verification_token: 'synthetic-balance-receipt', deductible: true, out_of_pocket: false }
      if (verifyCosts) {
        body.payer_answer_verification = { verification_token: 'synthetic-cost-receipt', deductible: true, out_of_pocket: false,
          deductible_applies: true, copay: true, coinsurance: true, cost_share_sequence: true }
        body.lines[0].benefits = { copay_cents: null, coinsurance_percent: null }
      }
      payerAnswerEstimate = body
    }
  } else if (url.pathname === '/api/staff/intakes/search') {
    body = { intakes: [], has_more: false }
  } else {
    throw new Error(`Unexpected API ${url.pathname}`)
  }
  await route.fulfill({ json: body })
})

async function checkRecovery() {
  await page.getByLabel('Member ID').fill('SYNTHETIC-BACKGROUND')
  const beforeRecovery = checks
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('ClinicForce is continuing this estimate in the background.').waitFor()
  await page.getByText('Collect $25.00 for the specialist copay.').waitFor()
  // The supported component is separate from the full result.
  assert.equal(await page.locator('.prebooking-cost-card').count(), 0, 'pending estimate showed an arrival amount')
  assert.equal(await page.locator('.prebooking-result').count(), 0, 'pending estimate showed unverified coverage or identity')
  assert.equal(await page.getByRole('button', { name: 'Estimate in progress…' }).isDisabled(), true)
  await page.getByText('$13.90', { exact: true }).waitFor()
  assert.equal(await page.getByText('Collect $25.00 for the specialist copay.').count(), 0)
  assert.equal(checks, beforeRecovery + 1)
  assert.equal(recoveryPolls, 2)
  for (const status of [401, 403, 404]) {
    recoveryHttpError = status
    await page.getByLabel('Member ID').fill(`SYNTHETIC-BACKGROUND-${status}`)
    const beforeError = checks
    await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
    await page.getByText('Could not retrieve the estimate status.', { exact: true }).waitFor({ timeout: 3000 })
    assert.equal(await page.locator('.prebooking-result').count(), 0)
    assert.equal(await page.locator('.prebooking-cost-card').count(), 0)
    recoveryHttpError = null
    await page.getByRole('button', { name: 'Retry estimate status' }).click()
    await page.getByText('$13.90', { exact: true }).waitFor()
    assert.equal(checks, beforeError + 1, 'status retry made an extra eligibility inquiry')
  }
}

async function checkClassificationAndLayout() {
  priced = true
  await page.getByLabel('Member ID').fill('SYNTHETIC-CLASSIFICATION')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('$60.00', { exact: true }).first().waitFor()
  assert.equal(await page.getByLabel('Patient visit type').inputValue(), 'established', 'form still showed New to NMCT after a verified history correction')
  assert.match(await page.locator('.prebooking-baseline').innerText(), /99213/)
  assert.equal(await page.getByText(/prior completed office visit with this clinician/).count(), 1)
  const form = await page.getByRole('heading', { name: 'Patient and insurance' }).boundingBox()
  const arrival = await page.getByText('Amount to collect at the visit', { exact: true }).boundingBox()
  const registration = await page.getByLabel('Patient registration details').boundingBox()
  assert.ok(form.y < arrival.y && arrival.y < registration.y, 'form, arrival decision, registration must follow the required visual order')
  const amountFont = await page.getByText('$60.00', { exact: true }).first().evaluate((node) => Number.parseFloat(getComputedStyle(node).fontSize))
  const otherFont = await page.getByText('Total estimated visit cost', { exact: true }).locator('..').locator('strong').evaluate((node) => Number.parseFloat(getComputedStyle(node).fontSize))
  assert.ok(amountFont > otherFont, 'arrival amount must dominate estimated total')
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), 'layout overflows the viewport')
  const before = checks
  await page.getByRole('button', { name: 'Update estimate' }).click()
  await page.getByText('$60.00', { exact: true }).first().waitFor()
  assert.equal(checks, before + 1)
  assert.equal(await page.getByLabel('Patient visit type').inputValue(), 'established')
  if (process.env.PREBOOKING_SCREENSHOT) await page.screenshot({ path: process.env.PREBOOKING_SCREENSHOT, fullPage: true })
}

try {
  await page.goto(process.env.UI_URL || 'http://127.0.0.1:5182/?staff')
  await page.getByRole('button', { name: 'Check before booking' }).click()
  await page.getByText(/Clinic provider and office used for pricing: Example Clinic/).waitFor()
  assert.equal(await page.getByLabel(/name on insurance card|relationship to policyholder|expected visit date|payment choice/i).count(), 0)
  await page.getByLabel("Patient's birth date").fill('1980-01-01')
  await page.getByLabel('Insurance company').fill('Example')
  await page.getByLabel('Reason for visit').fill('headache')
  assert.equal(checks, 0)
  await page.getByRole('option', { name: 'Example Health (EXAMPLE)' }).click()
  if (process.env.PREBOOKING_DOB_CORRECTION_ONLY === '1') {
    const prompt = page.getByRole('heading', { name: 'Please confirm the patient’s date of birth' })
    const input = page.getByRole('region', { name: 'Correct date of birth' }).getByLabel('Correct date of birth', { exact: true })
    const tryAgain = page.getByRole('button', { name: 'Try again', exact: true })
    await page.getByLabel("Patient's birth date").fill('1980-04-11')
    await page.getByLabel('Member ID').fill('SYNTHETIC-DOB-SWAP')
    await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
    await prompt.waitFor()
    await page.waitForFunction(() => document.activeElement?.textContent === 'Please confirm the patient’s date of birth')
    assert.ok(await prompt.evaluate(node => { const r=node.getBoundingClientRect(); return r.top >= 0 && r.bottom <= window.innerHeight }))
    assert.ok(await prompt.evaluate(node => parseFloat(getComputedStyle(node).fontSize) >= 24))
    assert.ok(await prompt.evaluate(node => Boolean(node.compareDocumentPosition(document.querySelector('.prebooking-arrival-card')) & Node.DOCUMENT_POSITION_FOLLOWING)))
    assert.equal(await input.inputValue(), '1980-11-04')
    assert.equal(await page.getByRole('button', { name: 'Confirm date of birth below' }).isDisabled(), true)
    await page.getByText('Confirm November 4, 1980', { exact: true }).waitFor()
    assert.equal(await tryAgain.isEnabled(), true)
    assert.ok(await tryAgain.evaluate(node=>{ const rect=node.getBoundingClientRect(); return rect.top>=0 && rect.bottom<=window.innerHeight }))
    if (process.env.DOB_PROMPT_SCREENSHOT) await page.screenshot({path:process.env.DOB_PROMPT_SCREENSHOT})
    await input.fill('1980-04-11')
    assert.equal(await tryAgain.isDisabled(), true)
    await input.fill('1980-11-04')
    await tryAgain.evaluate(button=>{button.click();button.click()})
    await page.getByText('$61.23', { exact: true }).waitFor()
    assert.equal(dobChecks.length, 2)
    assert.equal(plans, 1)
    assert.equal(dobChecks[0].service_date, undefined)
    assert.deepEqual(dobChecks[1], { ...dobChecks[0], birth_date: '1980-11-04', service_date: implicitDay })
    assert.equal(await prompt.count(), 0)
    await page.waitForFunction(() => document.activeElement?.matches('.prebooking-arrival-card'))
    await page.getByLabel('Member ID').fill('SYNTHETIC-DOB-UNKNOWN')
    await page.getByLabel("Patient's birth date").fill('1978-08-12')
    const futureDate = new Date(Date.now() + 86400000).toISOString().slice(0,10)
    await page.getByLabel(/Planned visit date/).fill(futureDate)
    await page.getByRole('button', { name: /Check insurance and estimate visit|Update estimate/ }).click()
    await prompt.waitFor()
    assert.equal(await input.inputValue(), '')
    assert.equal(await tryAgain.isDisabled(), true)
    await input.fill('1978-08-12')
    assert.equal(await tryAgain.isDisabled(), true)
    await input.fill('1978-12-08')
    await page.getByText('Confirm December 8, 1978', { exact: true }).waitFor()
    await tryAgain.evaluate(button=>{button.click();button.click()})
    await page.getByText('$61.23', { exact: true }).waitFor()
    assert.equal(dobChecks.length, 4)
    assert.deepEqual(dobChecks[3], { ...dobChecks[2], birth_date: '1978-12-08' })
    assert.equal(dobChecks[3].service_date, futureDate)
    assert.equal(await prompt.count(), 0)
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    console.log('PASS: verified swapped DOB prompt, spelled month, unchanged DOB disabled, preserved patient/payer/visit/service scope, no uncorrelated prefill or duplicate click')
  } else if (process.env.PREBOOKING_NAME_PROMPT_ONLY === '1') {
    cardStatusError = null
    const heading = page.getByRole('heading', { name: 'I need the patient’s first name and surname' })
    async function verifyPromptFocus(prompt) {
      await prompt.waitFor()
      await page.waitForFunction(text => {
        const node = document.activeElement
        if (node?.textContent !== text || node?.tagName !== 'H2') return false
        const rect = node.getBoundingClientRect()
        return rect.top >= 0 && rect.bottom <= window.innerHeight
      }, await prompt.textContent(), { timeout: 3000 })
    }
    await page.getByLabel('Member ID').fill('SYNTHETIC-MEDICARE-NAME-RETRY')
    assert.equal(await heading.count(), 0)
    await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
    await heading.waitFor()
    await verifyPromptFocus(heading)
    const identityHold = page.locator('.prebooking-arrival-card')
    assert.match(await identityHold.innerText(), /Coverage unverified/)
    assert.match(await identityHold.innerText(), /deductible are still unknown/)
    assert.doesNotMatch(await identityHold.innerText(), /\$0\.00/)
    assert.ok(await heading.evaluate(node => parseFloat(getComputedStyle(node).fontSize) >= 24))
    assert.ok(await heading.evaluate(node => Boolean(node.compareDocumentPosition(document.querySelector('.prebooking-arrival-card')) & Node.DOCUMENT_POSITION_FOLLOWING)))
    await page.getByRole('button', { name: 'Retry secure patient information link' }).click()
    const link = page.getByRole('link', { name: 'Open secure patient form instead' })
    await link.waitFor()
    await verifyPromptFocus(heading)
    assert.equal(await link.getAttribute('href'), '/1234567893/synthetic-secure-link')
    assert.equal(cardLinkRetries, 1)
    assert.equal(checks, 1)
    await page.getByText(/A card upload is optional/).waitFor()
    const first = page.getByLabel('First name', { exact: true })
    const last = page.getByLabel('Surname', { exact: true })
    const tryAgain = page.getByRole('button', { name: 'Try again', exact: true })
    assert.ok(await tryAgain.evaluate(node => {
      const rect = node.getBoundingClientRect()
      return rect.top >= 0 && rect.bottom <= window.innerHeight
    }), 'inline name submission should be visible after the prompt receives focus')
    assert.equal(await tryAgain.isDisabled(), true)
    await first.fill('Pat')
    await last.fill('Example')
    await tryAgain.click()
    await page.getByRole('alert').filter({ hasText: 'Synthetic identity submission error.' }).waitFor()
    assert.equal(await first.inputValue(), 'Pat')
    assert.equal(await last.inputValue(), 'Example')
    assert.deepEqual(identitySubmissions, [{ given_name: 'Pat', family_name: 'Example' }])
    assert.equal(checks, 1)
    await tryAgain.evaluate(button => { button.click(); button.click() })
    await page.getByText('Patient information received. ClinicForce is checking insurance coverage.').waitFor()
    assert.equal(await heading.count(), 0)
    assert.equal(await tryAgain.count(), 0)
    assert.deepEqual(identitySubmissions, [
      { given_name: 'Pat', family_name: 'Example' }, { given_name: 'Pat', family_name: 'Example' },
    ])
    cardStatusState = 'complete'
    await page.getByText('$12.34', { exact: true }).first().waitFor({timeout: 12000})
    assert.equal(await first.count(), 0)
    assert.equal(checks, 1)
    cardStatusState = 'awaiting_card'
    await page.getByLabel('Member ID').fill('SYNTHETIC-MEDICARE-NAME-SURNAME')
    await page.getByRole('button', { name: /Check insurance and estimate visit|Update estimate/ }).click()
    const surname = page.getByRole('heading', { name: 'I need the patient’s surname' })
    await surname.waitFor()
    await verifyPromptFocus(surname)
    assert.equal(await first.count(), 0)
    assert.equal(await last.inputValue(), '')
    await last.fill('Example')
    await last.focus()
    const previousPolls = cardStatusPolls
    await page.waitForTimeout(8500)
    assert.ok(cardStatusPolls > previousPolls, 'expected an identity continuation status poll')
    assert.ok(await last.evaluate(node => document.activeElement === node), 'polling stole focus from the surname field')
    assert.equal(await heading.count(), 0)
    identitySubmitComplete = true
    await tryAgain.click()
    await page.getByText('$12.34', { exact: true }).first().waitFor({timeout: 12000})
    assert.equal(await surname.count(), 0)
    assert.deepEqual(identitySubmissions.at(-1), { family_name: 'Example' })
    assert.equal(identitySubmissions.length, 3)
    await page.waitForFunction(() => document.activeElement?.matches('.prebooking-arrival-card'))
    assert.equal(checks, 2)
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    console.log('PASS: inline missing-name fields, same continuation POST, submission error and retry, one-field form, pending and complete state, polling focus')
  } else if (process.env.PREBOOKING_LAYOUT_ONLY === '1') {
    await checkClassificationAndLayout()
    console.log('PASS: classification reconciliation and financial hierarchy')
  } else if (process.env.PREBOOKING_RECOVERY_ONLY === '1') {
    priced = true
    await checkRecovery()
    console.log('PASS: Pending estimate neutral, terminal polling failures visible and same-job status retry')
  } else {
  await page.getByLabel('Member ID').fill('SYNTHETIC')
  await page.getByLabel('Member ID').focus()
  assert.equal(await page.getByLabel('Member ID').evaluate((input) => document.activeElement === input), true)
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByRole('heading', { name: 'Example Health remaining evidence' }).waitFor()
  assert.equal(plans, 1)
  assert.equal(checks, 1)
  assert.match(await page.locator('.prebooking-status-row:not([aria-label])').innerText(), /rejected the birth date/)
  assert.match(await page.locator('.prebooking-status-row:not([aria-label])').innerText(), /Cannot check member network/)
  assert.equal(await page.getByText('Total estimated visit cost', { exact: true }).count(), 0)
  const deferred = page.locator('.prebooking-arrival-card').filter({ hasText: 'Take no payment today' })
  await page.getByText('Verified first and last name required').waitFor()
  await page.getByText('No verified identity found').waitFor()
  assert.equal(await deferred.count(), 1)
  assert.match(await deferred.innerText(), /\$0\.00/)
  assert.equal(await page.getByText('Amount to collect at the visit', { exact: true }).count(), 1)
  assert.equal(await page.getByText('Claim-first collection', { exact: true }).count(), 0)
  await page.getByRole('button', { name: 'Retry secure patient information link' }).click()
  assert.equal(cardLinkRetries, 1)
  for (const [message, nextError] of [[/Your session expired/, 403], [/Use the clinic account/, 404], [/This patient information request is unavailable/, 503]]) {
    await page.getByRole('alert').filter({ hasText: message }).waitFor()
    cardStatusError = nextError
    await page.getByRole('button', { name: 'Retry patient information status' }).click()
  }
  const initialTransientPolls = cardStatusPolls
  await page.getByRole('alert').filter({ hasText: /could not reach the patient information service/ }).waitFor({ timeout: 26000 })
  assert.ok(cardStatusPolls - initialTransientPolls <= 3)
  cardStatusError = null
  await page.getByRole('button', { name: 'Retry patient information status' }).click()
  await page.waitForFunction(() => !document.body.innerText.includes('Retry patient information status'))
  assert.equal(await page.getByRole('link', { name: 'Open secure patient information' }).getAttribute('href'), '/1234567893/synthetic-secure-link')
  assert.ok(cardStatusPolls >= 6)
  assert.equal(checks, 1)
  assert.equal(await page.getByRole('link', { name: '800-555-0130' }).getAttribute('href'), 'tel:800-555-0130')
  await page.getByText(/Please tell me the office benefits/).waitFor()
  await page.getByText('A confirmed copay can establish the amount to collect at arrival.').waitFor()
  assert.equal(await page.getByText('Needs review').count(), 0)
  assert.equal(await page.getByLabel('Add a clinician-confirmed CPT/HCPCS code').count(), 0)
  assert.equal(await page.getByText('Why other services were not included').count(), 0)
  assert.equal(await page.getByText('No separate test is established.').count(), 0)
  assert.match(await page.locator('.prebooking-baseline').innerText(), /99204/)
  await page.getByLabel('Office visit CPT for this estimate').selectOption('99203')
  newOfficeCode = '99203'
  assert.match(await page.locator('.prebooking-baseline').innerText(), /99203/)

  unexplained = true
  await page.getByLabel('Member ID').fill('SYNTHETIC-UNKNOWN')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  assert.equal(checks, 2)
  assert.match(await page.locator('.prebooking-status-row:not([aria-label])').innerText(), /Insurer rejection code 99.*Likely explanation \(AI inference\)/)
  assert.match(await deferred.innerText(), /\$0\.00.*Take no payment today/s)

  priced = true
  await page.getByLabel('Member ID').fill('SYNTHETIC2')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('Synthetic NMCT participation.').waitFor()
  assert.match(await page.locator('.prebooking-status-row:not([aria-label])').innerText(), /Plan type\s+PPO/)
  assert.match(await page.locator('.prebooking-status-row:not([aria-label])').innerText(), /Source: NMCT confirmed product list/)
  assert.equal(checks, 3)
  assert.equal(plans, 1)
  const totals = await page.locator('.prebooking-cost-grid').innerText()
  assert.match(totals, /\$100\.00/)
  assert.match(totals, /\$25\.00/)
  assert.match(await page.locator('.prebooking-share-labels').innerText(), /\$75\.00/)
  assert.match(await page.getByText('Amount to collect at the visit').locator('..').innerText(), /\$25\.00/)
  assert.match(await page.locator('.prebooking-service-row').innerText(), /Synthetic signed rate/)
  assert.equal(await page.locator('.prebooking-benefit-section').getByText('Deductible remaining').count(), 1)
  const benefits = await page.locator('.prebooking-benefit-section').innerText()
  assert.match(benefits, /Annual family out-of-pocket max\s+\$3,000\.00/)
  assert.match(benefits, /Family out-of-pocket remaining\s+\$1,200\.00/)
  await page.getByRole('region', { name: 'Scheduling readiness' }).getByText('Verify before scheduling').waitFor()
  partial = true
  await page.getByLabel('Member ID').fill('SYNTHETIC3')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('Take no payment today', { exact: true }).waitFor()
  assert.match(await page.locator('.prebooking-cost-grid').innerText(), /\$100\.00/)
  assert.match(await page.locator('.prebooking-cost-grid').innerText(), /Not calculated/)
  assert.match(await page.getByText('Estimated patient responsibility', { exact: true }).locator('..').innerText(), /Not calculated/)
  assert.match(await page.getByText('Amount to collect at the visit').locator('..').innerText(), /\$0\.00/)
  assert.equal(await page.locator('.prebooking-share').count(), 0)
  assert.match(await page.locator('.prebooking-service-row').innerText(), /Synthetic signed rate/)
  assert.match(await page.locator('.prebooking-benefit-section').innerText(), /No confirmed amount for this visit/)
  const portal = page.getByRole('link', { name: 'Availity Essentials provider instructions' })
  assert.equal(await portal.count(), 0)
  assert.equal(await page.getByRole('link', { name: '800-555-0130' }).getAttribute('href'), 'tel:800-555-0130')
  assert.match(await page.getByLabel('Remaining payer evidence').innerText(), /Review the Stedi office rows|Remaining individual deductible|Question for the payer/)
  assert.match(await page.locator('.prebooking-review').last().innerText(), /No remaining individual deductible was matched to this visit/)
  assert.equal(await page.getByText('Confirm the remaining individual deductible that applies to this visit.').count(), 0)
  await page.getByRole('region', { name: 'Scheduling readiness' }).getByText('Ready to schedule').waitFor()
  await page.getByText('Record verified payer answers').click()
  await page.getByLabel('Applicable deductible remaining ($)').fill('12.34')
  assert.equal(await page.getByLabel('Applicable out-of-pocket remaining ($)').count(), 0)
  await page.getByLabel('Payer call reference').fill(' ABC-123 ')
  const beforeAnswer = checks
  await page.getByRole('button', { name: 'Recalculate arrival amount' }).click()
  await page.getByText('$37.34', { exact: true }).first().waitFor()
  assert.equal(checks, beforeAnswer)
  verifyCosts = true
  await page.getByLabel('Member ID').fill('SYNTHETIC-COST-TERMS')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('Record verified payer answers').click()
  await page.getByLabel('Does the deductible apply to this service?').selectOption('yes')
  await page.getByLabel('Applicable copay for this service ($)').fill('10')
  await page.getByLabel('Applicable coinsurance (%)').fill('20')
  await page.getByLabel('Payer-confirmed order of cost sharing').selectOption('copay_first')
  await page.getByLabel('Applicable deductible remaining ($)').fill('30')
  await page.getByLabel('Payer call reference').fill('COST-123')
  const beforeCostAnswer = checks
  await page.getByRole('button', { name: 'Recalculate arrival amount' }).click()
  await page.getByText('$47.00', { exact: true }).first().waitFor()
  assert.equal(checks, beforeCostAnswer)
  verifyCosts = false
  partial = false
  copayOnly = true
  await page.getByLabel('Member ID').fill('SYNTHETIC-COPAY')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('Partial collection', { exact: true }).waitFor()
  assert.match(await page.getByRole('region', { name: 'Scheduling readiness' }).innerText(), /Verify before scheduling.*referral/s)
  assert.match(await page.getByText('Amount to collect at the visit').locator('..').innerText(), /\$15\.00/)
  assert.match(await page.getByText('Estimated patient responsibility', { exact: true }).locator('..').innerText(), /Plan fee unmatched/)
  assert.match(await page.locator('.prebooking-unavailable').innerText(), /Example Health fee for CPT 99\d{3} remains unmatched/)
  assert.match(await page.locator('.prebooking-unavailable').innerText(), /available schedule covers a different plan product/)
  assert.match(await page.locator('.prebooking-unavailable').innerText(), /No clinician input is needed/)
  assert.equal(await page.getByText('The insurer did not return enough applicable benefit terms to calculate the patient share.').count(), 0)
  assert.match(await page.getByRole('region', { name: 'Other limits of this estimate' }).innerText(), /combined in- and out-of-network \$0\.00 and \$3,000\.00/)
  assert.equal(await page.locator('.prebooking-result-footnote').count(), 0)
  assert.equal(await page.getByText(/Stedi check: ec_synthetic/).count(), 0)
  assert.equal(await page.locator('.prebooking-share').count(), 0)
  assert.equal(await page.locator('.prebooking-line-benefits').count(), 0)
  assert.match(await page.locator('.prebooking-benefit-section').innerText(), /Specialist copay\s+\$15\.00/)
  assert.match(await page.locator('.prebooking-benefit-section').innerText(), /Coinsurance\s+0%/)
  copayOnly = false
  await page.getByLabel('Patient visit type').selectOption('established')
  await page.getByLabel('Reason for visit').fill('hand numbness; EMG planned')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('Synthetic EMG rate').waitFor()
  assert.equal(plans, 2)
  assert.equal(checks, 7)
  assert.equal(await page.locator('.prebooking-baseline').count(), 0)
  assert.match(await page.getByText('Amount to collect at the visit').locator('..').innerText(), /\$0\.00/)
  assert.match(await page.locator('.nerve-study-ruler').innerText(), /95907/)
  assert.equal(await page.locator('#prebooking-plan-answer').count(), 0)
  assert.equal(await page.getByRole('button', { name: 'Confirm selected procedures and quantities' }).count(), 0)
  const diagnosticBenefits = await page.locator('.prebooking-benefit-section').innerText()
  assert.match(diagnosticBenefits, /Diagnostic copay\s+CPT 95907: \$50\.00 · CPT 95886: \$0\.00/)
  assert.match(diagnosticBenefits, /Coinsurance\s+CPT 95907: 0% · CPT 95886: 25%/)
  assert.match(diagnosticBenefits, /Annual deductible\s+\$1,500\.00/)
  assert.match(diagnosticBenefits, /Deductible applicability\s+Does not apply to this service/)
  assert.match(diagnosticBenefits, /Individual out-of-pocket remaining\s+\$5,840\.00/)
  assert.match(diagnosticBenefits, /Family out-of-pocket remaining\s+\$17,840\.00/)
  assert.equal(await page.locator('.prebooking-line-benefits').count(), 0)
  await page.getByLabel('Number of nerve conduction studies').fill('5')
  await page.getByText('Synthetic EMG rate').waitFor()
  assert.equal(checks, 8)
  assert.equal(plans, 2, 'clinician correction should preserve the plan instead of rebuilding it')
  assert.equal(await page.getByLabel('Number of nerve conduction studies').inputValue(), '5')
  assert.equal(await page.locator('#prebooking-plan-answer').count(), 0)
  await page.getByText('5 nerve-conduction studies selected for this estimate.').waitFor()
  assert.match(await page.locator('.nerve-study-ruler').innerText(), /95909/)
  assert.match(await page.locator('.prebooking-cost-grid').innerText(), /\$300\.00/)
  assert.match(await page.locator('.prebooking-cost-grid').innerText(), /\$75\.00/)
  assert.match(await page.locator('.prebooking-share-labels').innerText(), /\$225\.00/)
  if (process.env.PREBOOKING_SCREENSHOT) await page.screenshot({ path: process.env.PREBOOKING_SCREENSHOT, fullPage: true })
  await page.setViewportSize({ width: 390, height: 844 })
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true)
  await page.getByLabel('Insurance company').fill('Unlisted Insurer')
  await page.getByText(/No matching insurer found. Search the administrator shown on the card/).waitFor()
  assert.equal(await page.getByText('Amount to collect at the visit').count(), 0)
  await page.getByLabel('Insurance company').fill('PHCS')
  await page.getByText(/Search for the benefits administrator printed on the card, such as SBMA/).waitFor()
  multipleContexts = false
  newOfficeCode = '99204'
  await page.reload()
  await page.getByRole('button', { name: 'Check before booking' }).click()
  await page.getByLabel("Patient's birth date").fill('1980-01-01')
  await page.getByLabel('Insurance company').fill('Example')
  await page.getByRole('option', { name: 'Example Health (EXAMPLE)' }).click()
  await page.getByLabel('Member ID').fill('SYNTHETIC-MULTI')
  await page.getByLabel('Reason for visit').fill('office consultation')
  const beforeProviderChoice = checks
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('Estimate ready').waitFor()
  assert.equal(checks, beforeProviderChoice + 1)
  await page.getByLabel('Insurance company').fill('SBMA')
  await page.getByRole('option', { name: /Example Administrator.*Stedi eligibility unavailable/ }).click()
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByRole('heading', { name: 'Eligibility recovery outcome' }).waitFor()
  assert.equal(await page.getByText('Amount to collect at the visit', { exact: true }).count(), 1)
  assert.match(await page.locator('.prebooking-arrival-card').filter({ hasText: 'Take no payment today' }).innerText(), /This amount applies at arrival/)
  multipleContexts = false
  await page.reload()
  await page.getByRole('button', { name: 'Check before booking' }).click()
  await page.getByLabel("Patient's birth date").fill('1980-01-01')
  await page.getByLabel('Member ID').fill('SYNTHETIC-MEMBER-ONLY')
  const beforeInsurer = checks
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('Example Health ·', { exact: false }).waitFor()
  assert.equal(checks, beforeInsurer + 1)
  await page.getByLabel('Insurance company').fill('Example')
  await page.getByRole('option', { name: 'Example Health (EXAMPLE)' }).click()
  await page.getByLabel('Reason for visit').fill('office consultation')
  await page.getByLabel('Member ID').fill('SYNTHETIC-REFERENCE-DEPOSIT')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  await page.getByText('Refundable clinic deposit', { exact: true }).waitFor()
  assert.match(await page.locator('.prebooking-arrival-card').innerText(), /\$25\.00/)
  await page.getByText('CPT 99204 × 1: $138.95 · Approved clinic fee reference', { exact: true }).waitFor()
  verifiedZero = true
  await page.getByLabel('Member ID').fill('SYNTHETIC-VERIFIED-ZERO')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  const verifiedCard = page.getByText('Amount to collect at the visit', { exact: true }).locator('..')
  await verifiedCard.getByText('$0.00', { exact: true }).waitFor()
  await verifiedCard.getByText('Verified $0 patient responsibility').waitFor()
  assert.doesNotMatch(await verifiedCard.innerText(), /deferred|undetermined/i)
  verifiedZero = false
  protectedVisit = true
  await page.getByLabel('Member ID').fill('SYNTHETIC-QMB')
  await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
  const protectedCard = page.locator('.prebooking-arrival-card')
  await protectedCard.getByText('$0.00', { exact: true }).waitFor()
  assert.match(await protectedCard.innerText(), /QMB protection/)
  protectedVisit = false
  await checkRecovery()
  const coverage = page.getByLabel('Medicare coverage and scheduling')
  const confirm = coverage.getByRole('button', { name: 'Confirm insurance for scheduling' })
  const coordination = coverage.getByLabel('Verified the coordination record and applicable primary payer')
  async function checkMedicare(member) {
    await page.getByLabel('Member ID').fill(member)
    await page.getByRole('button', { name: 'Check insurance and estimate visit' }).click()
    await coverage.waitFor()
  }
  await checkMedicare('SYNTHETIC-MA-BLOCKED')
  await coverage.getByRole('heading', { name: 'MEDICARE ADVANTAGE DETECTED: Example Medicare — HMO' }).waitFor()
  assert.equal(await coverage.getByText('OUT OF NETWORK — DO NOT SCHEDULE').count(), 1)
  assert.equal(await confirm.count(), 0)
  assert.equal(confirmations.length, 0)
  await checkMedicare('SYNTHETIC-MA-UNVERIFIED')
  await coverage.getByText(/Resolve the coverage issue and update the estimate/).waitFor()
  assert.equal(await confirm.count(), 0)
  await checkMedicare('SYNTHETIC-MA-UNKNOWN')
  assert.equal(await confirm.isDisabled(), true)
  await coverage.getByRole('checkbox', { name: /Verified in network/ }).check()
  await confirm.click()
  await coverage.getByText('Insurance confirmed for scheduling.').waitFor()
  assert.deepEqual(confirmations[0], { confirmation_token: 'synthetic-ma', verified_in_network: true })

  await checkMedicare('SYNTHETIC-MSP-WORKING')
  await coverage.getByRole('heading', { name: 'MEDICARE IS SECONDARY — VERIFY EMPLOYMENT & PRIMARY PLAN' }).waitFor()
  await coverage.getByRole('radio', { name: 'Patient/Spouse Still Working' }).check()
  await coverage.getByRole('checkbox', { name: 'Verified the current primary commercial insurance card' }).check()
  await coordination.check()
  assert.equal(await confirm.isDisabled(), true)
  await coverage.getByRole('checkbox', { name: 'Verified NMCT participation with the primary plan' }).check()
  await confirm.click()
  await coverage.getByText('Insurance confirmed for scheduling.').waitFor()
  assert.deepEqual(confirmations[1], { confirmation_token: 'synthetic-msp', verified_in_network: false,
    msp_reason: 'working', retirement_date: null, verified_primary_card: true, verified_coordination: true, verified_primary_network: true })

  await checkMedicare('SYNTHETIC-MSP-RETIRED')
  await coverage.getByRole('radio', { name: 'Retired/Not Working' }).check()
  await coordination.check()
  assert.equal(await confirm.isDisabled(), true)
  await coverage.getByLabel('Retirement or employment end date').fill('2025-12-01')
  await confirm.click()
  await coverage.getByText('Insurance confirmed for scheduling.').waitFor()
  assert.equal(confirmations[2].retirement_date, '2025-12-01')

  await checkMedicare('SYNTHETIC-MSP-OTHER')
  await coverage.getByRole('radio', { name: 'Other/Unknown MSP Reason' }).check()
  await coverage.getByLabel('Reason Medicare may be secondary').selectOption('esrd')
  assert.equal(await confirm.isDisabled(), true)
  await coordination.check()
  await confirm.click()
  await coverage.getByText('Insurance confirmed for scheduling.').waitFor()
  assert.equal(confirmations[3].msp_other_reason, 'esrd')
  await page.goto(new URL('/?prebooking=1234567893', page.url()).href)
  assert.equal(await page.getByLabel(/Policyholder first name|Policyholder last name|expected visit date|how will you pay/i).count(), 0)
  await page.getByLabel('Insurance company').fill('Example Health')
  await page.getByLabel('Member ID').fill('SYNTHETIC-PATIENT')
  await page.getByLabel('What kind of visit or test are you planning?').fill('EMG planned')
  await page.getByRole('button', { name: 'Get estimate' }).click()
  await page.getByText('Collect $0 upfront until the planned testing is confirmed.').waitFor()
  await page.getByLabel(/How many nerve conduction studies/).fill('Five NCS studies are on the order.')
  await page.getByRole('button', { name: 'Update estimate' }).click()
  const patientAmount = page.getByText('Amount to pay at the visit').locator('..')
  await patientAmount.getByText('$30.00', { exact: true }).waitFor()
  assert.equal(await patientAmount.evaluate((el) => el.nextElementSibling?.tagName), 'FORM')
  const priorChecks = patientChecks
  await page.getByLabel('Read details from an insurance card').setInputFiles({ name: 'synthetic-card.png', mimeType: 'image/png', buffer: Buffer.from('synthetic-card') })
  await page.waitForFunction(() => document.querySelector('[name="member_id"]')?.value === 'SYNTHETIC-PATIENT-CORRECTED')
  await patientAmount.getByText('$30.00', { exact: true }).waitFor()
  assert.equal(patientChecks, priorChecks + 1)
  await page.getByLabel('Whose insurance is this?').selectOption('dependent')
  await page.getByLabel('Policyholder first name').fill('Parker')
  await page.getByLabel('Policyholder last name').fill('Holder')
  await page.getByLabel('Policyholder date of birth (if known)').fill('1965-02-02')
  await page.getByRole('button', { name: 'Update estimate' }).click()
  await patientAmount.getByText('$30.00', { exact: true }).waitFor()
  assert.equal(dependentPatientChecks, 1)
  console.log('PASS: arrival decisions, payer call guide, Medicare scheduling safeguards and patient pre-booking')
  }
} finally {
  await browser.close()
}
