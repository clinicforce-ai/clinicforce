import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import { networkSourceLabel } from './networkSourceLabel'

export function supportedVisitCopay(result: PrevisitEstimate, model: CommercialEstimateModel) {
  const guidance = result.collection_guidance
  if (!model.supportedAmount || !model.amount || !guidance?.amount_cents) return null
  if (guidance.scope === 'office_only' || stediOfficeAdvance(result)) return null
  if (!['office_copay', 'diagnostic_day_copay', 'payer_reported_copay',
        'cigna_refundable_office_copay'].includes(guidance.basis)) return null
  const label = guidance.copay_type ||
    (guidance.basis === 'diagnostic_day_copay' ? 'Diagnostic' : 'Office visit')
  return { label: `Amount to collect at visit · ${label} copay`, value: model.amount, detail: guidance.reason }
}

export function isProvisionalOfficeArrival(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
) {
  return (
    model.supportedAmount &&
    [
      'nmct_stedi_provisional_office_copay',
      'original_medicare_assumed_office_advance',
      'original_medicare_verified_office_advance',
    ].includes(result.collection_guidance?.collection_rule?.mode || '')
  )
}

export function arrivalNetworkSource(result: PrevisitEstimate | null | undefined) {
  const evidence = result?.network_evidence
  return evidence?.match_kind === 'shared_product_word'
    ? `NMCT product roster · shared plan word: ${(evidence.matched_words || []).join(', ')} · not an exact product or payer confirmation`
    : networkSourceLabel(
        evidence?.decision,
        result?.benefits?.network_source,
        result?.collection_guidance?.network_source,
      )
}

export function stediOfficeAdvance(result: PrevisitEstimate | null | undefined) {
  const guidance = result?.collection_guidance
  return (
    guidance?.collection_rule?.mode === 'nmct_stedi_provisional_office_copay' &&
    guidance.payer_response_date != null &&
    result?.encounter_summary?.collect_today_cents === guidance.amount_cents
  )
}

export function unconfirmedTierAdvance(result: PrevisitEstimate | null | undefined) {
  const guidance = result?.collection_guidance
  return (
    (['bcbstx_refundable_advance', 'cigna_refundable_office_copay'].includes(
      guidance?.basis || '',
    ) &&
      result?.encounter_summary?.collect_today_cents === guidance?.amount_cents) ||
    ['original_medicare_office_coinsurance', 'original_medicare_dbs_refundable_advance'].includes(
      guidance?.collection_rule?.mode || '',
    )
  )
}
