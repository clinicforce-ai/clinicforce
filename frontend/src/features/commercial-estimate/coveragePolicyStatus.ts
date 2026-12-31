import { stediOfficeAdvance } from './arrivalEvidence'
import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import { aetnaAssumedArrivalAmount } from './aetnaAssumedArrivalAmount'

export function coveragePolicyStatus({
  result,
  tooEarly,
  readOnly,
  busy,
  failureKind,
  candidateStatus,
  patientBenefitsBound,
}: {
  result: PrevisitEstimate | null
  tooEarly: boolean
  readOnly: boolean
  busy: string | null
  failureKind?: string
  candidateStatus?: string
  patientBenefitsBound: boolean
}) {
  if (!tooEarly && result?.recovery?.reason_code === 'expired_policy')
    return result.payment_mode === 'cash' ? 'Coverage expired · Self-pay' : 'Coverage expired'
  if (
    !tooEarly &&
    result?.ecw_coverage_active &&
    result.eligibility_failure?.kind === 'multiple_cards' &&
    result.benefits?.active == null &&
    !result.benefit_source
  )
    return `${result.payer || 'eCW policy'} on file · card review needed`
  if (
    !tooEarly &&
    result?.payment_mode === 'cash' &&
    !result.payer &&
    !result.insurance_hints?.length &&
    result.insurance_diagnosis?.reasonCodes.includes('ECW_UPSTREAM_NO_COVERAGE')
  )
    return 'No eCW insurance on file · Self Pay'
  if (
    !tooEarly &&
    result?.collection_guidance?.check_in_decision === 'inactive_policy_self_pay_recommended'
  )
    return 'Payer policy inactive for visit · self-pay recommended'
  if (!tooEarly && result?.collection_guidance?.check_in_decision === 'inactive_policy_hold')
    return 'Payer policy inactive for visit'
  if (
    !tooEarly &&
    result?.eligibility_failure?.kind === 'payer_routing_unresolved' &&
    result.benefits?.active == null &&
    result.recovery?.outcome === 'review_needed'
  )
    return 'Payer not identified · coverage unverified'
  if (
    !tooEarly &&
    result?.eligibility_failure?.kind === 'cms_us_ip_restriction' &&
    result.benefits?.active !== true
  )
    return 'Medicare access blocked · coverage unverified'
  if (
    !tooEarly &&
    result?.benefits?.active !== true &&
    result?.eligibility_failure?.codes?.includes('72') &&
    !result.eligibility_failure.codes.includes('71')
  )
    return `${result.payer || 'Payer'} eligibility rejected · member ID`
  if (!tooEarly && aetnaAssumedArrivalAmount(result) != null)
    return 'Aetna coverage active · clinic date assumption'
  if (
    !tooEarly &&
    result?.benefits?.active !== true &&
    result?.eligibility_failure?.codes?.length === 1 &&
    result.eligibility_failure.codes[0] === '62'
  )
    return /-(01|02)$/.test(result.service_date ?? '')
      ? 'Payer date window · staff review'
      : 'Payer date window · recheck in visit month'
  if (
    !tooEarly &&
    result?.ecw_coverage_active &&
    result.collection_guidance?.collection_rule?.reference === 'NMCT Aetna EMG no-advance rule' &&
    result.benefits?.active !== true
  )
    return 'eCW Aetna policy active · visit benefits unconfirmed'
  if (
    !tooEarly &&
    result?.collection_guidance?.collection_rule?.reference ===
      'Booked Original Medicare identifier recovery hold'
  )
    return 'eCW Medicare Part B on file · member identifier rejected'
  const benefits = result?.benefits
  if (
    !tooEarly &&
    patientBenefitsBound &&
    benefits?.active === true &&
    !benefits.coverage_status_conflict &&
    !benefits.coverage_dates_invalid &&
    !benefits.historical_only &&
    !benefits.source_errors?.length &&
    benefits.service_date_matches === false &&
    stediOfficeAdvance(result)
  )
    return 'Active payer benefits · provisional office copay'
  const policyStatus = tooEarly
    ? 'Check closer to visit'
    : result?.reference_only && result.reference_benefits?.active === true
      ? 'Aetna coverage active'
      : result?.recovery?.state === 'pending'
        ? readOnly
          ? benefits?.active === true
            ? 'Payer benefits returned · policy search was pending'
            : 'Coverage check was pending'
          : benefits?.active === true
            ? 'Payer benefits returned · policy search in progress'
            : 'Coverage check in progress'
        : result?.recovery?.state === 'indeterminate'
          ? benefits?.active === true
            ? 'Payer benefits returned · policy search outcome unknown'
            : 'Coverage check outcome unknown'
          : result?.recovery?.reason_code === 'multiple_active_policies'
            ? result?.coordination?.status === 'primacy_reported'
              ? 'Stedi COB reports payer roles · reconcile policies'
              : benefits?.active === true &&
                  benefits.service_date_matches !== false &&
                  patientBenefitsBound
                ? `${result.payer || 'Selected payer'} coverage active · payer order unverified`
                : 'Multiple active policies · payer order unknown'
            : result?.recovery?.reason_code === 'same_policy_evidence_conflict'
              ? benefits?.active === true
                ? 'Payer benefits returned · policy evidence conflicts'
                : 'Policy evidence conflicts'
              : result?.recovery?.state === 'complete' &&
                  result?.recovery?.outcome === 'no_match' &&
                  benefits?.active === true &&
                  result.coverage_status !== 'VERIFIED'
                ? result?.identity?.status === 'review'
                  ? 'Payer benefits returned · patient identity differs'
                  : 'Payer benefits returned · policy match unresolved'
                : result?.recovery?.state === 'complete' &&
                    result?.recovery?.outcome === 'no_match' &&
                    result.coverage_status !== 'VERIFIED'
                  ? result?.coverage_status === 'NOT_FOUND'
                    ? result?.eligibility_failure?.codes?.includes('71')
                      ? `${result.payer || 'Payer'} eligibility rejected · subscriber birth date`
                      : 'Coverage not found electronically'
                    : 'No matching policy found in discovery'
                  : result?.recovery?.state === 'rejected' ||
                      result?.recovery?.outcome === 'not_available'
                    ? benefits?.active === true
                      ? 'Payer benefits returned · policy search could not complete'
                      : 'Coverage check could not complete'
                    : result?.payment_mode === 'cash' && result.cash_fallback
                      ? result.insurance_diagnosis?.eligibilityStatus === 'BENEFITS_VERIFIED'
                        ? 'Coverage active'
                        : 'Payer benefits unresolved · cash option'
                      : benefits?.active === true && !patientBenefitsBound
                        ? result?.identity?.status === 'review'
                          ? 'Payer benefits returned · patient identity differs'
                          : 'Payer benefits returned · patient match missing'
                        : result?.collection_guidance?.collection_rule?.mode ===
                            'aetna_office_individual_oop_deferral'
                          ? 'Aetna office benefits · $0 check-in'
                          : benefits?.service_date_matches === false
                            ? benefits.coverage_evidence?.status === 'EXPIRED'
                              ? 'Returned policy expired'
                              : benefits.coverage_evidence?.status === 'FUTURE'
                                ? 'Returned coverage starts after this visit'
                                : benefits.returned_service_dates?.start &&
                                    benefits.returned_service_dates.start >
                                      (result?.service_date || '')
                                  ? 'Payer benefits dated after visit'
                                  : 'Payer benefits dated earlier than visit'
                            : benefits?.active === true
                              ? 'Coverage active'
                              : benefits?.coverage_evidence?.status === 'EXPIRED'
                                ? 'Returned policy expired'
                                : benefits?.coverage_evidence?.status === 'FUTURE'
                                  ? 'Coverage starts after this visit'
                                  : benefits?.active === false
                                    ? 'Coverage inactive'
                                    : candidateStatus === 'EXPIRED'
                                      ? 'Returned policy expired'
                                      : candidateStatus === 'INACTIVE'
                                        ? 'Returned policy inactive'
                                        : candidateStatus === 'FUTURE'
                                          ? 'Returned coverage starts after this visit'
                                          : result?.coverage_status === 'NOT_FOUND'
                                            ? 'Coverage not found electronically'
                                            : result?.coverage_status === 'REVIEW_REQUIRED'
                                              ? 'Coverage unverified'
                                              : result?.ecw_coverage_active
                                                ? 'eCW policy · payer check needed'
                                                : result?.recovery?.reason_code ===
                                                    'multiple_active_policies'
                                                  ? 'Multiple active policies found'
                                                  : failureKind === 'provider_enrollment'
                                                    ? 'Clinic payer access missing'
                                                    : result?.identity?.status === 'review'
                                                      ? 'Policy details differ'
                                                      : result?.cash_fallback
                                                        ? 'Payer check needed'
                                                        : result
                                                          ? 'Payer check incomplete'
                                                          : busy === 'estimate'
                                                            ? 'Coverage check in progress'
                                                            : 'Coverage not checked'
  return policyStatus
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
    policyStatus === 'Active payer benefits · provisional office copay' ||
    policyStatus === 'Aetna coverage active · clinic date assumption' ||
    policyStatus === 'Coverage active' ||
    policyStatus === 'Aetna office benefits · $0 check-in'
  )
    return 'is-confirmed'
  if (policyStatus === 'Payer benefits dated earlier than visit') return 'is-review'
  if (policyStatus === 'eCW Aetna policy active · visit benefits unconfirmed') return 'is-review'
  if (policyStatus === 'Medicare access blocked · coverage unverified') return 'is-review'
  if (
    !result ||
    tooEarly ||
    result.recovery?.state === 'pending' ||
    failureKind === 'provider_enrollment' ||
    (result.payment_mode === 'cash' && !result.cash_fallback)
  )
    return ''
  return 'is-missing'
}
