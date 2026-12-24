import type {
  PrebookingPlan,
  PrebookingVisitClassification,
} from '../../services/api/prebooking-eligibility'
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

export function toggledSelection(
  selected: Record<string, number>,
  code: string,
  group?: PrebookingPlan['groups'][number],
): Record<string, number> {
  const next = { ...selected }
  if (code in next) delete next[code]
  else {
    if (group?.selection_mode === 'single') {
      group.codes.forEach((candidate) => delete next[candidate.code])
    }
    next[code] = group?.codes.find((candidate) => candidate.code === code)?.default_units || 1
  }
  return next
}

export function isProvisionalPlan(plan: PrebookingPlan): boolean {
  return ['clinic_scenario', 'bedrock_provisional', 'question'].includes(plan.planning.source)
}

export function correctedPlan(plan: PrebookingPlan): PrebookingPlan {
  return {
    ...plan,
    planning: { ...plan.planning, source: 'front_desk_correction', question: '', assumptions: [] },
  }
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

export function reconciledPlan(
  plan: PrebookingPlan,
  scope: PrebookingVisitClassification,
  orderStatus?: string | null,
): PrebookingPlan {
  const effective = Object.fromEntries(
    scope.selected_services.map(({ code, units }) => [code, units]),
  )
  const officeFamily = scope.effective === 'new' ? /^9920[2-5]$/ : /^9921[2-5]$/
  const groups = plan.groups
    .map((group) => ({
      ...group,
      codes: group.codes
        .filter(
          (row) =>
            !/^992(?:0[2-5]|1[2-5])$/.test(row.code) ||
            scope.effective === 'unknown' ||
            officeFamily.test(row.code),
        )
        .map((row) => ({
          ...row,
          selected_by_default: row.code in effective,
          default_units: effective[row.code] ?? row.default_units,
        })),
    }))
    .filter((group) => group.codes.length || !group.label.startsWith('Office visit'))
  const missing = scope.selected_services.filter(
    ({ code }) => !groups.some((group) => group.codes.some((row) => row.code === code)),
  )
  for (const { code, units } of missing) {
    const isOffice = /^992(?:0[2-5]|1[2-5])$/.test(code)
    groups.unshift({
      label: isOffice ? 'Office visit included in estimate' : 'Confirmed planned service',
      description: 'Service scope used in the completed estimate.',
      selection_mode: 'single',
      codes: [
        {
          code,
          label: isOffice ? 'Office visit' : 'Planned service',
          reason:
            isOffice && scope.correction
              ? 'Returning-patient office baseline supported by eCW visit history.'
              : 'Service scope used in this estimate.',
          role: isOffice ? 'consultation' : 'procedure',
          service_type: isOffice ? '98' : null,
          selected_by_default: true,
          default_units: units,
        },
      ],
    })
  }
  if (orderStatus === 'matched') {
    return {
      ...plan,
      groups,
      message: 'ClinicForce used the dated eCW order for the selected testing.',
      planning: { ...plan.planning, source: 'explicit_reason', question: '', assumptions: [] },
    }
  }
  return { ...plan, groups }
}
