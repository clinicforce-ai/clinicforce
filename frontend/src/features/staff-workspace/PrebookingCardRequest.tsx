import { useEffect, useRef, useState, type FormEvent } from 'react'
import InsuranceCards from '../insurance-card/InsuranceCards'
import {
  getPrebookingCardLink,
  requestPrebookingCard,
} from '../../services/api/prebooking-eligibility'

export default function PrebookingCardRequest({
  ecwIntakeId,
  ecwLoading,
  suggestedEmail,
  onCardReceived,
}: {
  ecwIntakeId: string | null
  ecwLoading: boolean
  suggestedEmail: string
  onCardReceived: () => void
}) {
  const [open, setOpen] = useState(false)
  const [email, setEmail] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const [linkId, setLinkId] = useState<string | null>(null)
  const [uploadedIntakeId, setUploadedIntakeId] = useState<string | null>(null)
  const requestId = useRef<string | null>(null)

  useEffect(() => {
    if (!linkId) return
    let active = true
    const timer = window.setInterval(() => {
      void getPrebookingCardLink(linkId)
        .then((link) => {
          if (!active) return
          if (link.status === 'received' && link.intake_id) {
            setUploadedIntakeId(link.intake_id)
            onCardReceived()
            window.clearInterval(timer)
          } else if (link.status === 'expired' || link.status === 'revoked') {
            setNotice('This upload link is no longer available. Send a new request if needed.')
            window.clearInterval(timer)
          }
        })
        .catch(() => {})
    }, 10_000)
    return () => {
      active = false
      window.clearInterval(timer)
    }
  }, [linkId, onCardReceived])

  async function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || ecwLoading) return
    setBusy(true)
    setError('')
    setNotice('')
    const key = requestId.current || crypto.randomUUID()
    requestId.current = key
    try {
      const result = await requestPrebookingCard(
        ecwIntakeId
          ? { request_id: key, intake_id: ecwIntakeId }
          : { request_id: key, recipient: email.trim() },
      )
      if (result.link_id) setLinkId(result.link_id)
      if (result.status === 'accepted') {
        requestId.current = null
        setOpen(false)
        setNotice(
          `SES accepted the card request to ${result.recipient} from your staff email. Inbox delivery is not confirmed.`,
        )
      } else if (result.status === 'failed') {
        requestId.current = null
        setError(result.detail)
      } else {
        setError(
          result.detail || 'The send result is unknown. Check SES activity before a new request.',
        )
      }
    } catch (caught) {
      setError(
        caught instanceof Error
          ? caught.message
          : 'The request could not be confirmed. Check SES activity before trying again.',
      )
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="staff-panel prebooking-card-request" aria-label="Request insurance card">
      <h2>Insurance card</h2>
      <p className="staff-small staff-muted">
        Request a card only when needed. This does not schedule an appointment.
      </p>
      {!open ? (
        <button
          type="button"
          className="staff-primary"
          onClick={() => {
            setEmail(suggestedEmail)
            setOpen(true)
          }}
        >
          Request insurance card
        </button>
      ) : (
        <form onSubmit={(event) => void send(event)}>
          {!ecwIntakeId && (
            <label className="staff-field">
              <span>Email address confirmed with caller</span>
              <input
                type="email"
                required
                maxLength={254}
                value={email}
                onChange={(event) => setEmail(event.target.value)}
                disabled={busy}
              />
              <small>
                A payer email, when available, is only a suggestion. Confirm the address with the
                caller before sending.
              </small>
            </label>
          )}
          {ecwIntakeId && (
            <p className="staff-small">
              ClinicForce will read the current email from this matching NMCT eCW patient.
            </p>
          )}
          <button className="staff-primary" disabled={busy || ecwLoading}>
            {busy ? 'Sending…' : 'Email upload link'}
          </button>
          <button
            type="button"
            className="staff-text-button"
            disabled={busy}
            onClick={() => setOpen(false)}
          >
            Cancel
          </button>
        </form>
      )}
      {notice && <p role="status">{notice}</p>}
      {error && (
        <p role="alert" className="staff-error">
          {error}
        </p>
      )}
      {uploadedIntakeId && (
        <div>
          <p className="staff-small">
            Card uploaded. Review the patient's submitted identity before using this card for
            registration.
          </p>
          <InsuranceCards intakeId={uploadedIntakeId} background inline />
        </div>
      )}
    </section>
  )
}
