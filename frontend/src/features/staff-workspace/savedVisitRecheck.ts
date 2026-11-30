import type { PrevisitEstimate } from '../../services/api/commercial-estimator'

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
