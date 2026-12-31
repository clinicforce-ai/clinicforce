import type { PrebookingEstimate, PrebookingTerms } from '../../services/api/prebooking-eligibility'

const currency = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })

const benefitMoney = (cents: number | null | undefined) =>
  cents == null ? 'No confirmed amount for this visit' : currency.format(cents / 100)

type BenefitRow = { label: string; value: string }

const copayLabels = {
  specialist: 'Specialist copay',
  office: 'Office copay',
  diagnostic: 'Diagnostic copay',
  primary_care: 'Primary care copay',
}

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
    {
      label: terms.copay_scope ? copayLabels[terms.copay_scope] : 'Copay',
      value: benefitMoney(terms.copay_cents),
    },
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
  if (terms.deductible_applicability === 'DOES_NOT_APPLY') {
    for (const row of rows) {
      if (
        row.label.toLowerCase().includes('deductible') &&
        row.value === 'No confirmed amount for this visit'
      ) {
        row.value = 'Not applicable to this service'
      }
    }
    rows.push({ label: 'Deductible applicability', value: 'Does not apply to this service' })
  } else if (familyReported && householdUnresolved) {
    rows.push({
      label: 'Deductible applicability',
      value: 'Family deductible rule unconfirmed',
    })
  } else if (terms.deductible_applicability === 'UNKNOWN') {
    rows.push({ label: 'Deductible applicability', value: 'Unconfirmed for this service' })
  } else if (terms.deductible_applicability === 'APPLIES') {
    rows.push({
      label: 'Deductible applicability',
      value:
        terms.deductible_default_source === 'clinic_in_network_policy'
          ? 'Applied by clinic policy'
          : 'Applies to this service',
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
  const category = terms.accumulator_evidence?.category_oop?.[network]
  if (category) {
    const balances = [
      category.individual?.remaining_cents != null
        ? `Individual ${benefitMoney(category.individual.remaining_cents)}`
        : null,
      category.family?.remaining_cents != null
        ? `Family ${benefitMoney(category.family.remaining_cents)}`
        : null,
    ].filter(Boolean)
    if (balances.length) {
      rows.push({
        label: 'Category out-of-pocket remaining',
        value: `${balances.join(' · ')}. Procedure applicability unconfirmed.`,
      })
    }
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

/**
 * Each selected service carries the calculator's scoped benefit evidence. The
 * general medical response can legitimately lack those terms or describe a
 * different service. Display shared values once and identify differing CPTs.
 */
export function visitBenefitRows(result: PrebookingEstimate): BenefitRow[] {
  if (!result.lines.length) {
    return result.benefits ? benefitRows(result.benefits, result.network_status) : []
  }
  const coveredLines = result.lines.filter((line) => !line.benefits.service_noncovered_public)
  const grouped = new Map<string, Map<string, string[]>>()
  for (const line of coveredLines) {
    // Older office estimates may omit keys supplied by their office summary.
    // Current service terms (including explicit nulls) take precedence.
    const terms =
      result.lines.length === 1 && line.role === 'visit' && result.benefits
        ? { ...result.benefits, ...line.benefits }
        : line.benefits
    for (const { label, value } of benefitRows(terms, result.network_status)) {
      const values = grouped.get(label) ?? new Map<string, string[]>()
      const codes = values.get(value) ?? []
      codes.push(line.code)
      values.set(value, codes)
      grouped.set(label, values)
    }
  }
  return [...grouped].map(([label, values]) => {
    const entries = [...values]
    const shared = entries.length === 1 && entries[0][1].length === coveredLines.length
    return {
      label,
      value: shared
        ? entries[0][0]
        : entries.map(([value, codes]) => `CPT ${codes.join(', ')}: ${value}`).join(' · '),
    }
  })
}
