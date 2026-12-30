import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import { aetnaAssumedArrivalAmount } from './aetnaAssumedArrivalAmount'
import { stediOfficeAdvance } from './arrivalEvidence'

type CoveragePolicyInput = {
  result: PrevisitEstimate | null
  tooEarly: boolean
  readOnly: boolean
  busy: string | null
  failureKind?: string
  candidateStatus?: string
  patientBenefitsBound: boolean
}

// These labels also determine the color of the coverage badge.
const labels = {
  active: 'Coverage active',
  provisionalCopay: 'Active payer benefits · provisional office copay',
  aetnaAssumedDate: 'Aetna coverage active · clinic date assumption',
  aetnaZeroCheckIn: 'Aetna office benefits · $0 check-in',
  earlierBenefits: 'Payer benefits dated earlier than visit',
  unconfirmedAetna: 'eCW Aetna policy active · visit benefits unconfirmed',
  blockedMedicare: 'Medicare access blocked · coverage unverified',
}

const checkInProgress = 'Coverage check in progress'
const coverageNotFound = 'Coverage not found electronically'
const identityMismatch = 'Payer benefits returned · patient identity differs'
const expiredPolicy = 'Returned policy expired'

// The first matching rule wins. Visit timing and specific payer decisions
// take precedence over discovery results and general benefit messages.
export function coveragePolicyStatus(input: CoveragePolicyInput): string {
  const { result, tooEarly, busy, readOnly, patientBenefitsBound } = input

  if (tooEarly) return 'Check closer to visit'

  if (result) {
    const payerStatus = specificPayerStatus(result)
    if (payerStatus) return payerStatus

    if (patientBenefitsBound && hasProvisionalOfficeCopay(result)) {
      return labels.provisionalCopay
    }

    if (result.reference_only && result.reference_benefits?.active === true) {
      return 'Aetna coverage active'
    }

    const recoveryStatus = policySearchStatus(result, readOnly, patientBenefitsBound)
    if (recoveryStatus) return recoveryStatus

    const benefitStatus = payerBenefitStatus(result, patientBenefitsBound)
    if (benefitStatus) return benefitStatus
  }

  if (input.candidateStatus === 'EXPIRED') return expiredPolicy
  if (input.candidateStatus === 'INACTIVE') return 'Returned policy inactive'
  if (input.candidateStatus === 'FUTURE') return 'Returned coverage starts after this visit'

  return fallbackStatus(result, input.failureKind, busy)
}

function specificPayerStatus(result: PrevisitEstimate): string | undefined {
  const { payment_mode, payer, insurance_hints, insurance_diagnosis } = result
  const decision = result.collection_guidance?.check_in_decision
  const failure = result.eligibility_failure
  const active = result.benefits?.active

  if (
    payment_mode === 'cash' &&
    !payer &&
    !insurance_hints?.length &&
    insurance_diagnosis?.reasonCodes.includes('ECW_UPSTREAM_NO_COVERAGE')
  ) {
    return 'No eCW insurance on file · Self Pay'
  }

  if (decision === 'inactive_policy_self_pay_recommended') {
    return 'Payer policy inactive for visit · self-pay recommended'
  }
  if (decision === 'inactive_policy_hold') {
    return 'Payer policy inactive for visit'
  }

  if (
    failure?.kind === 'payer_routing_unresolved' &&
    active == null &&
    result.recovery?.outcome === 'review_needed'
  ) {
    return 'Payer not identified · coverage unverified'
  }

  if (failure?.kind === 'cms_us_ip_restriction' && active !== true) {
    return labels.blockedMedicare
  }

  if (aetnaAssumedArrivalAmount(result) != null) {
    return labels.aetnaAssumedDate
  }

  if (active !== true && failure?.codes?.length === 1 && failure.codes[0] === '62') {
    return 'Payer date window · recheck in visit month'
  }

  if (
    active !== true &&
    result.ecw_coverage_active &&
    result.collection_guidance?.collection_rule?.reference === 'NMCT Aetna EMG no-advance rule'
  ) {
    return labels.unconfirmedAetna
  }
}

function hasProvisionalOfficeCopay(result: PrevisitEstimate): boolean {
  const benefits = result.benefits
  if (benefits?.active !== true || benefits.service_date_matches !== false) return false
  if (benefits.coverage_status_conflict || benefits.coverage_dates_invalid) return false
  if (benefits.historical_only || benefits.source_errors?.length) return false

  return stediOfficeAdvance(result)
}

