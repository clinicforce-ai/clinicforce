import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import { aetnaAssumedArrivalAmount } from './aetnaAssumedArrivalAmount'

export function tierLabel(result: PrevisitEstimate | null, label: string) {
  if (!result?.benefits?.active && result?.eligibility_failure?.codes?.join() === '62')
    return 'Network not checked'
  if (
    result?.collection_guidance?.collection_rule?.reference === 'NMCT Aetna EMG no-advance rule' &&
    label === 'Provider network tier missing'
  )
    return 'NMCT participates with Aetna · member tier unconfirmed'
  return label
}

export function networkEvidenceStatus(result: PrevisitEstimate | null) {
  const benefits = result?.benefits
  const price = result?.price_range
  const participationConflict =
    benefits?.network_conflict === true ||
    benefits?.review_reasons?.some((reason) =>
      reason.toLowerCase().includes('provider-network evidence reports nonparticipation'),
    ) === true
  const networkConfirmed =
    benefits?.network_status === 'in_network' &&
    !participationConflict &&
    [
      'clinic_library_contract',
      'clinic_group_agreement',
      'payer_participation_message',
      'clinic_attested_phcs_roster',
      'clinic_attested_cigna_tpa',
      'clinic_attested_cigna_ppo',
      'clinic_attested_aetna_office',
      'clinic_product_roster',
      'clinic_nmct_insurer_policy',
    ].includes(benefits.network_source || '')
  const outOfNetworkConfirmed =
    benefits?.network_status === 'out_of_network' &&
    [
      'payer_participation_message',
      'clinic_nonparticipation_rule',
      'clinic_contract_inventory',
      'clinic_no_insurer_contract',
    ].includes(benefits.network_source || '') &&
    !participationConflict
  const outOfNetworkAllowance =
    outOfNetworkConfirmed &&
    price?.mode === 'services' &&
    price.complete === true &&
    !!price.lines?.length &&
    price.lines.every(
      (line) =>
        ['payer_out_of_network', 'medicare_fee_schedule'].includes(line.allowed_basis || '') &&
        Number.isInteger(line.allowed_cents) &&
        line.allowed_cents! >= 0 &&
        line.rate_resolution?.status === 'RESOLVED' &&
        !!line.calculation,
    )
  return { participationConflict, networkConfirmed, outOfNetworkConfirmed, outOfNetworkAllowance }
}

export function networkDisplayTone({
  result,
  tooEarly,
  patientBenefitsBound,
  networkConfirmed,
  outOfNetworkConfirmed,
  networkLabel,
  referenceActive,
}: {
  result: PrevisitEstimate | null
  tooEarly: boolean
  patientBenefitsBound: boolean
  networkConfirmed: boolean
  outOfNetworkConfirmed: boolean
  networkLabel: string
  referenceActive: boolean
}) {
  if (referenceActive && networkLabel === 'Provider network tier missing') return 'is-unknown'
  if (!result || tooEarly || result.recovery?.state === 'pending') return ''
  if (aetnaAssumedArrivalAmount(result) != null) return 'is-reported'
  const benefits = result.benefits
  if (benefits?.original_medicare === true && benefits.active === true && patientBenefitsBound)
    return 'is-reported'
  if (benefits?.active === true && !patientBenefitsBound) return 'is-review'
  if (benefits?.network_status === 'in_network')
    return networkConfirmed ? 'is-confirmed' : 'is-review'
  if (benefits?.network_status === 'out_of_network')
    return outOfNetworkConfirmed && benefits.network_source !== 'clinic_contract_inventory'
      ? 'is-missing'
      : 'is-review'
  return 'is-review'
}
