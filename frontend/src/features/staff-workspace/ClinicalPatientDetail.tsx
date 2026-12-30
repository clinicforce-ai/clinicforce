import { useState, type RefObject } from 'react'
import { ArrowLeft, ChevronRight, Link2, Mail, Trash2 } from 'lucide-react'
import { type ClinicalPatient } from '../../services/api/staff-patients'
import PatientAppointmentHistory from './PatientAppointmentHistory'
import PrebookingIssueReport from './PrebookingIssueReport'
import LatestSavedEstimate from './LatestSavedEstimate'
import InsuranceCards from '../insurance-card/InsuranceCards'
import { name, accountLabel, stateLabel } from './clinical-patient-labels'

interface Props {
  patient: ClinicalPatient
  returnLabel: string
  heading: RefObject<HTMLHeadingElement | null>
  deleting: boolean
  cleanupPending: boolean
  gmailAvailable?: boolean
  cardRequesting: boolean
  error: string
  notice: string
  onBack: () => void
  onDelete: () => void
  onOpenIntake: (id: string) => void
  onRecheckEstimate: (intakeId: string, appointmentId: string) => void
  onRequestCard: (patient: ClinicalPatient) => void
  onCreateLink: (patient: ClinicalPatient) => void
  onCardDeleted: () => Promise<void>
  onOpenIssues: () => void
}

export default function ClinicalPatientDetail({
  patient: selected,
  returnLabel,
  heading,
  deleting,
  cleanupPending,
  gmailAvailable,
  cardRequesting,
  error,
  notice,
  onBack,
  onDelete,
  onOpenIntake,
  onRecheckEstimate,
  onRequestCard,
  onCreateLink,
  onCardDeleted,
  onOpenIssues,
}: Props) {
  const [estimateRefresh, setEstimateRefresh] = useState(0)
  return (
    <div className="staff-narrow">
      <button className="staff-text-button" disabled={deleting} onClick={onBack}>
        <ArrowLeft size={18} /> {returnLabel}
      </button>
      <header className="staff-header">
        <div>
          <div className="staff-eyebrow">Clinical patient record</div>
          <h1 ref={heading} tabIndex={-1}>
            {name(selected)}
          </h1>
          <p className="staff-muted">
            Date of birth: {selected.birth_date || 'Missing from eCW'} ·{' '}
            {accountLabel(selected.account_status)}
            {selected.ecw_account_number && ` · eCW ACCT ${selected.ecw_account_number}`}
          </p>
        </div>
        <div className="staff-actions">
          {selected.clinic_patient_id && selected.identity_status === 'confirmed' && (
            <PrebookingIssueReport
              patient={{
                patientId: selected.clinic_patient_id,
                patientName: name(selected),
                accountNumber: selected.ecw_account_number || null,
              }}
              disabled={deleting || cleanupPending}
              onOpenIssues={onOpenIssues}
            />
          )}
          {selected.latest_intake_id && (
            <button
              disabled={deleting || cleanupPending}
              onClick={() => onOpenIntake(selected.latest_intake_id!)}
            >
              Open insurance review <ChevronRight size={17} />
            </button>
          )}
          {(selected.clinic_patient_id || selected.latest_intake_id) && (
            <button
              className="staff-text-button staff-delete-button"
              disabled={deleting}
              onClick={onDelete}
            >
              <Trash2 size={17} aria-hidden="true" />
              {deleting
                ? 'Deleting…'
                : cleanupPending
                  ? 'Retry file cleanup'
                  : selected.clinic_patient_id
                    ? 'Delete patient'
                    : 'Delete unconfirmed upload'}
            </button>
          )}
          <button
            className="staff-primary"
            disabled={deleting || cleanupPending || cardRequesting}
            onClick={() => onRequestCard(selected)}
          >
            <Mail size={18} />{' '}
            {cardRequesting
              ? 'Sending card request…'
              : gmailAvailable && selected.ecw_linked
                ? 'Email card request'
                : 'Request insurance card'}
          </button>
          {gmailAvailable && selected.ecw_linked && (
            <button
              className="staff-text-button"
              disabled={deleting || cleanupPending || cardRequesting}
              onClick={() => onCreateLink(selected)}
            >
              <Link2 size={17} /> Create private link instead
            </button>
          )}
        </div>
      </header>
      {error && (
        <p className="staff-alert staff-error" role="alert">
          {error}
        </p>
      )}
      {notice && (
        <p className="staff-alert staff-success" role="status">
          {notice}
        </p>
      )}
      {selected.clinic_patient_id && selected.identity_status === 'confirmed' && (
        <LatestSavedEstimate
          key={`${selected.clinic_patient_id}:${estimateRefresh}`}
          patientId={selected.clinic_patient_id}
          cardIntakeId={selected.latest_intake_id}
          onRecheck={onRecheckEstimate}
          onCardDeleted={onCardDeleted}
        />
      )}
      <>
        <details className="staff-panel">
          <summary>Insurance submissions</summary>
          <p className="staff-muted">
            Original card submissions and insurance review entry points.
          </p>
          {selected.email && (
            <p className="staff-small staff-muted">Contact email: {selected.email}</p>
          )}
          {!selected.intakes.length ? (
            <p className="staff-muted">
              No insurance submissions yet. Request a card to get started.
            </p>
          ) : (
            selected.intakes.map((intake) => (
              <div className="staff-document" key={intake.id}>
                <span>
                  <span>
                    <strong>
                      {intake.source === 'clinicforce_qr'
                        ? 'ClinicForce shared records'
                        : intake.source === 'patient_upload'
                          ? 'Patient-submitted insurance'
                          : intake.source === 'manual_entry'
                            ? 'Manual insurance details'
                            : 'Clinic insurance intake'}
                    </strong>
                    <small>
                      {new Date(intake.created_at).toLocaleString()} · {stateLabel(intake.status)}
                    </small>
                  </span>
                </span>
                <button
                  disabled={deleting || cleanupPending}
                  onClick={() => onOpenIntake(intake.id)}
                >
                  {intake.id === selected.latest_intake_id
                    ? 'Open insurance review'
                    : 'View submission history'}{' '}
                  <ChevronRight size={17} />
                </button>
              </div>
            ))
          )}
        </details>
      </>
      {(!selected.clinic_patient_id || selected.identity_status !== 'confirmed') &&
        selected.card_status === 'received' &&
        selected.latest_intake_id && (
          <InsuranceCards
            key={selected.latest_intake_id}
            intakeId={selected.latest_intake_id}
            background
            inline
            onCardDeleted={onCardDeleted}
          />
        )}
      {selected.account_status === 'automatic' && (
        <p className="staff-small staff-muted">
          This clinic record was created from submitted insurance details.{' '}
          {selected.identity_status === 'confirmed'
            ? 'Patient identity has been confirmed by clinic staff.'
            : 'Patient identity must be confirmed by staff before insurance review.'}{' '}
          No patient login was created.
        </p>
      )}
      {selected.clinic_patient_id && selected.identity_status === 'confirmed' && (
        <PatientAppointmentHistory
          key={selected.clinic_patient_id}
          patientId={selected.clinic_patient_id}
          patientName={name(selected)}
          onChecksChange={() => setEstimateRefresh((value) => value + 1)}
          onOpenIssues={onOpenIssues}
        />
      )}
    </div>
  )
}
