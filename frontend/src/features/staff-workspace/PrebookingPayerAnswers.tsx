import { useEffect, useRef, useState, type FormEvent } from 'react'
import {
  verifyPrebookingPayerAnswers,
  type PrebookingEstimate,
} from '../../services/api/prebooking-eligibility'

function remainingCents(value: string): number | undefined {
  if (!/^(?:\d{1,7}(?:\.\d{0,2})?|\.\d{1,2})$/.test(value)) return
  const cents = Math.round(Number(value) * 100)
  if (cents <= 100_000_000) return cents
}

export default function PrebookingPayerAnswers({
  verification,
  serviceDate,
  lines,
  onEstimate,
}: {
  verification: NonNullable<PrebookingEstimate['payer_answer_verification']>
  serviceDate: string
  lines: PrebookingEstimate['lines']
  onEstimate: (estimate: PrebookingEstimate) => void
}) {
  const [reference, setReference] = useState('')
  const [deductible, setDeductible] = useState('')
  const [outOfPocket, setOutOfPocket] = useState('')
  const [deductibleApplies, setDeductibleApplies] = useState('')
  const [copay, setCopay] = useState('')
  const [coinsurance, setCoinsurance] = useState('')
  const [sequence, setSequence] = useState<'deductible_first' | 'copay_first' | ''>('')
  const bothCharges = Boolean(
    verification.cost_share_sequence &&
    (verification.copay ? Number(copay) > 0 : Number(lines[0]?.benefits?.copay_cents) > 0) &&
    (verification.coinsurance
      ? Number(coinsurance) > 0
      : Number(lines[0]?.benefits?.coinsurance_percent) > 0),
  )
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const pending = useRef(false)

  useEffect(
    () => () => {
      pending.current = false
    },
    [],
  )

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (pending.current) return
    const deductibleCents = verification.deductible ? remainingCents(deductible.trim()) : undefined
    const oopCents = verification.out_of_pocket ? remainingCents(outOfPocket.trim()) : undefined
    const copayCents = verification.copay ? remainingCents(copay.trim()) : undefined
    const coinsuranceBasisPoints = verification.coinsurance
      ? remainingCents(coinsurance.trim())
      : undefined
    if (!reference.trim()) {
      setError('Enter the payer’s call reference.')
      return
    }
    if (
      (verification.deductible && deductibleCents === undefined) ||
      (verification.out_of_pocket && oopCents === undefined)
    ) {
      setError(
        'Enter each required balance in dollars and cents. Use 0 if the payer verified nothing remains.',
      )
      return
    }

    if (
      (verification.copay && copayCents === undefined) ||
      (verification.coinsurance &&
        (coinsuranceBasisPoints === undefined || coinsuranceBasisPoints > 10000)) ||
      (verification.deductible_applies && !deductibleApplies) ||
      (bothCharges && !sequence)
    ) {
      setError(
        'Enter the confirmed cost sharing and whether the deductible applies. Use 0 for a confirmed zero copay or coinsurance.',
      )
      return
    }

    pending.current = true
    setBusy(true)
    setError('')
    try {
      const estimate = await verifyPrebookingPayerAnswers({
        verification_token: verification.verification_token,
        reference: reference.trim(),
        deductible_remaining_cents: deductibleCents,
        oop_remaining_cents: oopCents,
        deductible_applies: verification.deductible_applies
          ? deductibleApplies === 'yes'
          : undefined,
        copay_cents: copayCents,
        coinsurance_basis_points: coinsuranceBasisPoints,
        cost_share_sequence: bothCharges && sequence ? sequence : undefined,
      })
      if (pending.current) onEstimate(estimate)
    } catch (cause) {
      if (pending.current) {
        setError(cause instanceof Error ? cause.message : 'Could not recalculate the visit amount.')
      }
    } finally {
      if (pending.current) setBusy(false)
      pending.current = false
    }
  }

  return (
    <details className="prebooking-payer-answers">
      <summary>Record verified payer answers</summary>
      <p>
        Enter the financial terms the payer confirmed apply to this member on {serviceDate}
        {lines.length > 0 && (
          <> for {lines.map(({ code, units }) => `CPT ${code} × ${units}`).join(', ')}</>
        )}
        . Use the cost sharing and balances that govern these services under this plan and
        provider’s network tier.
      </p>
      <form onSubmit={(event) => void submit(event)} autoComplete="off">
        <div className="staff-two-columns">
          {verification.deductible_applies && (
            <label className="staff-field">
              Does the deductible apply to this service?
              <select
                required
                disabled={busy}
                value={deductibleApplies}
                onChange={(event) => setDeductibleApplies(event.target.value)}
              >
                <option value="">Choose verified answer</option>
                <option value="yes">Yes</option>
                <option value="no">No</option>
              </select>
            </label>
          )}
          {verification.copay && (
            <label className="staff-field">
              Applicable copay for this service ($)
              <input
                inputMode="decimal"
                required
                value={copay}
                disabled={busy}
                onChange={(event) => setCopay(event.target.value)}
              />
            </label>
          )}
          {verification.coinsurance && (
            <label className="staff-field">
              Applicable coinsurance (%)
              <input
                inputMode="decimal"
                required
                value={coinsurance}
                disabled={busy}
                onChange={(event) => setCoinsurance(event.target.value)}
              />
            </label>
          )}
          {bothCharges && (
            <label className="staff-field">
              Payer-confirmed order of cost sharing
              <select
                required
                disabled={busy}
                value={sequence}
                onChange={(event) => setSequence(event.target.value as typeof sequence)}
              >
                <option value="">Choose verified order</option>
                <option value="deductible_first">Deductible and coinsurance before copay</option>
                <option value="copay_first">Copay before deductible and coinsurance</option>
              </select>
            </label>
          )}
          {verification.deductible && (
            <label className="staff-field">
              Applicable deductible remaining ($)
              <input
                inputMode="decimal"
                required
                value={deductible}
                disabled={busy}
                onChange={(event) => setDeductible(event.target.value)}
              />
            </label>
          )}
          {verification.out_of_pocket && (
            <label className="staff-field">
              Applicable out-of-pocket remaining ($)
              <input
                inputMode="decimal"
                required
                value={outOfPocket}
                disabled={busy}
                onChange={(event) => setOutOfPocket(event.target.value)}
              />
            </label>
          )}
        </div>
        <label className="staff-field">
          Payer call reference
          <input
            value={reference}
            required
            maxLength={120}
            disabled={busy}
            onChange={(event) => setReference(event.target.value)}
          />
          <small>
            Use the payer’s reference number. Keep patient identifiers out of this field.
          </small>
        </label>
        {error && (
          <p role="alert" className="staff-alert staff-error">
            {error}
          </p>
        )}
        <button type="submit" className="staff-primary" disabled={busy}>
          {busy ? 'Recalculating…' : 'Recalculate arrival amount'}
        </button>
      </form>
    </details>
  )
}
