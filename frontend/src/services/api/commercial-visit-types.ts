import type { CommercialAppointment } from './commercial-common'
import type { PrevisitEstimate } from './commercial-previsit'

export type CignaPriceResolution = {
  planned_cpt: string | null
  telehealth_rate_cents: number | null
  payer_category_fee_cents: number | null
  office_reference_cents: number | null
  cash_reference_cents: number | null
  cash_setting_confirmed: boolean
  missing: string[]
  contact: { phone: string; source_url: string; questions: string[] }
}

export type PayerCallResolution = {
  payer: string
  planned_cpts: string[]
  place_of_service: string | null
  missing: string[]
  contact: {
    phone: string | null
    source: 'patient_card' | 'payer_official' | 'clinic_payer_contact_research' | 'unavailable'
    source_label: string
    source_url?: string
  }
  questions: string[]
}

export type EligibilityTiming = {
  status: string
  appointment_date: string
  check_from: string
  message: string
}

export type AetnaOfficePlanning = {
  status: 'planning_only'
  code: string
  allowed_cents: number
  copay_cents?: number
  plan_share_cents?: number
  deductible_remaining_cents: number
  oop_remaining_cents: number
  coinsurance_percent: string | null
  deductible_applies_cents: number
  deductible_waived_cents: number
  gross_coinsurance_cents?: number
  coinsurance_scope?: 'in_person_office' | 'telemedicine_reference'
  payer_response_date: string
  service_date: string
  rate_source?: string | null
  collectable: false
}

export type FeeProxyBasis =
  | 'bcbstx_fee_proxy'
  | 'bcbstx_bluecard_mri_proxy'
  | 'bcbstx_uhc_in_network_fee_proxy'
  | 'bcbstx_uhc_choice_plus_fee_proxy'
  | 'bcbstx_uhc_dsnp_office_proxy'
  | 'bcbstx_cigna_fee_proxy'
  | 'cigna_clinic_fee_quote'

export type TemporaryRateReference = {
  source: string
  message: string
  complete: boolean
  lines: Array<{
    id?: string
    code: string
    units?: number
    modifiers?: string[]
    unit_reference_cents: number
    source_reference: string
  }>
  alternatives?: Array<{
    id?: string
    code: string
    units?: number
    modifiers?: string[]
    unit_reference_cents: number
    source_reference: string
  }>
}

export type CignaOfficeFeeScenarios = {
  basis: 'bcbstx_cigna_family_only_office'
  status: 'conditional'
  deductible_remaining_cents: number
  oop_remaining_cents: number
  coinsurance_percent: string
  message: string
  lines: Array<{
    code: string
    selected: boolean
    fee_reference_cents: number
    deductible_cents: number
    coinsurance_cents: number
    patient_share_cents: number
  }>
}

export type EcwEligibilityReference = {
  source: string
  report_date: string
  service_date: string
  individual_oop_annual_cents: number
  individual_oop_remaining_cents: number
  family_oop_annual_cents: number
  family_oop_remaining_cents: number
}

export type UhcBiopsyCollectionTarget = {
  basis: 'bcbstx_uhc_biopsy_deductible_target'
  status: 'provisional'
  amount_cents: number
  reference_cents: number
  oop_remaining_cents: number
  included_codes: string[]
  pending_codes: string[]
  assumption: 'full_deductible_applies'
  rate_source?: string
  message: string
}

export type AetnaDiagnosticReference = {
  copay_application?: 'visit'
  estimated_allowed_cents: number
  copay_cents: number
  deductible_cents: number
  coinsurance_cents: number
  coinsurance_percent: string
  oop_reduction_cents: number
  oop_remaining_cents: number
  patient_share_cents: number
  payer_share_cents: number
  benefit_source: { label: string; url: string; effective_from: string; effective_to: string }
  message: string
}

export type CommercialPastVisit = CommercialAppointment & {
  date: string
  visit_type: string
  coded_services: string[]
  saved_estimate: {
    created_at?: string
    allowed_cents?: number | null
    patient_cents?: number | null
    plan_cents?: number | null
    disclaimer?: string | null
  } | null
}

