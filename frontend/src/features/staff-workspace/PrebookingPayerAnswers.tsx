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

    pending.current = true
    setBusy(true)
    setError('')
    try {
      const estimate = await verifyPrebookingPayerAnswers({
        verification_token: verification.verification_token,
        reference: reference.trim(),
        deductible_remaining_cents: deductibleCents,
        oop_remaining_cents: oopCents,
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
        Enter only the remaining balances the payer confirmed apply to this member on {serviceDate}
        {lines.length > 0 && (
          <> for {lines.map(({ code, units }) => `CPT ${code} × ${units}`).join(', ')}</>
        )}
        . Use the balance that governs these services under this plan and provider’s network tier.
      </p>
      <form onSubmit={(event) => void submit(event)} autoComplete="off">
        <div className="staff-two-columns">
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
