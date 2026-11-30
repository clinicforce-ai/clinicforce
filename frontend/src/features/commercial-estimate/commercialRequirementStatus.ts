import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import { requirementForLine } from './requirementForLine'
import { aetnaReferenceRequirement } from './aetnaReferenceRequirements'
import { patientBenefitsBound } from './identityBinding'
import { dbsCodingIssue, validVisitLines } from './dbsCodingDisplay'

const missingRule = (kind: 'referral' | 'authorization') =>
  kind === 'referral' ? 'ask payer about referral' : 'ask payer about prior authorization'

export function requirementStatus(result: PrevisitEstimate, kind: 'referral' | 'authorization') {
  const lines = validVisitLines(
    result,
    result.price_range?.mode === 'services' ? result.price_range.lines || [] : [],
  )
  if (!lines.length) {
    if (dbsCodingIssue(result)) return 'Confirm planned procedure code before checking'
    const code = result.botox_preview?.code
    const candidate = result.candidate_requirements?.find((row) => row.code === code)
    const status = candidate?.[kind]?.status
    return candidate && code
      ? `CPT ${code} candidate: ${status === 'Required' ? 'required' : status === 'Not required' ? 'not required' : missingRule(kind)}`
      : 'Select planned CPTs to check'
  }
  return lines
    .map((line) => {
      const evidence = requirementForLine(
        result.requirement_evidence?.procedures,
        line.id,
        line.code,
      )?.[kind]
      const lineRule = line.benefits?.requirements?.[kind]
      const conflict =
        (evidence?.status === 'Required' && lineRule?.required === 'not_required') ||
        (evidence?.status === 'Not required' && lineRule?.required === 'required')
      const clearanceOnFile =
        lineRule?.status === 'valid' &&
        lineRule.cleared &&
        lineRule.reference &&
        lineRule.verified_at
      const clinicAssumed =
        result.collection_guidance?.basis === 'aetna_clinic_assumed_televisit' &&
        evidence?.status !== 'Required' &&
        lineRule?.required !== 'required'
      const status =
        (clinicAssumed ? 'assumed cleared for check-in under clinic rule' : null) ??
        aetnaReferenceRequirement(result, kind, line.code) ??
        (conflict
          ? 'conflicting rules'
          : evidence?.status === 'Not required' || lineRule?.required === 'not_required'
            ? 'not required'
            : evidence?.status === 'Required' || lineRule?.required === 'required'
              ? kind === 'authorization'
                ? clearanceOnFile && evidence?.approval_status === 'Verified'
                  ? 'approval verified'
                  : 'required; approval status unresolved'
                : clearanceOnFile
                  ? 'referral on file'
                  : 'required; referral status unresolved'
              : missingRule(kind))
      return `CPT ${line.code}: ${status}`
    })
    .join('; ')
}

