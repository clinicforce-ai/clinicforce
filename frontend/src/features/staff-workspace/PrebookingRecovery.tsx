import { useEffect, useRef, useState, type FormEvent } from 'react'
import { ApiError } from '../../services/api/client'
import {
  checkPrebookingRecovery,
  discoverPrebookingInsurance,
  type PrebookingDetails,
  type PrebookingDiscovery,
  type PrebookingEstimate,
} from '../../services/api/prebooking-eligibility'

type Resolution = {
  details: PrebookingDetails
  payerName: string
  discovery?: PrebookingDiscovery
}

const identityErrors = new Set(['58', '65', '67', '71', '72', '73', '75', '76'])

export default function PrebookingRecovery({
  result,
  details,
  payerName,
  networkContextId,
  onResolved,
}: {
  result: PrebookingEstimate
  details: PrebookingDetails
  payerName: string
  networkContextId: string | null
  onResolved: (resolution: Resolution) => Promise<void>
}) {
  const [givenName, setGivenName] = useState(details.given_name)
  const [familyName, setFamilyName] = useState(details.family_name)
  const [busy, setBusy] = useState(false)
  const [progress, setProgress] = useState('')
  const [error, setError] = useState('')
  const [review, setReview] = useState<Resolution | null>(null)
  const [pendingDiscoveryId, setPendingDiscoveryId] = useState<string | null>(null)
  const active = useRef(true)
  useEffect(() => {
    active.current = true
    return () => {
      active.current = false
    }
  }, [])

  async function recover(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    setBusy(true)
    setError('')
    setReview(null)
    const named = { ...details, given_name: givenName.trim(), family_name: familyName.trim() }
    try {
      if (!pendingDiscoveryId) {
        const variants = ['full', 'without_member', 'without_birth_date'] as const
        for (const [index, variant] of variants.entries()) {
          if (!active.current) return
          setProgress(`Checking the payer with confirmed caller details (${index + 1} of 3)…`)
          const answer = await checkPrebookingRecovery({ ...named, variant })
          if (!active.current) return
          if (answer.status === 'matched' && answer.given_name && answer.family_name) {
            await onResolved({
              details: { ...named, given_name: answer.given_name, family_name: answer.family_name },
              payerName,
            })
            return
          }
          if (answer.status === 'unavailable') throw new Error(answer.message)
          if (
            answer.error_codes?.length &&
            !answer.error_codes.some((code) => identityErrors.has(code))
          ) {
            throw new Error(
              'The payer rejection is not an identity mismatch. Review it in Stedi before another inquiry.',
            )
          }
        }
      }
      setProgress('Searching Stedi for one active policy…')
      let discovery = await discoverPrebookingInsurance({
        given_name: named.given_name,
        family_name: named.family_name,
        birth_date: named.birth_date,
        member_id: '',
        service_date: null,
        network_context_id: networkContextId,
        discovery_id: pendingDiscoveryId,
      })
      if (discovery.status === 'pending' && discovery.discovery_id)
        setPendingDiscoveryId(discovery.discovery_id)
      for (let polls = 0; active.current && discovery.status === 'pending' && polls < 12; polls++) {
        const pendingId = discovery.discovery_id
        if (!pendingId)
          throw new Error('Stedi did not provide a discovery ID to resume this search.')
        await new Promise((resolve) => window.setTimeout(resolve, 3_000))
        discovery = await discoverPrebookingInsurance({
          given_name: named.given_name,
          family_name: named.family_name,
          birth_date: named.birth_date,
          member_id: '',
          service_date: null,
          network_context_id: networkContextId,
          discovery_id: pendingId,
        })
      }
      if (!active.current) return
      if (discovery.status === 'pending') {
        throw new Error(
          'Stedi is still searching. Use Resume discovery to continue this same request without starting another search.',
        )
      }
      setPendingDiscoveryId(null)
      if (discovery.status !== 'matched' || !discovery.payer_id || !discovery.member_id) {
        throw new Error(
          discovery.message || 'Stedi could not identify one active policy for this caller.',
        )
      }
      const resolved: Resolution = {
        details: { ...named, payer_id: discovery.payer_id, member_id: discovery.member_id },
        payerName: discovery.payer_name || discovery.payer_id,
        discovery,
      }
      if (discovery.payer_id !== details.payer_id || discovery.member_id !== details.member_id) {
        setReview(resolved)
        setProgress('Review the changed insurance details before the final check.')
      } else {
        await onResolved(resolved)
      }
    } catch (caught) {
      if (active.current)
        setError(
          caught instanceof ApiError && [0, 408].includes(caught.status)
            ? 'A request may have reached Stedi. Check Stedi activity before another inquiry.'
            : caught instanceof Error
              ? caught.message
              : 'Coverage recovery could not be completed.',
        )
    } finally {
      if (active.current) setBusy(false)
    }
  }

  return (
    <section className="staff-panel prebooking-recovery" aria-label="Insurance recovery">
      <h2>Resolve the payer match</h2>
      <p className="staff-small">
        The first check did not return one member-bound patient: {result.coverage.message} Ask the
        caller for the name on their insurance card to try recovery.
      </p>
      <form onSubmit={(event) => void recover(event)}>
        <div className="staff-two-columns">
          <label className="staff-field">
            <span>First name on card</span>
            <input
              required
              maxLength={100}
              value={givenName}
              disabled={busy}
              onChange={(event) => {
                setGivenName(event.target.value)
                setPendingDiscoveryId(null)
              }}
            />
          </label>
          <label className="staff-field">
            <span>Last name on card</span>
            <input
              required
              maxLength={100}
              value={familyName}
              disabled={busy}
              onChange={(event) => {
                setFamilyName(event.target.value)
                setPendingDiscoveryId(null)
              }}
            />
          </label>
        </div>
        <button className="staff-primary" disabled={busy}>
          {busy
            ? 'Recovering coverage…'
            : pendingDiscoveryId
              ? 'Resume discovery'
              : 'Recover coverage'}
        </button>
      </form>
      {progress && <p role="status">{progress}</p>}
      {error && (
        <p role="alert" className="staff-error">
          {error}
        </p>
      )}
      {review && (
        <div className="staff-panel" role="group" aria-label="Review corrected insurance">
          <p>
            Stedi found {review.payerName} with member ID {review.details.member_id}. Confirm these
            with the caller before another payer check.
          </p>
          <button
            type="button"
            className="staff-primary"
            disabled={busy}
            onClick={() => {
              setBusy(true)
              void onResolved(review)
                .catch((caught) =>
                  setError(caught instanceof Error ? caught.message : 'The final check failed.'),
                )
                .finally(() => setBusy(false))
            }}
          >
            Use confirmed insurance details
          </button>
        </div>
      )}
    </section>
  )
}
