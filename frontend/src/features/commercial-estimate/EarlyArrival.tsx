import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import { money } from './format'
import AetnaAssumedArrival from './AetnaAssumedArrival'
import { aetnaAssumedArrivalAmount } from './aetnaAssumedArrivalAmount'
import InactivePolicyArrival from './InactivePolicyArrival'
import ClinicZeroArrival from './ClinicZeroArrival'
import { isClinicZeroArrival } from './isClinicZeroArrival'

export function earlyArrival(result: PrevisitEstimate, model: CommercialEstimateModel) {
  const guidance = result.collection_guidance
  if (model.supportedAmount && guidance?.basis === 'visit_copay_advance' && !model.calculating) {
    return (
      <>
        <span>
          Amount to collect at visit
          {guidance.copay_type ? ` · ${guidance.copay_type} copay` : null}
        </span>
        <strong role="status">{money(guidance.amount_cents!)}</strong>
        <p>{guidance.reason}</p>
      </>
    )
  }
  if (!model.previousEstimate && !model.calculating && aetnaAssumedArrivalAmount(result) != null)
    return <AetnaAssumedArrival result={result} />
  if (result.collection_guidance?.check_in_decision)
    return <InactivePolicyArrival guidance={result.collection_guidance} />
  const estimate = result.visit_fee_estimate
  if (
    estimate &&
    !model.previousEstimate &&
    !model.calculating &&
    !model.cash &&
    !result.encounter_summary?.integrity_error &&
    result.collection_guidance?.basis === 'claim_after_service'
  ) {
    return (
      <>
        <span>Estimated patient share{estimate.payments_cents > 0 ? ' after payments' : ''}</span>
        <strong role="status">
          {money(result.encounter_summary?.conditional_balance_cents ?? estimate.remaining_cents)}
        </strong>
        <p>
          {estimate.oop_unconfirmed ? 'Before any out-of-pocket reduction. ' : ''}
          {model.supportedAmount
            ? `Due at check-in ${money(result.collection_guidance.amount_cents!)}. `
            : ''}
          Final responsibility follows the claim.
        </p>
      </>
    )
  }
  if (isClinicZeroArrival(result, model)) return <ClinicZeroArrival result={result} />
  return null
}
