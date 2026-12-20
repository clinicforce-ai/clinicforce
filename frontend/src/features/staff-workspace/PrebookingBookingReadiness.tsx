import type { PrebookingEstimate } from '../../services/api/prebooking-eligibility'

export default function PrebookingBookingReadiness({ result }: { result: PrebookingEstimate }) {
  const readiness = result.booking_readiness
  if (result.recovery_pending || !readiness) return null
  const status = readiness.status
  const medicareVerification = result.medicare_scheduling?.status === 'verification_required'
  const label =
    status === 'do_not_schedule'
      ? 'Do not schedule until resolved'
      : status === 'verification_required'
        ? 'Verify before scheduling'
        : medicareVerification
          ? 'Service prerequisites met · Insurance confirmation required'
          : 'Ready to schedule'
  return (
    <section
      className={`staff-alert ${status === 'do_not_schedule' ? 'staff-error' : status === 'ready' && !medicareVerification ? 'staff-success' : 'staff-warning'}`}
      aria-label="Scheduling readiness"
    >
      <strong>{label}</strong>
      {readiness.reasons.map((reason) => (
        <p key={reason}>{reason}</p>
      ))}
    </section>
  )
}
