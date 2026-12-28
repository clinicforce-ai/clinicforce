import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { VisitPricedLine } from '../../services/api/commercial-visit-types'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import { patientBenefitsBound } from './identityBinding'
import { firstSelectedCptIssue } from './selectedCptIssue'
import { networkEvidenceStatus } from './networkEvidenceStatus'
import { money } from './format'
import { dbsCodingIssue } from './dbsCodingDisplay'
export { aetnaPriorDateReferenceCopay } from './aetnaPriorDateReferenceCopay'

export function singleOfficeCopayLine(lines: VisitPricedLine[]): VisitPricedLine | null {
  const line = lines.length === 1 ? lines[0] : null
  return line &&
    /^992(?:0[2-5]|1[2-5])$/.test(line.code) &&
    line.units === 1 &&
    line.benefits?.copay_cents != null
    ? line
    : null
}

export function aetnaCommonOfficeCopay(result: PrevisitEstimate): number | null {
  return result.collection_guidance?.collection_rule?.mode === 'aetna_common_office_copay_advance'
    ? (result.collection_guidance.payer_reported_office_copay_cents ?? null)
    : null
}

export function cignaTelevisitCopay(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
  lines: VisitPricedLine[],
) {
  const copay =
    model.supportedAmount &&
    result.collection_guidance?.collection_rule?.mode === 'cigna_oap_televisit_office_copay'
      ? result.collection_guidance.payer_reported_office_copay_cents
      : null
  return copay == null
    ? null
    : {
        copay,
        share: Math.min(
          copay,
          result.benefits?.oop_remaining_cents ?? copay,
          lines[0]?.allowed_cents ?? copay,
        ),
      }
}

export function aetnaNoOfficeDeductible(result: PrevisitEstimate, line: VisitPricedLine | null) {
  const benefits = result.reference_benefits ?? result.benefits
  return (
    benefits?.active === true &&
    benefits.service_date_matches === true &&
    benefits.network_status === 'in_network' &&
    aetnaSignatureOfficeNoDeductible(result, line)
  )
}

export function visibleCardOfficePlanningCopay(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
  references: Array<number | null>,
) {
  return references.some((value) => value != null) ? null : cardOfficePlanningCopay(result, model)
}

export function visibleAetnaDiagnosticPlanning(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
) {
  return !model.cash &&
    !model.previousEstimate &&
    result.collection_guidance?.amount_cents == null &&
    result.aetna_diagnostic_reference?.copay_application === 'visit'
    ? result.aetna_diagnostic_reference
    : null
}

export function formatCopayLine(line: VisitPricedLine): string {
  return `CPT ${line.code}: ${line.benefits?.copay_cents != null ? money(line.benefits.copay_cents) : 'not returned'}`
}

export function reportedCoinsurance(
  result: PrevisitEstimate,
  lines: VisitPricedLine[],
): string | number | null | undefined {
  if (dbsCodingIssue(result)) return null
  if (result.reference_benefits) {
    return specialistOfficeCoinsurance({ ...result, benefits: result.reference_benefits })
  }
  if (!lines.length) return result.benefits?.coinsurance_percent
  const values = [...new Set(lines.map((line) => line.benefits?.coinsurance_percent))]
  return values.length === 1 ? values[0] : null
}

export function diagnosticCopay(result: PrevisitEstimate, lines: VisitPricedLine[]) {
  return (result.collection_guidance?.basis === 'diagnostic_day_copay' ||
    result.collection_guidance?.diagnostic_copay_reference_cents != null) &&
    lines.length > 0 &&
    lines.every((line) => line.benefits?.copay_cents === lines[0].benefits?.copay_cents)
    ? lines[0].benefits?.copay_cents
    : null
}

