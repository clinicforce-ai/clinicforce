import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import { money } from './format'

export function medicareVerifiedOfficeRow(result: PrevisitEstimate): CostBreakdownRow | null {
  const guidance = result.collection_guidance
  const amount = guidance?.amount_cents
  const fee = guidance?.reference_fee_cents
  const share = guidance?.primary_medicare_share_cents
  if (
    guidance?.basis !== 'medicare_verified_office_advance' ||
    guidance.collection_rule?.mode !== 'original_medicare_verified_office_advance' ||
    !Number.isSafeInteger(amount) ||
    amount! < 0 ||
    !Number.isSafeInteger(fee) ||
    fee! <= 0 ||
    share !== Math.round(fee! * 0.2) ||
    result.encounter_summary?.collect_today_cents !== amount
  )
    return null
  return {
    label: 'Amount to collect at visit · refundable Medicare advance',
    value: money(amount!),
    detail: `Medicare reports a met Part B deductible and 20% coinsurance: 20% × ${money(fee!)} clinic Medicare CPT 99203 fee = ${money(share!)} before recorded payments. Reconcile the Blue Cross claim and refund any excess.`,
    emphasis: true,
  }
}
