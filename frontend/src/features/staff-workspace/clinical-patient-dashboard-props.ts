import type { ClinicalPatient } from '../../services/api/staff-patients'

export interface ClinicalPatientDashboardProps {
  visible: boolean
  initialPatientId?: string
  onOpenIntake: (id: string) => void
  onRecheckEstimate: (intakeId: string, appointmentId: string) => void
  onRequestCard: (patient?: ClinicalPatient) => void
  onAddCard: () => void
  onPullEcw: () => void
  onOpenIssues: () => void
}
