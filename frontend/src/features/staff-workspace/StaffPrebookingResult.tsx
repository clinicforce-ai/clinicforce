import type { PrebookingEstimate, PrebookingPlan } from '../../services/api/prebooking-eligibility'
import type { ReactNode } from 'react'
import PrebookingAmount, { BenefitTerms } from './PrebookingAmount'
import { prebookingCoverageLabel, isPrebookingRateReference, issueText } from './prebookingHints'
import PrebookingPayerAnswers from './PrebookingPayerAnswers'

const money = (cents: number | null | undefined) =>
  cents == null
    ? 'Not calculated'
    : new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(cents / 100)

const recoveryLabels: Record<string, { label: string; outcomes: Record<string, string> }> = {
  route: {
    label: 'Payer route',
    outcomes: {
      verified: 'Verified for electronic eligibility',
      unsupported: 'Electronic eligibility unsupported',
      unavailable: 'Verification unavailable',
    },
  },
  provider: {
    label: 'Provider access',
    outcomes: {
      configured_no_enrollment_required: 'Configured; enrollment not required',
      enrolled: 'Enrollment verified',
      enrollment_required: 'Enrollment required',
      invalid_configuration: 'Configuration could not be verified',
      unavailable: 'Verification unavailable',
    },
  },
  identity: {
    label: 'Patient identity',
    outcomes: {
      matched: 'Verified in authorized records',
      missing: 'No verified identity found',
      conflict: 'Conflicting identity evidence',
      unavailable: 'No match; a source was unavailable',
    },
  },
  discovery: {
    label: 'Insurance Discovery',
    outcomes: {
      verified_demographics_required: 'Verified first and last name required',
      no_verified_replacement: 'No verified replacement coverage',
      candidate: 'Candidate coverage needs validation',
      verified: 'Replacement coverage verified',
    },
  },
}

function EligibilityRecoveryDetails({
  recovery,
}: {
  recovery: PrebookingEstimate['eligibility_recovery']
}) {
  const checks = Object.entries(recoveryLabels).flatMap(([key, { label, outcomes }]) => {
    const status = recovery?.[key as keyof NonNullable<typeof recovery>]
    return status && outcomes[status] ? [{ label, text: outcomes[status] }] : []
  })
  return checks.length ? (
    <div className="prebooking-status-row" aria-label="Eligibility recovery checks">
      {checks.map(({ label, text }) => (
        <div key={label}>
          <span>{label}</span>
          <strong>{text}</strong>
        </div>
      ))}
    </div>
  ) : null
}

