import { useEffect, useRef } from 'react'
import type {
  CollectionDecision,
  EligibilityVerification,
  PrebookingTerms,
  PrebookingEstimate,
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
  conditionalResponsibility,
  eligibility,
  scenario,
  collectionBasis,
  staffDecisionLabel,
}: {
  amount: number | null
  message: string
  decision?: CollectionDecision
  responsibility?: number | null
  conditionalResponsibility?: number | null
  eligibility?: EligibilityVerification
  scenario?: PrebookingEstimate['collection']['scenario']
  collectionBasis?: string
  staffDecisionLabel?: string
}) {
  const card = useRef<HTMLDivElement>(null)
  const deferred = decision === 'deferred' || decision === 'hold'
  const status =
    decision === 'hold'
      ? 'Collection hold · Responsibility unknown'
      : collectionBasis === 'verified_zero_share'
        ? 'Verified $0 patient responsibility'
        : decision === 'deferred'
          ? 'Collect $0 now · Final responsibility pending'
          : decision === 'self_pay'
            ? 'Self-pay price'
            : decision === 'partial'
              ? 'Collect the supported portion only'
              : decision === 'insured'
                ? 'Estimated insured collection'
                : decision === 'protected'
                  ? 'Billing protection applies'
                  : null
  const label = staffDecisionLabel
    ? 'Amount to collect at the visit'
    : scenario
      ? 'Collect on arrival · Refundable advance'
      : decision === 'deposit'
        ? 'Refundable deposit'
        : decision === 'protected'
          ? 'Collectible for protected services'
          : 'Amount to pay at the visit'

  useEffect(() => {
    card.current?.focus()
  }, [])

  return (
    <div
      className={`prebooking-cost-card ${deferred ? '' : 'is-patient'}${staffDecisionLabel ? ' prebooking-arrival-card' : ''}`}
      ref={card}
      tabIndex={-1}
      role="status"
    >
      <span>{label}</span>
      <strong>
        {amount != null && Number.isFinite(amount)
          ? currency.format(amount / 100)
          : 'Check did not return a collection decision'}
      </strong>
      {staffDecisionLabel ? (
        <span
          className={`prebooking-result-badge ${decision === 'insured' || decision === 'self_pay' ? 'is-ready' : 'needs-review'}`}
        >
          {staffDecisionLabel}
        </span>
      ) : (
        collectionBasis && status && <span>{status}</span>
      )}
      {!staffDecisionLabel && conditionalResponsibility != null && (
        <small>
          Conditional patient share estimate {currency.format(conditionalResponsibility / 100)}.
          Final liability remains unverified.
        </small>
      )}
      {!staffDecisionLabel && deferred && responsibility != null && (
        <small>Estimated patient share {currency.format(responsibility / 100)}</small>
      )}
      {!staffDecisionLabel &&
        (decision === 'deposit' || decision === 'partial' || decision === 'protected') &&
        responsibility == null && (
          <small>Other visit charges may be determined after the claim.</small>
        )}
      {scenario && (
        <small>
          Covers {scenario.services.map(({ code, units }) => `${code} × ${units}`).join(', ')}.
          Modeled share before prior payments {currency.format(scenario.minimum_cents / 100)}–
          {currency.format(scenario.maximum_cents / 100)}.
          {scenario.rate_basis === 'reference' && ' Uses an approved pricing reference.'}
        </small>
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
