export function payerLookupHint(insurer: string): string {
  return /\b(phcs|multiplan|sbma)\b/i.test(insurer)
    ? 'PHCS/MultiPlan is a provider network. Check the card for its benefit administrator; for an SBMA card, verify the covered service and copay with SBMA using the provider contact on the card. Stedi did not list a matching eligibility route. '
    : 'Stedi did not list an insurer matching this search, so no payer benefit amount was obtained. '
}

export function visitTypeHint(visitType: string): string {
  return visitType === 'new'
    ? 'Starts at CPT 99204; choose another new-patient level in the service plan if needed.'
    : 'Starts at CPT 99213; the final billed level may differ.'
}
