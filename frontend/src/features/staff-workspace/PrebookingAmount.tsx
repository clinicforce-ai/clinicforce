import { useEffect, useRef } from 'react'
import type {
  CollectionDecision,
  EligibilityVerification,
  PrebookingTerms,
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

const benefitMoney = (cents: number | null | undefined) =>
  cents == null ? 'No confirmed amount for this visit' : currency.format(cents / 100)

export function BenefitTerms({ terms }: { terms: PrebookingTerms }) {
  return (
    <dl className="prebooking-benefits">
      <div>
        <dt>Copay</dt>
        <dd>{benefitMoney(terms.copay_cents)}</dd>
      </div>
      <div>
        <dt>Coinsurance</dt>
        <dd>
          {terms.coinsurance_percent == null
            ? 'No confirmed rate for this visit'
            : `${terms.coinsurance_percent}%`}
        </dd>
      </div>
      <div>
        <dt>Annual deductible</dt>
        <dd>{benefitMoney(terms.deductible_annual_cents)}</dd>
      </div>
      <div>
        <dt>Deductible remaining</dt>
        <dd>{benefitMoney(terms.deductible_remaining_cents)}</dd>
      </div>
      <div>
        <dt>
          {terms.oop_scope === 'family'
            ? 'Annual family out-of-pocket max'
            : 'Annual out-of-pocket max'}
        </dt>
        <dd>{benefitMoney(terms.oop_annual_cents)}</dd>
      </div>
      <div>
        <dt>
          {terms.oop_scope === 'family'
            ? 'Family out-of-pocket remaining'
            : 'Out-of-pocket remaining'}
        </dt>
        <dd>{benefitMoney(terms.oop_remaining_cents)}</dd>
      </div>
      {terms.separate_copay_limit && (
        <>
          <div>
            <dt>Individual copay limit remaining</dt>
            <dd>{benefitMoney(terms.copay_remaining_cents)}</dd>
          </div>
          {terms.copay_family_remaining_cents != null && (
            <div>
              <dt>Family copay limit remaining</dt>
              <dd>{benefitMoney(terms.copay_family_remaining_cents)}</dd>
            </div>
          )}
        </>
      )}
    </dl>
  )
}
