import { json, request } from './client'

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
    question?: string
    assumptions?: string[]
  }
}

export type PrebookingEstimateDetails = PrebookingDetails & {
  billing_protection?: { status: 'qmb' | 'not_qmb'; reference: string; notes: string } | null
  insurer_text: string
  reason: string
  visit_type: 'new' | 'established' | 'unknown'
  service_date: string | null
  network_context_id: string | null
  relationship: 'self' | 'dependent'
  subscriber_given_name: string
  subscriber_family_name: string
  subscriber_birth_date: string | null
  selected_services: Array<{ code: string; units: number }>
  planning_source?: string | null
}

export function prebookingEstimateRequest({
  details,
  billingProtection,
  insurerText,
  reason,
  visitType,
  contextId,
  selected,
  planningSource,
  discovery,
}: {
  details: PrebookingDetails
  billingProtection: PrebookingEstimateDetails['billing_protection']
  insurerText: string
  reason: string
  visitType: PrebookingEstimateDetails['visit_type']
  contextId: string
  selected: Record<string, number>
  planningSource: string
  discovery?: PrebookingDiscovery
}): PrebookingEstimateDetails {
  return {
    ...details,
    billing_protection: billingProtection,
    insurer_text: insurerText,
    reason,
    visit_type: visitType,
    service_date: null,
    network_context_id: contextId || null,
    relationship: discovery?.relationship === 'dependent' ? 'dependent' : 'self',
    subscriber_given_name: discovery?.subscriber_given_name || '',
    subscriber_family_name: discovery?.subscriber_family_name || '',
    subscriber_birth_date: discovery?.subscriber_birth_date || null,
    selected_services: Object.entries(selected).map(([code, units]) => ({ code, units })),
    planning_source: planningSource,
  }
}

export type PrebookingTerms = {
  copay_cents: number | null
  coinsurance_percent: string | null
  deductible_annual_cents: number | null
  deductible_remaining_cents: number | null
  oop_annual_cents: number | null
  oop_remaining_cents: number | null
  deductible_applicability: string | null
  authorization_signal: string | null
  referral_signal: string | null
  resolved_service_type: string | null
}

export type PrebookingEstimate = {
  coverage: Pick<PrebookingResult, 'status' | 'message' | 'coverage_start' | 'coverage_end'>
  payer: string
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
    rate_source: string | null
    benefits: PrebookingTerms
    issues: string[]
    conditions: string[]
  }>
  allowed_total_cents: number | null
  plan_total_cents: number | null
  patient_min_cents: number | null
  patient_max_cents: number | null
  collection: {
    amount_cents: number | null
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
    basis:
      | 'clinic_cash_schedule'
      | 'medicare_fee_benchmark'
      | 'payer_fee_benchmark'
      | 'clinic_minimum_deposit'
    source: string
  }>
  stedi_eligibility_support?: 'NOT_SUPPORTED' | null
  estimate_status: 'priced' | 'conditional' | 'needs_review'
  planning_provisional?: boolean
  issues: string[]
  next_steps?: Array<{ why: string; action: string; value_to_check: string }>
}

export const getPrebookingContexts = () =>
  request<{ contexts: Array<{ id: string; label: string }> }>(
    '/api/staff/prebooking-estimate/contexts',
  )

export type PrebookingDiscovery = {
  status: 'matched' | 'no_match' | 'multiple' | 'pending' | 'unavailable'
  message: string
  discovery_id?: string | null
  payer_id?: string | null
  payer_name?: string | null
  member_id?: string | null
  relationship?: 'self' | 'dependent' | null
  subscriber_given_name?: string | null
  subscriber_family_name?: string | null
  subscriber_birth_date?: string | null
  payer_eligibility_support?: 'NOT_SUPPORTED' | null
}

export const discoverPrebookingInsurance = (details: {
  given_name: string
  family_name: string
  birth_date: string
  member_id: string
  service_date: string | null
  network_context_id: string | null
  discovery_id?: string | null
}) => request<PrebookingDiscovery>('/api/staff/prebooking-estimate/discover', json(details))

export const planPrebookingServices = (
  reason: string,
  visit_type: PrebookingEstimateDetails['visit_type'],
) => request<PrebookingPlan>('/api/staff/prebooking-estimate/plan', json({ reason, visit_type }))

export const checkPrebookingEstimate = (details: PrebookingEstimateDetails) =>
  request<PrebookingEstimate>('/api/staff/prebooking-estimate/check', json(details))

export type PrebookingRecovery = {
  status: 'matched' | 'unresolved' | 'unavailable'
  check_id?: string | null
  error_codes?: string[]
  given_name?: string | null
  family_name?: string | null
  message: string
}

export const checkPrebookingRecovery = (
  details: PrebookingDetails & {
    variant: 'full' | 'without_member' | 'without_birth_date'
  },
) =>
  request<PrebookingRecovery>(
    '/api/staff/prebooking-estimate/recovery-check',
    json({
      payer_id: details.payer_id,
      given_name: details.given_name,
      family_name: details.family_name,
      birth_date: details.birth_date,
      member_id: details.member_id,
      variant: details.variant,
    }),
  )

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
