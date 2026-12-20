import type { StaffIntake } from '../../services/api/staff-contracts'
import type { PrebookingEstimate, PrebookingPlan } from '../../services/api/prebooking-eligibility'
import StaffPrebookingResult from './StaffPrebookingResult'
import PrebookingCardRequest from './PrebookingCardRequest'

type Props = {
  result: PrebookingEstimate | null
  plan: PrebookingPlan | null
  ecwIntake: StaffIntake | null
  ecwStatus: 'loading' | 'found' | 'unavailable'
  cardRefresh: number
  cardSession: number
  onCardReceived: () => void
  onEstimate: (estimate: PrebookingEstimate) => void
}

export default function PrebookingOutcome(props: Props) {
  const { result, plan, ecwIntake, ecwStatus, cardRefresh, cardSession, onCardReceived } = props
  return (
    <>
      {result && plan && (
        <StaffPrebookingResult
          result={result}
          plan={plan}
          ecwIntakeId={ecwIntake?.id}
          ecwStatus={ecwStatus}
          cardRefresh={cardRefresh}
          onEstimate={props.onEstimate}
        />
      )}
      {!result?.card_recovery && (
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
