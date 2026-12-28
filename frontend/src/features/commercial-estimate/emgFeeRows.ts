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
  const estimate = result.visit_fee_estimate ?? result.emg_fee_estimate
  if (!estimate || result.encounter_summary?.integrity_error) return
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
    ...(estimate.oop_reduction_cents > 0
      ? [{ label: 'Out-of-pocket reduction', value: `−${money(estimate.oop_reduction_cents)}` }]
      : []),
    ...(estimate.payments_cents > 0
      ? [{ label: 'Already paid', value: `−${money(estimate.payments_cents)}` }]
      : []),
    {
      label: 'Conditional patient share',
      value: `${money(estimate.remaining_cents ?? estimate.coinsurance_cents)}${estimate.oop_unconfirmed ? ' before out-of-pocket limits' : ''}`,
      detail: `${result.payer} will determine the allowed amounts when it processes the claim. ${estimate.date_unconfirmed ? `${result.payer} did not confirm the visit date. ` : ''}${estimate.oop_unconfirmed ? 'The medical out-of-pocket balance is unconfirmed.' : ''}`,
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
