import type { PrevisitEstimate } from '../../services/api/commercial-estimator'

export function aetnaAssumedArrivalAmount(result: PrevisitEstimate | null): number | null {
  const guidance = result?.collection_guidance
  const amount = guidance?.amount_cents
  if (
    guidance?.basis !== 'aetna_clinic_assumed_televisit' ||
    guidance.collection_rule?.mode !== 'aetna_clinic_assumed_televisit' ||
    guidance.status !== 'estimated' ||
    !Number.isSafeInteger(amount) ||
    amount! < 0 ||
    result?.encounter_summary?.collect_today_cents !== amount ||
    result?.encounter_summary?.integrity_error
  )
    return null
  return amount!
}
