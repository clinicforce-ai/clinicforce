import { useState, type ReactNode } from 'react'
import { request } from '../../services/api/client'
import type { StaffIntake } from '../../services/api/staff-contracts'
import type { PrebookingEstimate, PrebookingPlan } from '../../services/api/prebooking-eligibility'
import StaffPrebookingResult from './StaffPrebookingResult'
import PrebookingCardRequest from './PrebookingCardRequest'
import PrebookingCardRecovery from './PrebookingCardRecovery'
import PrebookingRegistration from './PrebookingRegistration'

type Props = {
  result: PrebookingEstimate | null
  plan: PrebookingPlan | null
  ecwIntake: StaffIntake | null
  ecwStatus: 'loading' | 'found' | 'unavailable'
  cardRefresh: number
  cardSession: number
  onCardReceived: () => void
  onEstimate: (estimate: PrebookingEstimate) => void
  safety?: ReactNode
}

function CardLinkUnavailable({
  result,
  onEstimate,
}: {
  result: PrebookingEstimate
  onEstimate: Props['onEstimate']
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function retry() {
    if (!result.card_link_retry_token || busy) return
    setBusy(true)
    setError('')
    try {
      const link = await request<NonNullable<PrebookingEstimate['card_recovery']>>(
        `/api/staff/prebooking/card-recovery/retry/${encodeURIComponent(result.card_link_retry_token)}`,
        { method: 'POST' },
      )
      onEstimate({ ...result, card_recovery: link })
    } catch {
      setError(
        'Could not create the secure link. Retry the same request or contact the clinic support team.',
      )
    } finally {
      setBusy(false)
    }
  }
  return (
    <section className="staff-panel" aria-label="Secure patient information request unavailable">
      <p role="alert">
        ClinicForce could not create a secure link for this estimate. The current collection
        decision is unchanged.
      </p>
      {result.card_link_retry_token ? (
        <button
          type="button"
          disabled={busy}
          className="staff-primary"
          onClick={() => void retry()}
        >
          {busy ? 'Retrying…' : 'Retry secure patient information link'}
        </button>
      ) : (
        <p>
          Contact ClinicForce support to restore this estimate's secure continuation before
          requesting another payer check.
        </p>
      )}
      {error && <p role="alert">{error}</p>}
    </section>
  )
}

export default function PrebookingOutcome(props: Props) {
  const { result, plan, ecwIntake, ecwStatus, cardRefresh, cardSession, onCardReceived } = props
  return (
    <>
      {result && plan && (
        <StaffPrebookingResult
          result={result}
          plan={plan}
          safety={props.safety}
          onEstimate={props.onEstimate}
        />
      )}
      {result && (
        <PrebookingRegistration
          result={result}
          ecwIntakeId={ecwIntake?.id}
          ecwStatus={ecwStatus}
          cardRefresh={cardRefresh}
        />
      )}
      {result?.card_recovery && (
        <PrebookingCardRecovery
          key={result.card_recovery.link_id}
          recovery={result.card_recovery}
          onEstimate={props.onEstimate}
        />
      )}
      {result?.offer_patient_card && !result.card_recovery && (
        <CardLinkUnavailable
          key={result.recovery_job_id || cardSession}
          result={result}
          onEstimate={props.onEstimate}
        />
      )}
      {!result?.card_recovery &&
        !result?.offer_patient_card &&
        result?.collection.basis !== 'eligibility_unresolved' && (
          <PrebookingCardRequest
            key={cardSession}
            ecwIntakeId={ecwIntake?.id || null}
            ecwLoading={ecwStatus === 'loading'}
            suggestedEmail={result?.patient_registration?.email || ''}
            onCardReceived={onCardReceived}
          />
        )}
    </>
  )
}
