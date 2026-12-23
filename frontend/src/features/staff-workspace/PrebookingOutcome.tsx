import { useEffect, useRef, useState } from 'react'
import { request } from '../../services/api/client'
import type { StaffIntake } from '../../services/api/staff-contracts'
import type { PrebookingEstimate, PrebookingPlan } from '../../services/api/prebooking-eligibility'
import StaffPrebookingResult from './StaffPrebookingResult'
import PrebookingCardRequest from './PrebookingCardRequest'
import PrebookingCardRecovery from './PrebookingCardRecovery'
import PrebookingRegistration from './PrebookingRegistration'
import PrebookingBirthDateCorrection from './PrebookingBirthDateCorrection'
import PrebookingMedicareCoverage from './PrebookingMedicareCoverage'
import PrebookingBookingReadiness from './PrebookingBookingReadiness'

type Props = {
  result: PrebookingEstimate | null
  plan: PrebookingPlan | null
  ecwIntake: StaffIntake | null
  ecwStatus: 'loading' | 'found' | 'unavailable'
  cardRefresh: number
  cardSession: number
  onCardReceived: () => void
  onEstimate: (estimate: PrebookingEstimate) => void
  onCorrectBirthDate: (date: string) => void
  onMedicareConfirmed: (token: string) => void
}

function CardLinkUnavailable({
  result,
  onEstimate,
  nameRequirement,
}: {
  result: PrebookingEstimate
  onEstimate: Props['onEstimate']
  nameRequirement?: string
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const prompt = useRef<HTMLHeadingElement>(null)
  useEffect(() => {
    if (nameRequirement) {
      prompt.current?.focus({ preventScroll: true })
      prompt.current?.scrollIntoView({ behavior: 'instant', block: 'start' })
    }
  }, [nameRequirement])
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
      {nameRequirement && (
        <>
          <h2 className="prebooking-required-name" ref={prompt} tabIndex={-1}>
            I need the patient’s {nameRequirement}
          </h2>
          <p>
            ClinicForce needs the missing name to continue coverage and benefit verification. A card
            upload is optional.
          </p>
        </>
      )}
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
  const correctBirthDate =
    result?.recovery_reason === 'birth_date_mismatch' && !result.recovery_pending
  const requiredNames = result?.required_patient_identity_fields || []
  const nameRequirement =
    result?.collection.basis === 'eligibility_unresolved' &&
    !result.recovery_pending &&
    ['unverified', 'rejected'].includes(result.eligibility_verification ?? '') &&
    requiredNames.length
      ? requiredNames.length === 2
        ? 'first name and surname'
        : requiredNames.includes('given_name')
          ? 'first name'
          : 'surname'
      : undefined
  const continuation = result?.card_recovery ? (
    <PrebookingCardRecovery
      key={result.card_recovery.link_id}
      recovery={result.card_recovery}
      onEstimate={props.onEstimate}
      nameRequirement={nameRequirement}
      requiredNames={requiredNames}
      medicare={Boolean(
        result.original_medicare || /^Medicare|^Original Medicare/i.test(result.payer),
      )}
    />
  ) : result?.offer_patient_card ? (
    <CardLinkUnavailable
      key={result.recovery_job_id || cardSession}
      result={result}
      onEstimate={props.onEstimate}
      nameRequirement={nameRequirement}
    />
  ) : null
  return (
    <>
      {correctBirthDate && result && (
        <PrebookingBirthDateCorrection
          key={cardSession}
          result={result}
          onCorrect={props.onCorrectBirthDate}
        />
      )}
      {nameRequirement && continuation}
      {result && plan && (
        <StaffPrebookingResult
          result={result}
          plan={plan}
          focusCollection={!nameRequirement && !correctBirthDate}
          safety={
            <>
              {result.medicare_scheduling && (
                <PrebookingMedicareCoverage
                  key={cardSession}
                  coverage={result.medicare_scheduling}
                  onConfirmed={() => {
                    const token = result.medicare_scheduling?.confirmation_token
                    if (token) props.onMedicareConfirmed(token)
                  }}
                />
              )}
              <PrebookingBookingReadiness result={result} />
            </>
          }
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
      {!nameRequirement && continuation}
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
