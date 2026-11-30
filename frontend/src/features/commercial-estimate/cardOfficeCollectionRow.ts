import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import { money } from './format'
import { phcsCashCollectionRow } from './phcsCashCollectionRow'

export function cardOfficeCollectionRow(result: PrevisitEstimate): CostBreakdownRow | null {
  const phcsCash = phcsCashCollectionRow(result)
  if (phcsCash) return phcsCash
  const guidance = result.collection_guidance
  const price = result.price_range
  if (
    result.payment_mode === 'insurance' &&
    result.eligibility_failure?.kind === 'payer_routing_unresolved' &&
    /^(?:phcs|multiplan)(?:\s|$)/i.test(result.payer || '') &&
    result.recovery?.state === 'complete' &&
    result.recovery.active_policy_count === 0 &&
    !result.benefits?.has_secondary &&
    (result.coverage_records?.filter((row) => row.status === 'active').length || 0) <= 1 &&
    result.benefits?.active !== true &&
    price?.cash_complete &&
    !price.service_issues?.length &&
    typeof price.cash_min_cents === 'number' &&
    price.cash_min_cents === price.cash_max_cents
  )
    return {
      label: 'Clinic self-pay option at visit · select Cash',
      value: money(
        Math.max(
          0,
          price.cash_min_cents - (result.encounter_summary?.payments_verified_cents || 0),
        ),
      ),
      detail:
        'The PHCS plan administrator is unidentified, so no insured amount is ready. Confirm other coverage and the planned service before selecting Cash and collecting the clinic price.',
      emphasis: true,
    }
  if (
    guidance?.check_in_decision === 'inactive_policy_self_pay_recommended' &&
    guidance.self_pay_recommendation
  )
    return {
      label: 'Recommended self-pay amount at visit · select Cash',
      value: money(guidance.self_pay_recommendation.amount_cents),
      detail: guidance.reason,
      emphasis: true,
    }
  if (guidance?.check_in_decision === 'inactive_policy_hold')
    return {
      label: 'Amount to collect at visit · inactive policy',
      value: money(guidance.check_in_collection_cents || 0),
      detail: guidance.reason,
      emphasis: true,
    }
  const pair = result.card_check?.office_visit_copay_pair
  const lines = result.price_range?.mode === 'services' ? result.price_range.lines || [] : []
  if (
    result.payment_mode === 'cash' ||
    result.benefits?.active === true ||
    !pair ||
    lines.length !== 1 ||
    !/^992(?:0[2-5]|1[2-5])$/.test(lines[0].code)
  )
    return null
  return {
    label: 'Amount to collect at visit · insurance verification pending',
    value: '$0 authorized now',
    detail: `The card prints ${pair} for office visits; it does not label the amounts or verify this member’s coverage. The payer returned no active office benefit for this visit. Confirm eligibility and the specialist copay before collecting.`,
    emphasis: true,
  }
}