export default function StaffPrebookingResult({
  result,
  plan,
  safety,
  onEstimate,
  focusCollection = true,
}: {
  result: PrebookingEstimate
  plan: PrebookingPlan
  safety?: ReactNode
  onEstimate: (estimate: PrebookingEstimate) => void
  focusCollection?: boolean
}) {
  const unresolvedEligibility = ['eligibility_unresolved', 'eligibility_inactive'].includes(
    result.collection.basis,
  )
  const hold = result.collection.decision === 'hold'
  const labels = new Map(
    plan.groups.flatMap((group) => group.codes.map((item) => [item.code, item.label] as const)),
  )
  const patient =
    result.patient_min_cents != null && result.patient_max_cents != null
      ? result.patient_min_cents === result.patient_max_cents
        ? money(result.patient_max_cents)
        : `${money(result.patient_min_cents)}–${money(result.patient_max_cents)}`
      : null
  const priced =
    result.estimate_status !== 'needs_review' &&
    result.allowed_total_cents != null &&
    patient != null
  const allowedCostAvailable = result.allowed_total_cents != null
  const patientPercent =
    priced && result.allowed_total_cents! > 0
      ? Math.min(
          100,
          Math.max(0, ((result.patient_max_cents ?? 0) / result.allowed_total_cents!) * 100),
        )
      : 0
  const networkLabel = result.original_medicare
    ? 'Original Medicare (CMS)'
    : result.network_status === 'in_network'
      ? 'In network'
      : result.network_status === 'out_of_network'
        ? 'Out of network'
        : result.coverage.status === 'payer_rejected'
          ? 'Cannot check member network'
          : 'NMCT participation not confirmed'
  const coverageLabel = prebookingCoverageLabel(result)
  const serviceExcluded = result.collection.basis === 'out_of_network_service_excluded'
  const resultLabel = hold
    ? serviceExcluded
      ? 'Collection hold · Out-of-network service not covered'
      : 'Collection hold · Responsibility unknown'
    : result.collection.basis === 'verified_zero_share'
      ? 'Verified $0 patient responsibility'
      : result.collection.decision === 'protected'
        ? 'Billing protection applies'
        : result.collection.decision === 'deferred'
          ? 'Collection hold · Remaining responsibility pending'
          : result.collection.decision === 'partial'
            ? 'Partial collection'
            : result.collection.decision === 'self_pay'
              ? 'Self-pay estimate'
              : result.collection.amount_cents == null
                ? 'Collection amount not calculated'
                : result.collection.decision === 'deposit'
                  ? 'Refundable clinic deposit'
                  : priced
                    ? result.estimate_status === 'conditional'
                      ? 'Conditional estimate'
                      : 'Estimate ready'
                    : 'Arrival amount ready'
  const chosenReferences = result.deposit_lines?.length
    ? result.deposit_lines
    : (result.pricing_reference_lines ?? [])
  const networkSource =
    result.network_status === 'unknown'
      ? null
      : result.network_evidence?.product_network_source === 'signed_bluecard_agreement'
        ? 'NMCT signed BlueCard agreement'
        : result.network_evidence?.decision === 'in_network_contract_supported' ||
            result.network_evidence?.source === 'clinic_library_contract'
          ? 'NMCT clinic contract'
          : result.network_evidence?.source === 'payer_participation_message'
            ? 'Payer provider statement'
            : result.network_evidence?.source === 'clinic_product_roster'
              ? 'NMCT confirmed product list'
              : null

  return (
    <section className="staff-panel prebooking-result" aria-labelledby="prebooking-result-title">
      <header className="prebooking-result-header">
        <div>
          <h2 id="prebooking-result-title">
            {unresolvedEligibility ? 'Eligibility recovery outcome' : 'Financial results'}
          </h2>
          <p className="staff-small staff-muted">
            {result.payer}
            {result.plan_name ? ` · ${result.plan_name}` : ''} · Checked for {result.checked_on}
          </p>
        </div>
      </header>
      {unresolvedEligibility && !hold ? (
        <div role="alert" className="prebooking-unavailable">
          <strong>Collection amount undetermined</strong>
          <span>{result.collection.reason}</span>
        </div>
      ) : (
        <PrebookingAmount
          autoFocus={focusCollection}
          staffDecisionLabel={resultLabel}
          amount={result.collection.amount_cents}
          message={result.collection.reason}
          decision={result.collection.decision}
          scenario={result.collection.scenario}
          responsibility={result.collection.estimated_patient_responsibility_cents}
          collectionBasis={result.collection.basis}
        />
      )}
      {unresolvedEligibility && (
        <EligibilityRecoveryDetails recovery={result.eligibility_recovery} />
      )}
      {safety}
      {result.planning_provisional && (
        <p className="staff-alert" role="note">
          {result.collection.basis === 'independent_component' &&
          result.collection.decision === 'partial'
            ? 'Collect only the separately verified office visit copay. Confirm the EMG/NCS testing details before calculating any additional amount.'
            : result.planning_question
              ? `${result.planning_question} Coverage information is shown independently. Confirm the planned services before collection.`
              : 'ClinicForce used an assumed EMG/NCS scope to explore this visit. The displayed patient share, if available, is conditional. Confirm the testing details before collection.'}
        </p>
      )}
      {!unresolvedEligibility && (
        <div className="prebooking-cost-grid">
          <div className="prebooking-cost-card">
            <span>Total estimated visit cost</span>
            <strong>
              {serviceExcluded ? 'No covered allowance' : money(result.allowed_total_cents)}
            </strong>
            <small>
              {serviceExcluded
                ? 'The plan excludes routine care at this provider.'
                : !allowedCostAvailable
                  ? 'Applicable allowed cost could not be calculated.'
                  : result.network_status === 'out_of_network'
                    ? 'Payer allowance for selected services'
                    : result.lines.some((line) => isPrebookingRateReference(line.rate_basis))
                      ? 'Estimated cost includes approved fee references'
                      : 'Allowed cost for selected services'}
            </small>
          </div>
          <div className="prebooking-cost-card is-patient">
            <span>
              {result.estimate_status === 'conditional'
                ? 'Conditional patient share estimate'
                : 'Estimated patient responsibility'}
            </span>
            <strong>{serviceExcluded ? 'No insured estimate' : patient || 'Not calculated'}</strong>
            <small>
              {serviceExcluded
                ? 'Any self-pay amount requires an explicit patient election.'
                : patient
                  ? result.estimate_status === 'conditional'
                    ? 'Modeled share before verified payments. Final liability depends on the remaining benefit evidence and claim adjudication.'
                    : 'Estimated insured share before verified payments.'
                  : 'Complete member cost sharing is undetermined.'}
            </small>
          </div>
        </div>
      )}
      {!unresolvedEligibility &&
        !priced &&
        result.issues[0] &&
        result.issues[0] !== result.coverage.message && (
          <div className="prebooking-unavailable" role="note">
            <strong>Remaining estimate limitation</strong>
            <span>{issueText(result.issues[0])}</span>
          </div>
        )}
      <div className="prebooking-status-row">
        <div>
          <span>Coverage</span>
          <strong>{coverageLabel}</strong>
          <small>{result.coverage.message}</small>
        </div>
        <div>
          <span>Plan type</span>
          <strong>{result.plan_type || 'Not reported by insurer'}</strong>
          {result.plan_type && <small>Verified for this member’s active medical plan.</small>}
        </div>
        <div>
          <span>{result.original_medicare ? 'Coverage route' : 'NMCT network'}</span>
          <strong>{networkLabel}</strong>
          {networkSource && <small>Source: {networkSource}</small>}
          {result.coverage.status === 'payer_rejected' && (
            <small>
              The insurer must complete eligibility before this plan's network can be checked.
            </small>
          )}
          {result.coverage.status === 'active_today' && !result.original_medicare && (
            <small>
              {result.network_status === 'unknown' &&
              result.issues[0]?.startsWith('Benefits did not match')
                ? 'Match the patient and member ID before using the clinic contract for this plan.'
                : result.network_status === 'unknown' &&
                    result.network_evidence?.reason_code === 'product_link_missing'
                  ? 'The insurer named this plan, but NMCT has not linked that exact plan to its contract for the selected provider and office.'
                  : result.network_evidence?.reason ||
                    (result.network_status !== 'unknown'
                      ? 'Verified for this provider and member plan.'
                      : 'The insurer did not state whether this NMCT provider participates in this member’s plan. Benefit-row network labels describe plan rules, not provider participation.')}
            </small>
          )}
        </div>
      </div>
      {(result.collection.secondary_share_cents != null ||
        result.collection.balance_billing_cents != null) && (
        <div className="prebooking-cost-card">
          {result.collection.secondary_share_cents != null && (
            <p>Verified secondary plan share {money(result.collection.secondary_share_cents)}</p>
          )}
          {result.collection.balance_billing_cents != null && (
            <p>
              Authorized charges above the payer allowance{' '}
              {money(result.collection.balance_billing_cents)}
            </p>
          )}
        </div>
      )}
      {result.payer_call && (
        <section className="prebooking-review" aria-label="Remaining payer evidence">
          <h3>{result.payer_call.name || result.payer} remaining evidence</h3>
          <p>
            {result.payer_call.phone ? (
              <>
                Provider services{' '}
                <a href={`tel:${result.payer_call.phone}`}>{result.payer_call.phone}</a>
              </>
            ) : (
              'The payer did not supply a phone number in this check. Use the provider services number on the patient’s insurance card.'
            )}
          </p>
          {result.payer_call.source && <a href={result.payer_call.source}>Payer contact source</a>}
          {!result.recovery_pending &&
            result.payer_call.provider_portal &&
            !/availity/i.test(
              `${result.payer_call.provider_portal.name} ${result.payer_call.provider_portal.url}`,
            ) && (
              <div>
                <a href={result.payer_call.provider_portal.url} target="_blank" rel="noreferrer">
                  {result.payer_call.provider_portal.name} provider instructions
                </a>
                <p>{result.payer_call.provider_portal.instructions}</p>
                <p className="staff-small staff-muted">
                  {result.payer_call.provider_portal.evidence_to_record}
                </p>
              </div>
            )}
          <p>
            <strong>Question for the payer:</strong> “{result.payer_call.script}”
          </p>
          {result.payer_call.question_impacts?.length ? (
            <ol className="prebooking-question-impacts">
              {result.payer_call.question_impacts.map(({ question, impact }, index) => (
                <li key={`${index}:${question}`}>
                  <strong>{question}</strong>
                  <p>{impact}</p>
                </li>
              ))}
            </ol>
          ) : null}
          {result.payer_answer_verification && !result.recovery_pending && (
            <PrebookingPayerAnswers
              key={result.payer_answer_verification.verification_token}
              verification={result.payer_answer_verification}
              serviceDate={result.checked_on}
              lines={result.lines}
              onEstimate={onEstimate}
            />
          )}
        </section>
      )}
      {!unresolvedEligibility && chosenReferences.length > 0 && (
        <div className="prebooking-cost-card" role="note">
          <span>Approved pricing references</span>
          <ul>
            {chosenReferences.map((line, index) => (
              <li key={`${line.code}-${index}`}>
                CPT {line.code} × {line.units}: {money(line.amount_cents)} · {line.source}
              </li>
            ))}
          </ul>
          <small>These rates are references for planning or a refundable deposit.</small>
        </div>
      )}
      {!unresolvedEligibility &&
        result.cash_reference &&
        result.collection.basis !== 'refundable_clinic_deposit' && (
          <div className="prebooking-cost-card" role="note">
            <span>Clinic direct-pay price reference</span>
            <strong>{money(result.cash_reference.amount_cents)}</strong>
            <small>
              {result.cash_reference.source}. This is not an insurer-verified patient share.
            </small>
          </div>
        )}
      {(result.next_steps?.length ?? 0) > 0 && (
        <section className="prebooking-review" aria-label="Steps to calculate collection">
          <h3>
            {unresolvedEligibility
              ? 'What remains necessary to verify eligibility'
              : result.collection.decision === 'deposit'
                ? 'What remains unverified for insurance'
                : 'What is needed to calculate the amount'}
          </h3>
          <ol>
            {result.next_steps?.map((step, index) => (
              <li key={index}>
                <p>{step.action}</p>
                <span>{step.value_to_check}</span>
              </li>
            ))}
          </ol>
        </section>
      )}
      {priced && result.plan_total_cents != null && (
        <div className="prebooking-share">
          <div className="prebooking-share-labels">
            <span>Patient {patient}</span>
            <span>Plan {money(result.plan_total_cents)}</span>
          </div>
          <div
            className="prebooking-share-track"
            role="img"
            aria-label={`Estimated visit cost: patient ${patient}, plan ${money(result.plan_total_cents)}`}
          >
            <span style={{ width: `${patientPercent}%` }} />
          </div>
        </div>
      )}
      {result.benefits && (
        <section className="prebooking-benefit-section" aria-labelledby="prebooking-benefit-title">
          <h3 id="prebooking-benefit-title">Payer benefit terms for this visit</h3>
          <BenefitTerms terms={result.benefits} network={result.network_status} />
        </section>
      )}
      {result.lines.length > 0 && (
        <section aria-labelledby="prebooking-services-title">
          <h3 id="prebooking-services-title">Services included in this estimate</h3>
          <div className="prebooking-service-list">
            {result.lines.map((line) => (
              <article className="prebooking-service-row" key={line.code}>
                <div className="prebooking-service-name">
                  <strong>
                    {labels.get(line.code) ||
                      (line.role === 'visit' ? 'Office visit' : 'Possible procedure or test')}
                  </strong>
                  <span className="prebooking-code-reference">
                    CPT {line.code} × {line.units}
                  </span>
                </div>
                <div>
                  <span>
                    {isPrebookingRateReference(line.rate_basis) ? 'Reference fee' : 'Allowed cost'}
                  </span>
                  <strong>{money(line.allowed_cents)}</strong>
                </div>
                <div>
                  <span>
                    {result.estimate_status === 'conditional'
                      ? 'Modeled patient share'
                      : 'Patient share'}
                  </span>
                  <strong>
                    {line.modeled_patient_min_cents != null &&
                    line.modeled_patient_max_cents != null
                      ? `${money(line.modeled_patient_min_cents)}–${money(line.modeled_patient_max_cents)}`
                      : money(line.patient_cents)}
                  </strong>
                </div>
                <small className="prebooking-rate-source">
                  {line.rate_source
                    ? `${isPrebookingRateReference(line.rate_basis) ? 'Estimation reference' : 'Rate source'}: ${line.rate_source}`
                    : 'No matched contract rate'}
                </small>
                {(line.issues.length > 0 || line.conditions.length > 0) && (
                  <ul className="prebooking-line-issues">
                    {[...line.issues, ...line.conditions].map((issue, index) => (
                      <li key={index}>{issueText(issue)}</li>
                    ))}
                  </ul>
                )}
                <details className="prebooking-line-benefits">
                  <summary>Service benefits</summary>
                  <BenefitTerms terms={line.benefits} network={result.network_status} />
                </details>
              </article>
            ))}
          </div>
        </section>
      )}
      {result.coverage.status === 'active_today' && result.issues.length > 1 && (
        <section className="prebooking-review" aria-labelledby="prebooking-review-title">
          <h3 id="prebooking-review-title">Other limits of this estimate</h3>
          <ul>
            {result.issues.slice(1, 4).map((issue, index) => (
              <li key={index}>{issueText(issue)}</li>
            ))}
          </ul>
        </section>
      )}
      {result.estimate_status === 'conditional' && (
        <p className="staff-small staff-muted">
          {result.lines.some(
            (line) => line.benefits.deductible_default_source === 'clinic_in_network_policy',
          )
            ? 'The payer did not specify deductible applicability. The clinic’s in-network deductible assumption was used.'
            : 'Benefit or approval conditions may change the final amount.'}
        </p>
      )}
      <p className="staff-small staff-muted prebooking-result-footnote">
        Estimate for selected services and checked date. Final responsibility depends on services
        performed and payer adjudication. Recheck after booking.
        {result.check_ids.length ? ` Stedi check: ${result.check_ids.join(', ')}.` : ''}
      </p>
    </section>
  )
}
