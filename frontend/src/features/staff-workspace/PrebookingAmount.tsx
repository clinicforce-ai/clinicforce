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
  conditionalRange,
  eligibility,
  scenario,
  collectionBasis,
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

const benefitMoney = (cents: number | null | undefined) =>
  cents == null ? 'No confirmed amount for this visit' : currency.format(cents / 100)

export function BenefitTerms({
  terms,
  network,
}: {
  terms: PrebookingTerms
  network: PrebookingEstimate['network_status']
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
  const deductible = terms.accumulator_evidence?.deductible?.[network]
  const family = deductible?.family
  const individual = deductible?.individual
  const familyReported = family && (family.annual_cents != null || family.remaining_cents != null)
  const householdUnresolved = ['family_rule_unverified', 'conflict'].includes(
    terms.deductible_balance_scope ?? '',
  )
  const familyOnly =
    familyReported &&
    householdUnresolved &&
    individual?.annual_cents == null &&
    individual?.remaining_cents == null
  const familySelected = terms.deductible_balance_scope === 'aggregate'
  const oop = terms.accumulator_evidence?.oop?.[network]
  const familyOop = oop?.family
  const individualOop = oop?.individual
  const unresolvedOop = terms.oop_balance_scope === 'family_rule_unverified'
  const reportedIndividualOop = unresolvedOop && individualOop && !individualOop.conflict
  const showFamilyOop =
    terms.oop_scope !== 'family' &&
    familyOop &&
    (familyOop.annual_cents != null || familyOop.remaining_cents != null)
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
        <dt>{familySelected || familyOnly ? 'Family annual deductible' : 'Annual deductible'}</dt>
        <dd>
          {benefitMoney(
            familySelected || familyOnly
              ? (family?.annual_cents ?? terms.deductible_annual_cents)
              : householdUnresolved
                ? (individual?.annual_cents ?? terms.deductible_annual_cents)
                : terms.deductible_annual_cents,
          )}
        </dd>
      </div>
      <div>
        <dt>
          {familySelected || familyOnly ? 'Family deductible remaining' : 'Deductible remaining'}
        </dt>
        <dd>
          {benefitMoney(
            familySelected || familyOnly
              ? (family?.remaining_cents ?? terms.deductible_remaining_cents)
              : householdUnresolved
                ? (individual?.remaining_cents ?? terms.deductible_remaining_cents)
                : terms.deductible_remaining_cents,
          )}
        </dd>
      </div>
      {familyReported && !familySelected && !familyOnly && (
        <>
          <div>
            <dt>Family annual deductible</dt>
            <dd>{benefitMoney(family.annual_cents)}</dd>
          </div>
          <div>
            <dt>Family deductible remaining</dt>
            <dd>{benefitMoney(family.remaining_cents)}</dd>
          </div>
        </>
      )}
      {familyReported && householdUnresolved && (
        <div>
          <dt>Deductible applicability</dt>
          <dd>
            Family amounts reported by the payer. The governing household rule remains unconfirmed.
          </dd>
        </div>
      )}
      <div>
        <dt>
          {terms.oop_scope === 'family'
            ? 'Annual family out-of-pocket max'
            : reportedIndividualOop
              ? 'Individual annual out-of-pocket max'
              : 'Annual out-of-pocket max'}
        </dt>
        <dd>
          {benefitMoney(
            terms.oop_annual_cents ?? (reportedIndividualOop ? individualOop.annual_cents : null),
          )}
        </dd>
      </div>
      <div>
        <dt>
          {terms.oop_scope === 'family'
            ? 'Family out-of-pocket remaining'
            : reportedIndividualOop
              ? 'Individual out-of-pocket remaining'
              : 'Out-of-pocket remaining'}
        </dt>
        <dd>
          {benefitMoney(
            terms.oop_remaining_cents ??
              (reportedIndividualOop ? individualOop.remaining_cents : null),
          )}
        </dd>
      </div>
      {showFamilyOop && (
        <>
          <div>
            <dt>Family annual out-of-pocket max</dt>
            <dd>{benefitMoney(familyOop.annual_cents)}</dd>
          </div>
          <div>
            <dt>Family out-of-pocket remaining</dt>
            <dd>{benefitMoney(familyOop.remaining_cents)}</dd>
          </div>
        </>
      )}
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