export function cardOfficePlanningCopay(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
): number | null {
  const copay = result.card_check?.office_copay_cents
  const officeLines =
    result.price_range?.mode === 'services'
      ? result.price_range.lines?.filter(
          (line) => /^9921[2-5]$/.test(line.code) && line.units === 1,
        ) || []
      : []
  return (!model.cash || !!result.cash_fallback) &&
    !model.calculating &&
    !model.previousEstimate &&
    !model.supportedAmount &&
    result.card_check?.status !== 'conflict' &&
    result.collection_guidance?.amount_cents == null &&
    result.collection_guidance?.basis !== 'qmb_protection' &&
    result.billing_protection?.status !== 'qmb' &&
    !result.benefits?.has_secondary &&
    !result.encounter_summary?.payments_verified_cents &&
    officeLines.length === 1 &&
    Number.isInteger(copay) &&
    copay! >= 0
    ? copay!
    : null
}

export function specialistOfficeCopay(
  result: PrevisitEstimate,
  networks = ['IN_NETWORK', 'IN_AND_OUT_OF_NETWORK'],
): number | null {
  const officeRequest =
    !result.telehealth &&
    (result.network_evidence?.place_of_service === '11' ||
      (!result.network_evidence?.place_of_service &&
        result.requested_service_types?.includes('98')))
  const amounts = new Set(
    (result.benefits?.active === true ? result.benefits.reported_options || [] : [])
      .filter(
        (row) =>
          row.kind === 'copay' &&
          row.service_type_code
            .split(',')
            .map((code) => code.trim())
            .includes('98') &&
          row.coverage_level === 'INDIVIDUAL' &&
          networks.includes(row.network) &&
          (row.places_of_service?.includes('11') ||
            (officeRequest && !row.places_of_service?.length)) &&
          /^Specialist(?: Visit or Evaluation| Benefit does apply to member.s out-of-pocket maximum)?$/i.test(
            row.payer_note || '',
          ) &&
          !/telemedicine|teladoc|virtual/i.test(row.payer_note || '') &&
          row.plan_association !== 'supplementary' &&
          Number.isInteger(row.amount_cents) &&
          row.amount_cents! >= 0,
      )
      .map((row) => row.amount_cents!),
  )
  return amounts.size === 1 ? [...amounts][0] : null
}

export function specialistOfficeCoinsurance(
  result: PrevisitEstimate,
  networks = ['IN_NETWORK', 'IN_AND_OUT_OF_NETWORK'],
): string | null {
  const officeRequest =
    !result.telehealth &&
    (result.network_evidence?.place_of_service === '11' ||
      (!result.network_evidence?.place_of_service &&
        result.requested_service_types?.includes('98')))
  const percents = new Set(
    (result.benefits?.active === true ? result.benefits.reported_options || [] : [])
      .filter(
        (row) =>
          row.kind === 'coinsurance' &&
          row.service_type_code
            .split(',')
            .map((code) => code.trim())
            .includes('98') &&
          row.coverage_level === 'INDIVIDUAL' &&
          networks.includes(row.network) &&
          (row.places_of_service?.includes('11') ||
            (officeRequest && !row.places_of_service?.length)) &&
          row.plan_association !== 'supplementary' &&
          row.percent != null,
      )
      .map((row) => row.percent!),
  )
  return percents.size === 1 ? [...percents][0] : null
}

export function aetnaOfficeReferenceCopay(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
): number | null {
  const benefits = result.reference_benefits ?? result.benefits
  const copay = specialistOfficeCopay(
    { ...result, benefits },
    benefits?.network_status === 'in_network' ? undefined : ['IN_AND_OUT_OF_NETWORK'],
  )
  const coinsurance = specialistOfficeCoinsurance(
    { ...result, benefits },
    benefits?.network_status === 'in_network' ? undefined : ['IN_AND_OUT_OF_NETWORK'],
  )
  if (
    !model.cash ||
    model.previousEstimate ||
    !result.cash_fallback ||
    !/\baetna\b/i.test([result.stedi_payer?.name, result.payer].filter(Boolean).join(' ')) ||
    !result.service_date ||
    benefits?.active !== true ||
    benefits.network_status === 'out_of_network' ||
    benefits.network_conflict ||
    benefits.has_secondary ||
    benefits.source_errors?.length ||
    benefits.qmb_status === 'protected' ||
    result.billing_protection?.status === 'qmb' ||
    benefits.deductible_remaining_cents !== 0 ||
    !/^0(?:\.0+)?$/.test(coinsurance || '') ||
    !Number.isInteger(benefits.oop_remaining_cents) ||
    benefits.oop_remaining_cents! < 0 ||
    copay == null
  )
    return null
  return benefits.network_status === 'in_network' && benefits.oop_remaining_cents === 0 ? 0 : copay
}

