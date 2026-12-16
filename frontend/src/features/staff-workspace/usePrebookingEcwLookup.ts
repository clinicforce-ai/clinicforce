import { useEffect, type Dispatch, type SetStateAction } from 'react'
import { createStaffEcwLookup } from '../../services/api/staff-intake'
import type { StaffIntake } from '../../services/api/staff-contracts'
import type { PrebookingEstimate } from '../../services/api/prebooking-eligibility'

export function usePrebookingEcwLookup(
  result: PrebookingEstimate | null,
  setEcwIntake: Dispatch<SetStateAction<StaffIntake | null>>,
  setEcwStatus: Dispatch<SetStateAction<'loading' | 'found' | 'unavailable'>>,
) {
  useEffect(() => {
    let active = true
    if (
      !result?.patient_registration ||
      !result.patient_given_name ||
      !result.patient_family_name
    ) {
      return () => {
        active = false
      }
    }
    void createStaffEcwLookup({
      given_name: result.patient_given_name,
      middle_initial: '',
      family_name: result.patient_family_name,
      birth_date: result.patient_birth_date,
    })
      .then((match) => {
        if (!active) return
        if ('status' in match && match.status === 'selection_required') {
          setEcwStatus('unavailable')
        } else if ('id' in match) {
          setEcwIntake(match)
          setEcwStatus('found')
        }
      })
      .catch(() => {
        if (active) setEcwStatus('unavailable')
      })
    return () => {
      active = false
    }
  }, [result, setEcwIntake, setEcwStatus])
}
