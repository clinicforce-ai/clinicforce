import { useEffect, useRef } from 'react'
import type {
  CollectionDecision,
  EligibilityVerification,
  PrebookingTerms,
  PrebookingEstimate,
} from '../../services/api/prebooking-eligibility'

import { differingBenefitRows } from './prebookingBenefitRows'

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
  conditionalRange,
  eligibility,
  scenario,
  collectionBasis,
  unresolvedAmountLabel,
  staffDecisionLabel,
  autoFocus = true,
}: {
  amount: number | null
  message: string
  decision?: CollectionDecision
  responsibility?: number | null
  conditionalResponsibility?: number | null
  conditionalRange?: [number, number] | null
  eligibility?: EligibilityVerification
  scenario?: PrebookingEstimate['collection']['scenario']
  collectionBasis?: string
  unresolvedAmountLabel?: string
  staffDecisionLabel?: string
  autoFocus?: boolean
}) {
  const card = useRef<HTMLDivElement>(null)
  const deferred = decision === 'deferred' || decision === 'hold'
  const status =
    decision === 'hold'
      ? collectionBasis === 'out_of_network_service_excluded'
        ? 'Collection hold · Out-of-network service not covered'
        : 'Collection hold · Responsibility unknown'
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
    if (autoFocus) card.current?.focus()
  }, [autoFocus])

  return (
    <div
      className={`prebooking-cost-card ${deferred ? '' : 'is-patient'}${staffDecisionLabel ? ' prebooking-arrival-card' : ''}`}
      ref={card}
      tabIndex={-1}
      role="status"
    >
      <span>{label}</span>
      <strong>
        {collectionBasis === 'eligibility_unresolved'
          ? unresolvedAmountLabel || 'Coverage unverified'
          : amount != null && Number.isFinite(amount)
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
      {!staffDecisionLabel && conditionalRange && (
        <small>
          Conditional patient share {currency.format(conditionalRange[0] / 100)}–
          {currency.format(conditionalRange[1] / 100)}. Final liability remains unverified.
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

export function BenefitTerms({
  terms,
  network,
  baseline,
}: {
  terms: PrebookingTerms
  network: PrebookingEstimate['network_status']
  baseline?: PrebookingTerms | null
}) {
  if (terms.service_noncovered_public) {
    const sources = (terms.prospective_public_plan_rule?.sources ?? [])
      .flatMap<{ url?: string; page?: number; sha256?: string }>((source) =>
        source.variant_sources?.length ? source.variant_sources : [source],
      )
      .filter((source) => source.url?.startsWith('https://'))
    return (
      <div>
        <p role="note">
          The official plan excludes this routine out-of-network service. No applicable copay,
          coinsurance or deductible is calculated for the excluded service.
        </p>
        {sources.length > 0 && (
          <ul>
            {sources.map((source) => (
              <li key={`${source.url}:${source.page}`}>
                <a href={source.url} target="_blank" rel="noreferrer">
                  Official plan document{source.page ? ` · Page ${source.page}` : ''}
                </a>
              </li>
            ))}
          </ul>
        )}
      </div>
    )
  }
  return (
    <dl className="prebooking-benefits">
      {differingBenefitRows(terms, baseline, network).map(({ label, value }) => (
        <div key={label}>
          <dt>{label}</dt>
          <dd>{value}</dd>
        </div>
      ))}
    </dl>
  )
}
