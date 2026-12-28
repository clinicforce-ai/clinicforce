import type { PrevisitEstimate } from '../../services/api/commercial-previsit'
import CostBreakdownTable, { type CostBreakdownRow } from '../insurance-estimate/CostBreakdownTable'
import { feeProxyFormula } from './coinsuranceFormula'
import { money } from './format'
import { bluecardFamilyDepositRow } from './bluecardFamilyDepositRows'
import { uhcLppoOfficeScenario } from './uhcLppoOfficeScenario'
import { uhcNmOfficeReference } from './uhcNmOfficeReference'
import type { CommercialEstimateModel } from './useCommercialEstimateModel'
import { uhcQmbOfficeRows } from './uhcQmbOfficeTable'
import { potentialOfficeFormula, potentialOfficeIssue } from './potentialOfficeAmount'

export default function CommercialCostTables({
  result,
  model,
  rows,
}: {
  result: PrevisitEstimate
  model: CommercialEstimateModel
  rows: CostBreakdownRow[]
}) {
  const cash = model.cash
  const lppo =
    !cash && !model.previousEstimate && !model.calculating ? uhcLppoOfficeScenario(result) : null
  const nmOffice = uhcNmOfficeReference(result, model)
  const proxy = result.fee_proxy_estimate
  const aetnaFamilyZero =
    result.collection_guidance?.amount_cents === 0 &&
    result.collection_guidance.collection_rule?.mode === 'aetna_choice_family_oop_deferral'
  const reported = result.benefits?.reported_options || []
  const diagnosticCopays = [
    ...new Set(
      reported
        .filter(
          (row) =>
            row.kind === 'copay' &&
            row.network === 'IN_NETWORK' &&
            row.service_type_code === '73' &&
            Number.isInteger(row.amount_cents),
        )
        .map((row) => row.amount_cents!),
    ),
  ].sort((a, b) => a - b)
  const diagnosticCoinsurance = reported.filter(
    (row) =>
      row.kind === 'coinsurance' && row.network === 'IN_NETWORK' && row.service_type_code === '73',
  )
  const displayedRows = aetnaFamilyZero
    ? rows.map((row) =>
        row.label === 'Estimated patient share'
          ? {
              ...row,
              label: 'Conditional patient share',
              value: '$0.00 if covered in-network',
              detail: result.collection_guidance?.reason,
            }
          : row.label === 'Copay' && diagnosticCopays.length
            ? {
                ...row,
                value: `${diagnosticCopays.map(money).join(' / ')} returned by diagnostic category`,
                detail:
                  'No CPT-specific EMG copay was identified; the covered in-network share is capped by the reported family out-of-pocket balance.',
              }
            : row.label === 'Coinsurance' &&
                diagnosticCoinsurance.length &&
                diagnosticCoinsurance.every((entry) => Number(entry.percent) === 0)
              ? { ...row, value: '0% across returned in-network diagnostic categories' }
              : row,
      )
    : rows
  const planning = result.aetna_office_planning
  const telemedicineReference = planning?.coinsurance_scope === 'telemedicine_reference'
  const cappedOffice =
    result.collection_guidance?.collection_rule?.mode === 'aetna_office_individual_oop_deferral' &&
    !!planning
  const visibleRows = displayedRows
    .filter((row) => cash || row.label !== 'Cash alternative')
    .map((row) => {
      const depositRow = bluecardFamilyDepositRow(result, model, row)
      if (depositRow) return depositRow
      const guidance = result.collection_guidance
      const hsaOffice =
        !model.previousEstimate &&
        guidance?.office_alternative_coinsurance_percent != null &&
        guidance.range_min_cents != null &&
        guidance.range_max_cents != null &&
        (guidance.basis === 'aetna_hsa_office_advance' ||
          guidance.collection_rule?.reference ===
            'Aetna HSA earlier-date office coinsurance deferral')
      if (hsaOffice) {
        const range = `${money(guidance.range_min_cents!)} – ${money(guidance.range_max_cents!)}`
        if (row.label === 'Copay')
          return {
            ...row,
            value: money(0),
            detail: 'Payer-reported in-network family specialist office benefit.',
          }
        if (row.label === 'Coinsurance')
          return {
            ...row,
            value: `${guidance.office_alternative_coinsurance_percent}% · ${range}`,
            detail:
              'Applied to each proposed clinic E/M fee after the met family deductible, capped by the family out-of-pocket remainder.',
          }
        if (row.label === 'Estimated patient share' || row.label === 'Conditional patient share')
          return {
            ...row,
            label: 'Estimated patient share across proposed CPTs',
            value: range,
            detail:
              'The final billed CPT and claim determine the balance. The lowest proposed share is the refundable advance after visit-date eligibility.',
          }
        if (row.label === 'Individual out-of-pocket maximum')
          return {
            ...row,
            value: 'Family-tier balance applies',
            detail:
              'Payer reported zero annual and remaining individual placeholders; the positive family medical limit determines the estimate.',
          }
        if (row.label === 'Office visit options · choose one')
          return {
            ...row,
            label: 'Proposed office E/M alternatives',
            detail:
              'One office visit is estimated. The final billed level follows the service performed.',
          }
      }
      const assumed =
        result.collection_guidance?.basis === 'aetna_clinic_assumed_televisit'
          ? result.collection_guidance
          : null
      if (assumed && row.label === 'Copay')
        return {
          ...row,
          value: '$0.00 · POS 02 telemedicine reference',
          detail:
            'The clinic assumes this returned telemedicine copay applies to the planned POS 10 video visit.',
        }
      if (assumed && row.label === 'Coinsurance')
        return {
          ...row,
          value: `${assumed.assumed_coinsurance_percent}% × clinic fee = ${money(assumed.assumed_gross_coinsurance_cents!)}`,
          detail:
            'The clinic assumes the returned POS 02 specialist telemedicine term applies to this POS 10 visit.',
        }
      if (assumed && row.label === 'Estimated patient share')
        return {
          ...row,
          label: 'Clinic-assumed patient share',
          value: money(assumed.reference_total_cents!),
          detail:
            'Coinsurance capped at the returned medical out-of-pocket remainder; before recorded payments.',
        }
      if (assumed && row.label === 'Total payer allowed')
        return {
          ...row,
          label: 'Clinic Aetna fee reference',
          value: money(result.price_range?.lines?.[0]?.allowed_cents || 0),
          detail:
            'Clinic fee used for the arrival advance; final Aetna allowance follows the claim.',
        }
      if (!planning || (model.supportedAmount && !cappedOffice)) return row
      if (row.label === 'Total payer allowed')
        return {
          ...row,
          label: 'Clinic Aetna fee reference',
          value: money(planning.allowed_cents),
          detail:
            'Approved clinic schedule for the proposed office CPT; final payer allowance follows the claim.',
        }
      if (row.label === 'Copay' && cappedOffice && telemedicineReference)
        return {
          ...row,
          detail:
            'The $0 specialist copay row is marked telemedicine. The in-person office copay was not returned; the medical out-of-pocket cap drives the $0 check-in decision.',
        }
      if (row.label === 'Coinsurance')
        return {
          ...row,
          value: telemedicineReference
            ? `${planning.coinsurance_percent}% telemedicine reference; in-person rate not returned`
            : planning.coinsurance_percent == null
              ? 'Not returned for the in-person specialist visit'
              : `${planning.coinsurance_percent}% in-network specialist office visit`,
          detail: telemedicineReference
            ? 'Aetna marked this specialist percentage as telemedicine. It illustrates the fee calculation but does not establish the in-person office rate.'
            : planning.copay_cents != null
              ? planning.coinsurance_percent == null
                ? 'The payer returned a telemedicine coinsurance row, which does not establish an in-person office rate. The displayed split assumes the fixed copay is the only cost share.'
                : 'The reported specialist office copay sets the conditional patient share; zero coinsurance adds nothing.'
              : 'The payer also returned a separate telemedicine rate; the planned visit is in person.',
        }
      if (
        row.label === 'Calculated Aetna share for this office visit' ||
        row.label === 'Estimated patient share'
      )
        return {
          ...row,
          label: 'Conditional patient share',
          value: cappedOffice
            ? money(0)
            : planning.copay_cents != null
              ? money(planning.copay_cents)
              : `${money(planning.deductible_applies_cents)} if deductible applies; ${money(planning.deductible_waived_cents)} if waived`,
          detail: cappedOffice
            ? telemedicineReference
              ? `The telemedicine reference gives ${planning.coinsurance_percent}% × ${money(planning.allowed_cents)} = ${money(planning.gross_coinsurance_cents || 0)} illustratively. The individual in-network medical maximum has ${money(0)} remaining, so covered office cost-sharing is capped at ${money(0)} regardless of the in-person rate.`
              : `${planning.coinsurance_percent}% × ${money(planning.allowed_cents)} = ${money(planning.gross_coinsurance_cents || 0)} before the out-of-pocket cap; min(${money(planning.gross_coinsurance_cents || 0)}, ${money(0)} individual in-network remaining) = ${money(0)} for covered care.`
            : planning.copay_cents != null
              ? `${money(planning.copay_cents)} reported copay + $0.00 remaining deductible${planning.coinsurance_percent == null ? '; in-person coinsurance was not returned. Copay-only scenario.' : ' + 0% office coinsurance.'} Prior-date planning only.`
              : 'The office-visit row does not establish whether the plan-wide deductible applies to this CPT.',
        }
      return row
    })
  if (cappedOffice) {
    const gross = planning!.gross_coinsurance_cents || 0
    const insertAt = visibleRows.findIndex((row) => row.label === 'Amount to collect at visit')
    visibleRows.splice(
      insertAt < 0 ? visibleRows.length : insertAt,
      0,
      {
        label: telemedicineReference
          ? 'Illustrative coinsurance before cap'
          : 'Gross coinsurance before cap',
        value: money(gross),
        detail: `${planning!.coinsurance_percent}% × ${money(planning!.allowed_cents)} clinic fee reference${telemedicineReference ? '; the source row is telemedicine and does not establish the in-person rate' : ''}.`,
      },
      {
        label: telemedicineReference
          ? 'Illustrative out-of-pocket adjustment'
          : 'Out-of-pocket adjustment',
        value: `−${money(gross)}`,
        detail: 'The individual in-network medical out-of-pocket remainder is $0 for covered care.',
      },
      {
        label: 'Estimated Aetna share',
        value: money(planning!.allowed_cents),
        detail:
          'Modeled plan share if the proposed CPT is covered in-network and the clinic fee reference equals the payer allowance; the processed claim sets the final amount.',
      },
    )
  } else if (planning?.plan_share_cents != null && !model.supportedAmount)
    visibleRows.push({
      label: 'Estimated Aetna share',
      value: money(planning.plan_share_cents),
      detail: `${money(planning.allowed_cents)} clinic Aetna fee reference less ${money(planning.copay_cents!)} patient copay, if covered in-network${planning.coinsurance_percent == null ? ' and the fixed copay is the only office cost share' : ''}. This is paid by Aetna after an eligible claim, not collected from the patient.`,
    })
  const finalRows = nmOffice
    ? visibleRows.map((row) => {
        if (row.label === 'Coverage')
          return {
            ...row,
            value: 'Card identifies UHC Medicare Advantage PPO · eligibility unverified',
            detail:
              'The electronic search did not establish inactive coverage. The payer-specific check needs provider enrollment review.',
          }
        if (row.label === 'Payer order')
          return {
            ...row,
            value: 'One card plan referenced · eCW entries need reconciliation',
            detail:
              'Optum Care and UnitedHealthcare may describe one administered plan. Establish each plan’s payment responsibility before billing.',
          }
        if (row.label === 'Copay')
          return {
            ...row,
            value: `${money(nmOffice.inNetworkCopay)} in-network / ${money(nmOffice.outOfNetworkCopay)} out-of-network · published specialist copays`,
            detail:
              'UnitedHealthcare 2026 plan summary; Optum Care administers this plan. Member coverage and provider tier were not verified.',
          }
        if (row.label === 'Estimated patient share')
          return {
            ...row,
            value: 'Provider tier needed for patient share',
            detail:
              'The applicable copay depends on the verified provider network tier and covered service. Final responsibility follows the claim.',
          }
        if (row.label.startsWith('Amount to collect at visit'))
          return {
            ...row,
            label: 'Amount to collect at visit',
            value: 'Check provider network before collecting',
            detail:
              'Confirm active coverage, provider network, QMB protection, other coverage and prior payments before charging. The $150 cash price is separate.',
          }
        return row
      })
    : lppo
      ? visibleRows.map((row) => {
          if (row.label === 'Total payer allowed')
            return {
              ...row,
              value: `Not confirmed by UHC · ${money(lppo.fee)} clinic Medicare fee reference`,
              detail:
                'The clinic Medicare schedule is a planning reference, not a UnitedHealthcare allowance.',
            }
          if (row.label === 'Coinsurance')
            return {
              ...row,
              value: `${lppo.percent}% reported · ${money(lppo.share)} provisional`,
              detail: `${lppo.percent}% × ${money(lppo.fee)} clinic Medicare fee reference.`,
            }
          if (row.label === 'Estimated patient share')
            return {
              ...row,
              value: `${money(lppo.share)} provisional`,
              detail:
                'The reported deductible has $0 remaining; the payer allowance and final claim share are unconfirmed.',
            }
          if (row.label === 'Amount to collect at visit')
            return {
              ...row,
              label: 'Amount to collect at visit · provisional',
              value: `${money(lppo.balance)} provisional · verify before charging`,
              detail: `${lppo.percent}% × ${money(lppo.fee)} clinic Medicare fee reference = ${money(lppo.share)}${lppo.paid ? `; less ${money(lppo.paid)} already paid` : ''}. Reconcile the policy conflict, network, QMB protection and payer order before charging.`,
            }
          return row
        })
      : visibleRows
  const potential = result.collection_guidance?.potential_office_collection
  const costRows = [...finalRows]
  const biopsy = !cash && !model.previousEstimate ? result.medicare_biopsy_reference : null
  if (biopsy) {
    const shareIndex = costRows.findIndex((row) => row.label === 'Estimated patient share')
    if (shareIndex >= 0)
      costRows[shareIndex] = {
        label: 'Estimated Medicare-side share before other coverage',
        value: `${money(biopsy.biopsy_share_cents)}–${money(biopsy.with_em_share_cents)} provisional`,
        detail: `Four distinct punch biopsies: 11104 × 1 plus 11105 × 3 = ${money(biopsy.biopsy_allowed_cents)} CMS fee reference, with 20% Part B share ${money(biopsy.biopsy_share_cents)}. If a significant, separately documented office evaluation is payable, add 99214 ${money(biopsy.fee_99214_cents)}; the combined Medicare-side share is ${money(biopsy.with_em_share_cents)}. Other coverage and claim processing determine the final patient balance.`,
      }
    const totalIndex = costRows.findIndex((row) => row.label === 'Total payer allowed')
    costRows.splice(totalIndex < 0 ? costRows.length : totalIndex + 1, 0, {
      label: 'CMS October 2026 Houston fee reference',
      value: `11104 ${money(biopsy.fee_11104_cents)} · 11105 ${money(biopsy.fee_11105_cents)} · 99214 ${money(biopsy.fee_99214_cents)}`,
      detail: `POS 11 nonfacility physician reference. Four distinct lesions use one base punch biopsy and three add-on units for planning; the scheduled duplicate 11104 lines are not assumed independently payable. Source: ${biopsy.source_url}`,
    })
  }
  const medicareInjection =
    result.collection_guidance?.collection_rule?.mode === 'original_medicare_injection_deferral' &&
    result.benefits?.original_medicare === true &&
    result.benefits.qmb_status !== 'protected' &&
    result.benefits.deductible_remaining_cents === 0 &&
    Number(result.benefits.coinsurance_percent) === 20
      ? result.price_range?.lines?.find(
          (line) =>
            line.code === '96372' &&
            line.units === 1 &&
            line.allowed_basis === 'medicare_fee_schedule' &&
            typeof line.allowed_cents === 'number' &&
            line.allowed_cents > 0,
        )
      : null
  if (medicareInjection?.allowed_cents != null) {
    const rowIndex = costRows.findIndex((row) => row.label === 'Estimated patient share')
    costRows.splice(rowIndex < 0 ? costRows.length : rowIndex, 0, {
      label: '96372-only illustration',
      value: `${money(Math.round(medicareInjection.allowed_cents * 0.2))} before other coverage`,
      detail: `20% × ${money(medicareInjection.allowed_cents)} clinic Medicare fee with $0 deductible remaining. This applies only if 96372 is the sole covered service and the claim uses that allowance; it is not the amount to collect at arrival. Confirm any QMB or secondary protection before billing.`,
    })
  }
  if (!cash && potential && result.collection_guidance?.amount_cents === 0) {
    const collectionIndex = costRows.findIndex((row) =>
      row.label.startsWith('Amount to collect at visit'),
    )
    costRows.splice(collectionIndex < 0 ? costRows.length : collectionIndex, 0, {
      label: 'Potential office amount · conditional',
      value: money(potential.amount_cents),
      detail: [
        potentialOfficeFormula(potential),
        ...potential.issues.map((issue) => potentialOfficeIssue(issue, result.payer || 'payer')),
      ].join(' '),
    })
  }
  return (
    <>
      {!cash &&
        result.collection_guidance?.basis !== 'qmb_protection' &&
        (proxy?.scenario_kind === 'oap_office_copay_general_coinsurance' ||
          proxy?.scenario_kind === 'oap_diagnostic_office_copay') && (
          <CignaPlanningTable
            proxy={proxy}
            basis={result.collection_guidance?.basis}
            payments={result.encounter_summary?.payments_verified_cents || 0}
          />
        )}
      <CostBreakdownTable
        rows={
          !cash && !model.previousEstimate
            ? uhcQmbOfficeRows(result, costRows) || costRows
            : costRows
        }
        open={
          (model.supportedAmount ||
            (result.collection_guidance?.basis === 'healthselect_ma_zero_televisit' &&
              !model.previousEstimate &&
              !model.calculating) ||
            !!lppo ||
            !!nmOffice ||
            !!planning ||
            !!biopsy ||
            result.collection_guidance?.collection_rule?.mode ===
              'original_medicare_injection_deferral' ||
            result.collection_guidance?.basis === 'published_uhc_tx_qmb_office') &&
          !cash
        }
      />
    </>
  )
}

