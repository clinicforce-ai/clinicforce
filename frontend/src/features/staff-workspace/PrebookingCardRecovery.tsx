import { useEffect, useRef, useState } from 'react'
import { ApiError } from '../../services/api/client'
import {
  getPrebookingCardRecovery,
  type PrebookingEstimate,
} from '../../services/api/prebooking-eligibility'

const MAX_READ_FAILURES = 3
const MAX_WAIT_MS = 15 * 60 * 1000

function pollingError(cause: unknown) {
  if (cause instanceof ApiError) {
    if (cause.status === 401)
      return 'Your session expired. Sign in again and retry this patient information status.'
    if (cause.status === 403)
      return 'Use the clinic account that requested this link and retry its status.'
    if (cause.status === 404)
      return 'This patient information request is unavailable or has expired. Verify the request before sending another link.'
  }
  return 'ClinicForce could not reach the patient information service. Retry the existing status; this will not submit an insurance inquiry.'
}

const messages = {
  awaiting_card:
    'Share this one-use link with the patient. They can provide their name and insurance details, with a card if available. ClinicForce will continue this estimate automatically.',
  checking: 'Patient information received. ClinicForce is checking insurance coverage.',
  complete: 'ClinicForce updated the estimate.',
  card_unavailable:
    'The card was received but could not be read. A clearer card or corrected patient information is needed; do not repeat the unchanged payer inquiry.',
  card_unverified:
    'The supplied information did not verify this patient’s insurance identity. Obtain corrected policy details before another payer inquiry.',
  visit_date_passed: 'The planned visit date has passed. Start a check for the new visit date.',
  review_submission:
    'The check may have reached Stedi. Review transaction activity before checking again.',
  expired:
    'This upload link has expired. Contact ClinicForce support for a replacement link for this estimate.',
}

export default function PrebookingCardRecovery({
  recovery,
  onEstimate,
  nameRequirement,
}: {
  recovery: NonNullable<PrebookingEstimate['card_recovery']>
  onEstimate: (estimate: PrebookingEstimate) => void
  nameRequirement?: string
}) {
  const [state, setState] = useState<keyof typeof messages>('awaiting_card')
  const [copied, setCopied] = useState(false)
  const [failure, setFailure] = useState<string | null>(null)
  const [retryCount, setRetryCount] = useState(0)
  const linkId = recovery.link_id
  const askForName = nameRequirement && state === 'awaiting_card'
  const prompt = useRef<HTMLHeadingElement>(null)

  useEffect(() => {
    if (nameRequirement) prompt.current?.focus()
  }, [nameRequirement])

  useEffect(() => {
    let active = true
    let timer: number | undefined
    let failedReads = 0
    const deadline = Date.now() + MAX_WAIT_MS
    async function poll() {
      if (Date.now() >= deadline) {
        if (active)
          setFailure(
            'The status check is paused. Retry the existing patient information request to continue monitoring.',
          )
        return
      }
      try {
        const value = await getPrebookingCardRecovery(linkId)
        if (!active) return
        failedReads = 0
        setState(value.state)
        if (value.state === 'complete') {
          if (value.result) onEstimate(value.result)
          else
            setFailure(
              'The request completed without an estimate. Retry its status before repeating a payer check.',
            )
        }
        if (value.state !== 'awaiting_card' && value.state !== 'checking') return
      } catch (cause) {
        if (!active) return
        failedReads++
        if (
          (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) ||
          failedReads >= MAX_READ_FAILURES
        ) {
          setFailure(pollingError(cause))
          return
        }
      }
      timer = window.setTimeout(() => void poll(), 8_000)
    }
    void poll()
    return () => {
      active = false
      window.clearTimeout(timer)
    }
  }, [linkId, onEstimate, retryCount])

  return (
    <section
      className="staff-panel prebooking-card-request"
      aria-label="Secure patient insurance information"
    >
      <h2
        className={askForName ? 'prebooking-required-name' : undefined}
        ref={askForName ? prompt : undefined}
        tabIndex={askForName ? -1 : undefined}
      >
        {askForName ? `I need the patient’s ${nameRequirement}` : 'Patient insurance information'}
      </h2>
      <p role="status">
        {askForName
          ? 'Medicare requires the missing name before verifying coverage and the deductible. Enter it as printed on the Medicare card and confirm the birth date in the secure form. A card upload is optional. ClinicForce will continue this estimate automatically.'
          : messages[state]}
      </p>
      {failure && (
        <>
          <p role="alert" className="staff-alert">
            {failure}
          </p>
          <button
            type="button"
            className="staff-text-button"
            onClick={() => {
              setFailure(null)
              setRetryCount((count) => count + 1)
            }}
          >
            Retry patient information status
          </button>
        </>
      )}
      {state === 'awaiting_card' && (
        <>
          <a
            className={askForName ? 'staff-primary prebooking-name-action' : 'staff-text-button'}
            href={recovery.url}
            target="_blank"
            rel="noreferrer"
          >
            {askForName ? `Enter ${nameRequirement}` : 'Open secure patient information'}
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