export type VisitCode = {
  id?: string
  code: string
  source: string
  description?: string
  units?: number | string | null
  modifiers?: string[]
  service_family?: string
  service_role?: string
  benefit_service_types?: string[]
  service_group?: 'visit' | 'nerve' | 'muscle' | 'other'
  catalogue_version?: number
  unit_allowed_cents?: number | null
  unit_cash_cents?: number | null
  allowed_basis?:
    | 'clinic_contract'
    | 'payer_out_of_network'
    | 'medicare_fee_schedule'
    | 'aetna_fee_schedule'
    | 'payer_fee_schedule'
    | 'bcbstx_rate_fallback'
  rate_source?: string
}

export type PayerAllowanceSummary = Record<
  string,
  {
    unit_allowed_cents?: number
    channel?: string
    reference?: string
    valid_through?: string
    verified_at?: string
  }
>

type VisitRequirement = {
  required: string
  status: string
  cleared: boolean
  reference?: string
  verified_at?: string
  verified_by?: string
  valid_to?: string
}

export type VisitPricedLine = VisitCode & {
  id: string
  allowed_cents?: number | null
  unit_allowed_cents?: number | null
  allowed_basis?:
    | 'clinic_contract'
    | 'payer_out_of_network'
    | 'medicare_fee_schedule'
    | 'aetna_fee_schedule'
    | 'payer_fee_schedule'
    | 'bcbstx_rate_fallback'
  cash_cents?: number | null
  cash_source?: string
  cash_rule?: { locator?: string; document_id?: string }
  cash_included?: boolean
  benefit_verification?: {
    reference: string
    notes: string
    verified_by: string
    verified_at: string
    valid_from: string
    valid_to: string
  } | null
  rate_source: string
  rate_version?: string
  rate_row_number?: number | null
  rate_effective_from?: string
  rate_resolution?: {
    status: 'RESOLVED' | 'RATE_UNAVAILABLE' | 'RATE_CONFLICT'
    matched_candidate_count: number
    source_checked: string
    provider_network_verified: boolean
  }
  benefit_source?: string | null
  benefit_basis: string
  issues: string[]
  conditions?: string[]
  benefits: NonNullable<PrevisitEstimate['benefits']> & {
    copay_period?: string
    benefit_label?: string
    benefit_summary?: string
    visits_remaining?: number
    deductible_applies?: boolean
    deductible_default_source?:
      'clinic_in_network_policy' | 'bcbstx_heritage_family_deductible' | null
    copay_id?: string | null
    coinsurance_id?: string | null
    deductible_id?: string | null
    deductible_balance_scope?: 'family_fallback'
    deductible_annual_id?: string | null
    oop_id?: string | null
    oop_balance_scope?: 'family_fallback'
    deductible_applicability_ids?: string[]
    policy_evidence?: { title: string; url: string; section: string }
    requirements: { referral: VisitRequirement; authorization: VisitRequirement }
  }
  calculation: null | {
    cost_share?: string
    allowed_cents: number
    patient_cents: number
    plan_cents: number
    deductible_cents: number
    copay_cents: number
    coinsurance_base_cents?: number
    coinsurance_percent?: string | null
    coinsurance_cents: number
    full_deductible_cost_share_invariant?: boolean
    allowed_cap_adjustment_cents?: number
    oop_adjustment_cents: number
  }
}

