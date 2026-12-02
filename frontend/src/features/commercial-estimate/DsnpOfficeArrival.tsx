import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import { money } from './format'

export default function DsnpOfficeArrival({
  scenario,
}: {
  scenario: NonNullable<PrevisitEstimate['fee_proxy_estimate']>
}) {
  return (
    <>
      <span>Amount to collect at visit · dual status unresolved</span>
      <strong role="status">{money(0)} at check-in</strong>
      <p>
        {money(scenario.patient_share_cents)} provisional pre-Medicaid share for CPT{' '}
        {scenario.scenario_cpt}. BCBS Texas fee reference × Stedi office coinsurance; the UHC
        allowance and this member’s dual cost-sharing protection are unresolved. Do not collect this
        share at check-in.
      </p>
    </>
  )
}