function policySearchStatus(
  result: PrevisitEstimate,
  readOnly: boolean,
  patientBenefitsBound: boolean,
): string | undefined {
  const { recovery, benefits, coverage_status } = result
  if (!recovery) return

  const hasActiveBenefits = benefits?.active === true
  if (recovery.state === 'pending') {
    if (readOnly) {
      if (hasActiveBenefits) return 'Payer benefits returned · policy search was pending'
      return 'Coverage check was pending'
    }
    if (hasActiveBenefits) return 'Payer benefits returned · policy search in progress'
    return checkInProgress
  }

  if (recovery.state === 'indeterminate') {
    if (hasActiveBenefits) return 'Payer benefits returned · policy search outcome unknown'
    return 'Coverage check outcome unknown'
  }

  if (recovery.reason_code === 'multiple_active_policies') {
    if (result.coordination?.status === 'primacy_reported') {
      return 'Stedi COB reports payer roles · reconcile policies'
    }
    if (hasActiveBenefits && benefits.service_date_matches !== false && patientBenefitsBound) {
      return `${result.payer || 'Selected payer'} coverage active · payer order unverified`
    }
    return 'Multiple active policies · payer order unknown'
  }

  if (recovery.reason_code === 'same_policy_evidence_conflict') {
    if (hasActiveBenefits) return 'Payer benefits returned · policy evidence conflicts'
    return 'Policy evidence conflicts'
  }

  if (
    recovery.state === 'complete' &&
    recovery.outcome === 'no_match' &&
    coverage_status !== 'VERIFIED'
  ) {
    if (hasActiveBenefits) {
      if (result.identity?.status === 'review') return identityMismatch
      return 'Payer benefits returned · policy match unresolved'
    }
    if (coverage_status !== 'NOT_FOUND') return 'No matching policy found in discovery'
    if (result.eligibility_failure?.codes?.includes('71')) {
      return `${result.payer || 'Payer'} eligibility rejected · subscriber birth date`
    }
    return coverageNotFound
  }

  if (recovery.state === 'rejected' || recovery.outcome === 'not_available') {
    if (hasActiveBenefits) return 'Payer benefits returned · policy search could not complete'
    return 'Coverage check could not complete'
  }
}

function payerBenefitStatus(
  result: PrevisitEstimate,
  patientBenefitsBound: boolean,
): string | undefined {
  const { benefits } = result
  if (result.payment_mode === 'cash' && result.cash_fallback) {
    if (result.insurance_diagnosis?.eligibilityStatus === 'BENEFITS_VERIFIED') return labels.active
    return 'Payer benefits unresolved · cash option'
  }

  if (benefits?.active === true && !patientBenefitsBound) {
    if (result.identity?.status === 'review') return identityMismatch
    return 'Payer benefits returned · patient match missing'
  }

  if (
    result.collection_guidance?.collection_rule?.mode === 'aetna_office_individual_oop_deferral'
  ) {
    return labels.aetnaZeroCheckIn
  }

  if (benefits?.service_date_matches === false) return labels.earlierBenefits
  if (benefits?.active === true) return labels.active
  if (benefits?.coverage_evidence?.status === 'EXPIRED') return expiredPolicy
  if (benefits?.coverage_evidence?.status === 'FUTURE') return 'Coverage starts after this visit'
  if (benefits?.active === false) return 'Coverage inactive'
}

function fallbackStatus(
  result: PrevisitEstimate | null,
  failureKind: string | undefined,
  busy: string | null,
): string {
  if (result?.coverage_status === 'NOT_FOUND') return coverageNotFound
  if (result?.coverage_status === 'REVIEW_REQUIRED') return 'Policy review pending'
  if (result?.ecw_coverage_active) return 'eCW policy · payer check needed'
  if (failureKind === 'provider_enrollment') return 'Clinic payer access missing'
  if (result?.identity?.status === 'review') return 'Policy details differ'
  if (result?.cash_fallback) return 'Payer check needed'
  if (result) return 'Payer check incomplete'
  if (busy === 'estimate') return checkInProgress
  return 'Coverage not checked'
}

export function coveragePolicyTone({
  policyStatus,
  result,
  tooEarly,
  failureKind,
  referenceActive,
}: {
  policyStatus: string
  result: PrevisitEstimate | null
  tooEarly: boolean
  failureKind?: string
  referenceActive: boolean
}) {
  if (
    referenceActive ||
    policyStatus === labels.provisionalCopay ||
    policyStatus === labels.aetnaAssumedDate ||
    policyStatus === labels.active ||
    policyStatus === labels.aetnaZeroCheckIn
  ) {
    return 'is-confirmed'
  }

  if (
    policyStatus === labels.earlierBenefits ||
    policyStatus === labels.unconfirmedAetna ||
    policyStatus === labels.blockedMedicare
  ) {
    return 'is-review'
  }

  if (
    !result ||
    tooEarly ||
    result.recovery?.state === 'pending' ||
    failureKind === 'provider_enrollment' ||
    (result.payment_mode === 'cash' && !result.cash_fallback)
  ) {
    return ''
  }

  return 'is-missing'
}
