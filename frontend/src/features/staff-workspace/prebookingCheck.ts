import {
  checkPrebookingEstimate,
  type PrebookingEstimateIdentity,
  type PrebookingEstimateDetails,
  type PrebookingPhase,
} from '../../services/api/prebooking-eligibility'

export type PrebookingScenario = {
  reason: string
  visitType: PrebookingEstimateDetails['visit_type']
  contextId: string | null
  serviceDate: string
  selected: Record<string, number>
  planningSource: string
  planningResumeJobId?: string
}

export function checkEstimate(
  identity: PrebookingEstimateIdentity,
  payerName: string,
  scenario: PrebookingScenario,
  onProgress: (phase: PrebookingPhase) => void,
) {
  return checkPrebookingEstimate(
    {
      ...identity,
      insurer_text: payerName,
      reason: scenario.reason,
      visit_type: scenario.visitType,
      ...(scenario.serviceDate ? { service_date: scenario.serviceDate } : {}),
      network_context_id: scenario.contextId,
      selected_services: Object.entries(scenario.selected).map(([code, units]) => ({
        code,
        units,
      })),
      planning_source: scenario.planningSource,
      ...(scenario.planningResumeJobId
        ? { planning_resume_job_id: scenario.planningResumeJobId }
        : {}),
    },
    onProgress,
  )
}
