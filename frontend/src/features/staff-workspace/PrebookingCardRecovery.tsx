import { useEffect, useState } from 'react'
import {
  getPrebookingCardRecovery,
  type PrebookingEstimate,
} from '../../services/api/prebooking-eligibility'

const messages = {
  awaiting_card:
    'Share this one-use upload link with the patient. ClinicForce will verify the card and continue this estimate automatically.',
  checking: 'Card verified. ClinicForce is checking Medicare coverage.',
  complete: 'ClinicForce updated the estimate.',
  card_unavailable:
    'The card was received but could not be read. Start another check to request a clearer card.',
  card_unverified:
    'The card did not verify this patient’s Medicare number and name. Start another check to request the current card.',
  visit_date_passed: 'The planned visit date has passed. Start a check for the new visit date.',
  review_submission:
    'The check may have reached Stedi. Review transaction activity before checking again.',
  expired: 'This upload link has expired. Start another check to request a new link.',
}

export default function PrebookingCardRecovery({
  recovery,
  onEstimate,
}: {
  recovery: NonNullable<PrebookingEstimate['card_recovery']>
  onEstimate: (estimate: PrebookingEstimate) => void
}) {
  const [state, setState] = useState<keyof typeof messages>('awaiting_card')
  const [copied, setCopied] = useState(false)
  const linkId = recovery.link_id

  useEffect(() => {
    let active = true
    let timer: number | undefined
    async function poll() {
      try {
        const value = await getPrebookingCardRecovery(linkId)
        if (!active) return
        setState(value.state)
        if (value.state === 'complete' && value.result) onEstimate(value.result)
        if (value.state !== 'awaiting_card' && value.state !== 'checking') return
      } catch {
        if (!active) return
      }
      timer = window.setTimeout(() => void poll(), 8_000)
    }
    void poll()
    return () => {
      active = false
      window.clearTimeout(timer)
    }
  }, [linkId, onEstimate])

  return (
    <section
      className="staff-panel prebooking-card-request"
      aria-label="Secure Medicare card capture"
    >
      <h2>Medicare card</h2>
      <p role="status">{messages[state]}</p>
      {state === 'awaiting_card' && (
        <>
          <a className="staff-text-button" href={recovery.url} target="_blank" rel="noreferrer">
            Open secure patient card upload
          </a>
          <button
            type="button"
            className="staff-text-button"
            onClick={() => {
              void navigator.clipboard.writeText(recovery.url).then(() => setCopied(true))
            }}
          >
            {copied ? 'Link copied' : 'Copy link for patient'}
          </button>
        </>
      )}
    </section>
  )
}
