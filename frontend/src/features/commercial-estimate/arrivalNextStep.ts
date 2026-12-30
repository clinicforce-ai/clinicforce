import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import { patientBenefitsBound } from './identityBinding'
import { money } from './format'

export function nextStep(model: CommercialEstimateModel, result: PrevisitEstimate) {
  const lines = result.price_range?.mode === 'services' ? result.price_range.lines || [] : []
  const guidance = result.collection_guidance
  if (
    model.supportedAmount &&
    guidance?.basis === 'visit_copay_advance' &&
    guidance.amount_cents != null
  )
    return { title: `Collect ${money(guidance.amount_cents)} at check-in`, hint: guidance.reason }
  if (
    result.cash_fallback?.kind === 'expired_policy' &&
    model.supportedAmount &&
    guidance?.amount_cents != null &&
    result.encounter_summary?.collect_today_cents === guidance.amount_cents
  )
    return { title: `Self-pay · ${money(guidance.amount_cents)}`, hint: guidance.reason }
  if (
    (guidance?.collection_rule?.reference === 'NMCT booked visit claim-first default' ||
      guidance?.collection_rule?.mode === 'individual_oop_zero_deferral') &&
    guidance.amount_cents === 0
  )
    return { title: 'Collect $0 at check-in', hint: guidance.reason }
  if (
    guidance?.collection_rule?.mode === 'aetna_common_office_copay_advance' &&
    model.supportedAmount &&
    result.encounter_summary?.collect_today_cents === guidance.amount_cents
  )
    return {
      title:
        guidance.amount_cents === 0
          ? 'Collect $0 at check-in'
          : `Collect ${money(guidance.amount_cents!)} office copay`,
      hint: guidance.reason,
    }
  if (
    [
      'bluecard_individual_office_refundable_deposit',
      'bluecard_family_office_refundable_deposit',
    ].includes(guidance?.collection_rule?.mode || '') &&
    guidance &&
    guidance.amount_cents != null &&
    result.encounter_summary?.collect_today_cents === guidance.amount_cents
  )
    return {
      title: `Collect ${money(guidance.amount_cents)} refundable deposit`,
      hint: guidance.reason,
    }
  if (
    guidance &&
    [
      'original_medicare_assumed_office_advance',
      'original_medicare_verified_office_advance',
    ].includes(guidance.collection_rule?.mode || '') &&
    guidance.amount_cents != null &&
    result.encounter_summary?.collect_today_cents === guidance.amount_cents
  )
    return {
      title: `Collect ${money(guidance.amount_cents)} refundable advance`,
      hint: guidance.reason,
    }
  if (
    result.eligibility_failure?.kind === 'cms_us_ip_restriction' &&
    result.benefits?.active !== true
  )
    return {
      title: 'Resolve Medicare eligibility access',
      hint: result.eligibility_failure.action,
    }
  if (result.payment_mode === 'cash' && result.cash_fallback?.kind === 'phcs_routing_unresolved')
    return {
      title: 'Collect clinic Cash price',
      hint: `${model.cashPrice || 'The clinic Cash price'} is the amount for the planned office visit. Coverage remains unverified; confirm other coverage and the performed CPT before charging.`,
    }
  if (
    result.collection_guidance?.check_in_decision === 'inactive_policy_self_pay_recommended' &&
    result.collection_guidance.self_pay_recommendation
  )
    return {
      title: 'Use Cash if no new coverage',
      hint: result.collection_guidance.reason,
    }
  if (result.collection_guidance?.check_in_decision === 'inactive_policy_hold')
    return {
      title: 'Coverage inactive for visit',
      hint: result.collection_guidance.reason,
    }
  if (
    result.benefits?.active !== true &&
    result.eligibility_failure?.codes?.length === 1 &&
    result.eligibility_failure.codes[0] === '62'
  )
    return {
      title: 'Recheck when payer date window opens',
      hint: result.collection_guidance?.reason || result.eligibility_failure.action,
    }
  if (result.benefits?.active !== true && result.eligibility_failure?.codes?.includes('71'))
    return {
      title: 'Verify subscriber birth date',
      hint: result.collection_guidance?.reason || result.eligibility_failure.action,
    }
  if (result.benefits?.active !== true && result.eligibility_failure?.codes?.includes('72'))
    return {
      title: 'Verify member ID',
      hint: result.eligibility_failure.action,
    }
  if (result.benefits?.active !== true && result.card_check?.office_visit_copay_pair)
    return {
      title: `Card office visit ${result.card_check.office_visit_copay_pair}`,
      hint: 'The card shows an office-visit pair, but the payer has not confirmed active coverage or this visit’s copay. Recheck eligibility before collecting.',
    }
  if (result.benefits?.active === false && result.checked_at)
    return {
      title: 'Coverage inactive for visit',
      hint: 'The payer returned inactive medical coverage for this date. Resolve the plan before collecting an insured copay.',
    }
  if (
    result.collection_guidance?.collection_rule?.mode === 'clinic_zero_arrival_default' &&
    result.collection_guidance.amount_cents === 0
  )
    return { title: 'Collect $0 at check-in', hint: result.collection_guidance.reason }
  if (
    result.eligibility_failure?.kind === 'payer_routing_unresolved' &&
    /^(?:phcs|multiplan)(?:\s|$)/i.test(result.payer || '') &&
    result.recovery?.state === 'complete' &&
    result.recovery.active_policy_count === 0 &&
    !result.benefits?.has_secondary &&
    (result.coverage_records?.filter((row) => row.status === 'active').length || 0) <= 1 &&
    model.cashPrice
  )
    return {
      title: 'Identify plan administrator',
      hint: `PHCS identifies the network, not the benefit payer. Obtain the insurance card and check the plan administrator. The clinic cash option is ${model.cashPrice} for the planned care; select Cash after confirming no other active coverage.`,
    }
  if (result.benefits?.active !== true)
    return {
      title: 'Check coverage',
      hint: 'Run eligibility for this visit before setting a collection amount.',
    }
  if (
    guidance &&
    ['multiple_policy_payer_copay', 'multiple_policy_no_copay'].includes(
      guidance.collection_rule?.mode || '',
    ) &&
    model.supportedAmount &&
    result.encounter_summary?.collect_today_cents === guidance.amount_cents
  )
    return {
      title: `Collect ${money(guidance.amount_cents!)} at check-in`,
      hint: guidance.reason,
    }
  if (
    guidance?.collection_rule?.mode === 'original_medicare_uncoded_emg_deferral' &&
    guidance.amount_cents === 0 &&
    result.encounter_summary?.collect_today_cents === 0
  )
    return { title: 'Collect $0 at check-in', hint: guidance.reason }
  if (
    guidance &&
    [
      'bcbstx_specialist_tier_floor',
      'bcbstx_office_alternative_advance',
      'aetna_hsa_office_advance',
    ].includes(guidance.collection_rule?.mode || '') &&
    model.supportedAmount &&
    guidance.amount_cents != null &&
    result.encounter_summary?.collect_today_cents === guidance.amount_cents
  )
    return {
      title: `Collect ${money(guidance.amount_cents)} refundable office advance`,
      hint: guidance.reason,
    }
  if (
    model.supportedAmount &&
    guidance &&
    ['patient_obligations', 'anticipated_services'].includes(guidance.basis) &&
    guidance.amount_cents != null &&
    result.encounter_summary?.collect_today_cents === guidance.amount_cents
  )
    return { title: `Collect ${money(guidance.amount_cents)} at check-in`, hint: guidance.reason }
  if (!lines.length && result.service_plan?.method === 'unavailable')
    return {
      title: 'CPT suggestion unavailable',
      hint: 'Retry the coding suggestion for this visit.',
    }
  if (!lines.length && !result.selected_ids?.length)
    return {
      title: 'Visit amount pending',
      hint:
        result.service_plan?.kind === 'botox'
          ? 'The booking does not identify the injection procedure; confirm the clinical plan before billing.'
          : 'The visit record does not identify one planned service; confirm the clinical plan before billing.',
    }
  if (result.benefits.source_errors?.length)
    return {
      title: 'Check payer response',
      hint: 'Review the incomplete benefit check for this visit.',
    }
  if (result.identity && !patientBenefitsBound(result.identity))
    return {
      title: 'Check payer response',
      hint: 'The payer response lacks enough patient or member details to set a collection amount. Recheck eligibility with the payer.',
    }
  if (
    result.collection_guidance?.basis === 'aetna_clinic_assumed_televisit' &&
    model.supportedAmount
  )
    return {
      title: 'Collect clinic-assumed advance',
      hint:
        result.collection_guidance.reason ||
        'Apply the advance to the Aetna claim and refund any excess.',
    }
  const dbsCodeIssue = result.price_range?.service_issues?.find((issue) =>
    issue.includes('CPT 95971 is for simple spinal cord'),
  )
  if (dbsCodeIssue)
    return {
      title: 'Confirm programming details',
      hint: 'Confirm the performed procedure code and programming time before billing. The payer did not return a procedure-specific amount.',
    }
  if (
    result.benefits.service_date_matches === false &&
    result.collection_guidance?.collection_rule?.mode !== 'nmct_stedi_provisional_office_copay'
  )
    return {
      title: 'Recheck on the visit date',
      hint: 'The payer returned an earlier-date benefit reference. Run a visit-date check when available and confirm the planned service terms before collecting.',
    }
  const cignaTerms = [result.benefits, ...lines.map((line) => line.benefits)]
  if (
    /^Cigna$/i.test(result.payer || '') &&
    result.collection_guidance?.amount_cents == null &&
    cignaTerms.every(
      (term) =>
        term?.copay_cents == null &&
        term?.deductible_annual_cents == null &&
        term?.deductible_remaining_cents == null &&
        term?.coinsurance_percent == null &&
        term?.oop_remaining_cents == null,
    )
  )
    return {
      title: 'Check Cigna plan benefits',
      hint:
        result.appointment_context?.place_of_service === '11'
          ? 'Request visit-date office cost sharing and provider participation from the plan administrator.'
          : 'Request visit-date cost sharing and provider participation from the plan administrator.',
    }
  if (
    result.benefits?.original_medicare !== true &&
    !/^in network|^out of network/i.test(model.networkLabel || '')
  )
    return { title: 'Verify network', hint: 'Confirm this plan and provider’s network tier.' }
  if (model.requirementIssue)
    return {
      title: 'Review requirements',
      hint: 'Check referral and authorization for the selected CPTs.',
    }
  if (
    result.collection_guidance?.positive_advance_policy_missing ||
    result.collection_guidance?.published_copay_policy_missing
  )
    return {
      title: 'Approve collection policy',
      hint: 'The clinic must approve this payer route’s advance rule.',
    }
  if (
    result.benefit_source?.includes('plan administrator') &&
    lines.length === 1 &&
    /^992(?:0[2-5]|1[2-5])$/.test(lines[0].code) &&
    lines[0].benefits?.copay_cents == null
  )
    return {
      title: 'Review office copay',
      hint: 'Confirm the diagnosis and applicable specialist copay.',
    }
  if (result.fee_proxy_estimate?.basis === 'bcbstx_bluecard_mri_proxy')
    return {
      title:
        result.collection_guidance?.collection_rule?.mode === 'bluecard_mri_refundable_deposit'
          ? 'Collect refundable deposit'
          : 'Conditional planning share',
      hint:
        result.collection_guidance?.collection_rule?.mode === 'bluecard_mri_refundable_deposit'
          ? result.collection_guidance.reason
          : result.fee_proxy_estimate.message,
    }
  return {
    title: 'Review estimate',
    hint: result.collection_guidance?.reason || 'See the missing item in the table below.',
  }
}
