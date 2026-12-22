import { Minus, Plus } from 'lucide-react'

/** The booked-visit and pre-booking planners use the same clinical quantity control. */
export function ServiceQuantityStepper({
  code,
  units,
  label,
  maximum,
  busy,
  onDelta,
}: {
  code: string
  units: number
  label: string
  maximum: number
  busy: boolean
  onDelta: (delta: number) => void
}) {
  const drug = code.startsWith('J')
  return (
    <div className="procedure-quantity">
      <span>{label}</span>
      <div className="quantity-stepper">
        {drug && (
          <button
            type="button"
            aria-label={`Decrease ${code} by 10 units`}
            disabled={busy || units <= 1}
            onClick={() => onDelta(-10)}
          >
            −10
          </button>
        )}
        <button
          type="button"
          aria-label={`Decrease ${code} quantity`}
          disabled={busy || units <= 1}
          onClick={() => onDelta(-1)}
        >
          <Minus size={16} />
        </button>
        <output aria-label={`${code} quantity`} aria-live="polite">
          {units || '—'}
        </output>
        <button
          type="button"
          aria-label={`Increase ${code} quantity`}
          disabled={busy || units >= maximum}
          onClick={() => onDelta(1)}
        >
          <Plus size={16} />
        </button>
        {drug && (
          <button
            type="button"
            aria-label={`Increase ${code} by 10 units`}
            disabled={busy || units >= maximum}
            onClick={() => onDelta(10)}
          >
            +10
          </button>
        )}
      </div>
    </div>
  )
}
