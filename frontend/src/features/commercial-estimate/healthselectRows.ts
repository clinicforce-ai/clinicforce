import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import { commercialRequirementRows } from './commercialRequirementStatus'
import { money } from './format'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'

export function healthselectOfficeBiopsy(result: PrevisitEstimate): boolean {
  return (
    result.collection_guidance?.basis === 'healthselect_ma_zero_office_biopsy' &&
    result.collection_guidance.amount_cents === 0
  )
}

export function healthselectZero(result: PrevisitEstimate): boolean {
  return (
    (result.collection_guidance?.basis === 'healthselect_ma_zero_televisit' ||
      healthselectOfficeBiopsy(result)) &&
    result.collection_guidance?.amount_cents === 0
  )
}

export function healthselectCopayDetail(result: PrevisitEstimate): string {
  if (healthselectOfficeBiopsy(result))
    return result.card_check?.independent_ecw_check
      ? 'UHC reports $0 office and surgical copays. The saved card differs from the selected eCW policy and was not used for this payer check.'
      : 'UHC reports $0 office and surgical copays for the proposed covered visit.'
  return result.card_check?.independent_ecw_check
    ? 'UHC returned a $0 specialist copay. The saved card differs from the selected eCW policy and was not used for this payer check.'
    : 'UHC returned a $0 specialist copay. Confirm that it applies to this provider’s telehealth visit.'
}

function healthselectVisitQuestion(result: PrevisitEstimate): CostBreakdownRow {
  const setting = result.telehealth
  const pos = setting?.place_of_service ?? result.appointment_context?.place_of_service
  const location = pos === '10' ? ' at home' : pos === '02' ? ' outside the home' : ''
  const service =
    setting?.modality === 'audio_video'
      ? 'live video follow-up'
      : setting?.modality === 'audio_only'
        ? 'audio-only follow-up'
        : 'telehealth follow-up'
  const possessive = result.patient_details?.gender?.toLowerCase() === 'female' ? 'her' : 'their'
  return {
    label: 'Ask UnitedHealthcare',
    value: `What does this member owe for one ${service}${location} with ${possessive} treating neurologist, billed under this provider’s NPI?`,
    detail:
      'Confirm the provider, visit setting and any additional services in eCW. In Availity Essentials, check specialist telehealth benefits for the visit date. If only office benefits appear, ask UHC for the copay, deductible and coinsurance and record the reference number.',
  }
}

export function healthselectShareDetail(
  result: PrevisitEstimate,
  clinicReference: number | null,
): string {
  return healthselectOfficeBiopsy(result)
    ? `$0.00 office copay + $0.00 surgical copay + $0.00 published deductible + 0% × ${clinicReference == null ? 'UHC allowance' : money(clinicReference) + ' clinic Medicare fee reference'} = $0.00 for the proposed covered office visit and biopsy. Biopsy authorization, payer order and final claim remain open.`
    : '$0.00 copay + $0.00 deductible + 0% × UHC allowed amount = $0.00 for one covered virtual E/M visit. Final code, payer order and claim are unresolved.'
}

export function healthselectAllowedRow(
  result: PrevisitEstimate,
  lineAllowedTotal: number | null,
): CostBreakdownRow {
  const price = result.price_range
  if (result.collection_guidance?.basis === 'healthselect_ma_zero_televisit')
    return {
      label: 'UHC allowed amount',
      value: 'Unconfirmed',
      detail:
        'The clinic Medicare fee is a reference for the provisional CPT. UHC determines the allowance when it processes the claim.',
    }
  return {
    label: 'Total payer allowed',
    value:
      lineAllowedTotal != null &&
      price?.lines?.every((line) => line.allowed_basis === 'medicare_fee_schedule')
        ? `Not confirmed by UHC · ${money(lineAllowedTotal)} clinic Medicare fee reference`
        : 'Not confirmed by UHC · clinic fee reference unavailable',
  }
}

export function healthselectEvidenceRows(result: PrevisitEstimate, model: CommercialEstimateModel) {
  const zero = healthselectZero(result)
  const biopsy = healthselectOfficeBiopsy(result)
  const televisit = zero && !biopsy && !model.previousEstimate && !model.calculating && !model.cash
  const visit: CostBreakdownRow[] = []
  const setting = result.telehealth
  const lines = result.price_range?.lines
  if (televisit && setting && lines?.length === 1) {
    const modality = setting.modality === 'audio_video' ? 'Video' : 'Audio-only'
    const location = setting.place_of_service === '10' ? 'at home' : 'outside the home'
    visit.push({
      label: 'Planned service',
      value: `${modality} visit ${location} · provisional CPT ${lines[0].code}`,
    })
  }
  if (televisit) visit.push(healthselectVisitQuestion(result))
  return {
    healthselectZero: zero,
    healthselectOfficeBiopsy: biopsy,
    copayLabel: televisit ? 'Specialist copay' : 'Copay',
    visit,
    balance: televisit
      ? [{ label: 'Final balance', value: 'Pending final coding and claim processing' }]
      : [],
    card:
      zero && result.card_check?.independent_ecw_check
        ? [
            {
              label: 'Insurance card',
              value: 'Saved card differs from the selected eCW policy',
              detail:
                'The payer check used the selected first eCW policy and its member ID. Review the card discrepancy; the $0 arrival amount comes from the matching payer response and published plan rule.',
            },
          ]
        : zero &&
            (result.card_check?.status === 'matched' ||
              (result.card_check?.status === 'filled_missing' &&
                result.card_check.payer_response_match))
          ? [
              {
                label: 'Insurance card',
                value: 'HealthSelect MA PPO · H2001-817 · $0 specialist copay',
                detail:
                  'Patient-bound card matched the member and group; the payer response supplies visit-date benefits.',
              },
            ]
          : [],
    coding:
      zero && result.price_range?.lines?.[0]?.code === '98006'
        ? [
            {
              label: 'Medicare billing code',
              value: 'CPT 98006 needs coding review',
              detail:
                'CMS assigns 98006 status I for Medicare payment. The documented service, modality, MDM or time must support the billed E/M code; prior visits do not set today’s level.',
            },
          ]
        : [],
  }
}

export function healthselectRequirementRows(
  result: PrevisitEstimate,
  aetnaRateReference: boolean,
  cignaCardReferral: boolean,
  healthselectZero: boolean,
): CostBreakdownRow[] {
  return commercialRequirementRows(result, aetnaRateReference, cignaCardReferral).map((row) =>
    !healthselectZero
      ? row
      : row.label === 'Referral'
        ? {
            ...row,
            value: 'Not required for this Group Medicare Advantage PPO',
            detail:
              'UnitedHealthcare’s 2026 provider guide says Group Medicare Advantage PPO specialist referrals are not needed.',
          }
        : row.label === 'Prior authorization'
          ? {
              ...row,
              value: 'No routine E/M authorization listed · coding review pending',
              detail:
                'The October 2026 UHC MA prior-authorization list omits 98006 and 99214; the actual billable code still depends on the documented service.',
            }
          : row,
  )
}
