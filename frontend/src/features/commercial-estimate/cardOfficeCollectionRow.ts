import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'

export function cardOfficeCollectionRow(result: PrevisitEstimate): CostBreakdownRow | null {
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
