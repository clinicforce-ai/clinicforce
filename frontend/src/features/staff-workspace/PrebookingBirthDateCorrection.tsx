import { useEffect, useRef, useState, type FormEvent } from 'react'
import type { PrebookingEstimate } from '../../services/api/prebooking-eligibility'

function transposedBirthDate(value: string) {
  const [year, month, day] = value.split('-')
  if (!year || !month || !day || Number(day) > 12 || day === month) return ''
  return `${year}-${day}-${month}`
}

export default function PrebookingBirthDateCorrection({
  result,
  onCorrect,
}: {
  result: PrebookingEstimate
  onCorrect: (date: string) => void
}) {
  const reversed = result.eligibility_recovery?.birth_date === 'month_day_swap_verified'
  const original = result.patient_birth_date || ''
  const [birthDate, setBirthDate] = useState(reversed ? transposedBirthDate(original) : '')
  const heading = useRef<HTMLHeadingElement>(null)
  const submitted = useRef(false)
  const formatted = birthDate
    ? new Intl.DateTimeFormat('en-US', { dateStyle: 'long', timeZone: 'UTC' }).format(
        new Date(`${birthDate}T00:00:00Z`),
      )
    : ''
  useEffect(() => {
    heading.current?.focus({ preventScroll: true })
    heading.current?.scrollIntoView({ block: 'start', behavior: 'instant' })
  }, [])
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!birthDate || birthDate === original || submitted.current) return
    submitted.current = true
    onCorrect(birthDate)
  }
  return (
    <section className="staff-panel prebooking-card-request" aria-label="Correct date of birth">
      <h2 className="prebooking-required-name" ref={heading} tabIndex={-1}>
        Please confirm the patient’s date of birth
      </h2>
      <p>
        {reversed
          ? 'The insurer rejected the entered date. Verified previous insurance evidence suggests that the month and day were reversed. Confirm the correct date before continuing.'
          : 'The insurer rejected the entered date of birth. Enter the correct birth date before continuing.'}
      </p>
      <form onSubmit={submit} className="prebooking-name-form">
        <label className="staff-field">
          Correct date of birth
          <input
            type="date"
            value={birthDate}
            onChange={(event) => setBirthDate(event.target.value)}
            required
          />
        </label>
        {formatted && <p>Confirm {formatted}</p>}
        <button
          type="submit"
          className="staff-primary"
          disabled={!birthDate || birthDate === original}
        >
          Try again
        </button>
      </form>
    </section>
  )
}
