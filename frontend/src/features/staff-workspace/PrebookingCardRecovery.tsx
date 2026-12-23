import { useEffect, useRef, useState, type FormEvent } from 'react'
import { ApiError } from '../../services/api/client'
import {
  getPrebookingCardRecovery,
  submitPrebookingIdentity,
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
  requiredNames = [],
  medicare = false,
}: {
  recovery: NonNullable<PrebookingEstimate['card_recovery']>
  onEstimate: (estimate: PrebookingEstimate) => void
  nameRequirement?: string
  requiredNames?: NonNullable<PrebookingEstimate['required_patient_identity_fields']>
  medicare?: boolean
}) {
  const [state, setState] = useState<keyof typeof messages>('awaiting_card')
  const [copied, setCopied] = useState(false)
  const [failure, setFailure] = useState<string | null>(null)
  const [retryCount, setRetryCount] = useState(0)
  const [names, setNames] = useState({ given_name: '', family_name: '' })
  const [submitting, setSubmitting] = useState(false)
  const [submissionError, setSubmissionError] = useState<string | null>(null)
  const submissionPending = useRef(false)
  const mounted = useRef(true)
  const linkId = recovery.link_id
  const askForName = nameRequirement && state === 'awaiting_card'
  const prompt = useRef<HTMLHeadingElement>(null)
  const allNamesEntered =
    requiredNames.length > 0 && requiredNames.every((field) => names[field].trim())

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])

  async function submitNames(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!askForName || !allNamesEntered || submissionPending.current) return
    const submittedNames = Object.fromEntries(
      requiredNames.map((field) => [field, names[field].trim()]),
    )
    submissionPending.current = true
    setSubmitting(true)
    setSubmissionError(null)
    setFailure(null)
    try {
      const value = await submitPrebookingIdentity(linkId, submittedNames)
      if (!mounted.current) return
      setState(value.state)
      if (value.state === 'complete' && value.result) onEstimate(value.result)
    } catch (cause) {
      if (mounted.current)
        setSubmissionError(
          cause instanceof ApiError
            ? cause.message
            : 'ClinicForce could not submit the missing name. Retry these details to resume the existing estimate.',
        )
    } finally {
      submissionPending.current = false
      if (mounted.current) setSubmitting(false)
    }
  }

  useEffect(() => {
    if (nameRequirement) {
      prompt.current?.focus({ preventScroll: true })
      prompt.current?.scrollIntoView({ behavior: 'instant', block: 'start' })
    }
  }, [nameRequirement])

  useEffect(() => {
    if (submitting) return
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
        if (!active || submissionPending.current) return
        failedReads = 0
        setState(value.state)
        if (value.state !== 'awaiting_card') setSubmissionError(null)
        if (value.state === 'complete') {
          if (value.result) onEstimate(value.result)
          else
            setFailure(
              'The request completed without an estimate. Retry its status before repeating a payer check.',
            )
        }
        if (value.state !== 'awaiting_card' && value.state !== 'checking') return
      } catch (cause) {
        if (!active || submissionPending.current) return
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
  }, [linkId, onEstimate, retryCount, submitting])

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
          ? medicare
            ? 'Medicare requires the missing name before verifying coverage and the deductible. Enter the patient’s name. A card upload is optional. ClinicForce will continue this estimate automatically.'
            : 'The payer could not identify the patient using the member ID and birth date. Enter the patient’s name. A card upload is optional. ClinicForce will continue insurance discovery and this estimate automatically.'
          : messages[state]}
      </p>
      {askForName && (
        <form onSubmit={(event) => void submitNames(event)} className="prebooking-name-form">
          <div className="staff-two-columns">
            {requiredNames.map((field) => (
              <label key={field} className="staff-field">
                {field === 'given_name' ? 'First name' : 'Surname'}
                <input
                  name={field}
                  value={names[field]}
                  onChange={(event) =>
                    setNames((current) => ({ ...current, [field]: event.target.value }))
                  }
                  autoComplete="off"
                  maxLength={100}
                  required
                  disabled={submitting}
                />
              </label>
            ))}
          </div>
          <button type="submit" className="staff-primary" disabled={submitting || !allNamesEntered}>
            {submitting ? 'Submitting…' : 'Try again'}
          </button>
          {submissionError && (
            <p role="alert" className="staff-alert staff-error">
              {submissionError}
            </p>
          )}
        </form>
      )}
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
          <a className="staff-text-button" href={recovery.url} target="_blank" rel="noreferrer">
            {askForName ? 'Open secure patient form instead' : 'Open secure patient information'}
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
