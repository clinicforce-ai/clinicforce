import { useRef, useState } from 'react'
import { emailPatientCardRequest, type ClinicalPatient } from '../../services/api/staff-patients'

export function useCardEmailRequest(
  gmailAvailable: boolean | undefined,
  onCreateLink: (patient?: ClinicalPatient) => void,
  setError: (message: string) => void,
  setNotice: (message: string) => void,
) {
  const [cardRequestingId, setCardRequestingId] = useState<string | null>(null)
  const inFlight = useRef(false)
  const requestKeys = useRef(new Map<string, string>())

  async function requestCard(patient?: ClinicalPatient) {
    if (
      !gmailAvailable ||
      !patient?.clinic_patient_id ||
      !patient.ecw_linked ||
      patient.identity_status !== 'confirmed'
    ) {
      onCreateLink(patient)
      return
    }
    if (inFlight.current) return
    inFlight.current = true
    setCardRequestingId(patient.id)
    setError('')
    setNotice('')
    const key = requestKeys.current.get(patient.id) || crypto.randomUUID()
    requestKeys.current.set(patient.id, key)
    try {
      const result = await emailPatientCardRequest(patient.clinic_patient_id, key)
      if (result.status === 'accepted') {
        requestKeys.current.delete(patient.id)
        setNotice(
          `Gmail accepted the card request to ${result.recipient}. Inbox delivery is not yet confirmed.`,
        )
      } else {
        if (result.status === 'failed') requestKeys.current.delete(patient.id)
        setError(result.detail)
      }
    } catch (caught) {
      setError(
        caught instanceof Error
          ? caught.message
          : 'The card request could not be confirmed. Check the staff Gmail Sent folder before retrying.',
      )
    } finally {
      inFlight.current = false
      setCardRequestingId(null)
    }
  }

  return { cardRequestingId, requestCard }
}
