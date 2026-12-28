import type { PrevisitEstimate } from '../../services/api/commercial-estimator'

export function arrivalAmountLabel({
  result,
  guidance,
  previousEstimate,
  provisionalAmount,
  supportedAmount,
  readOnly,
  estimatedShare,
  error,
  cash,
  amount,
}: {
  result: PrevisitEstimate | null
  guidance: PrevisitEstimate['collection_guidance'] | null | undefined
  previousEstimate: boolean
  provisionalAmount: number | null
  supportedAmount: boolean
  readOnly: boolean
  estimatedShare: string | null
  error: unknown
  cash: boolean
  amount: string | null
}) {
  if (
    !previousEstimate &&
    !readOnly &&
    !error &&
    supportedAmount &&
    result?.cash_fallback?.kind === 'expired_policy'
  )
    return 'Self-pay amount at visit'
  return previousEstimate
    ? 'Previous estimate · needs recheck'
    : result?.aetna_office_planning && provisionalAmount != null && !supportedAmount
      ? 'Conditional Aetna patient share · do not collect yet'
      : guidance?.collection_rule?.mode === 'aetna_common_office_copay_advance' && supportedAmount
        ? guidance.amount_cents === 0
          ? 'Office copay covered by prior payment'
          : 'Collect office copay at visit'
        : readOnly
          ? estimatedShare
            ? 'Recorded estimated patient share · do not collect'
            : 'Recorded recommendation at this visit'
          : error
            ? 'Visit needs review'
            : result?.cash_fallback
              ? 'Self-pay option for this visit'
              : provisionalAmount != null
                ? 'Provisional patient estimate · do not collect'
                : estimatedShare
                  ? 'Estimated patient share · do not collect'
                  : guidance?.collection_rule?.mode === 'blue_advantage_hmo_oop_deposit' && amount
                    ? 'Amount to collect at visit'
                    : !amount && !cash
                      ? 'Collection decision needed'
                      : [
                            'bcbstx_refundable_advance',
                            'cigna_refundable_office_copay',
                            'visit_copay_advance',
                            'aetna_hsa_office_advance',
                          ].includes(guidance?.basis || '')
                        ? 'Refundable advance to collect now'
                        : 'Amount to collect now'
}
