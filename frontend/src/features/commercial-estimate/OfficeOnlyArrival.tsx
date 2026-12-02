import type { CollectionGuidance } from '../../services/api/commercial-common'
import { money } from './format'

export default function OfficeOnlyArrival({ guidance }: { guidance: CollectionGuidance }) {
  return (
    <>
      <span>Amount to collect at visit · office only</span>
      <strong role="status">{money(guidance.amount_cents!)}</strong>
      <p>{guidance.reason}</p>
      {guidance.unresolved_service_issues?.length ? (
        <p>Other services still need review: {guidance.unresolved_service_issues.join('; ')}</p>
      ) : null}
    </>
  )
}
