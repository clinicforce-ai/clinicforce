import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import { money } from './format'

export default function BluecardIndividualArrival({
  guidance,
}: {
  guidance: NonNullable<PrevisitEstimate['collection_guidance']>
}) {
  return (
    <>
      <span>Refundable deposit at visit</span>
      <strong role="status">{money(guidance.amount_cents!)}</strong>
      <p>{guidance.reason}</p>
    </>
  )
}
