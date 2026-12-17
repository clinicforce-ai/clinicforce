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
  amount: number | null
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
        : deferred
          ? 'Estimated patient responsibility'
          : 'Amount to pay at the visit'
  const value = deferred ? (responsibility ?? null) : amount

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
        {value === null
          ? deferred
            ? 'Undetermined'
            : 'Not calculated'
          : currency.format(value / 100)}
      </strong>
      {deferred && <small>Collection deferred · $0 to collect upfront</small>}
      {(decision === 'deposit' || decision === 'partial' || decision === 'protected') &&
        responsibility == null && <small>Estimated patient responsibility is undetermined.</small>}
      {eligibility && decision !== 'self_pay' && <small>{eligibilityLabel[eligibility]}</small>}
      <small>{message}</small>
    </div>
  )
}
