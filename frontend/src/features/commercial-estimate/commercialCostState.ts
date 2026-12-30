import { applyVisitCopayRows } from './visitCopayRows'
import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import { cignaBtxOfficeScenario } from './cignaBtxOfficeScenario'
import { money } from './format'

export function showInsuranceCashOption(cash: boolean, result: PrevisitEstimate | null) {
  return cash && result?.cash_fallback != null && result.cash_fallback.kind !== 'expired_policy'
}

export function publishedGehaZero(result: PrevisitEstimate) {
  return (
    result.collection_guidance?.basis === 'published_geha_pshb_zero_office' &&
    result.collection_guidance.amount_cents === 0
  )
}

export function calculatedShare(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
  automaticCashFallback: boolean,
) {
  return (
    !automaticCashFallback &&
    !model.previousEstimate &&
    !result.encounter_summary?.integrity_error &&
    result.price_range?.complete === true &&
    (result.encounter_summary?.complete === true || model.supportedAmount === true)
  )
}

export function supportedOfficeCopayShare(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
) {
  const guidance = result.collection_guidance
  return model.supportedAmount &&
    guidance?.basis === 'office_copay' &&
    guidance.amount_cents != null
    ? `${money(guidance.amount_cents)} office copay advance; final share pending`
    : null
}

export function unresolvedShareDetail(result: PrevisitEstimate) {
  const commonCopay =
    result.collection_guidance?.collection_rule?.mode === 'aetna_common_office_copay_advance'
      ? result.collection_guidance.payer_reported_office_copay_cents
      : null
  if (commonCopay != null)
    return `One ${money(commonCopay)} specialist copay + ${money(0)} office deductible + 0% office coinsurance = ${money(commonCopay)} before verified payments. Every priced E/M alternative exceeds this copay; final allowance and liability follow the claim.`
  const lines = result.price_range?.mode === 'services' ? result.price_range.lines || [] : []
  if (result.benefits?.original_medicare && lines.some((line) => line.allowed_cents == null)) {
    return 'Full share awaits the Medicare fee for the selected service and confirmed visit setting'
  }
  return lines.length === 1 &&
    lines[0].benefits.oop_remaining_cents != null &&
    lines[0].benefits.deductible_remaining_cents == null
    ? 'Full share awaits the applicable office deductible balance or waiver'
    : 'Full share awaits applicable deductible and out-of-pocket terms'
}

export function supportedHumanaSpecialistAdvance(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
) {
  const guidance = result.collection_guidance
  return (
    !model.cash &&
    !model.previousEstimate &&
    model.supportedAmount &&
    guidance?.basis === 'humana_specialist_copay_advance' &&
    guidance.amount_cents != null &&
    result.billing_protection?.status !== 'qmb' &&
    result.benefits?.qmb_status !== 'protected'
  )
}

export function pendingHumanaSpecialistCopay(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
): number | null {
  const price = result.price_range
  const line = price?.mode === 'services' && price.lines?.length === 1 ? price.lines[0] : null
  const terms = line?.benefits
  const plan = result.plan_details?.stedi || result.benefits?.plan_details
  const identity = result.identity || result.benefits?.identity
  return !model.cash &&
    !model.previousEstimate &&
    result.collection_guidance?.amount_cents == null &&
    result.billing_protection?.status !== 'qmb' &&
    /\bhumana\b/i.test(result.payer || '') &&
    Boolean(plan?.medicare_ppo_evidence) &&
    ['matched', 'reconciled'].includes(identity?.status || '') &&
    result.benefits?.active === true &&
    !result.benefits.has_secondary &&
    !result.benefits.network_conflict &&
    !result.benefits.coverage_status_conflict &&
    !result.benefits.source_errors?.length &&
    result.benefits.service_date_matches !== false &&
    result.benefits.network_status === 'in_network' &&
    result.benefits.network_source === 'clinic_library_contract' &&
    !price?.service_issues?.length &&
    result.card_check?.status !== 'conflict' &&
    line != null &&
    /^992(?:0[2-5]|1[2-5])$/.test(line.code) &&
    line.units === 1 &&
    line.allowed_basis === 'payer_fee_schedule' &&
    line.rate_resolution?.status === 'RESOLVED' &&
    (line.allowed_cents || 0) > 0 &&
    terms?.active === true &&
    terms.copay_period === 'VISIT' &&
    terms.coinsurance_percent != null &&
    Number(terms.coinsurance_percent) === 0 &&
    !terms.source_errors?.length &&
    typeof terms.copay_cents === 'number' &&
    terms.copay_cents > 0
    ? Math.min(
        terms.copay_cents,
        line.allowed_cents!,
        terms.oop_remaining_cents ?? terms.copay_cents,
      )
    : null
}

