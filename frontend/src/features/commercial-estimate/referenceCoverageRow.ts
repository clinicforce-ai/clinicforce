import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { PrevisitBenefits } from '../../services/api/commercial-benefits'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import { visitDate } from './format'
import { aetnaAssumedArrivalAmount } from './aetnaAssumedArrivalAmount'
import { stediOfficeAdvance } from './arrivalEvidence'
import { commercialVisitReason } from './commercialCptRows'
import { suggestedDiagnosisRows } from './suggestedDiagnosisRows'

export function visitContextRows(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
  benefits: PrevisitBenefits,
  dsnpOffice: boolean,
  cardRows: CostBreakdownRow[],
): CostBreakdownRow[] {
  const order = payerOrderRow(result, benefits)
  const member = memberGroupRow(result)
  return [
    referenceCoverageRow(result, model, benefits),
    ...(order ? [order] : []),
    ...(member ? [member] : []),
    ...cardRows,
    networkRow(model, dsnpOffice, result),
    {
      label: result.reason ? 'Reason for visit' : 'Planned service',
      value: commercialVisitReason(result, model.anticipatedService || ''),
    },
    ...suggestedDiagnosisRows(result.reason),
  ]
}

export function referenceCoverageRow(
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
  benefits: PrevisitBenefits,
): CostBreakdownRow {
  const subscriber = result.reference_subscriber
  const requestedDate = result.service_date ? visitDate(result.service_date) : 'date unavailable'
  const emptyCash =
    result.payment_mode === 'cash' &&
    !result.payer &&
    !result.insurance_hints?.length &&
    result.insurance_diagnosis?.reasonCodes.includes('ECW_UPSTREAM_NO_COVERAGE')
  const payerValue = subscriber?.first_name
    ? [
        result.payer || 'Payer not recorded',
        `Stedi subscriber ${subscriber.first_name} ${subscriber.last_name || ''}`.trim(),
        subscriber.member_id ? `member ID ending ${subscriber.member_id.slice(-4)}` : '',
      ]
        .filter(Boolean)
        .join(' · ')
    : [result.payer || 'Payer not recorded', model.planName].filter(Boolean).join(' · ')
  const value = emptyCash ? 'Self Pay · no eCW insurance on file' : payerValue
  const detail = result.reference_benefits
    ? `Stedi subscriber and benefit values used for this reference; eCW identity differs · Stedi requested ${requestedDate}; payer returned service date ${benefits?.returned_service_dates?.start ? visitDate(benefits.returned_service_dates.start) : 'unavailable'}`
    : aetnaAssumedArrivalAmount(result) != null
      ? `Aetna coverage active for check-in under the clinic rule · Visit ${requestedDate}; payer response ${benefits?.returned_service_dates?.start ? visitDate(benefits.returned_service_dates.start) : 'date unavailable'} · final responsibility follows the claim`
      : result.collection_guidance?.collection_rule?.mode === 'aetna_office_individual_oop_deferral'
        ? `Aetna office benefits used for the $0 check-in calculation · Visit ${requestedDate}; payer response ${benefits?.returned_service_dates?.start ? visitDate(benefits.returned_service_dates.start) : 'date unavailable'} · final responsibility follows the claim`
        : benefits?.service_date_matches === false
          ? `${model.policyStatus} · Visit ${requestedDate}; payer response ${benefits.returned_service_dates?.start ? visitDate(benefits.returned_service_dates.start) : 'date differs'} · ${stediOfficeAdvance(result) && model.supportedAmount ? 'confirm coverage on the visit date' : 'reference estimate only'}`
          : result.service_date
            ? `${model.policyStatus} · Visit ${requestedDate}`
            : model.policyStatus
  const order = benefits?.primary_secondary_order
  const bluecardHome =
    result.network_evidence?.product_network_source === 'signed_bluecard_agreement'
      ? result.plan_details?.stedi?.verification_payer?.name || result.network_evidence.home_plan
      : null
  const coverageDetail = bluecardHome
    ? `${detail} · ${bluecardHome} is the BlueCard home plan; BCBS Texas is the local route`
    : detail
  return {
    label: 'Coverage',
    value,
    detail:
      order?.status === 'verified'
        ? `${coverageDetail} · ${result.payer || 'Selected plan'} primary · ${order.secondary_payer} secondary`
        : benefits?.medicare_part_b_secondary?.status === 'reported'
          ? `${coverageDetail} · Payer reports Original Medicare Part B as secondary; claim order not independently verified`
          : coverageDetail,
  }
}

