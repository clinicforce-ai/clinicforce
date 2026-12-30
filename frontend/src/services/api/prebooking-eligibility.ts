import { ApiError, detailFrom, json, request } from './client'

export type PrebookingDetails = {
  payer_id: string
  payer_eligibility_support?: 'NOT_SUPPORTED' | null
  given_name: string
  family_name: string
  birth_date: string
  member_id: string
}

export type PrebookingResult = {
  status: 'active_today' | 'inactive_today' | 'needs_review' | 'payer_rejected'
  message: string
  checked_at: string
  checked_on: string
  payer: string
  check_id: string | null
  coverage_start: string | null
  coverage_end: string | null
}

export const getPrebookingOptions = (query: string) =>
  request<{
    payers: Array<{ id: string; name: string; eligibility_support?: 'NOT_SUPPORTED' }>
  }>(`/api/staff/prebooking-eligibility/options?query=${encodeURIComponent(query)}`)

export const checkPrebookingEligibility = (details: PrebookingDetails) =>
  request<PrebookingResult>('/api/staff/prebooking-eligibility/check', json(details))

export type PrebookingPlan = {
  groups: Array<{
    label: string
    description: string
    selection_mode: 'single' | 'multiple'
    codes: Array<{
      code: string
      label: string
      reason: string
      role: string
      service_type: string | null
      selected_by_default: boolean
      default_units: number
    }>
  }>
  notes: string[]
  message: string
  planning: {
    kind: 'unknown' | 'other' | 'office' | 'emg_ncs'
    source: string
    policy_version?: number | null
    ncs_study_count?: number | null
    question?: string
    assumptions?: string[]
  }
}

export type PrebookingEstimateIdentity = Omit<PrebookingDetails, 'given_name' | 'family_name'>

export type PrebookingEstimateDetails = PrebookingEstimateIdentity & {
  billing_protection?: { status: 'qmb' | 'not_qmb'; reference: string; notes: string } | null
  insurer_text: string
  reason: string
  visit_type: 'new' | 'established' | 'unknown'
  service_date?: string
  network_context_id: string | null
  selected_services: Array<{ code: string; units: number }>
  planning_source?: string | null
  planning_resume_job_id?: string
}

export type PrebookingAccumulator = {
  annual_cents: number | null
  accumulated_cents: number | null
  remaining_cents: number | null
  conflict: boolean
  evidence_ids: string[]
}

export type PrebookingTerms = {
  service_coverage_confirmed?: boolean | null
  service_noncovered_public?: boolean | null
  prospective_public_plan_rule?: {
    sources?: Array<{
      url?: string
      page?: number
      sha256?: string
      variant_sources?: Array<{ url: string; page?: number; sha256: string }>
    }>
  } | null
  copay_cents: number | null
  copay_scope?: 'specialist' | 'office' | 'diagnostic' | 'primary_care' | null
  coinsurance_percent: string | null
  deductible_annual_cents: number | null
  deductible_remaining_cents: number | null
  oop_annual_cents: number | null
  oop_remaining_cents: number | null
  copay_remaining_cents?: number | null
  copay_family_remaining_cents?: number | null
  separate_copay_limit?: boolean | null
  oop_scope?: 'family' | null
  oop_balance_scope?: string | null
  deductible_balance_scope?: string | null
  deductible_applicability: string | null
  deductible_default_source?: string | null
  authorization_signal: string | null
  referral_signal: string | null
  resolved_service_type: string | null
  accumulator_evidence?: Record<
    string,
    Record<string, Record<string, PrebookingAccumulator>>
  > | null
}

export type CollectionDecision =
  | 'insured'
  | 'partial'
  | 'deposit'
  | 'self_pay'
  | 'protected'
  | 'deferred'
  | 'hold'
  | 'pending'
  | 'unavailable'
export type EligibilityVerification =
  'verified_active' | 'verified_inactive' | 'rejected' | 'unverified'

