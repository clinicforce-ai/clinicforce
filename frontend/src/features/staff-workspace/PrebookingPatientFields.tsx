import type { PrebookingEstimateIdentity } from '../../services/api/prebooking-eligibility'

type Props = {
  form: PrebookingEstimateIdentity
  today: string
  busy: boolean
  onPatientChange: (key: keyof PrebookingEstimateIdentity, value: string) => void
}

export default function PrebookingPatientFields({ form, today, busy, onPatientChange }: Props) {
  return (
    <>
      <label className="staff-field">
        <span>Patient's birth date *</span>
        <input
          type="date"
          value={form.birth_date}
          required
          min="1850-01-01"
          max={today}
          disabled={busy}
          onChange={(event) => onPatientChange('birth_date', event.target.value)}
        />
      </label>
      <label className="staff-field">
        <span>Member ID (if available)</span>
        <input
          value={form.member_id}
          maxLength={80}
          disabled={busy}
          onChange={(event) => onPatientChange('member_id', event.target.value)}
        />
        <small>Enter the complete ID from the insurance card.</small>
      </label>
    </>
  )
}
