import type { PrevisitEstimate } from '../../services/api/commercial-estimator'

export function servicePlanActionFor(result: PrevisitEstimate | null) {
  const issue = result?.price_range?.service_issues?.find((value) => value.trim())
  return issue
    ? `${issue.replaceAll(';', ',').replace(/\.$/, '')}. Correct the selected service plan and rerun the insured estimate.`
    : null
}

export function uncodedInjectionAdvance(result: PrevisitEstimate | null) {
  const guidance = result?.collection_guidance
  return (
    guidance?.basis === 'injection_copay_advance' &&
    guidance.scope === 'injection_only' &&
    guidance.collection_rule?.mode === 'bcbstx_botox_injection_copay_advance' &&
    result?.service_plan?.kind === 'botox' &&
    result.service_selection_status === 'preview' &&
    result.price_range?.mode === 'services' &&
    (result.price_range.lines?.length || 0) === 0
  )
}
