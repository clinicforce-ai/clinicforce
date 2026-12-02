import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import { money } from './format'

export function medicareAssumedOfficeRow(result: PrevisitEstimate): CostBreakdownRow | null {
  const plan = result.planning_estimate
  if (
    plan?.basis !== 'medicare_assumed_met_deductible' ||
    plan.collectable !== false ||
    result.benefits?.qmb_status === 'protected' ||
    result.billing_protection?.status === 'qmb' ||
    result.collection_guidance?.amount_cents != null ||
    !Number.isSafeInteger(plan.amount_cents) ||
    plan.amount_cents! < 0 ||
    !Number.isSafeInteger(plan.reference_fee_cents) ||
    plan.reference_fee_cents! <= 0
  )
    return null
  return {
    label: 'Amount to collect at visit · verification pending',
    value: `${money(plan.amount_cents!)} clinic-assumed planning share · do not collect yet`,
    detail: `Assuming the Part B deductible is met: 20% of the ${money(plan.reference_fee_cents!)} clinic Medicare CPT 99203 fee. Medicare eligibility, QMB status, payer order, secondary payment and prior payments are unverified. Confirm them before requesting payment.`,
    emphasis: true,
  }
}
