import type { PrebookingEstimate } from '../../services/api/prebooking-eligibility'

export const formatPrebookingMoney = (cents: number | null | undefined) =>
  cents == null
    ? 'Not calculated'
    : new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(cents / 100)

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

export function identityAwaitingInquiry(result: PrebookingEstimate) {
  return (
    !result.check_ids.length &&
    [
      'identity_not_found',
      'identity_source_unavailable',
      'patient_identity',
      'identity_conflict',
    ].includes(result.recovery_reason ?? '')
  )
}

export function prebookingCoverageLabel(result: PrebookingEstimate) {
  if (result.payer === 'No insurer entered') return 'No insurer checked'
  if (result.coverage.status === 'active_today') return 'Active for checked date'
  if (result.coverage.status === 'inactive_today') return 'Inactive for checked date'
  if (result.coverage.status === 'payer_rejected') return 'Insurer rejected inquiry'
  if (identityAwaitingInquiry(result)) return 'Eligibility not yet requested · Identity needed'
  return 'Insurer gave no coverage answer'
}

const calculationOnlyIssues = new Set([
  'The insurer did not return enough applicable benefit terms to calculate the patient share.',
  'ClinicForce did not complete the selected service price calculation, so no patient share was shown.',
])

export function specificEstimateIssues(result: PrebookingEstimate) {
  return result.issues.filter((issue) => !calculationOnlyIssues.has(issue))
}

