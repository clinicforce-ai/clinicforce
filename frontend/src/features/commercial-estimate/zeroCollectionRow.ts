import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import { money } from './format'
import { clinicFallbackReason, isClinicZeroArrival } from './isClinicZeroArrival'

export function zeroCollectionRow(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
): CostBreakdownRow | null {
  const guidance = result.collection_guidance
  const rule = guidance?.collection_rule?.mode
  const clinicFallback = isClinicZeroArrival(result, model)
  if (
    (guidance?.amount_cents !== 0 && !clinicFallback) ||
    !(
      clinicFallback ||
      rule === 'clinic_zero_arrival_default' ||
      rule === 'aetna_office_individual_oop_deferral' ||
      (model.supportedAmount &&
        (rule === 'individual_oop_zero_deferral' ||
          rule === 'bcbstx_botox_family_oop_deferral' ||
          rule === 'bcbstx_ppo_televisit_deferral' ||
          rule === 'family_balance_zero_cost_share_deferral' ||
          rule === 'uhc_choice_plus_family_oop_deferral'))
    )
  )
    return null
  return {
    label: 'Amount to collect at visit',
    value: guidance?.amount_cents == null ? 'Check copay conditions' : money(0),
    detail:
      clinicFallback && rule !== 'clinic_zero_arrival_default'
        ? clinicFallbackReason
        : guidance?.reason || clinicFallbackReason,
    emphasis: true,
  }
}
