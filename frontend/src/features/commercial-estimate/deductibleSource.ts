import type { PrevisitBenefits } from '../../services/api/commercial-benefits'
import type { VisitPricedLine } from '../../services/api/commercial-visit-types'
import { unknown } from './limitSummary'

export function selectedDeductibleValue(lines: VisitPricedLine[]): string {
  return lines.length && lines.every((line) => line.benefits?.deductible_applies === false)
    ? 'Does not apply to selected CPTs'
    : 'Not returned for this visit'
}

export function hasGeneralOnlyOfficeDeductible(benefits: PrevisitBenefits): boolean {
  const options = benefits?.reported_options || []
  return (
    options.some(
      (row) =>
        row.kind === 'deductible' &&
        row.service_type_code === '30' &&
        row.coverage_level === 'INDIVIDUAL' &&
        row.network === 'IN_NETWORK' &&
        row.time_period === 'REMAINING' &&
        row.amount_cents === benefits?.deductible_remaining_cents,
    ) &&
    !options.some(
      (row) =>
        row.kind === 'deductible' && row.service_type_code === '98' && row.network === 'IN_NETWORK',
    )
  )
}

export function unpricedDeductibleDetail(
  benefits: PrevisitBenefits,
  individual: { value: string; unassigned: boolean },
  surgical: { value: string },
  lines: VisitPricedLine[],
): string {
  if (benefits?.original_medicare && benefits.deductible_remaining_cents === 0) {
    return 'Part B deductible met; no remaining deductible applies to this visit estimate'
  }
  if (individual.unassigned) {
    return 'Payer did not link this plan amount to the medical benefit; check before using it'
  }
  if (surgical.value !== unknown) {
    return 'Payer did not report an office-specific deductible rule; surgical balance does not establish one'
  }
  if (lines.length && lines.every((line) => line.benefits?.deductible_applies === false)) {
    return 'Does not apply to the selected CPTs'
  }
  return hasGeneralOnlyOfficeDeductible(benefits)
    ? 'Stedi returned this plan-wide deductible under STC 30. Its office-visit STC 98 rows did not say whether the deductible applies to the selected CPTs.'
    : 'Office deductible applicability or amount is unresolved for the selected CPTs'
}
