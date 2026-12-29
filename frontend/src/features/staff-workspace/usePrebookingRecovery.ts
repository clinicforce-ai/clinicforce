import { useEffect, useState } from 'react'
import { ApiError } from '../../services/api/client'
import {
  getPrebookingRecovery,
  prebookingPhases,
  type PrebookingPhase,
  type CopayPreview,
} from '../../services/api/prebooking-eligibility'

const MAX_WAIT_MS = 15 * 60 * 1000
const MAX_READ_FAILURES = 3

function failureMessage(cause: unknown) {
  if (cause instanceof ApiError) {
    if (cause.status === 401)
      return 'Your session expired. Sign in again and retry the estimate status.'
    if (cause.status === 403)
      return 'Use the account that started this estimate and retry its status.'
    if (cause.status === 404)
      return 'This estimate is unavailable or has expired. Review Stedi activity before starting another check.'
  }
  return 'ClinicForce could not reach the recovery service. Retry the existing estimate status before starting another check.'
}

export function usePrebookingRecovery<T>(
  jobId: string | null | undefined,
  portal: boolean,
  onResult: (result: T) => void,
  onProgress?: (phase: PrebookingPhase) => void,
) {
  const [failure, setFailure] = useState<{ id: string; message: string } | null>(null)
  const [preview, setPreview] = useState<{ id: string; copay: CopayPreview }>()
  const [retryCount, setRetryCount] = useState(0)

  useEffect(() => {
    if (!jobId) return
    let active = true
    let timer: number | undefined
    let failedReads = 0
    const id = jobId
    const deadline = Date.now() + MAX_WAIT_MS
    function fail(message: string) {
      if (active) setFailure({ id, message })
    }
    async function poll() {
      if (Date.now() >= deadline) {
        fail(
          'Recovery is taking longer than expected. Retry estimate status or review Stedi activity before starting another check.',
        )
        return
      }
      try {
        const record = await getPrebookingRecovery<T>(id, portal)
        if (!active) return
        failedReads = 0
        setPreview(
          record.state === 'running' && record.copay_preview
            ? { id, copay: record.copay_preview }
            : undefined,
        )
        if (record.phase && record.phase in prebookingPhases) onProgress?.(record.phase)
        if (record.state === 'complete') {
          if (record.result) onResult(record.result)
          else
            fail(
              'Recovery finished without a result. Review Stedi activity before starting another check.',
            )
          return
        }
      } catch (cause) {
        if (!active) return
        failedReads++
        if (
          (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) ||
          failedReads >= MAX_READ_FAILURES
        ) {
          fail(failureMessage(cause))
          return
        }
      }
      if (active) timer = window.setTimeout(() => void poll(), 5000)
    }
    void poll()
    return () => {
      active = false
      window.clearTimeout(timer)
    }
  }, [jobId, onResult, portal, onProgress, retryCount])

  return {
    copay: preview?.id === jobId ? preview?.copay : undefined,
    error: failure?.id === jobId ? failure?.message : undefined,
    retry: () => {
      setFailure(null)
      setRetryCount((count) => count + 1)
    },
  }
}
