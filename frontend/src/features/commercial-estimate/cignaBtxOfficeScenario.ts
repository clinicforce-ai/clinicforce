import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import { money } from './format'
import { patientBenefitsBound } from './identityBinding'
import { specialistOfficeCopay, specialistOfficeCoinsurance } from './payerReportedPartialCopay'

export function cignaBtxOfficeScenario(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
): (CostBreakdownRow & { modeledAmountCents: number }) | null {
  const benefits = result.benefits
  const cignaBtx =
    /\bcigna\b/i.test(result.payer || '') &&
    (result.service_plan?.kind === 'botox' || /\b(?:BTX|Botox)\b/i.test(result.reason || ''))
  const officeCopay = cignaBtx ? specialistOfficeCopay(result) : null
  const officeCoinsurance = cignaBtx ? specialistOfficeCoinsurance(result) : null
  if (
    model.cash ||
    model.calculating ||
    model.previousEstimate ||
    result.reference_benefits ||
    result.collection_guidance?.amount_cents != null ||
    benefits?.active !== true ||
    benefits.service_date_matches === false ||
    benefits.network_status === 'out_of_network' ||
    benefits.network_conflict ||
    benefits.coverage_status_conflict ||
    benefits.coverage_dates_invalid ||
    benefits.source_errors?.length ||
    !patientBenefitsBound(result.identity) ||
    result.billing_protection?.status === 'qmb' ||
    result.codes?.length ||
    result.price_range?.lines?.length ||
    officeCopay == null ||
    officeCopay <= 0 ||
    officeCoinsurance == null ||
    Number(officeCoinsurance) !== 0 ||
    benefits.deductible_remaining_cents !== 0 ||
    benefits.oop_remaining_cents == null ||
    benefits.oop_remaining_cents <= 0
  )
    return null
  return {
    modeledAmountCents: officeCopay,
    label: 'Amount to collect at visit · refundable office advance',
    value: money(officeCopay),
    detail: `The payer reports ${money(benefits.oop_remaining_cents)} remaining out of pocket. Collect the full ${money(officeCopay)} specialist office copay. The office benefit has 0% coinsurance. This office-only advance excludes BTX injection, drug charges and separately performed E/M work. Check payer order, apply the advance to the processed claim and refund any excess.`,
    emphasis: true,
  }
}
