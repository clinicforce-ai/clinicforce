import { useCallback, useEffect, useEffectEvent, useRef, useState } from 'react'

/** Coalesce a clinician's rapid slider or quantity edits into one scoped estimate. */
export function usePrebookingPlanRecheck(recheck: () => void, paused: boolean) {
  const [revision, setRevision] = useState<object | null>(null)
  // An earlier request can finish before React renders the latest service edit.
  const queued = useRef(false)
  const hasPending = useCallback(() => queued.current, [])
  const cancel = useCallback(() => {
    queued.current = false
    setRevision(null)
  }, [])
  const run = useEffectEvent(recheck)
  useEffect(() => {
    if (!revision || paused) return
    const timer = window.setTimeout(() => {
      cancel()
      run()
    }, 650)
    return () => window.clearTimeout(timer)
  }, [revision, paused, cancel])
  return {
    scheduled: revision !== null,
    hasPending,
    schedule: () => {
      queued.current = true
      setRevision({})
    },
    cancel,
  }
}
