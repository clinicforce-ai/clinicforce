export type PrebookingBillingCheck = {
  status: 'qmb' | 'not_qmb'
  reference: string
  notes: string
}

export default function PrebookingBillingProtection({
  value,
  onChange,
  disabled,
}: {
  value: PrebookingBillingCheck | null
  onChange: (value: PrebookingBillingCheck | null) => void
  disabled: boolean
}) {
  return (
    <fieldset className="staff-panel">
      <legend>Medicare billing protection (administrator verified)</legend>
      <p className="staff-small">
        For Medicare Advantage, check this member’s QMB status in a current payer or Medicaid
        source. An unknown status cannot authorize collecting the reported copay.
      </p>
      <label className="staff-field">
        <span>Verified QMB status</span>
        <select
          value={value?.status || ''}
          disabled={disabled}
          onChange={(event) =>
            onChange(
              event.target.value
                ? {
                    status: event.target.value as PrebookingBillingCheck['status'],
                    reference: '',
                    notes: '',
                  }
                : null,
            )
          }
        >
          <option value="">Not verified</option>
          <option value="qmb">QMB protected</option>
          <option value="not_qmb">Verified not QMB</option>
        </select>
      </label>
      {value && (
        <>
          <label className="staff-field">
            <span>Payer or Medicaid reference</span>
            <input
              value={value.reference}
              minLength={8}
              maxLength={500}
              required
              disabled={disabled}
              onChange={(event) => onChange({ ...value, reference: event.target.value })}
            />
          </label>
          <label className="staff-field">
            <span>What the source confirmed</span>
            <input
              value={value.notes}
              minLength={10}
              maxLength={2000}
              required
              disabled={disabled}
              onChange={(event) => onChange({ ...value, notes: event.target.value })}
            />
          </label>
        </>
      )}
    </fieldset>
  )
}
