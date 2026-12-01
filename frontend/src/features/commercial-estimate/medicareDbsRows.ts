import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import { money } from './format'

export function medicarePrimaryShare(result: PrevisitEstimate): number | null {
  return ['medicare_primary_coinsurance_advance', 'medicare_dbs_refundable_advance'].includes(
    result.collection_guidance?.basis || '',
  )
    ? (result.collection_guidance?.primary_medicare_share_cents ?? null)
    : null
}

export function medicareDbsCptRows(result: PrevisitEstimate): CostBreakdownRow[] {
  if (result.collection_guidance?.basis !== 'medicare_dbs_refundable_advance') return []
  return (result.collection_guidance.reference_lines || []).map((row) => ({
    label: `CPT ${row.code} · Medicare primary share`,
    value: `${money(row.allowed_cents)} × 20% = ${money(row.primary_coinsurance_cents)}`,
    detail: `One planned unit; ${row.source === 'clinic_approved_medicare' ? 'dated clinic-approved Medicare fee' : 'CMS October 2026 Houston office fee'}. The additional policy and final coding may change the patient balance.`,
  }))
}

export function medicareDbsCollectionRow(
  result: PrevisitEstimate,
  supportedAmount: boolean,
): CostBreakdownRow | null {
  const guidance = result.collection_guidance
  if (
    !supportedAmount ||
    guidance?.basis !== 'medicare_dbs_refundable_advance' ||
    guidance.amount_cents == null
  )
    return null
  const terms = (guidance.reference_lines || []).map(
    (line) =>
      `${money(line.allowed_cents)} × 20% = ${money(line.primary_coinsurance_cents)} (CPT ${line.code})`,
  )
  const paid = result.encounter_summary?.payments_verified_cents || 0
  return {
    label: 'Amount to collect at visit · refundable advance',
    value: money(guidance.amount_cents),
    detail: `${terms.join(' + ')} = ${money(guidance.primary_medicare_share_cents || 0)} primary Part B share${paid ? ` − ${money(paid)} already paid` : ''}. The additional policy may pay this share; reconcile both claims and refund any excess. Final DBS coding and a separately billable office evaluation remain provisional.`,
    emphasis: true,
  }
}
