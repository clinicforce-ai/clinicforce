import type { PrebookingEstimate, PrebookingTerms } from '../../services/api/prebooking-eligibility'

const currency = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })

const benefitMoney = (cents: number | null | undefined) =>
  cents == null ? 'No confirmed amount for this visit' : currency.format(cents / 100)

type BenefitRow = { label: string; value: string }

function benefitRows(
  terms: PrebookingTerms,
  network: PrebookingEstimate['network_status'],
): BenefitRow[] {
  const deductible = terms.accumulator_evidence?.deductible?.[network]
  const family = deductible?.family
  const individual = deductible?.individual
  const familyReported = family && (family.annual_cents != null || family.remaining_cents != null)
  const householdUnresolved = ['family_rule_unverified', 'conflict'].includes(
    terms.deductible_balance_scope ?? '',
  )
  const familyOnly =
    familyReported &&
    householdUnresolved &&
    individual?.annual_cents == null &&
    individual?.remaining_cents == null
  const familySelected = terms.deductible_balance_scope === 'aggregate'
  const oop = terms.accumulator_evidence?.oop?.[network]
  const familyOop = oop?.family
  const individualOop = oop?.individual
  const unresolvedOop = terms.oop_balance_scope === 'family_rule_unverified'
  const reportedIndividualOop = unresolvedOop && individualOop && !individualOop.conflict
  const showFamilyOop =
    terms.oop_scope !== 'family' &&
    familyOop &&
    (familyOop.annual_cents != null || familyOop.remaining_cents != null)
  const rows = [
    { label: 'Copay', value: benefitMoney(terms.copay_cents) },
    {
      label: 'Coinsurance',
      value:
        terms.coinsurance_percent == null
          ? 'No confirmed rate for this visit'
          : `${terms.coinsurance_percent}%`,
    },
    {
      label: familySelected || familyOnly ? 'Family annual deductible' : 'Annual deductible',
      value: benefitMoney(
        familySelected || familyOnly
          ? (family?.annual_cents ?? terms.deductible_annual_cents)
          : householdUnresolved
            ? (individual?.annual_cents ?? terms.deductible_annual_cents)
            : terms.deductible_annual_cents,
      ),
    },
    {
      label: familySelected || familyOnly ? 'Family deductible remaining' : 'Deductible remaining',
      value: benefitMoney(
        familySelected || familyOnly
          ? (family?.remaining_cents ?? terms.deductible_remaining_cents)
          : householdUnresolved
            ? (individual?.remaining_cents ?? terms.deductible_remaining_cents)
            : terms.deductible_remaining_cents,
      ),
    },
  ]
  if (familyReported && !familySelected && !familyOnly) {
    rows.push(
      { label: 'Family annual deductible', value: benefitMoney(family.annual_cents) },
      { label: 'Family deductible remaining', value: benefitMoney(family.remaining_cents) },
    )
  }
  if (familyReported && householdUnresolved) {
    rows.push({
      label: 'Deductible applicability',
      value:
        'Family amounts reported by the payer. The governing household rule remains unconfirmed.',
    })
  }
  rows.push(
    {
      label:
        terms.oop_scope === 'family'
          ? 'Annual family out-of-pocket max'
          : reportedIndividualOop
            ? 'Individual annual out-of-pocket max'
            : 'Annual out-of-pocket max',
      value: benefitMoney(
        terms.oop_annual_cents ?? (reportedIndividualOop ? individualOop.annual_cents : null),
      ),
    },
    {
      label:
        terms.oop_scope === 'family'
          ? 'Family out-of-pocket remaining'
          : reportedIndividualOop
            ? 'Individual out-of-pocket remaining'
            : 'Out-of-pocket remaining',
      value: benefitMoney(
        terms.oop_remaining_cents ?? (reportedIndividualOop ? individualOop.remaining_cents : null),
      ),
    },
  )
  if (showFamilyOop) {
    rows.push(
      { label: 'Family annual out-of-pocket max', value: benefitMoney(familyOop.annual_cents) },
      { label: 'Family out-of-pocket remaining', value: benefitMoney(familyOop.remaining_cents) },
    )
  }
  if (terms.separate_copay_limit) {
    rows.push({
      label: 'Individual copay limit remaining',
      value: benefitMoney(terms.copay_remaining_cents),
    })
    if (terms.copay_family_remaining_cents != null) {
      rows.push({
        label: 'Family copay limit remaining',
        value: benefitMoney(terms.copay_family_remaining_cents),
      })
    }
  }
  return rows
}

export function differingBenefitRows(
  terms: PrebookingTerms,
  baseline: PrebookingTerms | null | undefined,
  network: PrebookingEstimate['network_status'],
) {
  const rows = benefitRows(terms, network)
  if (!baseline || baseline.service_noncovered_public) return rows
  const shared = new Map(benefitRows(baseline, network).map((row) => [row.label, row.value]))
  return rows.filter((row) => shared.get(row.label) !== row.value)
}

export function hasDistinctServiceBenefits(
  terms: PrebookingTerms,
  baseline: PrebookingTerms | null | undefined,
  network: PrebookingEstimate['network_status'],
) {
  if (terms.service_noncovered_public)
    return (
      !baseline?.service_noncovered_public ||
      JSON.stringify(terms.prospective_public_plan_rule?.sources ?? []) !==
        JSON.stringify(baseline.prospective_public_plan_rule?.sources ?? [])
    )
  return differingBenefitRows(terms, baseline, network).length > 0
}