export function publishedHumanaOfficeCopay(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
): number | null {
  const benefits = result.benefits
  const lines = result.price_range?.mode === 'services' ? result.price_range.lines || [] : []
  const cardPlanReference =
    ((result.card_check?.status === 'conflict' &&
      result.card_check.conflicts?.length === 1 &&
      result.card_check.conflicts[0] === 'member_id') ||
      (result.card_check?.status === 'unverified' &&
        result.card_check.reference_only === true &&
        (result.card_check.conflicts?.length === 0 ||
          (result.card_check.conflicts?.length === 1 &&
            result.card_check.conflicts[0] === 'member_id')))) &&
    result.card_check.cms_plan_id === 'H7617-057' &&
    result.card_check.plan_name === 'Humana Value Choice (PPO)' &&
    result.card_check.patient_name_matches === true &&
    result.plan_details?.stedi?.names?.length === 1 &&
    result.plan_details.stedi.names[0].toLowerCase() === 'humana value choice'
  const copay = cardPlanReference
    ? result.card_check?.published_office_copay_cents
    : benefits?.published_preferred_office_copay_cents
  return !model.previousEstimate &&
    !model.amount &&
    (!model.cash || !!result.cash_fallback) &&
    (result.plan_details?.stedi?.identified_product === 'Humana Value Choice PPO H7617-057' ||
      cardPlanReference) &&
    benefits?.active === true &&
    benefits.service_date_matches !== false &&
    !benefits.coverage_status_conflict &&
    !benefits.coverage_dates_invalid &&
    !benefits.network_conflict &&
    benefits.network_status !== 'out_of_network' &&
    !benefits.historical_only &&
    !benefits.source_errors?.length &&
    !benefits.has_secondary &&
    benefits.qmb_status !== 'protected' &&
    result.billing_protection?.status !== 'qmb' &&
    (benefits.copay_cents == null || benefits.copay_cents === copay) &&
    (specialistOfficeCopay(result) == null || specialistOfficeCopay(result) === copay) &&
    patientBenefitsBound(result.identity) &&
    lines.length === 1 &&
    /^992(?:0[2-5]|1[2-5])$/.test(lines[0].code) &&
    Number(lines[0].units) === 1 &&
    !lines[0].modifiers?.length &&
    !result.price_range?.service_issues?.length &&
    !firstSelectedCptIssue(result) &&
    Number.isInteger(copay) &&
    copay! >= 0
    ? copay!
    : null
}

export function aetnaSignatureOfficeNoDeductible(
  result: PrevisitEstimate,
  line: VisitPricedLine | null,
): boolean {
  const plan = result.plan_details?.stedi
  return (
    !!line &&
    /^992(?:0[2-5]|1[2-5])$/.test(line.code) &&
    result.service_date >= '2026-01-01' &&
    result.service_date <= '2026-12-31' &&
    plan?.names?.length === 1 &&
    plan.names[0] === 'Aetna Medicare Signature (PPO)' &&
    plan.group_number === '000003-TX' &&
    plan.plan_number === '000003-TX000047'
  )
}