export type VisitReview = {
  refresh_context?: boolean
  botox?: BotoxReview
  billing_protection?: {
    status: 'qmb' | 'not_qmb'
    reference: string
    notes: string
  }
  emg_required?: boolean
  separate_em_planned?: boolean
  identity_confirmation?: { binding: string; reference: string; notes: string }
  product_mapping?: {
    reference: string
    notes: string
    valid_from: string
    valid_to: string
    contract_product?: string
    rate_plan_matcher?: string
    network_identifiers?: string[]
  }
  payment_mode?: 'cash' | 'insurance'
  cash_visit_quote?: { amount_cents: number; reason: string }
  clear_cash_visit_quote?: boolean
  cash_selection?: string
  selected_ids?: string[]
  confirmed_units?: Record<string, number>
  confirmed_modifiers?: Record<string, string[]>
  payer_allowance?: {
    line_id: string
    unit_allowed_cents: number
    channel: 'payer_portal' | 'payer_phone' | 'payer_document'
    reference: string
    valid_through: string
  }
  clear_payer_allowance_line_id?: string
  payments_received_cents?: number
  payment_reference?: string
  verification?: {
    line_id: string
    kind: 'referral' | 'authorization' | 'benefits'
    status: string
    reference: string
    notes: string
    valid_from: string
    valid_to: string
    units: number
    selected_ids?: string[]
    service_type_code?: string
    cost_share?: string
    deductible_applies?: boolean
  }
}

export type BotoxReview = {
  evidence_reference?: string
  modifier_reference?: string
  indication?: string
  anatomical_region?: string
  encounter_status?: 'planned' | 'performed'
  brand?: 'Botox' | 'other' | 'unknown'
  supply_source?: 'clinic' | 'specialty_pharmacy' | 'unknown'
  planned_units?: number
  administered_units?: number
  discarded_units?: number
  separate_em_documented?: boolean
}

export type ClaimCollection = {
  status: 'estimated' | 'adjudicated'
  source: 'inferred_from_paid_claim' | 'adjudicated_835'
  code: string
  units: number
  submitted_cents: number
  insurer_paid_cents: number
  allowed_cents: number
  allowed_confirmed: boolean
  patient_share_cents: number
  payments_verified_cents: number
  amount_cents: number
  copay_cents: number
  coinsurance_percent: string
  deductible_remaining_cents: number | null
  oop_remaining_cents: number | null
  benefits_checked_at: string
  reason: string
}

export type VisitFinancials = {
  source: string
  checked_at: string
  status: string
  partial: boolean
  message: string
  transactions_checked: number
  claim_collection?: ClaimCollection | null
  lines: Array<{
    transaction_id: string
    claim_reference?: string
    line_index: number
    claim_status?: string
    code: string
    modifiers: string[]
    service_date?: string
    payer?: string
    allowed_cents: number | null
    insurer_paid_cents: number | null
    patient_responsibility_cents: number | null
    source: string
    received_at: string
  }>
}
export type BotoxPreview = {
  status: 'provisional'
  code: string
  units: number
  allowed_cents: number
  coinsurance_percent: string
  family_deductible_remaining_cents: number
  family_oop_remaining_cents: number
  patient_share_cents: number
  rate_source: string
  benefit_source: string
}
export type StediPlanDetails = {
  names?: string[]
  medicare_ppo_evidence?: string | null
  medicare_hmo_evidence?: string | null
  supplementary_names?: string[]
  network_names?: string[]
  identified_product?: string | null
  product_evidence?: Record<string, string> | null
  plan_number?: string
  group_number?: string
  group_name?: string | null
  response_payer_name?: string | null
  verification_payer?: { name: string; payer_id: string; evidence_path: string } | null
  source?: string
}

export type VisitServicePlan = {
  kind: string
  groups: Array<{
    id: string
    label: string
    description: string
    selection_mode: string
    role: string
    ids: string[]
  }>
  recommended_ids: string[]
  recommendation_basis: string
  history_count: number
  selection_source?: string
  method?: string
  assumptions?: string[]
  recommended_units?: Record<string, number>
  llm_replan_required?: boolean
}

export type VisitFeeEstimate = {
  lines: {
    id: string
    code: string
    units: number
    source: string
    fee_cents: number
    percent: string
    coinsurance_cents: number
  }[]
  fee_cents: number
  coinsurance_cents: number
  patient_share_cents: number
  payments_cents: number
  remaining_cents: number
  oop_reduction_cents: number
  date_unconfirmed: boolean
  oop_unconfirmed: boolean
}
