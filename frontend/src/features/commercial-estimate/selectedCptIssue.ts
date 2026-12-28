import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import { patientBenefitsBound } from './identityBinding'
import { stediOfficeAdvance } from './arrivalEvidence'

export function firstSelectedCptIssue(result?: PrevisitEstimate | null): string | null {
  const network = result?.benefits?.network_status
  return (
    result?.price_range?.lines
      ?.map((line) => {
        const terms = line.benefits
        const lineIdentity = terms.identity
        const code = `CPT ${line.code}`
        if (terms.active === false)
          return `${code} is marked inactive or noncovered. Ask the payer whether it is covered on this visit date.`
        if (
          terms.service_date_matches === false &&
          !(
            result?.price_range?.lines?.length === 1 &&
            stediOfficeAdvance(result) &&
            result.collection_guidance?.payer_response_date ===
              result.benefits?.returned_service_dates?.start
          )
        )
          return `${code} benefits cover a different date. Recheck this CPT for the visit date.`
        if (terms.coverage_status_conflict === true)
          return `${code} has conflicting active and inactive coverage. Ask the payer which status applies.`
        if (terms.coverage_dates_invalid === true)
          return `${code} has an unreadable coverage date. Obtain the correct payer date for this visit.`
        if (terms.historical_only === true)
          return `${code} has historical-only payer evidence. Rerun the payer check before collecting.`
        if (
          terms.has_secondary === true &&
          !(
            result?.collection_guidance?.collection_rule?.mode === 'multiple_policy_payer_copay' ||
            result?.collection_guidance?.basis === 'medicare_primary_coinsurance_advance' ||
            result?.collection_guidance?.basis === 'medicare_dbs_refundable_advance' ||
            (result?.benefits?.original_medicare === true &&
              result.benefits.qmb_status === 'protected' &&
              result.collection_guidance?.basis === 'qmb_protection' &&
              result.collection_guidance.amount_cents === 0) ||
            (result?.benefits?.primary_secondary_order?.status === 'verified' &&
              /^992(?:0[2-5]|1[2-5])$/.test(line.code))
          )
        )
          return `${code} has other coverage. Establish payer order and secondary benefits before collecting.`
        if (
          (terms.active !== null || line.calculation != null) &&
          lineIdentity != null &&
          (!patientBenefitsBound(lineIdentity) ||
            lineIdentity.binding !== result?.identity?.binding)
        ) {
          return `${code} benefits do not match this patient. Reconcile patient and subscriber identity with the payer.`
        }
        if (
          terms.network_conflict === true ||
          (['in_network', 'out_of_network'].includes(network || '') &&
            ['in_network', 'out_of_network'].includes(terms.network_status || '') &&
            network !== terms.network_status)
        ) {
          return `${code} network tier conflicts with this provider's plan result. Ask the payer which tier applies.`
        }
        return null
      })
      .find((issue) => issue != null) || null
  )
}
