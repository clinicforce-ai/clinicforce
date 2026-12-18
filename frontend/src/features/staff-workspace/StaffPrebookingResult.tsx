import type {
  PrebookingEstimate,
  PrebookingPlan,
  PrebookingTerms,
} from '../../services/api/prebooking-eligibility'
import InsuranceCards from '../insurance-card/InsuranceCards'

const money = (cents: number | null | undefined) =>
  cents == null
    ? 'Not calculated'
    : new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(cents / 100)

const benefitMoney = (cents: number | null | undefined) =>
  cents == null ? 'No confirmed amount for this visit' : money(cents)

function issueText(issue: string) {
  const explanations: Record<string, string> = {
    'Confirm the remaining individual deductible that applies to this visit.':
      'No remaining individual deductible was matched to this visit in the insurer’s response.',
    'Confirm the remaining individual out-of-pocket maximum.':
      'No remaining individual out-of-pocket maximum was matched to this visit in the insurer’s response.',
    'Confirm which copay or coinsurance term applies, including any visit-count conditions.':
      'The insurer did not establish one applicable copay or coinsurance term for this visit.',
    'Verify the active clinic contract rate and exact plan mapping for this code, modifier and visit.':
      'NMCT has no matched contract rate for this service and plan.',
  }
  return explanations[issue] || issue
}

function BenefitTerms({ terms }: { terms: PrebookingTerms }) {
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
    </dl>
  )
}

