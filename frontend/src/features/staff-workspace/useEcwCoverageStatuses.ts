import { useEffect, useState } from 'react'
import {
  getEcwCoverageStatuses,
  type ClinicalPatient,
  type EcwCoverageStatus,
} from '../../services/api/staff-patients'

const PATIENTS_PER_REQUEST = 8

export function useEcwCoverageStatuses(patients: ClinicalPatient[], enabled: boolean) {
  const [statuses, setStatuses] = useState<
    Record<string, { coverage: EcwCoverageStatus; selfPayDeclared: boolean | null }>
  >({})
  const patientIds = JSON.stringify(
    enabled
      ? patients.flatMap((patient) =>
          patient.ecw_linked && patient.clinic_patient_id ? [patient.clinic_patient_id] : [],
        )
      : [],
  )

  useEffect(() => {
    const ids: string[] = JSON.parse(patientIds)
    if (!ids.length) return
    let active = true
    async function load() {
      for (let start = 0; active && start < ids.length; start += PATIENTS_PER_REQUEST) {
        const batch = ids.slice(start, start + PATIENTS_PER_REQUEST)
        const result = await getEcwCoverageStatuses(batch).catch(() => null)
        if (!active) return
        setStatuses((current) => ({
          ...current,
          ...Object.fromEntries(
            batch.map((id) => [
              id,
              {
                coverage: result?.statuses[id] ?? 'unavailable',
                selfPayDeclared: result?.self_pay_declared?.[id] ?? null,
              },
            ]),
          ),
        }))
      }
    }
    const timer = window.setTimeout(() => void load(), 200)
    return () => {
      active = false
      window.clearTimeout(timer)
    }
  }, [patientIds])

  return statuses
}
