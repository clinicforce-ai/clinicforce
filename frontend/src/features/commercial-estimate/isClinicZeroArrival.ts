import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import { patientBenefitsBound } from './identityBinding'

export const clinicFallbackReason =
  'Check the payer benefit, planned CPT and clinic price before collecting.'

export function isUncodedBookedZeroArrival(result: PrevisitEstimate) {
  return (
    result.collection_guidance?.collection_rule?.reference ===
      'NMCT booked visit provisional CPT no-advance rule' &&
    result.collection_guidance.amount_cents === 0
  )
}

export function isDbsZeroArrivalDecision(result: PrevisitEstimate) {
  const guidance = result.collection_guidance
  return (
    guidance?.status === 'zero_advance' &&
    guidance.basis === 'claim_after_service' &&
    guidance.amount_cents === 0 &&
    guidance.collection_rule?.reference === 'NMCT Aetna Signature PPO DBS no-advance rule' &&
    result.encounter_summary?.collect_today_cents === 0 &&
    !result.encounter_summary.integrity_error &&
    result.benefits?.active === true &&
    patientBenefitsBound(result.identity)
  )
}

export function isClinicZeroArrival(result: PrevisitEstimate, model: CommercialEstimateModel) {
  if (result.eligibility_request_state === 'pending') return false
  if (
    result.collection_guidance?.potential_office_collection &&
    !model.previousEstimate &&
    !model.calculating
  )
    return true
  return (
    !model.previousEstimate &&
    !model.calculating &&
    result.collection_guidance?.collection_rule?.mode === 'clinic_zero_arrival_default' &&
    result.collection_guidance.amount_cents === 0 &&
    (model.supportedAmount || isDbsZeroArrivalDecision(result))
  )
}
