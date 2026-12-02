import type { CollectionGuidance } from '../../services/api/commercial-common'
import { money } from './format'

export default function InactivePolicyArrival({ guidance }: { guidance: CollectionGuidance }) {
  const cash =
    guidance.check_in_decision === 'inactive_policy_self_pay_recommended'
      ? guidance.self_pay_recommendation?.amount_cents
      : null
  return (
    <>
      <span>
        {cash == null
          ? 'Amount to collect at visit · inactive policy'
          : 'Recommended self-pay amount at visit · select Cash'}
      </span>
      <strong role="status">{money(cash ?? guidance.check_in_collection_cents ?? 0)}</strong>
      <p>{guidance.reason}</p>
    </>
  )
}
