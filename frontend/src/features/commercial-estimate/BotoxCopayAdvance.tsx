import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import { money } from './format'

export function BotoxCopayArrival({ result }: { result: PrevisitEstimate }) {
  const guidance = result.collection_guidance!
  return (
    <>
      <span>Amount to collect at visit · refundable injection advance</span>
      <strong role="status">{money(guidance.amount_cents!)}</strong>
      <p>{guidance.reason}</p>
    </>
  )
}
