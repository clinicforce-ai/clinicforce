export type CommercialAppointment = { id: string; start: string; status: string; reason: string }

export type MedicareBiopsyReference = {
  basis: 'cms_q4_2026_houston_punch_biopsy'
  source_url: string
  biopsy_allowed_cents: number
  with_em_allowed_cents: number
  biopsy_share_cents: number
  with_em_share_cents: number
  fee_99214_cents: number
  fee_11104_cents: number
  fee_11105_cents: number
  collectable: false
}

export type CptAuthorizationContext = {
  state?: string
  pos?: string
  network?: string
  patient_binding?: string | null
}

export type CignaCardReference = {
  tier1_specialist_copay_cents: number
  nontier1_specialist_copay_cents: number
  in_network_coinsurance_split?: string | null
  specialist_referral_note?: string | null
}

export type CommercialCardCheck = {
  status:
    | 'read'
    | 'matched'
    | 'payer_verified'
    | 'filled_missing'
    | 'conflict'
    | 'unverified'
    | 'not_found'
    | 'multiple_cards'
    | 'unavailable'
  source?: string | null
  reference_only?: boolean
  supplementary_plan?: string
  failure_reason?: string | null
  fields_added?: string[]
  conflicts: string[]
  resolved_conflicts?: string[]
  verified_policy_source?: 'ecw'
  differences: string[]
  alternative_supported?: boolean
  independent_ecw_check?: boolean
  payer_response_match?: boolean
  payer_comparison?: { ecw: string; card: string }
  office_copay_cents?: number
  office_visit_copay_pair?: string
  provider_service_phone?: string
  cigna_card_reference?: CignaCardReference
  patient_name_matches?: boolean
  cms_plan_id?: string
  plan_name?: string
  published_office_copay_cents?: number
  published_inn_specialist_copay_cents?: number
  published_oon_specialist_copay_cents?: number
  published_oon_source_url?: string
}

export type BillingProtection = {
  source?: 'CMS HETS' | 'Stedi'
  status?: 'qmb' | 'not_qmb'
  reference?: string
  verified_at?: string
}

export type CombinedEmgPlan = {
  amount_cents: number
  patient_share_cents: number
  office_copay_cents: number
  diagnostic_allowed_cents: number
  diagnostic_coinsurance_cents: number
  coinsurance_percent: string
  total_allowed_cents: number
  payments_cents: number
  basis: 'office_copay_plus_emg_coinsurance'
  assumptions: string[]
}

export type PrevisitIdentity = {
  status: 'matched' | 'warning' | 'review' | 'reconciled'
  match_version?: number
  reconciliation_rule?: string | null
  missing_fields?: string[]
  message?: string
  binding: string | null
  can_confirm: boolean
  differences: Array<{ field: string; ecw: string; payer: string }>
  policy_differences?: Array<{ field: string; ecw: string; payer: string }>
  evidence?: { reference: string; verified_at: string }
}

export type BillingNote = {
  kind: 'no_collection' | 'office_copay' | 'self_pay'
  amount_cents?: number
  source: string
  updated_at: string
  text: string
}

export type RequirementEvidence = {
  status: 'Required' | 'Not required' | 'Verification required'
  reason: string
  verify_url?: string
  verification?: string
  contact?: string
  approval_status?: string
  referral_obtained?: 'YES' | 'NO' | 'UNKNOWN' | 'NOT APPLICABLE'
  pa_approval?: 'APPROVED' | 'PENDING' | 'DENIED' | 'EXPIRED' | 'UNVERIFIED' | 'NOT APPLICABLE'
  member_specific_check?: boolean
  applicable_scope?: {
    payer_product?: string
    codes?: string[]
    service_categories?: string[]
    units_by_code?: Record<string, number | null | undefined>
    indication?: string | null
    diagnoses?: unknown
    network_tier?: string
    rendering_npi?: string
    billing_npi?: string
    tin?: string
    location_id?: string
    place_of_service?: string
    service_date?: string
  }
  approval_reference?: string
  approval_verified_at?: string
  sources: Array<{
    label?: string
    filename?: string
    page?: number
    document_id?: string
    url?: string
    source_type?: string
    source_version?: string
    effective_from?: string
    effective_to?: string
    verified_at?: string
  }>
}