export function aetnaOfficePlanningCopay(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
  lines: VisitPricedLine[],
): number | null {
  const benefits = result.reference_benefits ?? result.benefits
  const officeLine = lines.length === 1 ? lines[0] : null
  const terms = officeLine?.benefits
  const remaining = terms?.oop_remaining_cents ?? benefits?.oop_remaining_cents
  const separateLimit = terms?.separate_copay_limit && !(remaining != null && remaining > 0)
  const remainingCopayCap = separateLimit ? terms?.copay_remaining_cents : remaining
  const otherCoverage =
    benefits?.has_secondary || result.recovery?.reason_code === 'multiple_active_policies'
  return !model.cash &&
    !model.previousEstimate &&
    !(
      result.price_range?.complete === true &&
      !result.encounter_summary?.integrity_error &&
      (result.encounter_summary?.complete === true || model.supportedAmount === true)
    ) &&
    result.collection_guidance?.amount_cents == null &&
    /^aetna$/i.test(result.payer || '') &&
    officeLine?.units === 1 &&
    /^(9920[2-5]|9921[2-5])$/.test(officeLine.code) &&
    benefits?.active === true &&
    benefits.network_status === 'in_network' &&
    benefits.network_source === 'payer_participation_message' &&
    benefits.service_date_matches !== false &&
    (!otherCoverage ||
      (benefits.service_date_matches === true && patientBenefitsBound(result.identity))) &&
    result.recovery?.reason_code !== 'same_policy_evidence_conflict' &&
    !benefits.coverage_status_conflict &&
    !benefits.coverage_dates_invalid &&
    !benefits.source_errors?.length &&
    (!terms?.separate_copay_limit || patientBenefitsBound(result.identity)) &&
    benefits.qmb_status !== 'protected' &&
    result.benefits?.qmb_status !== 'protected' &&
    result.billing_protection?.status !== 'qmb' &&
    terms?.active === true &&
    terms.network_status === 'in_network' &&
    terms.service_date_matches !== false &&
    !terms.coverage_status_conflict &&
    !terms.coverage_dates_invalid &&
    !terms.source_errors?.length &&
    !!terms.selected_benefit_ids?.length &&
    terms.copay_cents != null &&
    terms.coinsurance_percent != null &&
    Number(terms.coinsurance_percent) === 0 &&
    (terms.deductible_applies === false ||
      terms.deductible_remaining_cents === 0 ||
      aetnaSignatureOfficeNoDeductible(result, officeLine)) &&
    remainingCopayCap != null &&
    Number.isInteger(remainingCopayCap) &&
    (separateLimit ? remainingCopayCap >= 0 : remainingCopayCap > 0)
    ? separateLimit
      ? Math.min(terms.copay_cents, remainingCopayCap)
      : terms.copay_cents
    : null
}

export function aetnaPendingOfficeCopay(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
): number | null {
  const benefits = result.benefits
  const lines = result.price_range?.mode === 'services' ? result.price_range.lines || [] : []
  const line = lines.length === 1 ? lines[0] : null
  const terms = line?.benefits
  const copay = terms?.copay_cents
  if (
    model.cash ||
    model.calculating ||
    model.previousEstimate ||
    model.amount ||
    model.requirementIssue ||
    model.estimatedShare ||
    model.provisionalAmount != null ||
    result.reference_only ||
    result.aetna_diagnostic_reference ||
    result.benefit_source !== 'Stedi' ||
    result.collection_guidance?.amount_cents != null ||
    result.collection_guidance?.basis !== 'missing_collection_inputs' ||
    !/^aetna$/i.test(result.payer?.trim() || '') ||
    result.plan_details?.stedi.names?.length !== 1 ||
    result.plan_details.stedi.names[0].trim().toLowerCase() !== 'oxy ppo with rx' ||
    benefits?.active !== true ||
    benefits.service_date_matches !== true ||
    !networkEvidenceStatus(result).networkConfirmed ||
    benefits.coverage_status_conflict ||
    benefits.coverage_dates_invalid ||
    benefits.historical_only ||
    benefits.source_errors?.length ||
    benefits.has_secondary ||
    result.recovery?.reason_code === 'multiple_active_policies' ||
    benefits.qmb_status === 'protected' ||
    result.billing_protection?.status === 'qmb' ||
    line?.code !== '99204' ||
    line.units !== 1 ||
    line.modifiers?.length ||
    !patientBenefitsBound(result.identity) ||
    firstSelectedCptIssue(result) ||
    result.encounter_summary?.integrity_error ||
    result.price_range?.service_issues?.length ||
    terms?.active !== true ||
    terms.service_date_matches !== true ||
    terms.network_status !== 'in_network' ||
    terms.source_errors?.length ||
    !terms.selected_benefit_ids?.length ||
    !Number.isInteger(copay) ||
    copay! <= 0 ||
    (benefits.copay_cents != null && benefits.copay_cents !== copay) ||
    (benefits.deductible_applies === true && benefits.deductible_remaining_cents !== 0) ||
    (benefits.oop_remaining_cents != null && benefits.oop_remaining_cents <= 0) ||
    specialistOfficeCopay({ ...result, benefits: terms }) !== copay ||
    Number(terms.coinsurance_percent) !== 0 ||
    (terms.deductible_applies === true && terms.deductible_remaining_cents !== 0) ||
    ((terms.deductible_applies === false || terms.deductible_remaining_cents === 0) &&
      terms.oop_remaining_cents != null) ||
    (terms.oop_remaining_cents != null && terms.oop_remaining_cents <= 0)
  )
    return null
  return copay!
}

