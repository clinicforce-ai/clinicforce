import { useState, type FormEvent } from 'react'
import {
  confirmPrebookingInsurance,
  type MedicareInsuranceVerification,
  type MedicareScheduling,
} from '../../services/api/prebooking-eligibility'

const mspReasons = {
  working_aged: 'Coverage through current employment',
  disability: 'Disability',
  esrd: 'End-stage renal disease (ESRD)',
  workers_compensation: 'Workers’ compensation',
  liability: 'Liability or no-fault insurance',
  other: 'Another coordination reason',
  unknown: 'Reason needs verification',
}

export default function PrebookingMedicareCoverage({
  coverage,
  onConfirmed,
}: {
  coverage: MedicareScheduling
  onConfirmed?: () => void
}) {
  const advantage = coverage.medicare_advantage
  const secondary = coverage.medicare_secondary
  const blocked =
    coverage.status === 'do_not_schedule' || advantage?.network_status === 'out_of_network'
  const [confirmed, setConfirmed] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [network, setNetwork] = useState(false)
  const [reason, setReason] = useState<MedicareInsuranceVerification['msp_reason']>()
  const [otherReason, setOtherReason] =
    useState<MedicareInsuranceVerification['msp_other_reason']>()
  const [retirementDate, setRetirementDate] = useState('')
  const [primaryCard, setPrimaryCard] = useState(false)
  const [coordination, setCoordination] = useState(false)
  const [primaryNetwork, setPrimaryNetwork] = useState(false)
  const token =
    (advantage && !advantage.can_confirm) || secondary?.primary_network_status === 'out_of_network'
      ? null
      : coverage.confirmation_token
  const ready =
    Boolean(token) &&
    (!advantage || network) &&
    (!secondary ||
      (coordination &&
        ((reason === 'working' && primaryCard && primaryNetwork) ||
          (reason === 'retired' && Boolean(retirementDate)) ||
          (reason === 'other_or_unknown' && Boolean(otherReason)))))
  const verified = !blocked && (confirmed || coverage.status === 'verified')

  function changeReason(next: MedicareInsuranceVerification['msp_reason']) {
    setReason(next)
    setOtherReason(undefined)
    setRetirementDate('')
    setPrimaryCard(false)
    setCoordination(false)
    setPrimaryNetwork(false)
    setError('')
  }

  async function confirm(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!ready || !token || blocked || busy || verified) return
    setBusy(true)
    setError('')
    try {
      await confirmPrebookingInsurance({
        confirmation_token: token,
        verified_in_network: network,
        ...(secondary && {
          msp_reason: reason,
          msp_other_reason: reason === 'other_or_unknown' ? otherReason : undefined,
          retirement_date: reason === 'retired' ? retirementDate : null,
          verified_primary_card: primaryCard,
          verified_coordination: coordination,
          verified_primary_network: primaryNetwork,
        }),
      })
      setConfirmed(true)
      onConfirmed?.()
    } catch (cause) {
      setError(
        cause instanceof Error ? cause.message : 'Insurance confirmation could not be completed.',
      )
    } finally {
      setBusy(false)
    }
  }

  return (
    <section
      className="staff-panel prebooking-medicare"
      aria-label="Medicare coverage and scheduling"
    >
      {advantage && (
        <div className="staff-alert prebooking-ma-alert" role="alert">
          <h2>
            MEDICARE ADVANTAGE DETECTED: {advantage.insurer} —{' '}
            {advantage.plan_type || 'Plan type unverified'}
          </h2>
          {advantage.plan_name && <p>{advantage.plan_name}</p>}
          <p>
            This patient has a private Medicare Advantage plan.{' '}
            {advantage.network_status === 'in_network' && verified
              ? 'ClinicForce verified NMCT network participation for this plan and visit.'
              : verified
                ? 'Insurance confirmation is recorded for this visit.'
                : 'Verify NMCT network participation before scheduling.'}
          </p>
        </div>
      )}
      {(advantage || secondary) && (
        <div className="prebooking-medicare-payer">
          <b>Primary payer</b>
          <span>
            {secondary
              ? secondary.primary_payer || 'Primary plan needs verification'
              : advantage?.insurer}
          </span>
          {secondary?.primary_plan_name && (
            <p>Stedi verified active primary coverage for {secondary.primary_plan_name}.</p>
          )}
          {secondary?.primary_network_status === 'in_network' && <p>Primary plan is in network.</p>}
          {secondary?.primary_network_status === 'out_of_network' && (
            <p>
              Primary plan is out of network. Resolve participation before confirming insurance.
            </p>
          )}
          {secondary?.primary_network_status === 'unknown' && (
            <p>Primary plan participation still needs verification.</p>
          )}
        </div>
      )}
      {secondary && (
        <div className="staff-alert staff-warning prebooking-msp-alert" role="alert">
          <h2>MEDICARE IS SECONDARY — VERIFY EMPLOYMENT &amp; PRIMARY PLAN</h2>
          <p>{mspReasons[secondary.reason]}</p>
          {secondary.primary_order_corroborated ? (
            <p>The primary payer also reported Medicare Part B as secondary for this visit.</p>
          ) : (
            <p>
              Verify which policy pays first for this visit. Employment or retirement alone does not
              establish payer order.
            </p>
          )}
        </div>
      )}
      {blocked ? (
        <p className="staff-alert staff-error" role="alert">
          <strong>
            {advantage?.network_status === 'out_of_network'
              ? 'OUT OF NETWORK — DO NOT SCHEDULE'
              : 'DO NOT SCHEDULE'}
          </strong>
        </p>
      ) : verified ? (
        <p className="staff-alert staff-success" role="status">
          Insurance confirmed for scheduling.
        </p>
      ) : (
        <>
          <p className="staff-alert staff-warning" role="status">
            Scheduling on hold until insurance is confirmed.
            {!token && ' Resolve the coverage issue and update the estimate before confirming.'}
          </p>
          {token && (
            <form className="prebooking-medicare-form" onSubmit={(event) => void confirm(event)}>
              {advantage && (
                <label className="prebooking-medicare-check">
                  <input
                    type="checkbox"
                    required
                    checked={network}
                    disabled={busy}
                    onChange={(event) => setNetwork(event.target.checked)}
                  />
                  Verified in network for this exact plan, NMCT provider, office and visit date
                </label>
              )}
              {secondary && (
                <fieldset disabled={busy}>
                  <legend>Employment and Medicare coordination</legend>
                  {(
                    [
                      ['working', 'Patient/Spouse Still Working'],
                      ['retired', 'Retired/Not Working'],
                      ['other_or_unknown', 'Other/Unknown MSP Reason'],
                    ] as const
                  ).map(([value, label]) => (
                    <label className="prebooking-medicare-check" key={value}>
                      <input
                        type="radio"
                        name="prebooking-msp-reason"
                        value={value}
                        required
                        checked={reason === value}
                        onChange={() => changeReason(value)}
                      />
                      {label}
                    </label>
                  ))}
                  {reason === 'working' && (
                    <>
                      <p>
                        Check the current primary commercial card and confirm the plan’s
                        coordination rules and NMCT participation for the visit date.
                      </p>
                      <label className="prebooking-medicare-check">
                        <input
                          type="checkbox"
                          required
                          checked={primaryCard}
                          onChange={(event) => setPrimaryCard(event.target.checked)}
                        />
                        Verified the current primary commercial insurance card
                      </label>
                      <label className="prebooking-medicare-check">
                        <input
                          type="checkbox"
                          required
                          checked={primaryNetwork}
                          onChange={(event) => setPrimaryNetwork(event.target.checked)}
                        />
                        Verified NMCT participation with the primary plan
                      </label>
                    </>
                  )}
                  {reason === 'retired' && (
                    <>
                      <p>
                        Record when employment ended and verify the Medicare coordination record for
                        this visit.
                      </p>
                      <label className="staff-field">
                        Retirement or employment end date
                        <input
                          type="date"
                          required
                          max={new Date().toLocaleDateString('en-CA')}
                          value={retirementDate}
                          onChange={(event) => setRetirementDate(event.target.value)}
                        />
                      </label>
                    </>
                  )}
                  {reason === 'other_or_unknown' && (
                    <>
                      <label className="staff-field">
                        Reason Medicare may be secondary
                        <select
                          required
                          value={otherReason ?? ''}
                          onChange={(event) => {
                            setOtherReason(event.target.value as typeof otherReason)
                            setCoordination(false)
                          }}
                        >
                          <option value="">Select the reason</option>
                          <option value="esrd">{mspReasons.esrd}</option>
                          <option value="disability">{mspReasons.disability}</option>
                          <option value="workers_compensation">
                            {mspReasons.workers_compensation}
                          </option>
                          <option value="liability">{mspReasons.liability}</option>
                          <option value="other">{mspReasons.other}</option>
                          <option value="unknown">Reason unknown</option>
                        </select>
                      </label>
                      <p>
                        Verify the applicable claim or coverage dates and payer order for the
                        planned services.
                      </p>
                    </>
                  )}
                  {reason && (
                    <label className="prebooking-medicare-check">
                      <input
                        type="checkbox"
                        required
                        checked={coordination}
                        onChange={(event) => setCoordination(event.target.checked)}
                      />
                      Verified the coordination record and applicable primary payer for this visit
                    </label>
                  )}
                </fieldset>
              )}
              {error && (
                <p className="staff-alert staff-error" role="alert">
                  {error}
                </p>
              )}
              <button type="submit" className="staff-primary" disabled={!ready || busy}>
                {busy ? 'Confirming insurance…' : 'Confirm insurance for scheduling'}
              </button>
            </form>
          )}
        </>
      )}
    </section>
  )
}
