import { useEffect, useEffectEvent, useState } from 'react'

/** Coalesce a clinician's rapid slider or quantity edits into one scoped estimate. */
export function usePrebookingPlanRecheck(recheck: () => void) {
  const [revision, setRevision] = useState<object | null>(null)
  const run = useEffectEvent(recheck)
  useEffect(() => {
    if (!revision) return
    const timer = window.setTimeout(() => {
      setRevision(null)
      run()
    }, 650)
    return () => window.clearTimeout(timer)
  }, [revision])
  return {
    scheduled: revision !== null,
    schedule: () => setRevision({}),
    cancel: () => setRevision(null),
  }
}
