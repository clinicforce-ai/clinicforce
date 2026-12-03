import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import AetnaAssumedArrival from './AetnaAssumedArrival'
import { aetnaAssumedArrivalAmount } from './aetnaAssumedArrivalAmount'
import InactivePolicyArrival from './InactivePolicyArrival'
import ClinicZeroArrival from './ClinicZeroArrival'
import { isClinicZeroArrival } from './isClinicZeroArrival'

export function earlyArrival(result: PrevisitEstimate, model: CommercialEstimateModel) {
  if (!model.previousEstimate && !model.calculating && aetnaAssumedArrivalAmount(result) != null)
    return <AetnaAssumedArrival result={result} />
  if (result.collection_guidance?.check_in_decision)
    return <InactivePolicyArrival guidance={result.collection_guidance} />
  if (isClinicZeroArrival(result, model)) return <ClinicZeroArrival result={result} />
  return null
}
