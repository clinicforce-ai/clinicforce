import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import { money } from './format'

export default function ProvisionalOfficeArrival({ result }: { result: PrevisitEstimate }) {
  const medicare = result.collection_guidance?.basis === 'medicare_assumed_office_advance'
  return (
    <>
      <span>
        {medicare
          ? 'Amount to collect at visit · refundable Medicare advance'
          : 'Amount to collect at visit · provisional office copay'}
      </span>
      <strong role="status">{money(result.collection_guidance!.amount_cents!)}</strong>
      <p>{result.collection_guidance!.reason}</p>
    </>
  )
}
