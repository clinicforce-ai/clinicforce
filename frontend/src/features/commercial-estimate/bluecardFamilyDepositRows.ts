import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import { money } from './format'

export function bluecardFamilyDepositRow(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
  row: CostBreakdownRow,
): CostBreakdownRow | null {
  const guidance = result.collection_guidance
  const deposit = guidance?.bluecard_family_deposit
  if (
    !deposit ||
    !model.supportedAmount ||
    model.previousEstimate ||
    result.encounter_summary?.collect_today_cents !== deposit.amount_cents
  )
    return null
  if (row.label === 'Family deductible')
    return {
      ...row,
      detail: `${money(deposit.deductible_cents)} applied to the reported family deductible for this provisional office estimate.`,
    }
  if (row.label === 'Coinsurance')
    return {
      ...row,
      value: `${deposit.coinsurance_percent}% · ${money(deposit.coinsurance_cents)}`,
      detail: `${deposit.coinsurance_percent}% × ${money(deposit.clinic_fee_reference_cents - deposit.deductible_cents)} after the deductible.`,
    }
  if (row.label === 'Estimated patient share' || row.label === 'Conditional patient share')
    return {
      ...row,
      label: 'Provisional patient share',
      value: money(deposit.reference_total_cents),
      detail:
        'Calculated from the scoped clinic fee and family deductible. The final balance follows the claim.',
    }
  return null
}
