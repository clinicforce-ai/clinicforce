import type { ReactNode } from 'react'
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
        <p className="staff-alert">
          The patient can sign in and upload their current insurance card for a new check.{' '}
          <a
            href={`/?prebooking${result.patient_card_clinic_npi ? `=${result.patient_card_clinic_npi}` : ''}`}
          >
            Open secure patient card upload
          </a>
        </p>
      )}
      {!result?.card_recovery &&
        (result?.collection.basis !== 'eligibility_unresolved' || result.offer_patient_card) && (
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
