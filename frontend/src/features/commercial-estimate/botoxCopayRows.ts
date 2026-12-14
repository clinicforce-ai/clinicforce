import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import { money } from './format'

export function applyBotoxCopayRows(
  rows: CostBreakdownRow[],
  result: PrevisitEstimate,
  supportedAmount: boolean,
) {
  if (!supportedAmount || result.collection_guidance?.basis !== 'injection_copay_advance') return
  const copay = result.benefits?.reported_options?.find(
    (row) =>
      row.kind === 'copay' &&
      row.service_type_code === 'BY' &&
      row.network === 'IN_NETWORK' &&
      row.plan_association === 'medical' &&
      row.coverage_level === 'INDIVIDUAL' &&
      row.places_of_service?.includes('11') &&
      row.payer_note === 'INJECTIONS - PROFESSIONAL',
  )?.amount_cents
  const copayRow = rows.find((row) => row.label === 'Copay')
  if (copayRow && copay != null) {
    copayRow.value = `${money(copay)} professional injection · payer-reported`
    copayRow.detail =
      'One in-network professional injection copay for the visit; the advance is refundable after the processed claim. Surgical benefits may differ.'
  }
  const coinsuranceRow = rows.find((row) => row.label === 'Coinsurance')
  if (coinsuranceRow) coinsuranceRow.value = '0% professional injection · surgical benefit separate'
}
