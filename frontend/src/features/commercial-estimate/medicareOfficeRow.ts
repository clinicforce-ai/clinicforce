import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import { money } from './format'
import { medicareVerifiedOfficeRow } from './medicareVerifiedOfficeRow'

export function medicareOfficeRow(result: PrevisitEstimate): CostBreakdownRow | null {
  const verified = medicareVerifiedOfficeRow(result)
  if (verified) return verified
  const plan = result.planning_estimate
  if (
    plan?.basis !== 'medicare_assumed_met_deductible' ||
    plan.collectable !== false ||
    result.benefits?.qmb_status === 'protected' ||
    result.billing_protection?.status === 'qmb' ||
    !Number.isSafeInteger(plan.amount_cents) ||
    plan.amount_cents! < 0 ||
    !Number.isSafeInteger(plan.reference_fee_cents) ||
    plan.reference_fee_cents! <= 0
  )
    return null
  const guidance = result.collection_guidance
  if (
    guidance?.collection_rule?.mode === 'original_medicare_assumed_office_advance' &&
    Number.isSafeInteger(guidance.amount_cents) &&
    guidance.amount_cents! >= 0 &&
    result.encounter_summary?.collect_today_cents === guidance.amount_cents
  )
    return {
      label: 'Amount to collect at visit · refundable Medicare advance',
      value: money(guidance.amount_cents!),
      detail: `Assumed met Part B deductible: 20% × ${money(plan.reference_fee_cents!)} clinic Medicare CPT 99203 fee = ${money(plan.amount_cents!)} before recorded payments. Apply this advance to the Medicare and Blue Cross claims and refund any excess.`,
      emphasis: true,
    }
  return {
    label: 'Amount to collect at visit · verification pending',
    value: `${money(plan.amount_cents!)} clinic-assumed planning share · do not collect yet`,
    detail: `Assuming the Part B deductible is met: 20% of the ${money(plan.reference_fee_cents!)} clinic Medicare CPT 99203 fee. Medicare eligibility, QMB status, payer order, secondary payment and prior payments are unverified. Confirm them before requesting payment.`,
    emphasis: true,
  }
}