function CignaPlanningTable({
  proxy,
  basis,
  payments,
}: {
  proxy: NonNullable<PrevisitEstimate['fee_proxy_estimate']>
  basis?: string
  payments: number
}) {
  const balance = Math.max(0, proxy.patient_share_cents - payments)
  return (
    <details
      className="cost-breakdown cigna-planning-table"
      aria-label="Visit cost and collection planning scenario"
    >
      <summary>Visit cost and collection · planning scenario</summary>
      <div className="cost-breakdown-scroll">
        <table>
          <thead>
            <tr>
              <th scope="col">Visit cost and collection</th>
              <th scope="col">Amount</th>
              <th scope="col">Formula or source</th>
            </tr>
          </thead>
          <tbody>
            {proxy.lines?.map((line, index) => (
              <tr key={`${line.code}-${index}`}>
                <th scope="row">
                  {line.code} × {line.units || 1}
                </th>
                <td>{money(line.reference_cents)}</td>
                <td>BCBSTX office fee reference</td>
              </tr>
            ))}
            <tr>
              <th scope="row">Reference total</th>
              <td>{money(proxy.reference_total_cents)}</td>
              <td>{proxy.lines?.map((line) => money(line.reference_cents)).join(' + ')}</td>
            </tr>
            <tr>
              <th scope="row">Individual deductible applied</th>
              <td>{money(proxy.deductible_cents)}</td>
              <td>Cigna reports $0 individual deductible remaining</td>
            </tr>
            <tr>
              <th scope="row">Specialist office copay</th>
              <td>{money(proxy.copay_cents)}</td>
              <td>
                {proxy.scenario_kind === 'oap_diagnostic_office_copay'
                  ? 'One payer-reported diagnostic specialist copay per office visit'
                  : 'One payer-reported copay per visit; application to these tests is assumed'}
              </td>
            </tr>
            <tr>
              <th scope="row">Diagnostic coinsurance in this scenario</th>
              <td>{proxy.coinsurance_percent}%</td>
              <td>
                {proxy.scenario_kind === 'oap_diagnostic_office_copay'
                  ? 'Cigna diagnostic office benefit row; CPT applicability remains conditional'
                  : 'General Cigna plan row; assumed for the selected tests'}
              </td>
            </tr>
            <tr className="is-total">
              <th scope="row">
                {basis === 'claim_after_service'
                  ? 'Conditional patient share'
                  : 'Planned amount to collect at visit'}
              </th>
              <td>{money(balance)} planning estimate</td>
              <td>{feeProxyFormula(proxy, payments).total}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p className="cigna-planning-note">
        Conditional estimate using BCBS Texas reference fees, not Cigna allowed amounts. Obtain
        Cigna’s Explanation of Estimate before collection.
      </p>
    </details>
  )
}
