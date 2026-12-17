import type { PrebookingDetails } from '../../services/api/prebooking-eligibility'

type Props = {
  form: PrebookingDetails
  today: string
  serviceDate: string
  relationship: 'self' | 'dependent'
  subscriberFirst: string
  subscriberLast: string
  subscriberBirth: string
  busy: boolean
  onPatientChange: (key: keyof PrebookingDetails, value: string) => void
  onServiceDate: (value: string) => void
  onRelationship: (value: 'self' | 'dependent') => void
  onSubscriberFirst: (value: string) => void
  onSubscriberLast: (value: string) => void
  onSubscriberBirth: (value: string) => void
}

export default function PrebookingPatientFields(props: Props) {
  const {
    form,
    today,
    serviceDate,
    relationship,
    subscriberFirst,
    subscriberLast,
    subscriberBirth,
    busy,
    onPatientChange,
  } = props
  return (
    <>
      <label className="staff-field">
        <span>Patient first name on insurance card *</span>
        <input
          value={form.given_name}
          required
          maxLength={100}
          disabled={busy}
          onChange={(event) => onPatientChange('given_name', event.target.value)}
        />
      </label>
      <label className="staff-field">
        <span>Patient last name on insurance card *</span>
        <input
          value={form.family_name}
          required
          maxLength={100}
          disabled={busy}
          onChange={(event) => onPatientChange('family_name', event.target.value)}
        />
      </label>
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
      <label className="staff-field">
        <span>Expected visit date *</span>
        <input
          type="date"
          value={serviceDate}
          required
          min={today}
          disabled={busy}
          onChange={(event) => props.onServiceDate(event.target.value)}
        />
      </label>
      <label className="staff-field">
        <span>Relationship to policyholder *</span>
        <select
          value={relationship}
          disabled={busy}
          onChange={(event) => props.onRelationship(event.target.value as 'self' | 'dependent')}
        >
          <option value="self">Self</option>
          <option value="dependent">Dependent</option>
        </select>
      </label>
      {relationship === 'dependent' && (
        <>
          <label className="staff-field">
            <span>Policyholder first name *</span>
            <input
              value={subscriberFirst}
              required
              maxLength={100}
              disabled={busy}
              onChange={(event) => props.onSubscriberFirst(event.target.value)}
            />
          </label>
          <label className="staff-field">
            <span>Policyholder last name *</span>
            <input
              value={subscriberLast}
              required
              maxLength={100}
              disabled={busy}
              onChange={(event) => props.onSubscriberLast(event.target.value)}
            />
          </label>
          <label className="staff-field">
            <span>Policyholder birth date (if known)</span>
            <input
              type="date"
              value={subscriberBirth}
              max={today}
              disabled={busy}
              onChange={(event) => props.onSubscriberBirth(event.target.value)}
            />
          </label>
        </>
      )}
    </>
  )
}