export type CollectionGuidance = {
  billing_note?: BillingNote
  amount_cents: number | null
  estimated_balance_cents?: number
  check_in_collection_cents?: number
  check_in_decision?: 'inactive_policy_hold' | 'inactive_policy_self_pay_recommended'
  self_pay_recommendation?: { amount_cents: number; source: 'practice_cash_schedule' }
  scope?: 'office_only' | 'injection_only'
  office_only_line_id?: string
  unresolved_service_issues?: string[]
  office_visit_copay_advance?: { amount_cents: number; source: 'selected_office_benefit' } | null
  payer_reported_office_copay_cents?: number
  copay_type?: string
  visit_copay_evidence?: {
    amount_cents: number
    copay_cents: number
    evidence_ids: string[]
    payments_cents: number
    scope: 'selected_service' | 'office_encounter'
  }
  payer_response_date?: string
  potential_office_collection?: {
    amount_cents: number
    copay_cents: number
    allowed_cents: number | null
    oop_remaining_cents: number | null
    separate_copay_remaining_cents?: number | null
    verified_payments_cents: number
    office_code: string
    other_codes: string[]
    source: string
    issues: Array<{
      code: string
      field?: string
      ecw?: string
      payer?: string
      office_code?: string
      reported_cpt?: string
      expected_code?: string
      description?: string
      codes?: string[]
      services?: Array<{ code: string; description: string }>
      selection_status?: string
      end?: string
      detail?: string
    }>
  }
  reference_total_cents?: number
  bluecard_family_deposit?: {
    amount_cents: number
    reference_total_cents: number
    clinic_fee_reference_cents: number
    deductible_cents: number
    coinsurance_cents: number
    coinsurance_percent: string
  }
  assumed_coinsurance_percent?: string
  assumed_gross_coinsurance_cents?: number
  assumed_copay_cents?: number
  clinic_fee_reference_cents?: number
  primary_secondary_copay?: boolean
  primary_medicare_share_cents?: number
  reference_fee_cents?: number
  reference_lines?: Array<{
    code: string
    allowed_cents: number
    primary_coinsurance_cents: number
    assumed_units: number
    source?: 'public_cms_q4_houston' | 'clinic_approved_medicare'
  }>
  source?: string
  office_alternative_coinsurance_percent?: string
  range_min_cents?: number | null
  range_max_cents?: number | null
  status: string
  basis: string
  integrity_error?: 'patient_total_mismatch' | 'line_amount_mismatch' | 'collection_amount_mismatch'
  reason: string
  unresolved_collection_reason?: string
  patient_message: string
  assumptions: string[]
  patient_actions: string[]
  policy_setup_required?: boolean
  positive_advance_policy_missing?: boolean
  diagnostic_copay_reference_cents?: number
  published_copay_policy_missing?: boolean
  unconfirmed_zero_oop?: boolean
  deferred_supported_share?: boolean
  collection_rule?: { mode: string; reference: string; approved_at?: string }
  network: string
  network_source?: string
  requirement_sources?: { referral?: string; authorization?: string }
  requirements: { referral: string; authorization: string }
  services: Array<{
    id: string
    code: string
    benefit: string
    benefit_source?: string | null
    patient_cents: number | null
    oop_remaining_cents?: number | null
    oop_balance_scope?: 'family_fallback' | null
    copay_cents?: number | null
    coinsurance_percent?: string | null
    deductible_remaining_cents?: number | null
    deductible_balance_scope?: 'family_fallback' | null
    deductible_annual_cents?: number | null
    deductible_applicability?: 'DOES_NOT_APPLY' | 'APPLIES' | 'ALREADY_MET' | 'UNKNOWN'
    selected_benefit_ids: string[]
  }>
}