export function commercialRequirementRows(
  result: PrevisitEstimate,
  aetnaRateReference: boolean,
  cignaCardReferral: boolean,
): CostBreakdownRow[] {
  const lines = validVisitLines(
    result,
    result.price_range?.mode === 'services' ? result.price_range.lines || [] : [],
  )
  const aetnaOfficeResearch =
    aetnaRateReference &&
    result.service_date >= '2026-11-01' &&
    result.service_date <= '2026-12-31' &&
    lines.length === 1 &&
    lines[0].code === '99203'
  const aetnaChoiceOffice =
    /^aetna$/i.test(result.payer || '') &&
    result.plan_details?.stedi?.names?.length === 1 &&
    /^aetna choice pos ii$/i.test(result.plan_details.stedi.names[0].trim()) &&
    (result.benefits?.active === true || result.reference_benefits?.active === true) &&
    !(result.reference_benefits ?? result.benefits)?.coverage_dates_invalid &&
    (result.benefits?.network_status === 'in_network' || !!result.aetna_office_planning) &&
    patientBenefitsBound(result.identity) &&
    result.service_date >= '2026-11-01' &&
    result.service_date <= '2026-12-31' &&
    lines.length === 1 &&
    lines[0].code === '99203'
  const aetnaChoiceEmg =
    /^aetna$/i.test(result.payer || '') &&
    result.plan_details?.stedi?.names?.length === 1 &&
    /^aetna choice pos ii$/i.test(result.plan_details.stedi.names[0].trim()) &&
    result.benefits?.active === true &&
    patientBenefitsBound(result.identity) &&
    result.service_date >= '2026-11-01' &&
    result.service_date <= '2026-12-31' &&
    lines.length === 2 &&
    lines.every((line) => line.units === 1) &&
    new Set(lines.map((line) => line.code)).size === 2 &&
    lines.every((line) => ['95908', '95886'].includes(line.code))
  const referral = requirementStatus(result, 'referral')
  const authorization = requirementStatus(result, 'authorization')
  const reason = (kind: 'referral' | 'authorization') =>
    [
      ...new Set(
        lines
          .map(
            (line) =>
              requirementForLine(result.requirement_evidence?.procedures, line.id, line.code)?.[
                kind
              ]?.reason,
          )
          .filter(Boolean),
      ),
    ].join(' ') || undefined
  const referralResearch =
    (aetnaOfficeResearch || aetnaChoiceOffice) &&
    referral === `CPT 99203: ${missingRule('referral')}`
  const authorizationResearch =
    (aetnaOfficeResearch || aetnaChoiceOffice) &&
    authorization === `CPT 99203: ${missingRule('authorization')}`
  const emgReferralResearch =
    aetnaChoiceEmg &&
    lines.every((line) => referral.includes(`CPT ${line.code}: ${missingRule('referral')}`))
  const emgAuthorizationResearch =
    aetnaChoiceEmg &&
    lines.every((line) =>
      authorization.includes(`CPT ${line.code}: ${missingRule('authorization')}`),
    )
  const clinicAssumed = result.collection_guidance?.basis === 'aetna_clinic_assumed_televisit'
  return [
    {
      label: 'Referral',
      value: clinicAssumed
        ? 'CPT 99213: no referral hold · clinic assumption'
        : emgReferralResearch
          ? 'CPT 95908: No; CPT 95886: No'
          : referralResearch
            ? aetnaChoiceOffice
              ? 'CPT 99203: Aetna Choice POS II generally needs no referral; verify member terms'
              : 'CPT 99203: published PPO says no PCP referral; verify member plan'
            : referral,
      detail: clinicAssumed
        ? 'Clinic collection assumption for this planned video visit; the payer has not confirmed this member’s referral rule.'
        : cignaCardReferral
          ? 'The card says no specialist referral is required; confirm any separate selected-CPT requirement.'
          : emgReferralResearch
            ? 'NMCT payer plan matrix places Choice POS II in the no-referral Aetna group; Aetna Choice POS II permits direct specialist access.'
            : referralResearch
              ? aetnaChoiceOffice
                ? 'Aetna Choice POS II published specialist-access guidance; self-funded member terms may differ.'
                : 'Aetna Medicare Signature (PPO) H2293-016 2026 Summary of Benefits; the member’s exact plan ID has not been confirmed.'
              : reason('referral'),
    },
    {
      label: 'Prior authorization',
      value: clinicAssumed
        ? 'CPT 99213: no authorization hold · clinic assumption'
        : emgAuthorizationResearch
          ? 'CPT 95908: No; CPT 95886: No'
          : authorizationResearch
            ? 'CPT 99203: absent from Aetna precert list; verify member terms'
            : authorization,
      detail: clinicAssumed
        ? 'Clinic collection assumption for this planned video visit; the payer has not confirmed this member’s authorization rule.'
        : emgAuthorizationResearch
          ? 'Neither CPT appears on Aetna’s participating-provider precertification list updated 1 Nov 2026. Standard office-based service; final coverage follows the member plan.'
          : authorizationResearch
            ? 'Aetna participating-provider precertification list updated 1 Nov 2026; this research is not member-specific approval.'
            : reason('authorization'),
    },
  ]
}
