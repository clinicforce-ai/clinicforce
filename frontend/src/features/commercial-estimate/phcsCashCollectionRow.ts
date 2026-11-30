import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import { money } from './format'

export function phcsCashCollectionRow(result: PrevisitEstimate): CostBreakdownRow | null {
  const guidance = result.collection_guidance
  if (
    result.payment_mode !== 'cash' ||
    result.cash_fallback?.kind !== 'phcs_routing_unresolved' ||
    guidance?.basis !== 'practice_cash_price' ||
    guidance.amount_cents == null
  )
    return null
  return {
    label: 'Amount to collect at visit · clinic Cash price',
    value: money(guidance.amount_cents),
    detail: guidance.reason,
    emphasis: true,
  }
}
