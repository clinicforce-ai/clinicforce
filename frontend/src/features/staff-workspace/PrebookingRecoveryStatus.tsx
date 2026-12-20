import { prebookingPhases, type PrebookingPhase } from '../../services/api/prebooking-eligibility'

export default function PrebookingRecoveryStatus({
  phase,
  error,
  retry,
  onClose,
}: {
  phase: PrebookingPhase
  error?: string
  retry: () => void
  onClose: () => void
}) {
  if (error)
    return (
      <section className="staff-panel" role="alert">
        <h2>Could not retrieve the estimate status.</h2>
        <p>{error}</p>
        <p>
          Retrying status reads the existing estimate without submitting another eligibility
          inquiry.
        </p>
        <button type="button" className="staff-primary" onClick={retry}>
          Retry estimate status
        </button>
        <button type="button" className="staff-text-button" onClick={onClose}>
          Close estimate status
        </button>
      </section>
    )
  return (
    <section className="staff-panel" role="status" aria-live="polite">
      <h2>ClinicForce is continuing this estimate in the background.</h2>
      <p>{prebookingPhases[phase]}</p>
      <p>Wait for the completed coverage and collection decision before collecting payment.</p>
    </section>
  )
}
