import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import { patientBenefitsBound } from '../commercial-estimate/identityBinding'

export function priorDateBenefitsRecheckAvailable(
  result: PrevisitEstimate,
  now = new Date(),
): boolean {
  if (result.benefits?.service_date_matches !== false || !result.service_date) return false
  try {
    const today = now.toLocaleDateString('sv-SE', {
      timeZone:
        result.appointment_context?.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone,
    })
    return result.service_date <= today
  } catch {
    return false
  }
}

export function priorDateBenefitsCanResume(result: PrevisitEstimate, now = new Date()): boolean {
  const benefits = result.benefits
  const returned = benefits?.returned_service_dates
  const coverage = benefits?.coverage_evidence
  if (
    !result.appointment_id ||
    !result.check_id ||
    !result.checked_at ||
    result.payment_mode !== 'insurance' ||
    result.eligibility_request_state !== 'complete' ||
    ['pending', 'indeterminate'].includes(result.recovery?.state || '') ||
    !patientBenefitsBound(result.identity) ||
    benefits?.active !== true ||
    benefits.service_date_matches !== false ||
    benefits.coverage_dates_invalid ||
    benefits.coverage_status_conflict ||
    coverage?.status !== 'ACTIVE' ||
    (coverage.end && coverage.end < result.service_date) ||
    (coverage.start && coverage.start > result.service_date) ||
    !returned?.start ||
    (returned.end || returned.start) >= result.service_date
  )
    return false
  try {
    const options = { timeZone: result.appointment_context?.timezone || 'America/New_York' }
    const checked = new Date(result.checked_at)
    return (
      Number.isFinite(checked.getTime()) &&
      now.toLocaleDateString('sv-SE', options) === result.service_date &&
      checked.toLocaleDateString('sv-SE', options) < result.service_date
    )
  } catch {
    return false
  }
}

export function blockedMedicareCheckCanResume(result: PrevisitEstimate): boolean {
  const originalMedicare =
    result.benefits?.original_medicare === true ||
    ['CMS', 'CMSMED', 'JDNSN', 'TPTWE'].includes(result.stedi_payer?.id || '') ||
    (result.plan === 'MB' &&
      /^Medicare(?: of)? (?:Texas|TX)(?: Part B)?$/i.test(result.payer || ''))
  return (
    originalMedicare &&
    result.eligibility_failure?.kind === 'provider_enrollment' &&
    result.eligibility_request_state === 'not_requested' &&
    result.payment_mode === 'insurance' &&
    !['pending', 'indeterminate'].includes(result.recovery?.state || '') &&
    !!result.appointment_id &&
    !!result.check_id
  )
}

export function legacyMatchedBenefitsCanResume(result: PrevisitEstimate): boolean {
  const identity = result.identity
  const alternatives = result.price_range?.lines || []
  return (
    result.payment_mode === 'insurance' &&
    result.eligibility_request_state === 'complete' &&
    result.benefits?.active === true &&
    result.benefits.service_date_matches !== false &&
    result.benefits.has_secondary !== true &&
    identity?.status === 'matched' &&
    (identity.match_version == null || identity.match_version < 2) &&
    !identity.differences?.length &&
    !identity.policy_differences?.length &&
    !patientBenefitsBound(identity) &&
    result.collection_guidance?.amount_cents == null &&
    result.price_range?.mode === 'alternatives' &&
    alternatives.length > 0 &&
    alternatives.every((line) => /^992(?:0[2-5]|1[2-5])$/.test(line.code)) &&
    !['pending', 'indeterminate'].includes(result.recovery?.state || '') &&
    !!result.appointment_id &&
    !!result.check_id
  )
}

export function savedEmgPlanCanResume(result: PrevisitEstimate): boolean {
  return (
    result.service_plan?.llm_replan_required === true &&
    result.payment_mode === 'insurance' &&
    result.eligibility_request_state === 'complete' &&
    !['pending', 'indeterminate'].includes(result.recovery?.state || '') &&
    !!result.appointment_id &&
    !!result.check_id
  )
}