export function memberGroupRow(result: PrevisitEstimate): CostBreakdownRow | null {
  if (result.reference_benefits) return null
  const member = result.insurance_details?.member_id
  const group = result.insurance_details?.group_number || result.plan_details?.stedi?.group_number
  if (!member && !group) return null
  return {
    label: 'Member and group',
    value: [member && `Member ${member}`, group && `Group ${group}`].filter(Boolean).join(' · '),
  }
}

export function isOriginalMedicareRecord(result: PrevisitEstimate | null): boolean {
  return (
    !!result &&
    result.plan === 'MB' &&
    ['CMS', 'JDNSN', 'TPTWE'].includes(result.stedi_payer?.id || '') &&
    /^Medicare(?: of)? (?:Texas|TX)(?: Part B)?$/i.test(result.payer || '')
  )
}

export function networkRow(
  model: CommercialEstimateModel,
  dsnpOffice: boolean,
  result: PrevisitEstimate,
): CostBreakdownRow {
  const recordedMedicare = isOriginalMedicareRecord(result)
  const originalMedicare =
    result.benefits?.original_medicare === true ||
    ['CMS', 'JDNSN', 'TPTWE'].includes(result.stedi_payer?.id || '')
  if (
    originalMedicare &&
    (result.benefits?.active === true || (recordedMedicare && result.benefits?.active == null))
  ) {
    return {
      label: 'Provider billing status',
      value:
        result.benefits?.active === true
          ? 'Original Medicare · no plan network tier'
          : 'Original Medicare record · no plan network tier',
      detail:
        result.benefits?.active !== true
          ? 'eCW lists Original Medicare Part B, but Stedi has not verified coverage or provider assignment for this visit.'
          : result.price_range?.lines?.length &&
              result.price_range.lines.every(
                (line) =>
                  line.allowed_basis === 'medicare_fee_schedule' && line.allowed_cents != null,
              )
            ? 'Original Medicare has no plan network tier. The clinic Medicare fee supports this estimate; eligibility does not establish claim assignment.'
            : 'Original Medicare has no plan network tier. Eligibility does not establish claim assignment or an allowed fee for every selected CPT.',
    }
  }
  const texasEpo =
    /(?:blue cross.*blue shield.*(?:tx|texas)|bcbs\s*(?:tx|texas))/i.test(result.payer || '') &&
    result.plan_details?.stedi?.names?.some((name) => /\bEPO\b/i.test(name))
  return {
    label: 'Network',
    value:
      aetnaAssumedArrivalAmount(result) != null
        ? 'In network · clinic assumption for check-in'
        : dsnpOffice && model.networkLabel === 'Provider network tier missing'
          ? 'Office benefit in/out of network · provider participation unknown'
          : model.networkLabel,
    detail:
      result.collection_guidance?.basis === 'healthselect_ma_zero_televisit' &&
      result.benefits?.network_source === 'clinic_library_contract'
        ? 'Network participation is based on the clinic’s UnitedHealthcare contract.'
        : aetnaAssumedArrivalAmount(result) != null
          ? 'The clinic treats this Aetna visit as in network for the advance; the payer did not return a provider tier.'
          : texasEpo &&
              result.network_evidence?.product_network_source === 'signed_bluecard_agreement' &&
              model.networkLabel.startsWith('In network')
            ? 'Signed Texas BlueCard agreement and the scoped clinic provider record support this in-network EPO visit.'
            : texasEpo && model.networkLabel === 'Patient plan not matched'
              ? 'BCBSTX EPO uses the Blue Choice PPO network. Reconcile the subscriber identity, then confirm the clinic agreement and this provider’s participation for the member plan and visit.'
              : undefined,
  }
}

