import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import { money } from './format'
import { visitContextRows } from './referenceCoverageRow'
import { commercialOopRows, familyOopLimitApplied } from './commercialOopRows'
import { commercialCashAlternativeRow } from './commercialCptRows'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'

export function emgFeeRows(
  rows: CostBreakdownRow[],
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
  cpt: CostBreakdownRow,
): void {
  const estimate = result.emg_fee_estimate!
  const price = result.price_range
  const cashLines = (price?.lines || []).filter(
    (line) => line.cash_cents != null && !line.cash_included,
  )
  rows.splice(
    0,
    rows.length,
    ...visitContextRows(result, model, result.benefits, false, []),
    cpt,
    ...estimate.lines.map((line) => ({
      label: `CPT ${line.code} × ${line.units}`,
      value: `${money(line.fee_cents)} · ${line.source}`,
      detail: `${Number(line.percent)}% × ${money(line.fee_cents)} = ${money(line.coinsurance_cents)}`,
    })),
    { label: 'Total reference fees', value: money(estimate.fee_cents) },
    { label: 'Copay', value: money(0) },
    { label: 'Deductible applied', value: '$0.00 · waived for these services' },
    {
      label: 'Coinsurance',
      value: money(estimate.coinsurance_cents),
      detail: 'Rounded separately for each CPT.',
    },
    {
      label: 'Conditional patient share',
      value: `${money(estimate.coinsurance_cents)} before out-of-pocket limits`,
      detail: `UHC will determine the allowed amounts when it processes the claim. ${estimate.date_unconfirmed ? 'UHC did not confirm the visit date. ' : ''}${estimate.oop_unconfirmed ? 'The medical out-of-pocket balance is unconfirmed.' : ''}`,
    },
    ...commercialOopRows(
      result,
      result,
      result.benefits,
      familyOopLimitApplied(result),
      false,
      null,
    ),
    commercialCashAlternativeRow(price, model.cashPrice, false, cashLines),
  )
}
