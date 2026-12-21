export function payerLookupHint(insurer: string): string {
  return /\b(phcs|multiplan|sbma)\b/i.test(insurer)
    ? 'PHCS/MultiPlan is the provider network, while SBMA administers the benefits. Stedi has no matching eligibility route for this search. Use the exact member ID on the card in the SBMA provider portal or provider eligibility line; check that the planned office visit or EMG is one of this member’s covered services, the $25 specialist copay applies, and the selected NMCT clinician participates in this PHCS product.'
    : 'Stedi has no matching eligibility route for this search. Check the exact benefit administrator and member ID on the card, then contact the verified benefit administrator if Stedi cannot retrieve the information. Confirm service-date coverage, the planned CPT benefit, provider network tier, copay or coinsurance, deductible and out-of-pocket remaining, and the applicable clinic or payer allowed amount.'
}

export function visitTypeHint(visitType: string): string {
  return visitType === 'new'
    ? 'Starts at CPT 99204; choose another new-patient level in the service plan if needed.'
    : 'Starts at CPT 99213; the final billed level may differ.'
}

export const isPrebookingRateReference = (basis?: string | null) =>
  [
    'bcbstx_rate_fallback',
    'bcbstx_published_reference',
    'prior_contract_reference',
    'medicare_fee_benchmark',
    'clinic_cash_schedule_reference',
    'tic_published_reference',
    'historical_adjudicated_reference',
  ].includes(basis ?? '')

export function issueText(issue: string) {
  const explanations: Record<string, string> = {
    'Confirm the remaining individual deductible that applies to this visit.':
      'No remaining individual deductible was matched to this visit in the insurer’s response.',
    'Confirm the remaining individual out-of-pocket maximum.':
      'No remaining individual out-of-pocket maximum was matched to this visit in the insurer’s response.',
    'Confirm which copay or coinsurance term applies, including any visit-count conditions.':
      'The insurer did not establish one applicable copay or coinsurance term for this visit.',
    'Verify the active clinic contract rate and exact plan mapping for this code, modifier and visit.':
      'NMCT has no matched contract rate for this service and plan.',
  }
  return explanations[issue] || issue
}
