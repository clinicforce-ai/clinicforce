import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import { money } from './format'

export function bluecardMriArrival(result: PrevisitEstimate, model: CommercialEstimateModel) {
  const proxy = result.fee_proxy_estimate
  if (
    model.cash ||
    model.previousEstimate ||
    model.calculating ||
    proxy?.basis !== 'bcbstx_bluecard_mri_proxy'
  )
    return null
  const deposit =
    model.supportedAmount &&
    result.collection_guidance?.collection_rule?.mode === 'bluecard_mri_refundable_deposit'
      ? result.collection_guidance.amount_cents
      : null
  return {
    label:
      deposit != null
        ? 'Refundable deposit to collect at visit'
        : 'Conditional patient share · collection pending',
    amount: money(
      deposit ??
        Math.max(
          0,
          proxy.patient_share_cents - (result.encounter_summary?.payments_verified_cents || 0),
        ),
    ),
    detail:
      deposit != null
        ? result.collection_guidance?.reason
        : `${proxy.message} Do not collect until the clinic deposit rule is approved.`,
  }
}