export function payerOrderRow(
  result: PrevisitEstimate,
  benefits: PrevisitBenefits,
): CostBreakdownRow | null {
  const verified = benefits?.primary_secondary_order
  if (verified?.status === 'verified')
    return {
      label: 'Payer order',
      value: `${result.payer || 'Selected payer'} primary · ${verified.secondary_payer} secondary`,
      detail:
        'eCW policy sequence and the primary payer response agree; secondary payment remains unknown.',
    }
  const reported = benefits?.reported_secondary_payer
  if (reported?.status === 'reported')
    return {
      label: 'Payer order',
      value: `${result.payer || 'Selected payer'} 271 lists ${reported.payer} as secondary`,
      detail: 'Secondary entitlement and claim order have not been independently verified.',
    }
  const cob = result.coordination
  if (cob?.status === 'primacy_reported' && cob.payer_roles?.length)
    return {
      label: 'Payer order',
      value: `Stedi COB: ${cob.payer_roles
        .map((row) => `${row.payer_name} ${row.role.replace(' Payer', '').toLowerCase()}`)
        .join(' · ')}`,
      detail:
        'Match the payer-reported roles to this patient and the other active policies before collection.',
    }
  const ordered = (result.coverage_records || [])
    .filter((row) => row.status === 'active' && (row.order === 1 || row.order === 2))
    .sort((a, b) => (a.order || 0) - (b.order || 0))
  if (
    result.collection_guidance?.basis === 'medicare_primary_coinsurance_advance' &&
    ordered.length === 2 &&
    ordered[0].order === 1 &&
    ordered[1].order === 2
  )
    return {
      label: 'Payer order',
      value: `Original Medicare first · ${ordered[1].payer?.join(' / ') || 'second policy'} second (eCW order)`,
      detail:
        'The Part B coinsurance is a provisional advance before secondary payment; final claim order and balance follow the remittances.',
    }
  if (
    result.collection_guidance?.basis === 'healthselect_ma_zero_office_biopsy' &&
    ordered.length === 2 &&
    ordered[0].order === 1 &&
    ordered[1].order === 2 &&
    /united\s*health/i.test(ordered[0].payer?.join(' ') || '') &&
    /tricare\s+for\s+life/i.test(ordered[1].payer?.join(' ') || '')
  )
    return {
      label: 'Payer order',
      value: 'UHC first · TRICARE For Life second (eCW order; payer COB not verified)',
      detail:
        'The eCW policy sequence and general TRICARE coordination rule agree; confirm this member’s claim order before billing. The $0 check-in decision is separate from final liability.',
    }
  if (
    result.plan === 'MB' &&
    ['CMS', 'JDNSN', 'TPTWE'].includes(result.stedi_payer?.id || '') &&
    ordered.length === 2 &&
    ordered[0].order === 1 &&
    ordered[1].order === 2 &&
    /^Medicare(?: of)? (?:Texas|TX)(?: Part B)?$/i.test(result.payer || '') &&
    ordered[0].payer?.some((name) => /^Medicare(?: of)? (?:Texas|TX)/i.test(name))
  )
    return {
      label: 'Payer order',
      value: `eCW order: Medicare first · ${ordered[1].payer?.join(' / ') || 'second policy'} second · payer order unverified`,
      detail:
        'eCW records policy priority; the card date does not establish which payer must pay first. Verify coordination before claim billing.',
    }
  if (
    benefits?.has_secondary &&
    result.recovery?.reason_code !== 'multiple_active_policies' &&
    result.coverage_records?.filter((row) => row.status === 'active').length === 1
  )
    return {
      label: 'Payer order',
      value: 'Other coverage reported · claim order not verified',
      detail:
        'eCW lists one active policy; the payer reports other coverage. Reconcile the additional policy for claim billing.',
    }
  if (
    benefits?.has_secondary &&
    result.recovery?.reason_code !== 'multiple_active_policies' &&
    ordered.length === 2 &&
    ordered[0].order === 1 &&
    ordered[1].order === 2 &&
    ordered.every((row) => row.payer?.length)
  )
    return {
      label: 'Payer order',
      value: `eCW lists ${ordered[0].payer?.join(' / ')} first · ${ordered[1].payer?.join(' / ')} second`,
      detail:
        'The chart lists two policies. Confirm secondary coverage and claim order with the payers.',
    }
  return benefits?.has_secondary || result.recovery?.reason_code === 'multiple_active_policies'
    ? { label: 'Payer order', value: 'Multiple active policies · order not verified' }
    : null
}
