import type { PrebookingPlan } from '../../services/api/prebooking-eligibility'
import { nerveCodeForStudyCount } from '../commercial-estimate/service-code'

export function defaultSelection(plan: PrebookingPlan): Record<string, number> {
  return Object.fromEntries(
    plan.groups.flatMap((group) =>
      group.codes
        .filter((candidate) => candidate.selected_by_default)
        .map(({ code, default_units }) => [code, default_units || 1]),
    ),
  )
}

export function correctedPlan(plan: PrebookingPlan): PrebookingPlan {
  return { ...plan, planning: { ...plan.planning, source: 'front_desk_correction' } }
}

export function withStudyCount(
  selected: Record<string, number>,
  count: number,
  plan: PrebookingPlan,
): Record<string, number> {
  const code = nerveCodeForStudyCount(count)
  if (!code) throw new Error('Change the visit reason if nerve testing is no longer planned.')
  if (code && !plan.groups.some((group) => group.codes.some((row) => row.code === code))) {
    throw new Error(`CPT ${code} is not available in the clinic planning catalog.`)
  }
  return {
    ...Object.fromEntries(
      Object.entries(selected).filter(
        ([key]) => !/^959(0[7-9]|1[0-3])$/.test(key) && (code || !/^9588[5-7]$/.test(key)),
      ),
    ),
    ...(code ? { [code]: 1 } : {}),
  }
}
