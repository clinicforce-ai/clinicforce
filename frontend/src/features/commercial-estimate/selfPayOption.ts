import type { PrevisitEstimate } from '../../services/api/commercial-estimator'

export function selfPayOption(result: PrevisitEstimate): number | null {
  const price = result.price_range
  const lines = price?.mode === 'services' ? price.lines || [] : []
  const cash = price?.cash_min_cents
  if (
    result.payment_mode === 'cash' ||
    result.benefits?.active === true ||
    result.benefits?.has_secondary ||
    result.collection_guidance?.amount_cents != null ||
    !result.cash_quote?.complete ||
    !price?.cash_complete ||
    !Number.isInteger(cash) ||
    cash == null ||
    cash !== price.cash_max_cents ||
    lines.length !== 1 ||
    !/^992(?:0[2-5]|1[2-5])$/.test(lines[0].code) ||
    (price.service_issues || []).length > 0 ||
    /^(?:original )?medicare\b/i.test(result.payer || '')
  )
    return null
  return Math.max(0, cash - (result.encounter_summary?.payments_verified_cents || 0))
}