export type MedicareScheduling = {
  medicare_advantage?: {
    insurer: string
    plan_type: string | null
    plan_name: string | null
    network_status: PrebookingEstimate['network_status']
    can_confirm: boolean
  } | null
  medicare_secondary?: {
    primary_payer: string | null
    primary_plan_name?: string | null
    primary_network_status?: 'in_network' | 'out_of_network' | 'unknown' | null
    primary_order_corroborated?: boolean | null
    reason:
      | 'working_aged'
      | 'disability'
      | 'esrd'
      | 'workers_compensation'
      | 'liability'
      | 'other'
      | 'unknown'
  } | null
  status: 'do_not_schedule' | 'verification_required' | 'verified'
  confirmation_token: string | null
}

export type MedicareInsuranceVerification = {
  confirmation_token: string
  verified_in_network: boolean
  msp_reason?: 'working' | 'retired' | 'other_or_unknown'
  msp_other_reason?:
    'esrd' | 'disability' | 'workers_compensation' | 'liability' | 'other' | 'unknown'
  retirement_date?: string | null
  verified_primary_card?: boolean
  verified_coordination?: boolean
  verified_primary_network?: boolean
}

export const confirmPrebookingInsurance = (verification: MedicareInsuranceVerification) =>
  request<{ status: 'verified' }>(
    '/api/staff/prebooking-estimate/confirm-insurance',
    json(verification),
  )

export const prebookingPhases = {
  starting_agent: 'Starting your insurance estimate…',
  searching_records: 'Searching patient records…',
  retrieving_identity: 'Retrieving patient identity…',
  verifying_coverage: 'Verifying insurance coverage…',
  recovering_eligibility: 'Recovering eligibility…',
  checking_secondary_coverage: 'Checking the second insurance policy…',
  checking_transaction_status: 'Checking the payer transaction status…',
  checking_clinic_pricing: 'Checking clinic pricing and contracts…',
  checking_payer_rules: 'Checking applicable payer rules…',
  checking_benefits: 'Checking applicable benefits…',
  calculating_collection: 'Calculating the collection amount…',
}

export type PrebookingPhase = keyof typeof prebookingPhases

export function prebookingCheck<T>(
  path: string,
  payload: object,
  onProgress: (phase: PrebookingPhase) => void,
) {
  return request<T>(
    path,
    {
      ...json(payload),
      headers: { 'Content-Type': 'application/json', Accept: 'application/x-ndjson' },
    },
    {
      timeoutMs: 60_000,
      readBody: async (response) => {
        if (!response.headers.get('content-type')?.includes('application/x-ndjson'))
          return response.json()
        const reader = response.body?.pipeThrough(new TextDecoderStream()).getReader()
        if (!reader) throw new ApiError(502, 'The check response did not arrive.')
        let remainder = ''
        try {
          for (;;) {
            const chunk = await reader.read()
            if (chunk.done) break
            const lines = (remainder + chunk.value).split('\n')
            remainder = lines.pop() ?? ''
            for (const line of lines) {
              if (!line) continue
              const event = JSON.parse(line)
              if ('error' in event)
                throw new ApiError(event.error.status, detailFrom(event.error, 'The check failed.'))
              if ('result' in event) return event.result
              if (Object.hasOwn(prebookingPhases, event.phase)) onProgress(event.phase)
            }
          }
          throw new ApiError(502, 'The check ended before ClinicForce returned a decision.')
        } finally {
          await reader.cancel().catch(() => {})
        }
      },
    },
  )
}

export type PrebookingVisitClassification = {
  requested: PrebookingEstimateDetails['visit_type']
  effective: PrebookingEstimateDetails['visit_type']
  correction?: 'verified_ecw_prior_office_visit' | null
  history_status?: 'unavailable' | null
  selected_services: Array<{ code: string; units: number; modifiers?: string[] }>
}