export default function StaffPrebookingResult({
  result,
  plan,
  ecwIntakeId,
  ecwStatus,
  cardRefresh,
}: {
  result: PrebookingEstimate
  plan: PrebookingPlan
  ecwIntakeId?: string | null
  ecwStatus?: 'loading' | 'found' | 'unavailable'
  cardRefresh?: number
}) {
  const address = result.patient_address
  const registration = result.patient_registration
  const labels = new Map(
    plan.groups.flatMap((group) => group.codes.map((item) => [item.code, item.label] as const)),
  )
  const locality = [address?.city, address?.state].filter(Boolean).join(', ')
  const localityAndPostal = [locality, address?.postal_code].filter(Boolean).join(' ')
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
  const coverageLabel =
    result.payer === 'No insurer entered'
      ? 'No insurer checked'
      : result.coverage.status === 'active_today'
        ? 'Active for checked date'
        : result.coverage.status === 'inactive_today'
          ? 'Inactive for checked date'
          : result.coverage.status === 'payer_rejected'
            ? 'Insurer rejected inquiry'
            : 'Insurer gave no coverage answer'
  const resultLabel =
    result.collection.decision === 'protected'
      ? 'Billing protection applies'
      : result.collection.decision === 'deferred'
        ? 'Claim-first collection'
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
    <section
      className="staff-panel prebooking-result"
      role="status"
      aria-live="polite"
      aria-labelledby="prebooking-result-title"
    >
      <section className="prebooking-registration" aria-label="Patient registration details">
        <p className="staff-eyebrow">Patient registration details</p>
        {registration && result.patient_given_name && result.patient_family_name ? (
          <>
            <h2>
              {result.patient_family_name}, {result.patient_given_name}
            </h2>
            {address && (
              <address className="prebooking-patient-address">
                {address.line1 && <span>{address.line1}</span>}
                {address.line2 && <span>{address.line2}</span>}
                {localityAndPostal && <span>{localityAndPostal}</span>}
                {address.country && <span>{address.country}</span>}
              </address>
            )}
            <dl className="prebooking-registration-fields">
              <div>
                <dt>Member status</dt>
                <dd>{coverageLabel}</dd>
              </div>
              <div>
                <dt>Date of birth</dt>
                <dd>{result.patient_birth_date}</dd>
              </div>
              <div>
                <dt>Gender</dt>
                <dd>{registration.gender || 'Not provided'}</dd>
              </div>
              <div>
                <dt>Relationship to subscriber</dt>
                <dd>{registration.relationship || 'Not provided'}</dd>
              </div>
              <div>
                <dt>Member ID</dt>
                <dd>{registration.member_id || 'Not provided'}</dd>
              </div>
              <div>
                <dt>Email</dt>
                <dd>{registration.email || 'Not provided by insurer'}</dd>
              </div>
            </dl>
            <p className="staff-small staff-muted">
              ClinicForce used these payer details for this decision.
            </p>
          </>
        ) : (
          <p>
            The insurer did not return one patient matching this member ID and birth date.
            Registration details are unavailable.
          </p>
        )}
      </section>
      {result.planning_provisional && (
        <p className="staff-alert" role="note">
          ClinicForce used an assumed EMG/NCS scope to explore this visit. The displayed patient
          share, if available, is conditional. Do not collect from this plan until the testing
          details are confirmed and the insurer is checked again.
        </p>
      )}
      <section className="prebooking-card-result" aria-label="Insurance card preview">
        {ecwStatus === 'loading' && (
          <p role="status">Checking NMCT eCW for an existing insurance card…</p>
        )}
        {ecwIntakeId && (
          <InsuranceCards
            key={`${ecwIntakeId}:${cardRefresh || 0}`}
            intakeId={ecwIntakeId}
            background
            inline
          />
        )}
        {ecwStatus === 'unavailable' && (
          <p className="staff-small staff-muted">
            No matching NMCT eCW card is available. Staff can request a card from the caller below.
          </p>
        )}
      </section>
      <header className="prebooking-result-header">
        <div>
          <p className="staff-eyebrow">Check before booking</p>
          <h2 id="prebooking-result-title">Prospective visit estimate</h2>
          <p className="staff-small staff-muted">
            {result.patient_given_name && result.patient_family_name
              ? `${result.patient_given_name} ${result.patient_family_name}`
              : 'Name not retrieved'}
            {' · '}
            {result.payer}
            {result.plan_name ? ` · ${result.plan_name}` : ''} · Checked for {result.checked_on}
          </p>
        </div>
        <span className={`prebooking-result-badge ${priced ? 'is-ready' : 'needs-review'}`}>
          {resultLabel}
        </span>
      </header>
      <div className="prebooking-status-row">
        <div>
          <span>Coverage</span>
          <strong>{coverageLabel}</strong>
          <small>{result.coverage.message}</small>
        </div>
        <div>
          <span>Plan type</span>
          <strong>{result.plan_type || 'Not reported by insurer'}</strong>
          {result.plan_type && <small>Reported for this member’s active medical plan.</small>}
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
        <section className="prebooking-review" aria-label="Call the insurance company">
          <h3>{result.payer_call.name || result.payer} call guide</h3>
          <p>
            {result.payer_call.phone ? (
              <>
                Call <a href={`tel:${result.payer_call.phone}`}>{result.payer_call.phone}</a>
              </>
            ) : (
              'The payer did not supply a phone number in this check. Use the provider services number on the patient’s insurance card.'
            )}
          </p>
          {result.payer_call.source && <a href={result.payer_call.source}>Payer contact source</a>}
          <p>
            <strong>What to say:</strong> “{result.payer_call.script}”
          </p>
          <p className="staff-small staff-muted">
            Keep collection on hold until the payer confirms these details.
          </p>
        </section>
      )}
      {result.collection.decision === 'deposit' && (result.deposit_lines?.length ?? 0) > 0 && (
        <div className="prebooking-cost-card" role="note">
          <span>Clinic deposit references for planned services</span>
          <ul>
            {result.deposit_lines?.map((line) => (
              <li key={line.code}>
                CPT {line.code} × {line.units}: {money(line.amount_cents)} · {line.source}
                {line.basis !== 'clinic_cash_schedule' ? ' (fee benchmark)' : ''}
              </li>
            ))}
          </ul>
          <small>
            These references set a refundable advance, not the insurer’s allowed amounts.
          </small>
        </div>
      )}
      {result.collection.decision !== 'deposit' &&
        Boolean(result.pricing_reference_lines?.length) && (
          <section className="prebooking-service-benefits">
            <h3>Approved pricing references</h3>
            <ul>
              {result.pricing_reference_lines?.map((line, index) => (
                <li key={`${line.code}-${index}`}>
                  {line.code} × {line.units} · {money(line.amount_cents)} · {line.source}
                </li>
              ))}
            </ul>
          </section>
        )}
      {result.cash_reference && result.collection.basis !== 'refundable_clinic_deposit' && (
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
            {result.collection.decision === 'deposit'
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
      {allowedCostAvailable ? (
        <div className="prebooking-cost-grid">
          <div className="prebooking-cost-card">
            <span>Total estimated visit cost</span>
            <strong>{money(result.allowed_total_cents)}</strong>
            <small>
              {result.network_status === 'out_of_network'
                ? 'Payer allowance for selected services'
                : result.lines.some((line) => line.rate_basis === 'bcbstx_rate_fallback')
                  ? 'Allowed cost estimate includes a BCBS Texas reference rate'
                  : 'Allowed cost for selected services'}
            </small>
          </div>
          <div className="prebooking-cost-card is-patient">
            <span>Estimated patient share</span>
            <strong>{patient || 'Not calculated'}</strong>
            <small>
              {patient
                ? 'See the collection decision above for the amount due at the visit.'
                : 'The selected service has a clinic rate, but member cost sharing could not be calculated.'}
            </small>
          </div>
        </div>
      ) : null}
      {!priced && (
        <div className="prebooking-unavailable" role="note">
          <strong>
            {allowedCostAvailable
              ? 'Estimated patient share not calculated.'
              : 'Total insured visit cost not calculated.'}
          </strong>
          <span>{issueText(result.issues[0] || result.coverage.message)}</span>
        </div>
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
          <BenefitTerms terms={result.benefits} />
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
                    {line.rate_basis === 'bcbstx_rate_fallback' ? 'Reference fee' : 'Allowed cost'}
                  </span>
                  <strong>{money(line.allowed_cents)}</strong>
                </div>
                <div>
                  <span>Patient share</span>
                  <strong>{money(line.patient_cents)}</strong>
                </div>
                <small className="prebooking-rate-source">
                  {line.rate_source
                    ? `${line.rate_basis === 'bcbstx_rate_fallback' ? 'BCBSTX estimation reference' : 'Rate source'}: ${line.rate_source}`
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
                  <BenefitTerms terms={line.benefits} />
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
          Benefit or approval conditions may change the final amount.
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
