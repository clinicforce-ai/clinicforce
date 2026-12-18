import { useEffect } from 'react'
import { ApiError } from '../../services/api/client'
import {
  getPrebookingRecovery,
  prebookingPhases,
  type PrebookingPhase,
} from '../../services/api/prebooking-eligibility'

export function usePrebookingRecovery<T>(
  jobId: string | null | undefined,
  portal: boolean,
  onResult: (result: T) => void,
  onProgress?: (phase: PrebookingPhase) => void,
) {
  useEffect(() => {
    if (!jobId) return
    let active = true
    let timer: number | undefined
    const id = jobId
    async function poll() {
      try {
        const record = await getPrebookingRecovery<T>(id, portal)
        if (active && record.phase && record.phase in prebookingPhases) onProgress?.(record.phase)
        if (record.state === 'complete' && record.result) {
          if (active) onResult(record.result)
          return
        }
      } catch (cause) {
        if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) return
      }
      if (active) timer = window.setTimeout(() => void poll(), 5000)
    }
    void poll()
    return () => {
      active = false
      window.clearTimeout(timer)
    }
  }, [jobId, onResult, portal, onProgress])
}