export type PrebookingEstimate = {
  visit_classification?: PrebookingVisitClassification | null
  recovery_job_id?: string | null
  recovery_pending?: boolean
  eligibility_verification?: EligibilityVerification
  eligibility_recovery?: {
    birth_date?: string
    member_id?: string
    route?: string
    provider?: string
    identity?: string
    discovery?: string
  }
  offer_patient_card?: boolean
  card_recovery?: { link_id: string; url: string } | null
  card_link_retry_token?: string | null
  patient_card_clinic_npi?: string | null
  coverage: Pick<PrebookingResult, 'status' | 'message' | 'coverage_start' | 'coverage_end'>
  payer: string
  payer_route_id?: string | null
  checked_at: string
  checked_on: string
  check_ids: string[]
  patient_given_name: string
  patient_family_name: string
  patient_birth_date: string
  patient_address: {
    line1: string | null
    line2: string | null
    city: string | null
    state: string | null
    postal_code: string | null
    country: string | null
  } | null
  patient_registration?: {
    member_id: string | null
    gender: string | null
    relationship: string | null
    email: string | null
  } | null
  network_status: 'in_network' | 'out_of_network' | 'unknown'
  original_medicare?: boolean
  medicare_scheduling?: MedicareScheduling | null
  booking_readiness?: {
    status: 'ready' | 'verification_required' | 'do_not_schedule'
    reasons: string[]
  } | null
  qmb_protected?: boolean
  deposit_protected?: boolean
  network_evidence: {
    reason?: string
    reason_code?: string
    decision?: string
    source?: string
    product_network_source?: string
  } | null
  plan_name: string | null
  plan_type: 'PPO' | 'HMO' | 'EPO' | 'POS' | null
  benefits: PrebookingTerms | null
  lines: Array<{
    code: string
    units: number
    role: string
    service_type: string | null
    allowed_cents: number | null
    patient_cents: number | null
    modeled_patient_min_cents?: number | null
    modeled_patient_max_cents?: number | null
    rate_source: string | null
    rate_basis?: string | null
    rate_scope_issue?: string | null
    benefits: PrebookingTerms
    issues: string[]
    conditions: string[]
  }>
  allowed_total_cents: number | null
  plan_total_cents: number | null
  patient_min_cents: number | null
  patient_max_cents: number | null
  collection: {
    office_copay_rule?:
      'shared' | 'shared_deductible_unknown' | 'separate' | 'no_office_copay' | 'unresolved' | null
    arrival_action?: 'collect' | 'no_payment' | null
    amount_cents: number | null
    scenario?: {
      services: Array<{ code: string; units: number }>
      rate_basis: 'contracted' | 'reference'
      minimum_cents: number
      maximum_cents: number
    } | null
    decision?: CollectionDecision
    estimated_patient_responsibility_cents?: number | null
    secondary_share_cents?: number | null
    balance_billing_cents?: number | null
    basis: string
    reason: string
    components: {
      copay_cents: number | null
      deductible_cents: number | null
      coinsurance_cents: number | null
      allowed_cap_adjustment_cents: number | null
      oop_adjustment_cents: number | null
    } | null
  }
  place_of_service?: string | null
  coordination_status?: string | null
  payer_call?: {
    name?: string
    phone: string | null
    source?: string
    contact_evidence?: string
    questions?: string[]
    question_impacts?: Array<{ question: string; impact: string }>
    provider_portal?: {
      name: string
      url: string
      instructions: string
      evidence_to_record: string
    } | null
    script: string
  } | null
  payer_answer_verification?: {
    verification_token: string
    deductible: boolean
    out_of_pocket: boolean
    deductible_applies?: boolean
    copay?: boolean
    coinsurance?: boolean
    cost_share_sequence?: boolean
  } | null
  recovery_reason?: string | null
  patient_question?: string | null
  required_patient_identity_fields?: Array<'given_name' | 'family_name'>
  planning_question?: string | null
  planning_resume_job_id?: string | null
  cash_reference?: {
    amount_cents: number
    source: string
    basis: 'clinic_cash_schedule'
    scope: 'full_visit' | 'office_component'
  } | null
  deposit_lines?: Array<{
    code: string
    units: number
    amount_cents: number
    basis: string
    source: string
  }>
  pricing_reference_lines?: PrebookingEstimate['deposit_lines']
  stedi_eligibility_support?: 'NOT_SUPPORTED' | null
  estimate_status: 'priced' | 'conditional' | 'needs_review'
  clinical_order_status?: 'matched' | 'not_established' | null
  planning_provisional?: boolean
  financial_gaps?: string[]
  issues: string[]
  next_steps?: Array<{ why: string; action: string; value_to_check: string }>
}