export function pendingHumanaPatientShare(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
): string | null {
  const copay = pendingHumanaSpecialistCopay(result, model)
  const advanceCopay = supportedHumanaSpecialistAdvance(result, model)
    ? result.collection_guidance!.payer_reported_office_copay_cents
    : null
  return (
    model.estimatedShare ||
    (advanceCopay != null
      ? `${money(advanceCopay)} payer-reported specialist office copay; final share follows the claim`
      : copay == null
        ? null
        : `${money(copay)} payer-reported specialist office copay; full patient share unresolved`)
  )
}

export function calculatedCoinsurance(
  amountCents: number,
  percent: string | number | null | undefined,
) {
  return `${percent != null ? `${Number(percent).toLocaleString()}% · ` : ''}${money(amountCents)}`
}

export function visibleRateReference(result: PrevisitEstimate) {
  const temporaryRateReference =
    result.benefits?.original_medicare ||
    /medicare/i.test(result.payer || '') ||
    (/\bhumana\b/i.test(result.payer || '') &&
      /blue cross/i.test(result.temporary_rate_reference?.source || ''))
      ? null
      : result.temporary_rate_reference
  return {
    temporaryRateReference,
    aetnaRateReference: Boolean(
      (/\baetna\b/i.test(result.payer || '') &&
        /\baetna\b/i.test(temporaryRateReference?.source || '')) ||
      result.price_range?.lines?.some(
        (line) =>
          line.allowed_basis === 'aetna_fee_schedule' &&
          line.rate_resolution?.status === 'RESOLVED',
      ),
    ),
  }
}

export function verifiedPaymentRows(cents: number | null | undefined): CostBreakdownRow[] {
  return cents != null && cents > 0 ? [{ label: 'Already paid', value: `−${money(cents)}` }] : []
}

export function applyCostRowCopy(
  rows: CostBreakdownRow[],
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
) {
  const cignaBtxScenario = cignaBtxOfficeScenario(result, model)
  const share = cignaBtxScenario && rows.find((row) => row.label === 'Estimated patient share')
  if (share && cignaBtxScenario) {
    share.label = 'Conditional office-only share'
    share.value = `${money(cignaBtxScenario.modeledAmountCents)} specialist office scenario; full BTX share unknown`
    share.detail = cignaBtxScenario.detail
  }
  if (
    pendingHumanaSpecialistCopay(result, model) != null ||
    supportedHumanaSpecialistAdvance(result, model)
  ) {
    const copayRow = rows.find((row) => row.label === 'Copay')
    if (copayRow)
      copayRow.detail = 'Stedi reports this specialist office copay for the selected visit date.'
    const coinsuranceRow = rows.find((row) => row.label === 'Coinsurance')
    if (coinsuranceRow) coinsuranceRow.value = '0% specialist office coinsurance'
  }
  const officeLine = result.price_range?.lines?.[0]
  if (officeLine?.benefits?.deductible_default_source === 'bcbstx_heritage_family_deductible') {
    const individual = rows.find((row) => row.label === 'Individual deductible')
    if (individual) individual.detail = 'The payer returned a family deductible for this visit.'
    const family = rows.find((row) => row.label === 'Family deductible')
    if (family && officeLine.calculation?.deductible_cents != null) {
      family.detail = `${money(officeLine.calculation.deductible_cents)} applied before coinsurance under the payer’s family deductible rule.`
    }
  }
  applyBluePpoFamilyQuote(rows, result)
  applyVisitCopayRows(rows, result, model.supportedAmount)
}

export function applyBluePpoFamilyQuote(rows: CostBreakdownRow[], result: PrevisitEstimate) {
  const guidance = result.collection_guidance
  const mode = guidance?.collection_rule?.mode
  if (
    !guidance ||
    ![
      'blue_ppo_family_deductible_quote',
      'cigna_ppo_deductible_quote',
      'bluecard_individual_office_refundable_deposit',
    ].includes(mode || '')
  )
    return
  const share = rows.find((row) => row.label.endsWith('patient share'))
  if (!share) return
  share.value = `${money(guidance.reference_total_cents!)} provisional · ${mode === 'cigna_ppo_deductible_quote' ? 'office deductible assumed' : mode === 'bluecard_individual_office_refundable_deposit' ? 'individual deductible applies' : 'family deductible assumed'}`
  share.detail = guidance.reason
}
