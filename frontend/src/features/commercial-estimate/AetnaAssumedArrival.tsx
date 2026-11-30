import { money } from './format'
import { aetnaAssumedArrivalAmount } from './aetnaAssumedArrivalAmount'
import type { PrevisitEstimate } from '../../services/api/commercial-estimator'

export default function AetnaAssumedArrival({ result }: { result: PrevisitEstimate }) {
  const amount = aetnaAssumedArrivalAmount(result)!
  return (
    <>
      <span>Amount to collect at visit · clinic assumption</span>
      <strong role="status">{money(amount)}</strong>
      <p>
        {result.collection_guidance?.reason} Apply the advance to the claim and refund any excess.
      </p>
    </>
  )
}