export const getPrebookingContexts = () =>
  request<{ contexts: Array<{ id: string; label: string }> }>(
    '/api/staff/prebooking-estimate/contexts',
  )

export const planPrebookingServices = (
  reason: string,
  visit_type: PrebookingEstimateDetails['visit_type'],
) => request<PrebookingPlan>('/api/staff/prebooking-estimate/plan', json({ reason, visit_type }))

export const checkPrebookingEstimate = (
  details: PrebookingEstimateDetails,
  onProgress: (phase: PrebookingPhase) => void,
) =>
  prebookingCheck<PrebookingEstimate>('/api/staff/prebooking-estimate/check', details, onProgress)

export const verifyPrebookingPayerAnswers = (answers: {
  verification_token: string
  reference: string
  deductible_remaining_cents?: number
  oop_remaining_cents?: number
  deductible_applies?: boolean
  copay_cents?: number
  coinsurance_basis_points?: number
  cost_share_sequence?: 'deductible_first' | 'copay_first'
}) => request<PrebookingEstimate>('/api/staff/prebooking-estimate/payer-answers', json(answers))

export type PrebookingCardEmailResult = {
  status: 'accepted' | 'unknown' | 'failed' | 'sending'
  recipient: string | null
  link_id: string | null
  detail: string
}

export const requestPrebookingCard = (details: {
  request_id: string
  recipient?: string
  intake_id?: string
}) =>
  request<PrebookingCardEmailResult>(
    '/api/staff/prebooking/request-insurance-card',
    json(details),
    { timeoutMs: 100_000 },
  )

export const getPrebookingCardLink = (linkId: string) =>
  request<{
    status: 'pending' | 'received' | 'revoked' | 'expired'
    intake_id: string | null
  }>(`/api/staff/upload-links/${encodeURIComponent(linkId)}`)

export type PrebookingCardRecoveryStatus = {
  state:
    | 'awaiting_card'
    | 'checking'
    | 'complete'
    | 'card_unavailable'
    | 'card_unverified'
    | 'visit_date_passed'
    | 'review_submission'
    | 'expired'
  result: PrebookingEstimate | null
}

export const getPrebookingCardRecovery = (linkId: string) =>
  request<PrebookingCardRecoveryStatus>(
    `/api/staff/prebooking/card-recovery/${encodeURIComponent(linkId)}`,
  )

export const submitPrebookingIdentity = (
  linkId: string,
  names: Partial<Record<'given_name' | 'family_name', string>>,
) =>
  request<PrebookingCardRecoveryStatus>(
    `/api/staff/prebooking/card-recovery/${encodeURIComponent(linkId)}/identity`,
    json(names),
  )

export type CopayPreview = {
  amount_cents: number
  scope: 'specialist' | 'office' | 'diagnostic'
}

export const getPrebookingRecovery = <T>(jobId: string, portal: boolean) =>
  request<{
    state: 'running' | 'complete'
    result: T | null
    phase?: PrebookingPhase | null
    copay_preview?: CopayPreview | null
  }>(
    `/api/${portal ? 'patient/prebooking' : 'staff/prebooking-estimate'}/recovery/${encodeURIComponent(jobId)}`,
    {},
    { timeoutMs: 15_000 },
  )
