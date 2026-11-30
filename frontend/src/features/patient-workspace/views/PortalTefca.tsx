import { useEffect, useState } from 'react'
import { Building2, LoaderCircle } from 'lucide-react'
import { beginIdmeAuthorization } from '../../../services/api/idme'
import {
  getTefcaStatus,
  grantTefcaConsent,
  revokeTefcaConsent,
  type TefcaStatus,
} from '../../../services/api/tefca'
import type { WorkspaceTab } from '../portal-types'

export function PortalTefca({
  workspaceTab,
  patientId,
}: {
  workspaceTab: WorkspaceTab
  patientId: string
}) {
  const [status, setStatus] = useState<TefcaStatus | null>(null)
  const [accepted, setAccepted] = useState(false)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')

  useEffect(() => {
    let active = true
    void getTefcaStatus()
      .then((value) => {
        if (active) setStatus(value)
      })
      .catch(() => {
        if (active) setMessage('Unable to check your records connection.')
      })
    return () => {
      active = false
    }
  }, [patientId])

  const grant = async () => {
    if (!status || !accepted) return
    setBusy(true)
    setMessage('')
    try {
      setStatus(await grantTefcaConsent(status.current_notice_version))
      setAccepted(false)
      setMessage('Your consent is saved. Verify with ID.me to request records.')
    } catch {
      setMessage('Consent could not be saved. Please try again.')
    } finally {
      setBusy(false)
    }
  }

  const revoke = async () => {
    setBusy(true)
    setMessage('')
    try {
      setStatus(await revokeTefcaConsent())
      setMessage(
        'Consent revoked. Saved PRISMANet records were deleted and existing ClinicForce QR shares were revoked.',
      )
    } catch {
      setMessage('Consent could not be revoked. Please try again.')
    } finally {
      setBusy(false)
    }
  }

  const requestRecords = async () => {
    setBusy(true)
    setMessage('')
    try {
      window.location.assign(await beginIdmeAuthorization('tefca_ias'))
    } catch {
      setMessage('Could not start identity verification. Please try again.')
      setBusy(false)
    }
  }

  return (
    <section
      className="section-card"
      data-workspace-panel
      aria-labelledby="tefca-heading"
      hidden={workspaceTab !== 'connections'}
    >
      <div className="section-heading">
        <div>
          <p className="section-kicker">Patient-authorized network records</p>
          <h2 id="tefca-heading">PRISMANet</h2>
        </div>
        <Building2 aria-hidden="true" className="section-icon" />
      </div>
      <p className="text-sm leading-6 text-[var(--muted-ink)]">
        With your permission, ClinicForce can request your records through the TEFCA network after
        ID.me verifies your identity. Epic and healow connections remain separate.
      </p>
      {!status ? (
        <p role="status">{message || 'Checking availability…'}</p>
      ) : status.consented ? (
        <div className="storage-choice mt-4">
          <div>
            <strong>Consent active</strong>
            <p>You can revoke future network queries at any time.</p>
          </div>
          <button
            className="button button-primary"
            type="button"
            disabled={busy || !status.available}
            onClick={() => void requestRecords()}
          >
            {busy ? <LoaderCircle aria-hidden="true" /> : null} Get my records
          </button>
          <button
            className="button button-secondary"
            type="button"
            disabled={busy}
            onClick={() => void revoke()}
          >
            Revoke consent
          </button>
        </div>
      ) : !status.available ? (
        <p role="status">
          PRISMANet records access is not available yet. Your existing care connections still work.
        </p>
      ) : (
        <div className="mt-4">
          <p>
            Review the{' '}
            <a href={status.notice_url ?? undefined} target="_blank" rel="noopener noreferrer">
              PRISMANet IAS privacy and security notice
            </a>{' '}
            before consenting. Your consent authorizes ClinicForce to query participating
            organizations for your health records until you revoke it.
          </p>
          <label className="mt-3 flex items-start gap-2">
            <input
              type="checkbox"
              checked={accepted}
              onChange={(event) => setAccepted(event.target.checked)}
            />
            <span>
              I have read the notice and consent to ClinicForce requesting my records through
              PRISMANet.
            </span>
          </label>
          <button
            className="button button-primary mt-3"
            type="button"
            disabled={busy || !accepted}
            onClick={() => void grant()}
          >
            Save consent
          </button>
        </div>
      )}
      {message ? (
        <p role="status" className="mt-3">
          {message}
        </p>
      ) : null}
      {status?.imports.length ? (
        <div className="mt-4">
          <strong>Records received from</strong>
          <ul>
            {status.imports.map((item) => (
              <li key={item.source_hcid}>
                {item.source_hcid} · {new Date(item.retrieved_at).toLocaleString()}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      {status?.events.length ? (
        <details className="mt-4">
          <summary>Connection activity</summary>
          <ul>
            {status.events.map((item, index) => (
              <li key={`${item.created_at}-${index}`}>
                {item.event.replaceAll('_', ' ')} · {new Date(item.created_at).toLocaleString()}
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </section>
  )
}
