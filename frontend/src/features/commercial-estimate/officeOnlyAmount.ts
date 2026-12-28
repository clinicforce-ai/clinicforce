import { stediOfficeAdvance } from './arrivalEvidence'
import { visitCopayRow } from './visitCopayRows'
import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import { money } from './format'

export function officeOnlyAmount(
  result: PrevisitEstimate | null | undefined,
  coverageIssue: string | null,
  memberAndTierConfirmed: boolean,
) {
  const guidance = result?.collection_guidance
  const benefits = result?.benefits
  const office = result?.price_range?.lines?.find(
    (line) => line.id === guidance?.office_only_line_id && /^992(?:0[2-5]|1[2-5])$/.test(line.code),
  )
  return (
    guidance?.scope === 'office_only' &&
    guidance.basis === 'office_copay' &&
    !!office &&
    guidance.office_visit_copay_advance?.amount_cents === guidance.amount_cents &&
    result?.encounter_summary?.collect_today_cents === guidance.amount_cents &&
    !result?.encounter_summary?.integrity_error &&
    memberAndTierConfirmed &&
    benefits?.active === true &&
    benefits.service_date_matches !== false &&
    !benefits.has_secondary &&
    result?.recovery?.reason_code !== 'multiple_active_policies' &&
    !coverageIssue &&
    !benefits?.historical_only &&
    !benefits?.source_errors?.length &&
    !benefits?.network_conflict &&
    !office.benefits.source_errors?.length &&
    !['conflict', 'mismatch'].includes(result?.card_check?.status || '') &&
    result?.card_check?.independent_ecw_check !== true &&
    result?.billing_protection?.status !== 'qmb'
  )
}

export function officeOnlyCollectionRow(
  result: PrevisitEstimate,
  supported: boolean,
): CostBreakdownRow | null {
  if (supported && stediOfficeAdvance(result) && result.collection_guidance?.amount_cents != null) {
    return {
      label: 'Amount to collect at visit',
      value: money(result.collection_guidance.amount_cents),
      detail: result.collection_guidance.reason,
      emphasis: true,
    }
  }
  const visit = visitCopayRow(result, supported)
  if (visit) return visit
  const guidance = result.collection_guidance
  if (
    guidance?.collection_rule?.reference === 'NMCT booked visit claim-first default' &&
    guidance.amount_cents === 0
  )
    return {
      label: 'Amount to collect at visit',
      value: money(0),
      detail: guidance.reason,
      emphasis: true,
    }
  if (supported && guidance?.basis === 'aetna_hsa_office_advance' && guidance.amount_cents != null)
    return {
      label: 'Amount to collect at visit',
      value: money(guidance.amount_cents),
      detail: guidance.reason,
      emphasis: true,
    }
  if (
    supported &&
    guidance?.amount_cents === 0 &&
    guidance.collection_rule?.mode === 'uhc_choice_plus_unassigned_oop_deferral'
  )
    return {
      label: 'Amount to collect at visit',
      value: money(0),
      detail: guidance.reason,
      emphasis: true,
    }
  if (!supported || guidance?.scope !== 'office_only' || guidance.amount_cents == null) return null
  return {
    label: 'Amount to collect at visit · office only',
    value: money(guidance.amount_cents),
    detail: [guidance.reason, ...(guidance.unresolved_service_issues || [])].join(' '),
    emphasis: true,
  }
}
