import type { getPrebookingOptions } from '../../services/api/prebooking-eligibility'

type Payer = Awaited<ReturnType<typeof getPrebookingOptions>>['payers'][number]

export default function PrebookingInsurerField({
  insurer,
  payerId,
  payers,
  optionsState,
  busy,
  onText,
  onSelect,
}: {
  insurer: string
  payerId: string
  payers: Payer[]
  optionsState: 'idle' | 'loading' | 'ready' | 'failed'
  busy: boolean
  onText: (value: string) => void
  onSelect: (payer: Payer) => void
}) {
  return (
    <div className="staff-field">
      <label htmlFor="prebooking-insurer">Insurance company *</label>
      <input
        id="prebooking-insurer"
        value={insurer}
        maxLength={200}
        disabled={busy}
        aria-describedby="prebooking-insurer-help"
        placeholder="Search an insurer or enter Self-pay"
        onChange={(event) => onText(event.target.value)}
      />
      {payers.length > 0 && !payerId && !/^(self[ -]pay|no insurance)$/i.test(insurer.trim()) && (
        <div
          className="prebooking-payer-options"
          role="listbox"
          aria-label="Matching insurance companies"
        >
          {payers.map((payer) => (
            <button
              key={payer.id}
              type="button"
              role="option"
              aria-selected={false}
              disabled={busy}
              onClick={() => onSelect(payer)}
            >
              {payer.name} ({payer.id})
              {payer.eligibility_support === 'NOT_SUPPORTED'
                ? ' · Stedi eligibility unavailable'
                : ''}
            </button>
          ))}
        </div>
      )}
      <small id="prebooking-insurer-help" aria-live="polite">
        {/^(self[ -]pay|no insurance)$/i.test(insurer.trim())
          ? 'Leave member ID blank for an approved self-pay quote.'
          : payerId
            ? 'Insurer selected.'
            : optionsState === 'loading'
              ? 'Searching insurance companies…'
              : optionsState === 'ready' && !payers.length
                ? 'No matching insurer found. Search the administrator shown on the card.'
                : optionsState === 'failed'
                  ? 'Payer search is unavailable. Try again when the directory is available.'
                  : 'Select the insurer from the search results when available.'}
      </small>
      {/\b(?:phcs|multiplan)\b/i.test(insurer) && !/\bsbma\b/i.test(insurer) && (
        <small>
          PHCS and MultiPlan name a provider network. Search for the benefits administrator printed
          on the card, such as SBMA.
        </small>
      )}
    </div>
  )
}
