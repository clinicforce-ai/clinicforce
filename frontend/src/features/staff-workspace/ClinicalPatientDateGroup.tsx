import { ChevronRight, Mail, TriangleAlert } from 'lucide-react'
import type { ClinicalPatient } from '../../services/api/staff-patients'
import { accountLabel, name } from './clinical-patient-labels'
import { formatVisitDay } from './clinical-patient-groups'
import { useEcwCoverageStatuses } from './useEcwCoverageStatuses'

const PATIENTS_PER_GROUP = 50

export default function ClinicalPatientDateGroup({
  day,
  patients,
  expanded,
  coverageEnabled,
  visibleRows,
  onToggle,
  onShowMore,
  onOpen,
  onRequestCard,
  gmailAvailable,
  cardRequestingId,
}: {
  day: string
  patients: ClinicalPatient[]
  expanded: boolean
  coverageEnabled: boolean
  visibleRows: number
  onToggle: () => void
  onShowMore: () => void
  onOpen: (patient: ClinicalPatient) => void
  onRequestCard: (patient: ClinicalPatient) => void
  gmailAvailable?: boolean
  cardRequestingId: string | null
}) {
  const displayed = patients.slice(0, visibleRows || PATIENTS_PER_GROUP)
  const coverageStatuses = useEcwCoverageStatuses(displayed, expanded && coverageEnabled)
  return (
    <details className="clinical-visit-group" open={expanded}>
      <summary
        onClick={(event) => {
          event.preventDefault()
          onToggle()
        }}
      >
        <span className="clinical-visit-date">
          {day === 'search'
            ? 'Search results'
            : day === 'pending'
              ? 'Appointment date still being checked'
              : day === 'undated'
                ? 'Appointment date not available'
                : formatVisitDay(day)}
        </span>
        <span className="clinical-visit-count">
          {patients.length} {patients.length === 1 ? 'patient' : 'patients'}
        </span>
      </summary>
      <div>
        {displayed.map((patient) => (
          <article className="clinical-patient-row" key={patient.id}>
            <button className="clinical-patient-open" onClick={() => onOpen(patient)}>
              <span>
                <strong>{name(patient)}</strong>
                <small>Date of birth: {patient.birth_date || 'Missing from eCW'}</small>
                <small>
                  {accountLabel(patient.account_status)}
                  {patient.ecw_account_number && ` · ACCT ${patient.ecw_account_number}`}
                </small>
                {patient.ecw_linked &&
                  patient.clinic_patient_id &&
                  coverageStatuses[patient.clinic_patient_id]?.coverage === 'empty' &&
                  coverageStatuses[patient.clinic_patient_id]?.selfPayDeclared === false &&
                  !patient.next_day_processing?.some(
                    (visit) =>
                      visit.service_date === day &&
                      ['active', 'self_pay'].includes(visit.reason_code ?? ''),
                  ) && (
                    <span className="staff-status staff-status-attention clinical-coverage-warning">
                      <TriangleAlert size={14} aria-hidden="true" />
                      <span>No insurance on file in eCW. Coverage unverified.</span>
                    </span>
                  )}
                {patient.ecw_linked &&
                  patient.clinic_patient_id &&
                  coverageStatuses[patient.clinic_patient_id]?.coverage === 'unavailable' && (
                    <small>Could not check eCW coverage.</small>
                  )}
                {patient.next_day_processing
                  ?.filter((visit) => day === visit.service_date || day === 'search')
                  .map((visit, index, sameDayVisits) => (
                    <small key={visit.encounter_id}>
                      {sameDayVisits.length > 1 ? `Appointment ${index + 1} · ` : ''}
                      {visit.reason_code === 'appointment_not_on_schedule'
                        ? 'Appointment removed from eCW schedule · review saved work'
                        : visit.reason_code === 'active'
                          ? 'Coverage verified'
                          : visit.reason_code === 'self_pay'
                            ? 'Self-pay confirmed'
                            : (
                                {
                                  imported: 'Imported from eCW',
                                  processing: 'Insurance processing',
                                  estimated: 'Visit estimate ready',
                                  missing_insurance: 'Insurance information missing',
                                  manual_review: 'Visit needs review',
                                  failed: 'Visit processing failed',
                                } as const
                              )[visit.state]}
                      {visit.state === 'estimated' && visit.amount_cents !== null
                        ? ` · Saved amount to collect $${(visit.amount_cents / 100).toFixed(2)}`
                        : ''}
                    </small>
                  ))}
              </span>
              <span
                className={`staff-status ${patient.card_status === 'missing' ? 'staff-status-attention' : ''}`}
              >
                {patient.card_status === 'received'
                  ? 'Card received'
                  : patient.card_status === 'available'
                    ? 'Card available in eCW'
                    : patient.card_status === 'not_checked'
                      ? 'Card not checked'
                      : 'Card missing'}
              </span>
              <ChevronRight size={19} aria-hidden="true" />
            </button>
            <button disabled={cardRequestingId !== null} onClick={() => onRequestCard(patient)}>
              <Mail size={17} />{' '}
              {cardRequestingId === patient.id
                ? 'Sending…'
                : gmailAvailable && patient.ecw_linked && patient.identity_status === 'confirmed'
                  ? 'Email card request'
                  : 'Request insurance card'}
            </button>
          </article>
        ))}
        {patients.length > (visibleRows || PATIENTS_PER_GROUP) && (
          <button onClick={onShowMore}>Show more patients</button>
        )}
      </div>
    </details>
  )
}
