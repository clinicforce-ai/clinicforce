type Relationship = 'self' | 'dependent'
type Subscriber = { given: string; family: string; birth: string }

export default function StaffPrebookingOtherDetails({
  relationship,
  subscriber,
  serviceDate,
  busy,
  today,
  onRelationshipChange,
  onSubscriberChange,
  onServiceDateChange,
}: {
  relationship: Relationship
  subscriber: Subscriber
  serviceDate: string
  busy: boolean
  today: string
  onRelationshipChange: (value: Relationship) => void
  onSubscriberChange: (key: keyof Subscriber, value: string) => void
  onServiceDateChange: (value: string) => void
}) {
  return (
    <details className="prebooking-more-options">
      <summary>Other details: dependent and visit date</summary>
      <div className="staff-two-columns">
        <label className="staff-field">
          <span>Insurance belongs to</span>
          <select
            value={relationship}
            disabled={busy}
            onChange={(event) => onRelationshipChange(event.target.value as Relationship)}
          >
            <option value="self">Patient</option>
            <option value="dependent">Someone else (dependent)</option>
          </select>
        </label>
        {relationship === 'dependent' && (
          <>
            <label className="staff-field">
              <span>Policyholder's first name *</span>
              <input
                value={subscriber.given}
                required
                maxLength={100}
                disabled={busy}
                onChange={(event) => onSubscriberChange('given', event.target.value)}
              />
            </label>
            <label className="staff-field">
              <span>Policyholder's last name *</span>
              <input
                value={subscriber.family}
                required
                maxLength={100}
                disabled={busy}
                onChange={(event) => onSubscriberChange('family', event.target.value)}
              />
            </label>
            <label className="staff-field">
              <span>Policyholder's birth date *</span>
              <input
                type="date"
                value={subscriber.birth}
                required
                min="1850-01-01"
                max={today}
                disabled={busy}
                onChange={(event) => onSubscriberChange('birth', event.target.value)}
              />
            </label>
          </>
        )}
        <label className="staff-field">
          <span>Possible service date</span>
          <input
            type="date"
            value={serviceDate}
            min={today}
            disabled={busy}
            onChange={(event) => onServiceDateChange(event.target.value)}
          />
          <small>Blank checks today. Some payers reject future dates.</small>
        </label>
      </div>
    </details>
  )
}
