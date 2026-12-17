import type { PrevisitEstimate } from '../../services/api/commercial-estimator'

export function namedCollectionActionFor(result: PrevisitEstimate): string | null {
  const code = result.payment_explanation?.reason_code
  return code === 'clinic_product_mismatch'
    ? 'Match member plan to clinic agreement'
    : code === 'contract_rate_missing'
      ? 'Check plan-to-rate match for selected CPT'
      : null
}

export function pendingCollectionActionFor(result: PrevisitEstimate): string {
  const blocker = result.payment_explanation
  if (blocker?.reason_code === 'multiple_active_policies' && blocker.sentence)
    return blocker.sentence
  const missingRatePrompt = result.price_range?.lines
    ?.flatMap((line) => line.issues || [])
    .find((issue) => issue.startsWith('Please enter rate for CPT '))
  return (
    missingRatePrompt ||
    namedCollectionActionFor(result) ||
    blocker?.sentence ||
    'Review the listed estimate items before collection'
  )
}