export function remainingEstimateFacts(result: PrebookingEstimate) {
  const missingRates = result.lines.filter(
    (line) => line.allowed_cents == null || isPrebookingRateReference(line.rate_basis),
  )
  const codes = [
    ...new Set((missingRates.length ? missingRates : result.lines).map((line) => line.code)),
  ]
  const services = codes.length ? `CPT ${codes.join(', ')}` : 'the selected services'
  const rateScopeIssues = [
    ...new Set(
      missingRates
        .map((line) => line.rate_scope_issue)
        .filter((issue): issue is string => Boolean(issue)),
    ),
  ]
    .map((issue) => `${issue.replace(/\.?$/, '')}.`)
    .join(' ')
  const feeMatchDetail = rateScopeIssues
    ? `The ${result.payer} fee for ${services} remains unmatched. ${rateScopeIssues}`
    : `ClinicForce could not match an applicable fee for ${services} to ${result.payer}${result.plan_name ? ` (${result.plan_name})` : ''} for this visit.`
  const confirmedOfficeCopay =
    result.collection.basis === 'office_copay' && (result.collection.amount_cents ?? 0) > 0
  const officeRule = result.collection.office_copay_rule
  const facts: Record<string, { label: string; detail: string }> = {
    clinic_rate: {
      label: 'Plan fee unmatched',
      detail: `${feeMatchDetail}${confirmedOfficeCopay ? ' No clinician input is needed for the confirmed office copay.' : ''}`,
    },
    payer_allowance: {
      label: 'Payer allowance missing',
      detail: `The member-specific payer allowance for ${services} has not been established.`,
    },
    cost_sharing: {
      label:
        officeRule === 'unresolved'
          ? 'Separate office copay unresolved'
          : 'Cost-sharing terms unresolved',
      detail:
        officeRule === 'unresolved'
          ? 'The payer did not establish whether the specialist office visit adds a separate charge to the diagnostic copay.'
          : 'The applicable copay, coinsurance or order of cost sharing for the selected service remains unresolved.',
    },
    deductible: {
      label:
        officeRule === 'shared_deductible_unknown'
          ? 'Office deductible rule missing'
          : 'Deductible terms unresolved',
      detail:
        officeRule === 'shared_deductible_unknown'
          ? 'The payer waived the testing deductible but did not specify whether it applies to the office evaluation.'
          : 'The applicable remaining deductible or whether it applies to the selected service is missing.',
    },
    out_of_pocket: {
      label: 'Remaining limit unresolved',
      detail:
        'The applicable individual or family remaining out-of-pocket balance is missing or conflicting.',
    },
    billing_protection: {
      label: 'Billing protection unresolved',
      detail: 'Applicable Medicare or Medicaid cost-sharing protection has not been established.',
    },
    secondary_coverage: {
      label: 'Payer coordination unresolved',
      detail:
        'The applicable secondary coverage or its share of the patient balance is unresolved.',
    },
    diagnosis_applicability: {
      label: 'Diagnosis-specific coverage unresolved',
      detail:
        'The selected service requires a verified diagnosis to determine which benefit applies.',
    },
    service_coverage: {
      label: 'Service coverage unresolved',
      detail:
        'Coverage or an applicable benefit limit for the selected service remains unresolved.',
    },
    payer_requirements: {
      label: 'Service requirements unresolved',
      detail: 'The applicable referral or authorization requirement has not been established.',
    },
    provider_network: {
      label: 'Provider participation unresolved',
      detail: 'Participation for the member’s exact plan, provider and office remains unresolved.',
    },
    network_tier: {
      label: 'Network tier unresolved',
      detail: 'The applicable network benefit tier for the selected provider is unresolved.',
    },
    plan_product: {
      label: 'Insurance product unresolved',
      detail: 'The member’s exact medical insurance product has not been established.',
    },
    clinic_collection_policy: {
      label: 'Collection policy missing',
      detail: 'An applicable clinic collection policy has not been established for this estimate.',
    },
    payer_cost_estimator: {
      label: 'Member cost estimate missing',
      detail: 'The payer’s member-specific service cost estimate is unavailable.',
    },
    calculation_evidence: {
      label: 'Calculation evidence incomplete',
      detail: 'The service amounts could not be reconciled into a complete estimate.',
    },
    service_noncovered: {
      label: 'Selected service not covered',
      detail: 'The plan excludes coverage for the selected service in this setting.',
    },
  }
  const gaps = [...new Set(result.financial_gaps ?? [])]
  const specific = specificEstimateIssues(result).filter(
    (issue) => issue !== result.coverage.message,
  )
  if (gaps.length) {
    return gaps.map((gap) => {
      const fact = facts[gap] ?? {
        label: gap.replaceAll('_', ' '),
        detail: 'The applicable evidence remains unresolved.',
      }
      const step = result.next_steps?.find((item) => item.why === gap)
      return {
        ...fact,
        detail: gap === 'clinic_rate' ? fact.detail : step?.value_to_check || fact.detail,
      }
    })
  }
  const evidence = specific[0]
  if (evidence?.toLowerCase().includes('deductible')) {
    return [{ label: 'Deductible terms unresolved', detail: issueText(evidence) }]
  }
  return [
    {
      label: 'Calculation evidence incomplete',
      detail: evidence ? issueText(evidence) : facts.calculation_evidence.detail,
    },
  ]
}

export function estimateDisplay(result: PrebookingEstimate) {
  const estimateFacts =
    result.estimate_status !== 'needs_review' &&
    result.patient_min_cents != null &&
    result.patient_max_cents != null
      ? []
      : remainingEstimateFacts(result)
  const otherIssues = specificEstimateIssues(result).filter(
    (issue) =>
      issue !== result.coverage.message &&
      !estimateFacts.some((fact) => fact.detail === issueText(issue)),
  )
  return { estimateFacts, otherIssues }
}

export function unresolvedEligibilityLabel(result: PrebookingEstimate): string {
  if (result.coverage.message.includes('AAA 72')) return 'Member ID rejected'
  if (result.required_patient_identity_fields?.length) return 'Patient name required'
  switch (result.recovery_reason) {
    case 'payer_route':
      return 'Payer route unresolved'
    case 'provider_access':
      return 'Payer access blocked'
    case 'birth_date_mismatch':
      return 'Birth date mismatch'
    case 'payer_unavailable':
      return 'Payer service unavailable'
    case 'retained_receipt_conflict':
      return 'Conflicting payer responses'
    default:
      return result.coverage.status === 'payer_rejected'
        ? 'Insurer rejected inquiry'
        : 'Awaiting applicable payer response'
  }
}
