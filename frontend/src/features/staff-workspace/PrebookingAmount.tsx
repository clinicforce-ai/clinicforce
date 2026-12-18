import { useEffect, useRef } from 'react'
import type {
  CollectionDecision,
  EligibilityVerification,
} from '../../services/api/prebooking-eligibility'

const currency = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })

const eligibilityLabel = {
  verified_active: 'Active coverage verified',
  verified_inactive: 'Inactive coverage verified',
  rejected: 'Insurer rejected the inquiry',
  unverified: 'Eligibility unverified',
}

export default function PrebookingAmount({
  amount,
  message,
  decision,
  responsibility,
  eligibility,
}: {
  amount: number
  message: string
  decision?: CollectionDecision
  responsibility?: number | null
  eligibility?: EligibilityVerification
}) {
  const card = useRef<HTMLDivElement>(null)
  const deferred = decision === 'deferred'
  const label =
    decision === 'deposit'
      ? 'Refundable deposit'
      : decision === 'protected'
        ? 'Collectible for protected services'
        : 'Amount to pay at the visit'

  useEffect(() => {
    card.current?.focus()
  }, [])

  return (
    <div
      className={`prebooking-cost-card ${deferred ? '' : 'is-patient'}`}
      ref={card}
      tabIndex={-1}
      role="status"
    >
      <span>{label}</span>
      <strong>
        {Number.isFinite(amount)
          ? currency.format(amount / 100)
          : 'Check did not return a collection decision'}
      </strong>
      {deferred && responsibility != null && (
        <small>Estimated patient share {currency.format(responsibility / 100)}</small>
      )}
      {(decision === 'deposit' || decision === 'partial' || decision === 'protected') &&
        responsibility == null && (
          <small>Other visit charges may be determined after the claim.</small>
        )}
      {eligibility && decision !== 'self_pay' && <small>{eligibilityLabel[eligibility]}</small>}
      <small>{message}</small>
    </div>
  )
}
