import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import { money } from './format'

export function visitCopayRow(
  result: PrevisitEstimate,
  supported: boolean,
): CostBreakdownRow | null {
  const guidance = result.collection_guidance
  if (!supported || guidance?.basis !== 'visit_copay_advance' || guidance.amount_cents == null)
    return null
  return {
    label: guidance.copay_type
      ? `Amount to collect at visit · ${guidance.copay_type} copay`
      : 'Amount to collect at visit',
    value: money(guidance.amount_cents),
    detail: guidance.reason,
    emphasis: true,
  }
}

export function applyVisitCopayRows(
  rows: CostBreakdownRow[],
  result: PrevisitEstimate,
  supported: boolean,
) {
  const guidance = result.collection_guidance
  if (supported && guidance?.collection_rule?.mode === 'individual_oop_zero_deferral') {
    const copay = rows.find((row) => row.label === 'Copay')
    if (copay && guidance.payer_reported_office_copay_cents != null) {
      copay.label = 'Specialist office copay'
      copay.value = money(guidance.payer_reported_office_copay_cents)
      copay.detail = 'The individual out-of-pocket maximum has been met.'
    } else if (
      copay &&
      !result.price_range?.lines?.some((line) => line.benefits?.copay_cents != null)
    ) {
      rows.splice(rows.indexOf(copay), 1)
    }
    return
  }
  const advance = guidance?.visit_copay_evidence
  if (!supported || guidance?.basis !== 'visit_copay_advance' || !advance) return
  const copay = rows.find((row) => row.label === 'Copay')
  if (copay) {
    copay.value = `${money(advance.copay_cents)} once for the visit`
    copay.detail = 'Payer-reported visit copay. Selected CPT cost sharing is calculated separately.'
  }
  if (advance.scope === 'office_encounter') {
    const share = rows.find((row) => row.label === 'Estimated patient share')
    if (share) {
      share.label = 'Estimated selected CPT patient share'
      share.detail =
        'Procedure cost sharing only. The visit copay is a separate refundable advance.'
    }
  }
}
