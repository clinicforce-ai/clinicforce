import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import {
  pendingHumanaSpecialistCopay,
  supportedHumanaSpecialistAdvance,
} from './commercialCostState'
import { money } from './format'

export function applyVisitCopayRow(
  row: { label: string; value: string; detail?: string },
  result: PrevisitEstimate,
  model: CommercialEstimateModel,
) {
  const pendingHumanaCopay = pendingHumanaSpecialistCopay(result, model)
  if (pendingHumanaCopay != null) {
    row.label = 'Amount approved to collect at visit'
    row.value = money(0)
    row.detail = `Stedi reports a ${money(pendingHumanaCopay)} specialist office copay and the clinic has a current CPT fee. No positive advance is approved from this record. Medicare billing protection and the full patient share remain unresolved; final responsibility follows the processed claim.`
  }
  if (supportedHumanaSpecialistAdvance(result, model)) {
    row.label = 'Amount approved to collect at visit'
    row.value = money(result.collection_guidance!.amount_cents!)
    row.detail =
      'Refundable advance from the matched Humana specialist office copay, less recorded payments. Final liability follows the processed claim and member billing protections.'
  }
  if (result.collection_guidance?.basis === 'cigna_refundable_office_copay') {
    row.label = 'Refundable Cigna copay advance at visit'
    row.detail = result.collection_guidance.reason
  }
  if (
    !model.cash &&
    !model.previousEstimate &&
    !model.calculating &&
    [
      'cms_msp_part_b_deferral',
      'aetna_choice_family_oop_deferral',
      'aetna_office_individual_oop_deferral',
    ].includes(result.collection_guidance?.collection_rule?.mode || '')
  ) {
    row.label = 'Amount to collect at visit'
    row.value = money(0)
    row.detail = result.collection_guidance?.reason
  }
  const guidance = result.collection_guidance
  if (
    guidance?.copay_type &&
    guidance.amount_cents != null &&
    !model.previousEstimate &&
    !model.calculating
  ) {
    row.label = `Amount to collect at visit · ${guidance.copay_type} copay`
    row.value = money(guidance.amount_cents)
    row.detail = guidance.reason
  }
}