export function payerReportedPartialCopay(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
) {
  const benefits = result.benefits
  const line = model.officeCopayLine
  const payer = [result.stedi_payer?.name, result.payer].filter(Boolean).join(' ')
  const plans = result.plan_details?.stedi.names || []
  const officeLines = result.price_range?.lines?.filter((item) =>
    /^992(?:0[2-5]|1[2-5])$/.test(item.code),
  )
  if (
    model.cash ||
    model.calculating ||
    model.previousEstimate ||
    model.amount ||
    model.estimatedShare ||
    model.provisionalAmount != null ||
    !/\b(?:uhc|united\s*health(?:care)?)\b/i.test(payer) ||
    plans.length !== 1 ||
    !(
      /(?:\bmedicare(?:\s+advantage)?\s+ppo\b|\b(?:rppo|lppo)\b)/i.test(plans[0]) ||
      (/\bhmopos\b/i.test(plans[0]) && /\bmedicare\s+advantage\b/i.test(plans[0]))
    ) ||
    result.price_range?.mode !== 'services' ||
    result.price_range.service_issues?.length ||
    officeLines?.length !== 1 ||
    benefits?.active !== true ||
    benefits.service_date_matches === false ||
    benefits.coverage_status_conflict ||
    benefits.coverage_dates_invalid ||
    benefits.network_conflict ||
    benefits.historical_only ||
    benefits.source_errors?.length ||
    benefits.has_secondary ||
    benefits.qmb_status === 'protected' ||
    result.billing_protection?.status === 'qmb' ||
    result.recovery?.reason_code === 'multiple_active_policies' ||
    !patientBenefitsBound(result.identity) ||
    firstSelectedCptIssue(result) ||
    line?.benefits.active !== true ||
    Number(line.units) !== 1 ||
    line.benefits.source_errors?.length ||
    !['', 'VISIT', '27', 'DAY', '7', 'SERVICE', 'PROCEDURE'].includes(
      line.benefits.copay_period || '',
    ) ||
    !(
      line.benefits.network_independent ||
      (networkEvidenceStatus(result).networkConfirmed &&
        line.benefits.network_status === 'in_network')
    )
  )
    return null
  const copay = line.benefits.copay_cents
  if (typeof copay !== 'number' || !Number.isInteger(copay) || copay <= 0) return null
  const remaining = line.benefits.oop_remaining_cents ?? benefits.oop_remaining_cents
  return remaining != null && remaining > 0
    ? copay
    : Math.max(0, copay - (result.encounter_summary?.payments_verified_cents || 0))
}
